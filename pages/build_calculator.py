"""Build Calculator: end-to-end cost of producing an item.

The user picks a product in the sidebar, then decides for each buildable
input whether to build it (and where) or buy it. Calculate prices every job
through BuildCalculatorService. Taxes, the invention toggle and the owned
materials toggle are applied when the results are shown, so changing them
needs no new calculation.
"""

import math
from dataclasses import dataclass, replace
from typing import Mapping, Optional, Sequence

import pandas as pd
import streamlit as st
from millify import millify

from domain.build_plan import (
    MANUFACTURING,
    REACTION,
    STAGE_COMPONENTS,
    STAGE_ORDER,
    STAGE_REACTIONS,
    BuildPlan,
    BuildPlanResult,
    BuildTree,
    CostSummary,
    Decryptor,
    Estimate,
    Invention,
    JobChoice,
    critical_path_seconds,
    estimate_plan,
    material_totals,
    stage_for,
    summarize_costs,
    unit_costs,
)
from logging_config import setup_logging
from pages.components.build_inputs import (
    RunLock,
    ensure_industry_index,
    price_source_label,
    order_by_jumps,
    render_include_closed,
    render_industry_index_timestamp,
    render_item_picker,
    render_location_filter,
    structure_label,
    render_run_inputs,
)
from pages.components.db_refresh import ensure_active_market_fresh
from pages.components.layout import render_legal_notice
from repositories import get_market_repository, get_sde_repository
from services import get_price_service
from services.build_calculator_service import get_build_calculator_service
from services.build_cost_service import PRICE_SOURCE_MAP, get_build_cost_service
from services.pricer_service import get_pricer_service
from services.type_name_localization import get_localized_name_map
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
OWNED_KEY = "build_calc_owned"
# The decryptor select sits in the fragment; main() reads it for the sidebar.
DECRYPTOR_KEY = "bc_decryptor"
MAX_UNSCROLLED_ROWS = 20
SCROLLED_TABLE_HEIGHT = 740
SHIP_CATEGORY_ID = 6
HEADER_MIN_COLUMN_WIDTH = 170
# The job pipeline lists inputs in build order, one table per stage.
PIPELINE_STAGES = ((STAGE_REACTIONS, REACTION), (STAGE_COMPONENTS, MANUFACTURING))
# P&L lines that total the lines above them.
PNL_SUBTOTALS = ("net_revenue", "outlay", "build_cost", "profit")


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
        builds = default_builds(preset, activity, info.get("groupName") or "")
        manufacturing = activity == MANUFACTURING
        rows.append(
            {
                "type_id": node.type_id,
                "item": info.get("typeName") or str(node.type_id),
                "depth": node.depth,
                "source": SOURCE_BUILD if builds else buy_source,
                "structure": default_structure,
                "me": component_me if manufacturing else 0,
                "te": component_te if manufacturing else 0,
                "other": 0.0,
            }
        )
    columns = ["type_id", "item", "depth", *EDITABLE_COLUMNS]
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


def with_estimates(frame: pd.DataFrame, estimates: Mapping[int, Estimate]) -> pd.DataFrame:
    """Add ``est_units``: the estimated quantity needed, blank for an input nothing uses."""
    shown = frame.copy()
    units = [estimates[t].units_needed if t in estimates else None for t in shown.index]
    shown["est_units"] = pd.array(units, dtype="Int64")
    return shown


def owned_quantities(items: Sequence) -> dict[int, float]:
    """Total quantity per type_id from parsed items (``type_id`` and ``quantity``)."""
    owned: dict[int, float] = {}
    for item in items:
        if item.type_id is not None and item.quantity > 0:
            owned[int(item.type_id)] = owned.get(int(item.type_id), 0.0) + item.quantity
    return owned


def plan_signature(plan: BuildPlan, estimates: Mapping[int, Estimate]) -> tuple:
    """Hashable identity of what a calculation depends on.

    Choices for inputs the plan does not reach are left out, so editing a
    "not needed" row does not mark the results as out of date.
    """
    root = plan.tree.root_id
    reached = sorted([root, *estimates])
    return (
        root,
        plan.runs,
        plan.material_prices,
        tuple((t, plan.choices[t]) for t in reached),
        tuple(sorted(plan.owned.items())),
        plan.invention,
    )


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


@dataclass(frozen=True)
class Sale:
    """Selling the final product in one market. Rates are percent of the price."""

    market: str
    unit_price: Optional[float]  # None when no sell price is available
    sales_tax_pct: float
    broker_fee_pct: float

    @property
    def tax_pct(self) -> float:
        return self.sales_tax_pct + self.broker_fee_pct

    @property
    def net_unit_price(self) -> Optional[float]:
        """What one unit brings in after sales tax and broker fee."""
        if self.unit_price is None:
            return None
        return self.unit_price * (1 - self.tax_pct / 100)


def jobs_frame(
    result: BuildPlanResult,
    tree: BuildTree,
    details: Mapping[int, dict],
    costs: Mapping[int, Optional[float]],
) -> pd.DataFrame:
    """One row per priced job, in build order (deepest inputs first).

    ``costs`` is the cost of one produced unit per job, from ``unit_costs()``.
    """
    rows = []
    for level in reversed(tree.by_depth()):
        for node in sorted(level, key=lambda n: details.get(n.type_id, {}).get("typeName", "")):
            job = result.jobs.get(node.type_id)
            if job is None:
                continue
            info = details.get(node.type_id, {})
            unit_cost, market = costs.get(node.type_id), job.market_unit_price
            rows.append(
                {
                    "type_id": node.type_id,
                    "item": info.get("typeName") or str(node.type_id),
                    "stage": stage_for(job.activity, node.type_id == tree.root_id),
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
    """What was spent in each stage, in build order, from a jobs frame."""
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
    """Every material to buy with quantity, price and cost, largest cost first.

    Owned stock is already deducted; a material it covers in full is left out.
    """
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
        for line in material_totals(result)
        if line.quantity > 0
    ]
    frame = pd.DataFrame(
        rows,
        columns=["type_id", "type_name", "quantity", "unit_price", "price_source", "cost",
                 "volume"],
    )
    return frame.sort_values("cost", ascending=False, na_position="first", kind="stable")


def owned_frame(result: BuildPlanResult, names: Mapping[int, str]) -> pd.DataFrame:
    """Owned stock the plan uses: one row per item with its value, largest first."""
    rows = [
        {
            "type_id": line.type_id,
            "type_name": names.get(line.type_id) or str(line.type_id),
            "quantity": line.owned_quantity,
            "value": line.owned_value,
        }
        for line in material_totals(result)
        if line.owned_quantity > 0
    ]
    frame = pd.DataFrame(rows, columns=["type_id", "type_name", "quantity", "value"])
    frame = frame.groupby(["type_id", "type_name"], as_index=False).agg(
        quantity=("quantity", "sum"), value=("value", lambda s: s.sum(min_count=len(s)))
    )
    return frame.sort_values("value", ascending=False, na_position="first", kind="stable")


def build_multibuy(shopping: pd.DataFrame) -> str:
    """``type_name<TAB>quantity`` per line, summed per item: paste-ready for EVE Multibuy."""
    totals = shopping.groupby("type_name", sort=False)["quantity"].sum()
    return "\n".join(f"{name}\t{quantity}" for name, quantity in totals.items())


def net_profit(sell_price: float, cost_per_unit: float, tax_pct: float) -> tuple[float, float]:
    """(profit per unit, margin) after selling costs of ``tax_pct`` percent of the price."""
    profit = sell_price * (1 - tax_pct / 100) - cost_per_unit
    return profit, profit / sell_price


def pnl_frame(summary: CostSummary, sales: Sequence[Sale]) -> pd.DataFrame:
    """Profit and loss statement: one row per line, one column per market in ``sales``.

    Indexed by line key. Amounts are ISK totals for every unit built; costs
    and deductions are negative. ``margin`` is profit as a share of revenue.
    A market with no sell price has no revenue, profit or margin.
    """
    owned = summary.owned_value if summary.owned_counted else 0.0
    invention = summary.invention if summary.invention_counted else 0.0
    costs = {
        "materials": -summary.materials,
        "owned": -owned,
        "job_fees": -summary.job_fees,
        "other": -summary.other,
    }
    if summary.invention is not None:
        costs["invention"] = -invention
    costs |= {
        "outlay": -summary.outlay,
        "leftovers": summary.leftover_value,
        "build_cost": -summary.build_cost,
    }
    columns = {}
    for sale in sales:
        if sale.unit_price is None:
            revenue = dict.fromkeys(("revenue", "sales_tax", "broker_fee", "net_revenue"))
            profit = margin = unit_profit = None
        else:
            gross = sale.unit_price * summary.units
            revenue = {
                "revenue": gross,
                "sales_tax": -gross * sale.sales_tax_pct / 100,
                "broker_fee": -gross * sale.broker_fee_pct / 100,
                "net_revenue": sale.net_unit_price * summary.units,
            }
            profit = revenue["net_revenue"] - summary.build_cost
            margin = profit / gross if gross else None
            unit_profit = profit / summary.units if summary.units else None
        columns[sale.market] = revenue | costs | {
            "profit": profit,
            "margin": margin,
            "unit_cost": None if summary.cost_per_unit is None else -summary.cost_per_unit,
            "unit_profit": unit_profit,
        }
    return pd.DataFrame(columns, dtype="float64")


def format_isk(value) -> str:
    """Whole ISK with thousands separators; a deduction in parentheses; blank when unknown."""
    if value is None or pd.isna(value):
        return "–"
    rounded = round(value)
    return f"({-rounded:,})" if rounded < 0 else f"{rounded:,}"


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
    item_display_name: str
    item_group_id: Optional[int]
    item_category_id: Optional[int]
    runs: int
    me: int
    te: int
    tree: BuildTree
    details: dict[int, dict]
    final_structures: list
    component_structures: list
    reaction_structures: list
    jumps: Optional[dict[int, int]]  # system_id -> jumps from the chosen system; None when off
    # Decryptors offered for the product: empty when it is not Tech II, None
    # when they could not be read.
    decryptors: Optional[list[Decryptor]]
    decryptor_id: Optional[int]  # the decryptor runs, me and te above come from
    local_price: Optional[float]  # sell price of the product; None when unavailable
    jita_price: Optional[float]


def decryptor_label(decryptor: Decryptor, language_code: str) -> str:
    """A decryptor's name with what it changes on the invented copy."""
    return translate_text(
        language_code,
        "build_calc.decryptor_option",
        name=decryptor.name,
        chance=f"{decryptor.probability_multiplier:g}",
        me=f"{decryptor.me_modifier:+d}",
        te=f"{decryptor.te_modifier:+d}",
        runs=f"{decryptor.run_modifier:+d}",
    )


def _decryptors_for(type_id: int, language_code: str) -> Optional[list[Decryptor]]:
    """Decryptors offered for a product, named in the active language.

    Empty when the product is not Tech II; None when the SDE read fails.
    """
    sde_repo = get_sde_repository()
    try:
        if type_id not in sde_repo.get_tech2_type_ids():
            return []
        decryptors = sde_repo.get_decryptors()
    except Exception as e:
        logger.error(f"Decryptor lookup failed for {type_id}: {e}")
        return None
    names = get_localized_name_map([d.type_id for d in decryptors], sde_repo, language_code, logger)
    return [replace(d, name=names.get(d.type_id, d.name)) for d in decryptors]


def _clear_decryptor() -> None:
    st.session_state[DECRYPTOR_KEY] = None


def _decryptor_lock(item, decryptor: Decryptor, language_code: str) -> RunLock:
    """The sidebar lock for an active decryptor. Stops the page when the copy is unknown.

    The invented copy's runs, ME and TE come from the cost API. When that
    lookup fails the page shows the error and a way to clear the decryptor:
    it does not go on with the manual values.
    """
    clear_label = translate_text(language_code, "build_calc.decryptor_clear")
    try:
        invented = get_build_calculator_service().get_invented_blueprint(
            item.type_id, decryptor.type_id
        )
    except LookupError as e:
        logger.error(f"Invented blueprint lookup failed for {item.type_id}: {e}")
        st.error(
            translate_text(
                language_code,
                "build_calc.decryptor_lookup_failed",
                decryptor=decryptor.name,
                item=item.display_name,
            )
        )
        st.button(
            clear_label, on_click=_clear_decryptor, icon=":material/lock_open:",
            key="bc_decryptor_clear_failed",
        )
        st.stop()
    return RunLock(
        runs=invented.runs,
        me=invented.me,
        te=invented.te,
        message=translate_text(
            language_code,
            "build_calc.decryptor_active",
            decryptor=decryptor.name,
            runs=invented.runs,
            me=invented.me,
            te=invented.te,
        ),
        clear_label=clear_label,
        on_clear=_clear_decryptor,
    )


def _structure_select(
    label: str,
    structures: list,
    key: str,
    jumps: Optional[dict[int, int]],
    preferred: Optional[int] = None,
):
    """Selectbox over structures by ID; returns the chosen ID or None when empty.

    The options are nearest first when a system is chosen (``jumps``), else by name.
    """
    labels = {s.structure_id: structure_label(s, jumps) for s in order_by_jumps(structures, jumps)}
    ids = list(labels)
    if not ids:
        st.selectbox(label, [], key=key, disabled=True)
        return None
    return st.selectbox(
        label,
        ids,
        index=ids.index(preferred) if preferred in labels else 0,
        format_func=labels.get,
        key=key,
    )


def _pipeline_editor(
    shown: pd.DataFrame, activity: str, structure_labels: Mapping[str, str], key: str,
    alt: str, lang: str,
) -> None:
    """One stage's editor. ``structure_labels`` maps a structure name to its option label."""
    def t(name: str) -> str:
        return translate_text(lang, f"build_calc.{name}")

    sources = [SOURCE_BUILD, *PRICE_SOURCE_MAP.values()]
    source_labels = {SOURCE_BUILD: t("source_build")} | {
        source_id: translate_text(
            lang, "build_calc.source_buy", source=price_source_label(name, lang)
        )
        for name, source_id in PRICE_SOURCE_MAP.items()
    }
    column_order = ["item", "est_units", "source", "structure"]
    if activity == MANUFACTURING:
        column_order += ["me", "te"]
    column_order.append("other")
    st.data_editor(
        shown,
        key=key,
        alt=alt,
        hide_index=True,
        # Every row is visible up to a screenful, so the pipeline reads without inner scrolling.
        height="content" if len(shown) <= MAX_UNSCROLLED_ROWS else SCROLLED_TABLE_HEIGHT,
        column_order=column_order,
        disabled=["item", "est_units"],
        column_config={
            "item": st.column_config.TextColumn(t("column_item"), pinned=True, width=230),
            "est_units": st.column_config.NumberColumn(
                t("column_est_units"), help=t("column_est_help"), format="localized"
            ),
            "source": st.column_config.SelectboxColumn(
                t("column_source"),
                options=sources,
                format_func=source_labels.get,
                required=True,
                help=t("column_source_help"),
            ),
            "structure": st.column_config.SelectboxColumn(
                t("column_structure"),
                options=list(structure_labels),
                format_func=lambda name: structure_labels.get(name, name),
                help=t("column_structure_help"),
            ),
            "me": st.column_config.NumberColumn("ME", min_value=0, max_value=10, step=1),
            "te": st.column_config.NumberColumn("TE", min_value=0, max_value=20, step=1),
            "other": st.column_config.NumberColumn(
                t("column_other"), help=t("column_other_help"), min_value=0, format="localized"
            ),
        },
    )


def _parse_owned(text: str):
    """Parse pasted materials with the Pricer's parser. Returns None when it fails.

    The result is kept in session state for as long as the text is unchanged,
    so other edits on the page do not repeat the SDE lookups.
    """
    cached = st.session_state.get(OWNED_KEY)
    if cached is None or cached["text"] != text:
        try:
            parsed = get_pricer_service().parse_items(text)
        except Exception as e:
            logger.error(f"Owned materials could not be parsed: {e}")
            return None
        cached = {"text": text, "parsed": parsed}
        st.session_state[OWNED_KEY] = cached
    return cached["parsed"]


def _owned_input(tree: BuildTree, lang: str) -> tuple[dict[int, float], bool]:
    """Render the owned-materials paste box.

    Returns the owned quantity of every pasted type this build can use, and
    whether owned stock counts toward the build cost.
    """
    def t(name: str, **kwargs) -> str:
        return translate_text(lang, f"build_calc.{name}", **kwargs)

    col_text, col_info = st.columns([3, 2])
    text = col_text.text_area(
        t("owned_label"),
        height=160,
        placeholder=t("owned_placeholder"),
        help=t("owned_help"),
        key="bc_owned_text",
    )
    with col_info:
        count_value = st.toggle(
            t("owned_count_value"), value=True, help=t("owned_count_value_help"),
            key="bc_owned_count",
        )
        text = (text or "").strip()
        if not text:
            st.caption(t("owned_empty"))
            return {}, count_value
        parsed = _parse_owned(text)
        if parsed is None:
            st.error(t("owned_unreadable"))
            return {}, count_value

        usable_ids = {
            material_id for node in tree.nodes.values() for material_id, _ in node.recipe.materials
        }
        quantities = owned_quantities(parsed.items)
        owned = {type_id: qty for type_id, qty in quantities.items() if type_id in usable_ids}
        st.caption(t("owned_summary", used=len(owned), count=len(quantities)))
        unused = sorted(
            {item.display_name for item in parsed.items if item.type_id not in usable_ids}
        )
        if unused:
            st.caption(t("owned_unused", items=", ".join(unused)))
        if parsed.errors:
            st.warning("\n".join(f"- {error}" for error in parsed.errors), title=t("owned_errors"))
    return owned, count_value


@st.fragment(key=FRAGMENT_KEY)
def render_body(ctx: _Context) -> None:
    """Header, settings, job pipeline and results. Edits here rerun only this fragment."""
    lang = ctx.language_code
    settings = SettingsService()
    cost_service = get_build_cost_service()
    tree = ctx.tree
    root_activity = tree.nodes[tree.root_id].recipe.activity

    def t(name: str, **kwargs) -> str:
        return translate_text(lang, f"build_calc.{name}", **kwargs)

    # The header shows the result, which is known only at the end of the run.
    header = st.container()

    # ---- Settings ------------------------------------------------------
    config_grid = st.grid(2)
    with config_grid.card(t("structures_card"), icon=":material/factory:"):
        final_id = _structure_select(
            t("final_structure"), ctx.final_structures, "bc_final_structure", ctx.jumps,
            settings.default_material_structure_id,
        )
        component_id = _structure_select(
            t("component_structure"), ctx.component_structures, "bc_component_structure",
            ctx.jumps, settings.default_material_structure_id,
        )
        reaction_id = _structure_select(
            t("reaction_structure"), ctx.reaction_structures, "bc_reaction_structure", ctx.jumps
        )
    with config_grid.card(t("prices_card"), icon=":material/sell:"):
        source_name = st.segmented_control(
            label=translate_text(lang, "build_costs.material_price_source_label"),
            options=list(PRICE_SOURCE_MAP),
            default=list(PRICE_SOURCE_MAP)[0],
            required=True,
            format_func=lambda name: price_source_label(name, lang),
            help=t("material_prices_help"),
            key="bc_material_prices",
        )
        material_prices = PRICE_SOURCE_MAP[source_name]
        preset = st.segmented_control(
            t("depth_label"),
            PRESETS,
            default=DEFAULT_PRESET,
            required=True,
            format_func=lambda name: t(f"depth_{name}"),
            help=t("depth_help"),
            key="bc_depth",
        )

    # Calculate sits here, above the less used settings. It is drawn further
    # down, once the plan those settings produce is known.
    actions = st.container()

    with st.expander(t("advanced_options"), icon=":material/tune:"):
        default_me, default_te = settings.build_calculator_component_efficiency
        tax_defaults = settings.build_calculator_tax_pct
        col_me, col_te, col_other = st.columns(3)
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
        col_sales, col_local, col_jita = st.columns(3)
        sales_tax = col_sales.number_input(
            t("sales_tax"), 0.0, 100.0, tax_defaults["sales_tax"], step=0.1,
            help=t("taxes_help"), key="bc_sales_tax",
        )
        local_broker = col_local.number_input(
            t("local_broker_fee", market=ctx.market_name), 0.0, 100.0,
            tax_defaults["local_broker_fee"], step=0.1, key="bc_local_broker",
        )
        jita_broker = col_jita.number_input(
            t("jita_broker_fee"), 0.0, 100.0, tax_defaults["jita_broker_fee"], step=0.1,
            key="bc_jita_broker",
        )
        invention_level = settings.build_calculator_invention_skill_level
        include_invention = st.toggle(
            t("include_invention"), value=True,
            help=t("include_invention_help", level=invention_level),
            key="bc_include_invention",
        )
        if ctx.decryptors is None:
            st.warning(t("decryptors_unavailable"))
        elif ctx.decryptors:
            decryptor_labels = {
                d.type_id: decryptor_label(d, lang) for d in ctx.decryptors
            }
            selected_decryptor = st.selectbox(
                t("decryptor_label"),
                list(decryptor_labels),
                index=None,
                format_func=decryptor_labels.get,
                placeholder=t("decryptor_none"),
                help=t("decryptor_help"),
                key=DECRYPTOR_KEY,
            )
            # The sidebar, drawn outside this fragment, shows the invented
            # copy's runs, ME and TE, so the whole page has to run again.
            if selected_decryptor != ctx.decryptor_id:
                st.rerun()

    with st.expander(t("owned_header"), icon=":material/inventory_2:"):
        owned, count_owned = _owned_input(tree, lang)

    # ---- Plan ----------------------------------------------------------
    structures = {
        s.structure_id: s
        for s in [*ctx.final_structures, *ctx.component_structures, *ctx.reaction_structures]
    }
    structure_ids = {s.structure: s.structure_id for s in structures.values()}
    reaction_ids = {s.structure_id for s in ctx.reaction_structures}
    # Option labels by structure name, in the order the editors list them.
    structure_labels = {
        activity: {
            s.structure: structure_label(s, ctx.jumps) for s in order_by_jumps(found, ctx.jumps)
        }
        for activity, found in (
            (MANUFACTURING, [s for s in structures.values() if s.structure_id not in reaction_ids]),
            (REACTION, ctx.reaction_structures),
        )
    }
    default_ids = {MANUFACTURING: component_id, REACTION: reaction_id}

    reset_count = st.session_state.get("bc_reset_count", 0)
    bases, frames, keys = {}, {}, {}
    choices = {
        tree.root_id: JobChoice(
            build=True, structure_id=final_id, me=ctx.me, te=ctx.te,
            other_cost_per_unit=final_other,
        )
    }
    for activity, default_id in default_ids.items():
        default_structure = structures[default_id].structure if default_id else None
        bases[activity] = pipeline_frame(
            tree, ctx.details, activity, preset, material_prices, component_me, component_te,
            default_structure,
        )
        keys[activity] = f"bc_pipeline_{activity}_{tree.root_id}_{reset_count}"
        frames[activity] = apply_edits(bases[activity], st.session_state.get(keys[activity]))
        choices.update(choices_from_frame(frames[activity], structure_ids))

    plan = BuildPlan(
        tree=tree, runs=ctx.runs, choices=choices, material_prices=material_prices, owned=owned,
        invention=(
            Invention(invention_level, ctx.decryptor_id) if root_activity == MANUFACTURING
            else None
        ),
    )
    estimates = estimate_plan(plan)
    built_ids = {type_id for type_id, e in estimates.items() if e.runs is not None}
    input_count = len(tree.nodes) - 1

    # ---- Job pipeline --------------------------------------------------
    with st.expander(t("pipeline_header"), icon=":material/account_tree:"):
        if input_count == 0:
            st.caption(t("pipeline_empty"))
        else:
            st.caption(t("pipeline_help"))
        for stage, activity in PIPELINE_STAGES:
            frame = frames[activity]
            if frame.empty:
                continue
            stage_label = t(f"stage_{stage}")
            st.markdown(
                t(
                    "pipeline_stage",
                    stage=stage_label,
                    built=len(built_ids & set(frame.index)),
                    total=len(frame),
                )
            )
            # The quantity comes from the edited frame; the editable columns
            # are passed unedited, because the editor layers its own pending
            # edits on top.
            shown = with_estimates(frame, estimates)
            shown[list(EDITABLE_COLUMNS)] = bases[activity][list(EDITABLE_COLUMNS)]
            _pipeline_editor(
                shown, activity, structure_labels[activity], keys[activity], stage_label, lang
            )
        final_structure = structures.get(final_id)
        st.markdown(
            t(
                "pipeline_final",
                stage=t("stage_final"),
                item=ctx.item_display_name,
                runs=ctx.runs,
                me=ctx.me,
                te=ctx.te,
                structure=final_structure.structure if final_structure else "–",
            )
        )
        if not frames[REACTION].empty:
            st.caption(t("reaction_structures_note"))
        if input_count and st.button(
            t("reset_overrides"), help=t("reset_overrides_help"), icon=":material/restart_alt:",
            key="bc_reset",
        ):
            st.session_state.bc_reset_count = reset_count + 1
            st.rerun(scope="fragment")

    group_ids = {t_id: info.get("groupID") for t_id, info in ctx.details.items()}
    group_ids[tree.root_id] = ctx.item_group_id
    if root_activity == REACTION:
        reaction_ids = reaction_ids | {s.structure_id for s in ctx.final_structures}
    invalid = validate_plan(plan, estimates, structures, reaction_ids, group_ids, cost_service)

    signature = plan_signature(plan, estimates)
    stored = st.session_state.get(RESULT_KEY)
    if stored is not None and stored["root_id"] != tree.root_id:
        stored = None

    # ---- Calculate -----------------------------------------------------
    job_count = 1 + len(built_ids)
    with actions:
        if invalid:
            names = ", ".join(
                ctx.details.get(type_id, {}).get("typeName") or str(type_id)
                for type_id in invalid
            )
            st.error(t("invalid_structures", items=names))
        action_row = st.container(horizontal=True, vertical_alignment="center")
        calculate = action_row.button(
            t("calculate"),
            type="primary",
            icon=":material/calculate:",
            disabled=bool(invalid),
            key="bc_calculate",
        )
        action_row.caption(
            t("plan_summary", built=len(built_ids), total=input_count, count=job_count)
            if input_count
            else t("plan_summary_no_inputs")
        )
        progress_slot = st.empty()

    if calculate:
        progress_bar = progress_slot.progress(0.0, text=t("progress", current=0, total=job_count))
        result = get_build_calculator_service().calculate(
            plan,
            structures,
            progress_callback=lambda current, total, _message: progress_bar.progress(
                min(current / total, 1.0) if total else 0.0,
                text=t("progress", current=current, total=total),
            ),
        )
        progress_slot.empty()
        stored = {"root_id": tree.root_id, "signature": signature, "result": result}
        st.session_state[RESULT_KEY] = stored
    if stored is not None and stored["signature"] != signature:
        actions.warning(t("results_stale"))

    # ---- Results -------------------------------------------------------
    result: Optional[BuildPlanResult] = stored["result"] if stored else None
    summary = summarize_costs(result, tree, count_owned, include_invention) if result else None
    local_sale = Sale(ctx.market_name, ctx.local_price, sales_tax, local_broker)
    jita_sale = Sale("Jita", ctx.jita_price, sales_tax, jita_broker)
    with header:
        _render_header(ctx, summary, local_sale, jita_sale)
    if result is None:
        st.info(t("no_results_yet"))
        return
    _render_results(ctx, result, summary, [local_sale, jita_sale], count_owned)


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


def _isk(value: Optional[float]) -> str:
    """Compact ISK for the header; a dash when unknown."""
    return "–" if value is None else millify(value, precision=2)


def _render_header(
    ctx: _Context, summary: Optional[CostSummary], local: Sale, jita: Sale
) -> None:
    """The product and its headline numbers: profit, market prices and cost per item."""
    lang = ctx.language_code

    def t(name: str, **kwargs) -> str:
        return translate_text(lang, f"build_calc.{name}", **kwargs)

    recipe = ctx.tree.nodes[ctx.tree.root_id].recipe
    units = summary.units if summary else ctx.runs * recipe.units_per_run
    cost = summary.cost_per_unit if summary else None
    net_price = local.net_unit_price
    # Ships have a render; everything else has an icon.
    image_type = "render?size=256" if ctx.item_category_id == SHIP_CATEGORY_ID else "icon"

    # Five tracks down to a 900px page; narrower pages wrap the cards.
    grid = st.grid(5, min_column_width=HEADER_MIN_COLUMN_WIDTH, gap="small")
    with grid.cell(column_span=2):
        with st.card(
            translate_text(lang, "build_costs.header", item_name=ctx.item_display_name),
            elevated=True,
            border=True,
        ):
            img_col, item_col = st.columns([0.3, 0.7])
            img_col.image(
                f"https://images.evetech.net/types/{ctx.item_type_id}/{image_type}",
                alt=ctx.item_display_name,
            )
            with item_col:
                st.header(ctx.item_display_name, divider="green")
                st.markdown(t("header_job", runs=ctx.runs, me=ctx.me, te=ctx.te))
                if units != ctx.runs:
                    st.caption(t("header_units", units=f"{units:,}"))

    with grid.cell():
        if cost is None or net_price is None:
            reason = t("header_not_calculated") if cost is None else t("price_unavailable")
            st.metric(t("header_profit_per_item"), "–", help=reason, border=True)
            st.metric(t("header_total_profit", units=units), "–", border=True)
        else:
            profit = net_price - cost
            st.metric(
                t("header_profit_per_item"),
                _isk(profit),
                delta=profit / cost if cost else None,
                format="percent",
                delta_description=t("header_after_tax", tax=_isk(local.unit_price - net_price)),
                help=t("header_profit_help", market=local.market, tax=f"{local.tax_pct:.2f}"),
                border=True,
            )
            st.metric(t("header_total_profit", units=units), _isk(profit * units), border=True)

    with grid.cell():
        with st.card(t("header_market_prices"), height="content"):
            # The total is the same number again for a single unit.
            price_line = "header_price_line" if units == 1 else "header_price_line_total"
            lines = [
                t(
                    price_line,
                    market=sale.market,
                    price=_isk(sale.unit_price),
                    total=_isk(None if sale.unit_price is None else sale.unit_price * units),
                )
                for sale in (jita, local)
            ]
            if local.unit_price is not None and jita.unit_price:
                delta = local.unit_price / jita.unit_price - 1
                color = "green" if delta >= 0 else "red"
                lines.append(t("header_jita_delta", color=color, delta=f"{delta:+.1%}"))
            st.markdown("  \n".join(lines))
        st.metric(
            t("header_net_sell_price"),
            _isk(net_price),
            help=t("header_net_sell_price_help", market=local.market, tax=f"{local.tax_pct:.2f}"),
            border=True,
        )

    with grid.cell():
        with st.card(t("header_costs_per_item"), height="content"):
            if summary is None or not units:
                st.caption(t("header_not_calculated"))
            else:
                parts = [
                    ("header_cost_materials", summary.materials),
                    ("header_cost_jobs", summary.job_fees),
                    ("header_cost_other", summary.other),
                ]
                if summary.owned_counted and summary.owned_value:
                    parts.append(("header_cost_owned", summary.owned_value))
                if summary.invention_counted and summary.invention:
                    parts.append(("header_cost_invention", summary.invention))
                if summary.leftover_value:
                    parts.append(("header_cost_leftovers", -summary.leftover_value))
                st.markdown(
                    "  \n".join(
                        f"{t(key)}: :orange[{_isk(value / units)}]" for key, value in parts
                    )
                )
        st.metric(
            t("header_build_cost"), _isk(cost), help=t("header_build_cost_help"), border=True
        )


def _pnl_table(frame: pd.DataFrame, labels: Mapping[str, str]):
    """Style a P&L frame for ``st.table``: labelled lines, ISK text, subtotals in bold."""
    def label(key: str) -> str:
        return f"**{labels[key]}**" if key in PNL_SUBTOTALS else labels[key]

    table = frame.rename(index=label)
    subtotals = pd.IndexSlice[[label(key) for key in PNL_SUBTOTALS], :]
    return (
        table.style.format(format_isk, na_rep="–")
        .format("{:.1%}", subset=pd.IndexSlice[[label("margin")], :], na_rep="–")
        .set_properties(subset=subtotals, **{"font-weight": "bold"})
    )


def _render_results(
    ctx: _Context,
    result: BuildPlanResult,
    summary: Optional[CostSummary],
    sales: Sequence[Sale],
    count_owned: bool,
) -> None:
    lang = ctx.language_code
    tree, details = ctx.tree, ctx.details

    def t(name: str, **kwargs) -> str:
        return translate_text(lang, f"build_calc.{name}", **kwargs)

    def name_of(type_id: int) -> str:
        return details.get(type_id, {}).get("typeName") or str(type_id)

    material_ids = sorted({line.type_id for job in result.jobs.values() for line in job.bought})
    names = {type_id: name_of(type_id) for type_id in tree.nodes}
    missing = [type_id for type_id in material_ids if type_id not in names]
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
    if summary is None:
        st.warning(t("totals_withheld"))

    jobs = jobs_frame(result, tree, details, unit_costs(result, tree, count_owned))
    if jobs.empty:
        return
    stage_labels = {stage: t(f"stage_{stage}") for stage in STAGE_ORDER}
    money = {"format": "compact"}

    # ---- Profit and loss, cost by stage --------------------------------
    stage_slot = st
    if summary is not None:
        col_pnl, stage_slot = st.columns(2)
        with col_pnl.card(
            t("pnl_header"),
            icon=":material/receipt_long:",
            caption=t("pnl_caption", units=f"{summary.units:,}", item=ctx.item_display_name),
            help=t("pnl_help"),
        ):
            pnl = pnl_frame(summary, sales)
            labels = {key: t(f"pnl_{key}") for key in pnl.index}
            if summary.owned_value and not summary.owned_counted:
                labels["owned"] = t("pnl_owned_excluded", value=format_isk(summary.owned_value))
            if summary.invention and not summary.invention_counted:
                labels["invention"] = t(
                    "pnl_invention_excluded", value=format_isk(summary.invention)
                )
            st.table(
                _pnl_table(pnl, labels),
                border="horizontal",
                alt=t("pnl_alt", item=ctx.item_display_name),
            )
    duration = critical_path_seconds(result, tree)
    with stage_slot.card(
        t("stage_table_header"),
        icon=":material/stacked_bar_chart:",
        caption=None if duration is None else t("build_time", time=format_duration(duration)),
        height="content",
    ):
        stages = stage_frame(jobs)
        stages["stage"] = stages["stage"].map(stage_labels)
        stage_columns = ["stage", "jobs", "materials_cost", "job_cost", "own_cost", "share"]
        if stages["other_cost"].any():
            stage_columns.insert(4, "other_cost")
        st.dataframe(
            stages,
            hide_index=True,
            alt=t("stage_alt"),
            column_order=stage_columns,
            column_config={
                "stage": st.column_config.TextColumn(t("column_stage")),
                "jobs": st.column_config.NumberColumn(t("column_jobs"), width=60),
                "materials_cost": st.column_config.NumberColumn(
                    t("column_materials_cost"), help=t("column_materials_cost_help"), **money
                ),
                "job_cost": st.column_config.NumberColumn(
                    t("column_job_cost"), help=t("column_job_cost_help"), **money
                ),
                "other_cost": st.column_config.NumberColumn(t("column_other_total"), **money),
                "own_cost": st.column_config.NumberColumn(
                    t("column_subtotal"), help=t("column_subtotal_help"), **money
                ),
                "share": st.column_config.NumberColumn(t("column_share"), format="percent"),
            },
        )

    # ---- Detail tables -------------------------------------------------
    shopping = shopping_frame(result, names)
    owned_used = owned_frame(result, names)
    tab_labels = [t("shopping_header"), t("jobs_table_header")]
    if not owned_used.empty:
        tab_labels.append(t("owned_table_header"))
    tabs = st.tabs(tab_labels)

    with tabs[0]:
        if shopping.empty:
            st.caption(t("shopping_empty"))
        else:
            source_labels = {
                source_id: price_source_label(name, lang)
                for name, source_id in PRICE_SOURCE_MAP.items()
            }
            shopping["price_source"] = shopping["price_source"].map(source_labels)
            col_table, col_export = st.columns([3, 2])
            col_table.dataframe(
                shopping,
                hide_index=True,
                alt=t("shopping_alt"),
                column_order=["type_name", "quantity", "unit_price", "price_source", "cost",
                              "volume"],
                column_config={
                    "type_name": st.column_config.TextColumn(t("column_material")),
                    "quantity": st.column_config.NumberColumn(
                        t("column_quantity"), format="localized"
                    ),
                    "unit_price": st.column_config.NumberColumn(
                        t("column_unit_price"), format="localized"
                    ),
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

    with tabs[1]:
        jobs["stage"] = jobs["stage"].map(stage_labels)
        st.dataframe(
            jobs,
            hide_index=True,
            alt=t("jobs_alt"),
            column_order=[
                "item", "stage", "runs", "units", "leftover", "own_cost", "unit_cost",
                "market_price", "vs_buy",
            ],
            column_config={
                "item": st.column_config.TextColumn(t("column_item"), pinned=True),
                "stage": st.column_config.TextColumn(t("column_stage")),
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
                    t("column_market_price"), help=t("column_market_price_help"),
                    format="localized",
                ),
                "vs_buy": st.column_config.NumberColumn(
                    t("column_vs_buy"), help=t("column_vs_buy_help"), format="percent"
                ),
            },
        )

    if not owned_used.empty:
        with tabs[2]:
            st.caption(t("owned_table_caption" if count_owned else "owned_table_caption_excluded"))
            st.dataframe(
                owned_used,
                hide_index=True,
                alt=t("owned_alt"),
                column_order=["type_name", "quantity", "value"],
                column_config={
                    "type_name": st.column_config.TextColumn(t("column_material")),
                    "quantity": st.column_config.NumberColumn(
                        t("column_owned_used"), format="localized"
                    ),
                    "value": st.column_config.NumberColumn(
                        t("column_owned_value"), help=t("column_owned_value_help"), **money
                    ),
                },
            )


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
    decryptors = _decryptors_for(item.type_id, language_code)
    decryptor = {d.type_id: d for d in decryptors or []}.get(
        st.session_state.get(DECRYPTOR_KEY)
    )
    lock = _decryptor_lock(item, decryptor, language_code) if decryptor else None
    runs, me, te = render_run_inputs(language_code, lock)
    st.sidebar.divider()
    # Above the location filter: it decides which systems the filter offers.
    include_closed = render_include_closed(language_code)
    location = render_location_filter(language_code, include_closed)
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
            item_display_name=item.display_name,
            item_group_id=item.group_id,
            item_category_id=item.category_id,
            runs=runs,
            me=me,
            te=te,
            tree=tree,
            details=details,
            final_structures=final_structures,
            component_structures=component_structures,
            reaction_structures=reaction_structures,
            jumps=location.jumps,
            decryptors=decryptors,
            decryptor_id=decryptor.type_id if decryptor else None,
            local_price=_local_sell_price(item.type_id),
            jita_price=_jita_sell_price(item.type_id),
        )
    )
    render_legal_notice()


if __name__ == "__main__":
    main()
