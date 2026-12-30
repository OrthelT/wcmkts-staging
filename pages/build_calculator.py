"""Build Calculator: end-to-end cost of producing an item.

The user picks a product in the sidebar, then decides for each buildable
input whether to build it (and where) or buy it. Calculate prices every job
through BuildCalculatorService.
"""

import math
from dataclasses import dataclass
from typing import Mapping, Optional

import pandas as pd
import streamlit as st
from millify import millify

from domain.build_plan import (
    MANUFACTURING,
    REACTION,
    STAGE_ORDER,
    BuildPlan,
    BuildPlanResult,
    BuildTree,
    Estimate,
    JobChoice,
    critical_path_seconds,
    estimate_plan,
    shopping_list,
    stage_for,
)
from logging_config import setup_logging
from pages.components.build_inputs import (
    BuildItem,
    ensure_industry_index,
    price_source_label,
    render_include_closed,
    render_industry_index_timestamp,
    render_item_picker,
    render_location_filter,
    render_run_inputs,
)
from pages.components.db_refresh import ensure_active_market_fresh
from pages.components.layout import render_legal_notice
from repositories import get_market_repository, get_sde_repository
from services import get_price_service
from services.build_calculator_service import get_build_calculator_service
from services.build_cost_service import PRICE_SOURCE_MAP, get_build_cost_service
from settings_service import SettingsService
from state import get_active_language
from ui.i18n import translate_text
from ui.market_selector import render_market_selector

logger = setup_logging(__name__)

SOURCE_BUILD = "build"
PRESETS = ("none", "components", "reactions", "all")
DEFAULT_PRESET = "reactions"
EDITABLE_COLUMNS = ("source", "structure", "me", "te", "other")
FRAGMENT_KEY = "build_calculator_body"
RESULT_KEY = "build_calc_result"
MAX_UNSCROLLED_ROWS = 20
SCROLLED_TABLE_HEIGHT = 740


# =============================================================================
# Pipeline model (pure helpers)
# =============================================================================


def default_builds(preset: str, activity: str, group_name: str) -> bool:
    """Whether the depth preset builds an input of this activity and group."""
    if preset == "all":
        return True
    if preset == "none":
        return False
    if activity == REACTION:
        return preset == "reactions"
    return group_name != "Fuel Block"


def pipeline_frame(
    tree: BuildTree,
    details: Mapping[int, dict],
    activity: str,
    preset: str,
    buy_source: str,
    component_me: int,
    component_te: int,
    default_structure: Optional[str] = None,
) -> pd.DataFrame:
    """One row per buildable input of ``activity``, with its default settings.

    Indexed by type_id, ordered by tree depth then name. The row set depends
    only on the tree, so data-editor edits stay attached to their rows.
    ``default_structure`` is the name of the structure every row starts with.
    """
    rows = []
    for node in tree.nodes.values():
        if node.type_id == tree.root_id or node.recipe.activity != activity:
            continue
        info = details.get(node.type_id, {})
        group_name = info.get("groupName") or ""
        builds = default_builds(preset, activity, group_name)
        manufacturing = activity == MANUFACTURING
        rows.append(
            {
                "type_id": node.type_id,
                "item": info.get("typeName") or str(node.type_id),
                "group": group_name,
                "depth": node.depth,
                "source": SOURCE_BUILD if builds else buy_source,
                "structure": default_structure,
                "me": component_me if manufacturing else 0,
                "te": component_te if manufacturing else 0,
                "other": 0.0,
            }
        )
    columns = ["type_id", "item", "group", "depth", *EDITABLE_COLUMNS]
    frame = pd.DataFrame(rows, columns=columns)
    return frame.sort_values(["depth", "item"], kind="stable").set_index("type_id")


def apply_edits(base: pd.DataFrame, editor_state) -> pd.DataFrame:
    """Apply a data editor's pending edits (``edited_rows``) to its base frame."""
    edited = base.copy()
    for position, changes in (editor_state or {}).get("edited_rows", {}).items():
        for column, value in changes.items():
            if column in EDITABLE_COLUMNS:
                edited.iloc[int(position), edited.columns.get_loc(column)] = value
    return edited


def _number(value, default=0.0) -> float:
    """A cell value as a float; ``default`` for an emptied cell."""
    return default if value is None or pd.isna(value) else float(value)


def choices_from_frame(
    frame: pd.DataFrame, structure_ids: Mapping[str, int]
) -> dict[int, JobChoice]:
    """Turn an edited pipeline frame into a JobChoice per input.

    A row whose structure is blank or no longer in ``structure_ids`` (for
    example after the location filter changed) gets ``structure_id=None``,
    which validation reports. It does not fall back to another structure.
    """
    choices = {}
    for type_id, row in frame.to_dict("index").items():
        builds = row["source"] == SOURCE_BUILD
        choices[int(type_id)] = JobChoice(
            build=builds,
            structure_id=structure_ids.get(row["structure"]) if builds else None,
            me=int(_number(row["me"])),
            te=int(_number(row["te"])),
            price_source=None if builds else row["source"],
            other_cost_per_unit=_number(row["other"]),
        )
    return choices


def with_estimates(
    frame: pd.DataFrame, estimates: Mapping[int, Estimate], labels: Mapping[str, str]
) -> pd.DataFrame:
    """Add the status and estimate columns a pipeline table displays."""
    shown = frame.copy()
    statuses, units, runs = [], [], []
    for type_id, source in zip(shown.index, shown["source"]):
        estimate = estimates.get(type_id)
        if estimate is None:
            statuses.append(labels["not_needed"])
            units.append(None)
            runs.append(None)
        else:
            statuses.append(labels["build"] if source == SOURCE_BUILD else labels["buy"])
            units.append(estimate.units_needed)
            runs.append(estimate.runs)
    shown["status"] = statuses
    shown["est_units"] = pd.array(units, dtype="Int64")
    shown["est_runs"] = pd.array(runs, dtype="Int64")
    return shown


def plan_signature(plan: BuildPlan, estimates: Mapping[int, Estimate]) -> tuple:
    """Hashable identity of what a calculation depends on.

    Choices for inputs the plan does not reach are left out, so editing a
    "not needed" row does not mark the results as out of date.
    """
    root = plan.tree.root_id
    reached = sorted([root, *estimates])
    return (root, plan.runs, plan.material_prices, tuple((t, plan.choices[t]) for t in reached))


def validate_plan(
    plan: BuildPlan,
    estimates: Mapping[int, Estimate],
    structures: Mapping[int, object],
    reaction_structure_ids: set[int],
    group_ids: Mapping[int, int],
    cost_service,
) -> list[int]:
    """Type IDs of built jobs whose structure is missing or cannot run the job."""
    root = plan.tree.root_id
    built = [root] + [t for t, e in estimates.items() if e.runs is not None]
    invalid = []
    for type_id in built:
        structure = structures.get(plan.choices[type_id].structure_id)
        if structure is None:
            invalid.append(type_id)
        elif plan.tree.nodes[type_id].recipe.activity == REACTION:
            if structure.structure_id not in reaction_structure_ids:
                invalid.append(type_id)
        elif not cost_service.can_build(structure, group_ids.get(type_id)):
            invalid.append(type_id)
    return invalid


# =============================================================================
# Result tables (pure helpers)
# =============================================================================


def jobs_frame(
    result: BuildPlanResult, tree: BuildTree, details: Mapping[int, dict]
) -> pd.DataFrame:
    """One row per priced job, in build order (deepest inputs first)."""
    rows = []
    for level in reversed(tree.by_depth()):
        for node in sorted(level, key=lambda n: details.get(n.type_id, {}).get("typeName", "")):
            job = result.jobs.get(node.type_id)
            if job is None:
                continue
            info = details.get(node.type_id, {})
            is_root = node.type_id == tree.root_id
            unit_cost, market = job.unit_cost, job.market_unit_price
            rows.append(
                {
                    "type_id": node.type_id,
                    "item": info.get("typeName") or str(node.type_id),
                    "stage": stage_for(job.activity, info.get("groupName") or "", is_root),
                    "structure": job.structure_name,
                    "runs": job.runs,
                    "units": job.units,
                    "leftover": job.leftover,
                    "materials_cost": job.materials_cost,
                    "job_cost": job.job_cost,
                    "other_cost": job.other_cost,
                    "own_cost": job.own_cost,
                    "unit_cost": None if unit_cost is None else round(unit_cost, 2),
                    "market_price": market,
                    "vs_buy": (unit_cost / market - 1) if unit_cost and market else None,
                }
            )
    return pd.DataFrame(rows)


def stage_frame(jobs: pd.DataFrame) -> pd.DataFrame:
    """Cost per stage, in build order, from a jobs frame."""
    stages = (
        jobs.groupby("stage")
        .agg(
            jobs=("type_id", "count"),
            materials_cost=("materials_cost", lambda s: s.sum(min_count=len(s))),
            job_cost=("job_cost", "sum"),
            other_cost=("other_cost", "sum"),
            own_cost=("own_cost", lambda s: s.sum(min_count=len(s))),
        )
        .reindex([s for s in STAGE_ORDER if s in set(jobs["stage"])])
        .reset_index()
    )
    total = stages["own_cost"].sum(min_count=len(stages))
    stages["share"] = stages["own_cost"] / total if total else None
    return stages


def shopping_frame(result: BuildPlanResult, names: Mapping[int, str]) -> pd.DataFrame:
    """Every bought material with quantity, price and cost, largest cost first."""
    rows = [
        {
            "type_id": line.type_id,
            "type_name": names.get(line.type_id) or str(line.type_id),
            "quantity": math.ceil(line.quantity),
            "unit_price": line.unit_price,
            "price_source": line.price_source,
            "cost": line.cost,
            "volume": line.volume,
        }
        for line in shopping_list(result)
    ]
    frame = pd.DataFrame(
        rows,
        columns=["type_id", "type_name", "quantity", "unit_price", "price_source", "cost",
                 "volume"],
    )
    return frame.sort_values("cost", ascending=False, na_position="first", kind="stable")


def build_multibuy(shopping: pd.DataFrame) -> str:
    """``type_name<TAB>quantity`` per line, summed per item: paste-ready for EVE Multibuy."""
    totals = shopping.groupby("type_name", sort=False)["quantity"].sum()
    return "\n".join(f"{name}\t{quantity}" for name, quantity in totals.items())


def net_profit(sell_price: float, cost_per_unit: float, tax_pct: float) -> tuple[float, float]:
    """(profit per unit, margin) after selling costs of ``tax_pct`` percent of the price."""
    profit = sell_price * (1 - tax_pct / 100) - cost_per_unit
    return profit, profit / sell_price


def format_duration(seconds: float) -> str:
    """``3d 4h`` / ``5h 12m`` / ``42m``."""
    minutes = int(seconds // 60)
    days, hours, minutes = minutes // 1440, (minutes % 1440) // 60, minutes % 60
    if days:
        return f"{days}d {hours}h"
    return f"{hours}h {minutes}m" if hours else f"{minutes}m"


# =============================================================================
# Rendering
# =============================================================================


@dataclass
class _Context:
    """Everything the page body needs from the sidebar and the databases."""

    language_code: str
    market_name: str
    item_type_id: int
    item_name: str
    item_group_id: Optional[int]
    runs: int
    me: int
    te: int
    tree: BuildTree
    details: dict[int, dict]
    final_structures: list
    component_structures: list
    reaction_structures: list


def _structure_select(label: str, structures: list, key: str, preferred: Optional[int] = None):
    """Selectbox over structures by ID; returns the chosen ID or None when empty."""
    names = {s.structure_id: s.structure for s in structures}
    ids = sorted(names, key=names.get)
    if not ids:
        st.selectbox(label, [], key=key, disabled=True)
        return None
    return st.selectbox(
        label,
        ids,
        index=ids.index(preferred) if preferred in names else 0,
        format_func=names.get,
        key=key,
    )


def _pipeline_editor(
    shown: pd.DataFrame, activity: str, structure_names: list[str], key: str, lang: str
) -> None:
    def t(name: str) -> str:
        return translate_text(lang, f"build_calc.{name}")

    sources = [SOURCE_BUILD, *PRICE_SOURCE_MAP.values()]
    source_labels = {SOURCE_BUILD: t("source_build")} | {
        source_id: translate_text(
            lang, "build_calc.source_buy", source=price_source_label(name, lang)
        )
        for name, source_id in PRICE_SOURCE_MAP.items()
    }
    manufacturing = activity == MANUFACTURING
    column_order = ["item", "group", "status", "est_units", "est_runs", "source", "structure"]
    if manufacturing:
        column_order += ["me", "te"]
    column_order.append("other")
    st.data_editor(
        shown,
        key=key,
        hide_index=True,
        # Every row is visible up to a screenful, so the pipeline reads without inner scrolling.
        height="content" if len(shown) <= MAX_UNSCROLLED_ROWS else SCROLLED_TABLE_HEIGHT,
        column_order=column_order,
        disabled=["item", "group", "status", "est_units", "est_runs"],
        column_config={
            "item": st.column_config.TextColumn(t("column_item"), pinned=True, width=230),
            "group": st.column_config.TextColumn(t("column_group"), width=110),
            "status": st.column_config.TextColumn(t("column_status"), help=t("column_status_help")),
            "est_units": st.column_config.NumberColumn(
                t("column_est_units"), help=t("column_est_help"), format="localized"
            ),
            "est_runs": st.column_config.NumberColumn(t("column_est_runs"), format="localized"),
            "source": st.column_config.SelectboxColumn(
                t("column_source"),
                options=sources,
                format_func=source_labels.get,
                required=True,
                help=t("column_source_help"),
            ),
            "structure": st.column_config.SelectboxColumn(
                t("column_structure"), options=structure_names, help=t("column_structure_help")
            ),
            "me": st.column_config.NumberColumn("ME", min_value=0, max_value=10, step=1),
            "te": st.column_config.NumberColumn("TE", min_value=0, max_value=20, step=1),
            "other": st.column_config.NumberColumn(
                t("column_other"), help=t("column_other_help"), min_value=0, format="localized"
            ),
        },
    )


@st.fragment(key=FRAGMENT_KEY)
def render_body(ctx: _Context) -> None:
    """Defaults, job pipeline and results. Edits here rerun only this fragment."""
    lang = ctx.language_code
    settings = SettingsService()
    cost_service = get_build_cost_service()
    tree = ctx.tree
    root_activity = tree.nodes[tree.root_id].recipe.activity

    def t(name: str, **kwargs) -> str:
        return translate_text(lang, f"build_calc.{name}", **kwargs)

    # ---- 1. Defaults ---------------------------------------------------

    config_grid = st.grid(2)
    
    with config_grid.cell():
        final_id = _structure_select(
                t("final_structure"), ctx.final_structures, "bc_final_structure",
                settings.default_material_structure_id,
            )
        component_id = _structure_select(
            t("component_structure"), ctx.component_structures, "bc_component_structure",
            settings.default_material_structure_id,
        )
        reaction_id = _structure_select(
            t("reaction_structure"), ctx.reaction_structures, "bc_reaction_structure"
        )
    with config_grid.cell():
        # Material price source
        source_name = st.segmented_control(
            label=translate_text(lang, "build_costs.material_price_source_label"),
            options=list(PRICE_SOURCE_MAP),
            selection_mode="single",
            key="bc_material_prices",
            format_func=lambda name: price_source_label(name, lang),
            help=t("material_prices_help"),
            default=list(PRICE_SOURCE_MAP)[0],
        )
        material_prices = PRICE_SOURCE_MAP[source_name]

        # Build coat presets 
        preset = st.segmented_control(
            t("depth_label"),
            PRESETS,
            default=DEFAULT_PRESET,
            required=True,
            format_func=lambda name: t(f"depth_{name}"),
            help=t("depth_help"),
            key="bc_depth",
        )

    # Advanced Options
    with st.expander("Advanced Options", expanded=False):
        default_me, default_te = settings.build_calculator_component_efficiency
        col_me, col_te, col_other = st.columns([1, 1, 2], divider=True)

        component_me = col_me.number_input(
            t("component_me"), min_value=0, max_value=10, value=default_me, key="bc_component_me"
        )
        component_te = col_te.number_input(
            t("component_te"), min_value=0, max_value=20, value=default_te, key="bc_component_te"
        )
        final_other = col_other.number_input(
            t("final_other_cost"),
            min_value=0.0,
            value=0.0,
            step=100_000.0,
            format="%.0f",
            help=t("final_other_cost_help"),
            key="bc_final_other",
        )
    # ---- 2. Pipeline ---------------------------------------------------
    structures = {
        s.structure_id: s
        for s in [*ctx.final_structures, *ctx.component_structures, *ctx.reaction_structures]
    }
    structure_ids = {s.structure: s.structure_id for s in structures.values()}
    reaction_ids = {s.structure_id for s in ctx.reaction_structures}
    manufacturing_names = sorted(
        s.structure for s in structures.values() if s.structure_id not in reaction_ids
    )
    reaction_names = sorted(s.structure for s in ctx.reaction_structures)

    reset_count = st.session_state.get("bc_reset_count", 0)
    bases, frames, keys = {}, {}, {}
    choices = {
        tree.root_id: JobChoice(
            build=True, structure_id=final_id, me=ctx.me, te=ctx.te,
            other_cost_per_unit=final_other,
        )
    }
    for activity, default_id in ((MANUFACTURING, component_id), (REACTION, reaction_id)):
        default_structure = structures[default_id].structure if default_id else None
        bases[activity] = pipeline_frame(
            tree, ctx.details, activity, preset, material_prices, component_me, component_te,
            default_structure,
        )
        keys[activity] = f"bc_pipeline_{activity}_{tree.root_id}_{reset_count}"
        frames[activity] = apply_edits(bases[activity], st.session_state.get(keys[activity]))
        choices.update(choices_from_frame(frames[activity], structure_ids))

    plan = BuildPlan(tree=tree, runs=ctx.runs, choices=choices, material_prices=material_prices)
    estimates = estimate_plan(plan)
    built_count = 1 + sum(1 for e in estimates.values() if e.runs is not None)
    status_labels = {
        "build": t("status_build"), "buy": t("status_buy"), "not_needed": t("status_not_needed")
    }

    st.subheader(t("pipeline_header"))
    input_count = len(tree.nodes) - 1
    if input_count == 0:
        st.caption(t("pipeline_empty"))
    else:
        st.caption(t("pipeline_caption", built=built_count - 1, total=input_count))
        for activity, names, header in (
            (MANUFACTURING, manufacturing_names, t("manufacturing_jobs")),
            (REACTION, reaction_names, t("reaction_jobs")),
        ):
            if frames[activity].empty:
                continue
            st.markdown(f"**{header}**")
            # Status and estimates come from the edited frame; the editable
            # columns are passed unedited, because the editor layers its own
            # pending edits on top.
            shown = with_estimates(frames[activity], estimates, status_labels)
            shown[list(EDITABLE_COLUMNS)] = bases[activity][list(EDITABLE_COLUMNS)]
            _pipeline_editor(shown, activity, names, keys[activity], lang)
        if reaction_names and not frames[REACTION].empty:
            st.caption(t("reaction_structures_note"))

    group_ids = {t_id: info.get("groupID") for t_id, info in ctx.details.items()}
    group_ids[tree.root_id] = ctx.item_group_id
    if root_activity == REACTION:
        reaction_ids = reaction_ids | {s.structure_id for s in ctx.final_structures}
    invalid = validate_plan(plan, estimates, structures, reaction_ids, group_ids, cost_service)
    if invalid:
        names = ", ".join(
            ctx.details.get(type_id, {}).get("typeName") or str(type_id) for type_id in invalid
        )
        st.error(t("invalid_structures", items=names))

    signature = plan_signature(plan, estimates)
    stored = st.session_state.get(RESULT_KEY)
    if stored is not None and stored["root_id"] != tree.root_id:
        stored = None
    stale = stored is not None and stored["signature"] != signature

    actions = st.container(horizontal=True, vertical_alignment="center")
    calculate = actions.button(
        t("calculate"),
        type="primary",
        disabled=bool(invalid),
        key="bc_calculate",
    )
    if actions.button(t("reset_overrides"), help=t("reset_overrides_help"), key="bc_reset"):
        st.session_state.bc_reset_count = reset_count + 1
        st.rerun(scope="fragment")
    tax_defaults = settings.build_calculator_tax_pct
    with actions.popover(t("taxes")):
        sales_tax = st.number_input(
            t("sales_tax"), 0.0, 100.0, tax_defaults["sales_tax"], step=0.1, key="bc_sales_tax"
        )
        local_broker = st.number_input(
            t("local_broker_fee", market=ctx.market_name), 0.0, 100.0,
            tax_defaults["local_broker_fee"], step=0.1, key="bc_local_broker",
        )
        jita_broker = st.number_input(
            t("jita_broker_fee"), 0.0, 100.0, tax_defaults["jita_broker_fee"], step=0.1,
            key="bc_jita_broker",
        )
    actions.caption(t("request_count", count=built_count))

    if calculate:
        progress_bar = st.progress(0.0, text=t("progress", current=0, total=built_count))
        result = get_build_calculator_service().calculate(
            plan,
            structures,
            progress_callback=lambda current, total, _message: progress_bar.progress(
                min(current / total, 1.0) if total else 0.0,
                text=t("progress", current=current, total=total),
            ),
        )
        progress_bar.empty()
        stored = {
            "root_id": tree.root_id,
            "signature": signature,
            "result": result,
            "local_price": _local_sell_price(ctx.item_type_id),
            "jita_price": _jita_sell_price(ctx.item_type_id),
        }
        st.session_state[RESULT_KEY] = stored
        stale = False

    # ---- 3. Results ----------------------------------------------------
    if stored is None:
        st.info(t("no_results_yet"))
        return
    st.subheader(t("results_header"))
    if stale:
        st.warning(t("results_stale"))
    _render_results(
        ctx, stored, sales_tax + local_broker, sales_tax + jita_broker
    )


def _local_sell_price(type_id: int) -> Optional[float]:
    try:
        price = get_market_repository().get_local_price(type_id)
    except Exception as e:
        logger.error(f"Local price lookup failed for {type_id}: {e}")
        return None
    return float(price) if price else None


def _jita_sell_price(type_id: int) -> Optional[float]:
    try:
        price = get_price_service().get_jita_prices(type_id)
    except Exception as e:
        logger.error(f"Jita price lookup failed for {type_id}: {e}")
        return None
    return float(price.sell_price) if price.has_sell_price else None


def _render_profit(column, label: str, price: Optional[float], cost: float, tax_pct: float,
                   lang: str) -> None:
    def t(name: str, **kwargs) -> str:
        return translate_text(lang, f"build_calc.{name}", **kwargs)

    if price is None:
        column.metric(label, "–", help=t("price_unavailable"))
        return
    profit, margin = net_profit(price, cost, tax_pct)
    column.metric(
        label,
        f"{millify(price, precision=2)} ISK",
        delta=t("profit_delta", profit=millify(profit, precision=2), margin=f"{margin:.1%}"),
        help=t("profit_help", tax=f"{tax_pct:.2f}"),
    )


def _render_results(ctx: _Context, stored: dict, local_tax: float, jita_tax: float) -> None:
    lang = ctx.language_code
    result: BuildPlanResult = stored["result"]
    tree, details = ctx.tree, ctx.details

    def t(name: str, **kwargs) -> str:
        return translate_text(lang, f"build_calc.{name}", **kwargs)

    def name_of(type_id: int) -> str:
        return details.get(type_id, {}).get("typeName") or str(type_id)

    bought_ids = sorted({line.type_id for job in result.jobs.values() for line in job.bought})
    names = {type_id: name_of(type_id) for type_id in tree.nodes}
    missing = [type_id for type_id in bought_ids if type_id not in names]
    if missing:
        try:
            extra = get_sde_repository().get_type_details(missing)
            names.update(zip(extra["typeID"].astype(int), extra["typeName"]))
        except Exception as e:
            logger.error(f"Material name lookup failed: {e}")

    for type_id, message in result.errors.items():
        st.error(t("job_failed", item=names.get(type_id, type_id), error=message))
    if result.unpriced:
        unpriced = ", ".join(sorted(str(names.get(i, i)) for i in result.unpriced))
        st.error(t("unpriced_materials", items=unpriced))

    total, per_unit = result.total_cost, result.cost_per_unit
    if total is None:
        st.warning(t("totals_withheld"))
    else:
        col_total, col_unit, col_local, col_jita = st.columns(4)
        col_total.metric(t("total_cost"), f"{millify(total, precision=2)} ISK")
        duration = critical_path_seconds(result, tree)
        col_unit.metric(
            t("cost_per_unit"),
            f"{millify(per_unit, precision=2)} ISK",
            help=t("cost_per_unit_help", units=result.units),
        )
        if duration is not None:
            col_unit.caption(t("build_time", time=format_duration(duration)))
        _render_profit(
            col_local, t("sell_at", market=ctx.market_name), stored["local_price"], per_unit,
            local_tax, lang,
        )
        _render_profit(
            col_jita, t("sell_at", market="Jita"), stored["jita_price"], per_unit, jita_tax, lang
        )
    if result.invention_cost_per_unit:
        st.caption(
            t("invention_hint", cost=millify(result.invention_cost_per_unit, precision=2))
        )

    jobs = jobs_frame(result, tree, details)
    if jobs.empty:
        return
    stage_labels = {stage: t(f"stage_{stage}") for stage in STAGE_ORDER}
    money = {"format": "compact"}

    st.markdown(f"**{t('stage_table_header')}**")
    stages = stage_frame(jobs)
    stages["stage"] = stages["stage"].map(stage_labels)
    st.dataframe(
        stages,
        hide_index=True,
        column_config={
            "stage": st.column_config.TextColumn(t("column_stage")),
            "jobs": st.column_config.NumberColumn(t("column_jobs"), width="small"),
            "materials_cost": st.column_config.NumberColumn(
                t("column_materials_cost"), help=t("column_materials_cost_help"), **money
            ),
            "job_cost": st.column_config.NumberColumn(
                t("column_job_cost"), help=t("column_job_cost_help"), **money
            ),
            "other_cost": st.column_config.NumberColumn(t("column_other_total"), **money),
            "own_cost": st.column_config.NumberColumn(t("column_subtotal"), **money),
            "share": st.column_config.ProgressColumn(
                t("column_share"), format="percent", min_value=0, max_value=1
            ),
        },
    )

    st.markdown(f"**{t('jobs_table_header')}**")
    jobs["stage"] = jobs["stage"].map(stage_labels)
    st.dataframe(
        jobs,
        hide_index=True,
        column_order=[
            "item", "stage", "structure", "runs", "units", "leftover", "own_cost", "unit_cost",
            "market_price", "vs_buy",
        ],
        column_config={
            "item": st.column_config.TextColumn(t("column_item"), pinned=True),
            "stage": st.column_config.TextColumn(t("column_stage")),
            "structure": st.column_config.TextColumn(t("column_structure")),
            "runs": st.column_config.NumberColumn(t("column_runs"), format="localized"),
            "units": st.column_config.NumberColumn(t("column_units"), format="localized"),
            "leftover": st.column_config.NumberColumn(
                t("column_leftover"), help=t("column_leftover_help"), format="localized"
            ),
            "own_cost": st.column_config.NumberColumn(
                t("column_own_cost"), help=t("column_own_cost_help"), **money
            ),
            "unit_cost": st.column_config.NumberColumn(
                t("column_unit_cost"), help=t("column_unit_cost_help"), format="localized"
            ),
            "market_price": st.column_config.NumberColumn(
                t("column_market_price"), help=t("column_market_price_help"), format="localized"
            ),
            "vs_buy": st.column_config.NumberColumn(
                t("column_vs_buy"), help=t("column_vs_buy_help"), format="percent"
            ),
        },
    )
    leftover_value = sum(
        job.leftover * job.loaded_cost / job.units
        for job in result.jobs.values()
        if job.loaded_cost is not None and job.leftover > 0
    )
    if leftover_value:
        st.caption(t("leftover_note", value=millify(leftover_value, precision=2)))

    shopping = shopping_frame(result, names)
    if shopping.empty:
        return
    st.markdown(f"**{t('shopping_header')}**")
    source_labels = {
        source_id: price_source_label(name, lang) for name, source_id in PRICE_SOURCE_MAP.items()
    }
    shopping["price_source"] = shopping["price_source"].map(source_labels)
    col_table, col_export = st.columns([3, 2])
    col_table.dataframe(
        shopping,
        hide_index=True,
        column_order=["type_name", "quantity", "unit_price", "price_source", "cost", "volume"],
        column_config={
            "type_name": st.column_config.TextColumn(t("column_material")),
            "quantity": st.column_config.NumberColumn(t("column_quantity"), format="localized"),
            "unit_price": st.column_config.NumberColumn(t("column_unit_price"), format="localized"),
            "price_source": st.column_config.TextColumn(t("column_price_source")),
            "cost": st.column_config.NumberColumn(t("column_cost"), **money),
            "volume": st.column_config.NumberColumn(t("column_volume"), format="compact"),
        },
    )
    with col_export:
        st.caption(
            t(
                "shopping_caption",
                count=shopping["type_name"].nunique(),
                volume=f"{shopping['volume'].sum():,.0f}",
            )
        )
        st.code(build_multibuy(shopping), language=None, height=250)
        st.download_button(
            translate_text(lang, "doctrine_report.download_csv"),
            data=shopping.to_csv(index=False),
            file_name=f"build_calculator_{ctx.item_name.replace(' ', '_')}.csv",
            mime="text/csv",
            on_click="ignore",
            key="bc_download",
        )

# TODO replace dummy data with actual values
def render_build_job_header(item: BuildItem, runs: str, me: str, te: str, language_code: str):
    # determine header image (render for ships, icon for everything else)
    if item.category_id == 6:
        image_type = "render?size=256"
    else:
        image_type="icon"
    item_image_url = f"https://images.evetech.net/types/{item.type_id}/{image_type}"
    
    # this is dummy data that should be replaced with live data
    header_grid = st.grid(6, gap="xxsmall")
    buildqty=4
    price_4h = 163400000
    price_jita = 162900000
    pdelta = price_4h-price_jita
    jitadelta=(pdelta/price_jita)*100
    matcosts = 122300000
    jobcosts = 6710000
    othcosts = 2151000
    buildcosts=matcosts+jobcosts+othcosts
    tax=price_4h*.0437
    netprice=price_4h-tax
    netprofit=netprice-buildcosts

    with header_grid.cell(column_span=2): 
        with st.card(
        label=translate_text(
            language_code, 
            key="build_costs.header",
            item_name=item.display_name),
        elevated=True,
        border=True,
        ):
            img_col, item_col = st.columns([0.3,0.7])
            with img_col:
                st.image(item_image_url)
            with item_col:
                st.header(item.display_name,divider="green")
                st.markdown(
                    f'''
                        **Runs:** :orange[{runs}] |  **ME:** :blue[{me}]  **TE:** :blue[{te}]
                '''
                )

    with header_grid.cell():
        st.metric(label="Net Profit per Item", value=millify(netprofit,1),delta=netprofit/buildcosts, delta_description=f"after {millify(tax,1)} tax", format='percent',border=True, height='stretch')
        st.metric(label=f"Total Profit ({buildqty} items)", value=millify(netprofit*buildqty,1),  border=True)

    with header_grid.cell():
        if jitadelta >= 0:
            jdcolor="green-badge"
        else:
            jdcolor="red-badge"

        with st.card(
                label = "Market Prices"):
            st.markdown(
                f'''Jita: **{millify(price_jita,precision=1)}** :small[({millify(price_jita*buildqty,1)} tot.)]  
                        4-HWWF: **{millify(price_4h,1)}** :small[({millify(price_4h*buildqty,1)} tot.)]  
                        :small[Jita Delta: :{jdcolor}[{millify(jitadelta,1)}%]]
                        ''')
        st.metric(label="Sell Price (after tax)", value=millify(netprice,1), border=True)

    with header_grid.cell(row_span=1):
        with st.card(
            label = "Costs per item"):
            st.markdown(f'''
                materials: :orange[{millify(matcosts, precision=1)}]  
                job costs: :orange[{millify(jobcosts, precision=1)}]  
                other: :orange[{millify(othcosts, precision=1)}]
                ''')
        st.metric(label="Build Costs", value=millify(131315000, precision=1), border=True)

# =============================================================================
# Main Page
# =============================================================================


def main():
    language_code = get_active_language()
    market = render_market_selector()

    if not ensure_active_market_fresh(market.database_alias):
        st.error(
            f"Database for **{market.name}** is not available. "
            "Check Turso credentials and network connectivity."
        )
        st.stop()

    ensure_industry_index()
    st.title(translate_text(language_code, "build_calc.title"))

    item = render_item_picker(language_code, reaction_products=True)
    runs, me, te = render_run_inputs(language_code)
    st.sidebar.divider()
    location = render_location_filter(language_code)
    include_closed = render_include_closed(language_code)
    render_industry_index_timestamp(language_code)

    try:
        tree = get_build_calculator_service().get_tree(item.type_id)
    except Exception as e:
        logger.error(f"Recipe lookup failed for {item.type_id}: {e}")
        st.error(translate_text(language_code, "build_calc.recipes_unavailable"))
        st.stop()
    if tree is None:
        st.warning(
            translate_text(language_code, "build_calc.no_recipe", item=item.display_name)
        )
        st.stop()

    try:
        details_df = get_sde_repository().get_type_details(list(tree.nodes))
    except Exception as e:
        logger.error(f"Type detail lookup failed for {item.type_id}: {e}")
        st.error(translate_text(language_code, "build_calc.recipes_unavailable"))
        st.stop()
    details = details_df.set_index("typeID").to_dict("index")

    cost_service = get_build_cost_service()
    in_systems = location.in_systems
    reaction_structures = cost_service.get_reaction_structures(
        include_closed=include_closed, in_systems=in_systems
    )
    if tree.nodes[tree.root_id].recipe.activity == REACTION:
        final_structures = reaction_structures
    else:
        final_structures = cost_service.get_structures(
            item.group_id, include_closed=include_closed, in_systems=in_systems
        )
    component_structures = cost_service.get_component_structures(
        include_closed=include_closed, in_systems=in_systems
    )

    render_build_job_header(item, runs, me, te, language_code)

    if location.jumps is not None:
        st.sidebar.caption(
            translate_text(
                language_code,
                "build_costs.structures_in_range",
                count=len({s.structure_id for s in final_structures + component_structures
                           + reaction_structures}),
                jumps=location.max_jumps,
                system=location.origin_name,
            )
        )
    if not final_structures:
        st.warning(translate_text(language_code, "build_calc.no_final_structure"))
        st.stop()

    render_body(
        _Context(
            language_code=language_code,
            market_name=market.short_name,
            item_type_id=item.type_id,
            item_name=item.name,
            item_group_id=item.group_id,
            runs=runs,
            me=me,
            te=te,
            tree=tree,
            details=details,
            final_structures=final_structures,
            component_structures=component_structures,
            reaction_structures=reaction_structures,
        )
    )
    render_legal_notice()


if __name__ == "__main__":
    main()
