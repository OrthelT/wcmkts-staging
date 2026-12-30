"""Sidebar inputs shared by Structure Finder and Build Calculator.

The widgets use ``persist_state="session"`` with fixed keys, so a selection
made on one page is still set when the user opens the other.
"""

from dataclasses import dataclass
from typing import Callable, Optional

import pandas as pd
import streamlit as st

from domain.build_plan import REACTION
from logging_config import setup_logging
from repositories import get_sde_repository
from services.build_cost_service import get_build_cost_service
from services.type_name_localization import get_localized_name_map
from settings_service import SettingsService
from state import ss_init
from ui.i18n import translate_text

logger = setup_logging(__name__)

_CATEGORIES_CSV = "csvfiles/build_catagories.csv"
_SOVEREIGNTY_CATEGORY_ID = 40
_SOVEREIGNTY_HUB_GROUP_ID = 1012
_REACTION_CATEGORY_ID = 24


PRICE_SOURCE_TRANSLATION_KEYS = {
    "ESI Average": "build_costs.price_source_esi_average",
    "Jita Sell": "build_costs.price_source_jita_sell",
    "Jita Buy": "build_costs.price_source_jita_buy",
}


def price_source_label(price_source: str, language_code: str) -> str:
    """Display label for a PRICE_SOURCE_MAP name."""
    key = PRICE_SOURCE_TRANSLATION_KEYS.get(price_source)
    return translate_text(language_code, key) if key else price_source


@dataclass(frozen=True)
class BuildItem:
    """The product selected in the sidebar."""

    type_id: int
    name: str  # English name
    display_name: str  # in the active language
    group_id: Optional[int]
    category_id: Optional[int]


@dataclass(frozen=True)
class LocationFilter:
    """Jump-range filter. ``jumps`` is None when the filter is off."""

    origin_id: Optional[int] = None
    origin_name: Optional[str] = None
    max_jumps: Optional[int] = None
    jumps: Optional[dict[int, int]] = None  # system_id -> stargate jumps from origin

    @property
    def in_systems(self) -> Optional[frozenset[int]]:
        return None if self.jumps is None else frozenset(self.jumps)


def render_item_picker(language_code: str, reaction_products: bool = False) -> BuildItem:
    """Render the category and item selectors. Stops the page when nothing can be selected.

    The SDE "Reaction" category holds reaction formulas, not their products.
    With ``reaction_products`` the category lists the products instead.
    """
    categories_df = pd.read_csv(_CATEGORIES_CSV).sort_values(by="category")
    categories = categories_df["category"].unique().tolist()
    selected_category = st.sidebar.selectbox(
        translate_text(language_code, "build_costs.category_label"),
        categories,
        index=categories.index("Ship"),
        help=translate_text(language_code, "build_costs.category_help"),
        key="build_category",
        persist_state="session",
    )
    category_id = int(
        categories_df.loc[categories_df["category"] == selected_category, "id"].values[0]
    )

    group_id = None
    if category_id == _SOVEREIGNTY_CATEGORY_ID:
        st.sidebar.selectbox(
            translate_text(language_code, "build_costs.group_label"),
            ["Sovereignty Hub"],
            format_func=lambda _: translate_text(
                language_code, "build_costs.special_group_sovereignty_hub"
            ),
        )
        group_id = _SOVEREIGNTY_HUB_GROUP_ID

    try:
        sde_repo = get_sde_repository()
        if group_id is not None:
            types_df = sde_repo.get_types_for_group(group_id)
        elif reaction_products and category_id == _REACTION_CATEGORY_ID:
            recipes = sde_repo.get_industry_recipes()
            types_df = sde_repo.get_type_details(
                [t for t, recipe in recipes.items() if recipe.activity == REACTION]
            )
        else:
            types_df = sde_repo.get_types_for_category(category_id)
    except Exception as e:
        st.error(translate_text(language_code, "build_costs.load_items_error", error=str(e)))
        logger.error(f"Exception loading types for category {category_id}: {e}")
        st.stop()

    if types_df.empty:
        st.warning(
            translate_text(
                language_code, "build_costs.no_buildable_items", group_name=selected_category
            )
        )
        logger.warning(
            f"No types returned for category={category_id} group={group_id} "
            "— possible missing SDE table"
        )
        st.stop()

    types_df = types_df.sort_values(by="typeName").drop_duplicates(subset=["typeID"])
    type_ids = types_df["typeID"].astype(int).tolist()
    names = dict(zip(type_ids, types_df["typeName"], strict=False))
    localized = get_localized_name_map(type_ids, sde_repo, language_code, logger)
    type_id = st.sidebar.selectbox(
        translate_text(language_code, "build_costs.item_label"),
        type_ids,
        format_func=lambda item_id: localized.get(item_id, names[item_id]),
        key="build_item",
        persist_state="session",
    )
    # Only the category query returns groupID; the Sovereignty Hub path set it above.
    if "groupID" in types_df.columns:
        group_id = int(types_df.loc[types_df["typeID"] == type_id, "groupID"].values[0])
    return BuildItem(
        type_id=type_id,
        name=names[type_id],
        display_name=localized.get(type_id, names[type_id]),
        group_id=group_id,
        category_id=category_id
    )


@dataclass(frozen=True)
class RunLock:
    """Runs, ME and TE fixed by something other than the sidebar inputs."""

    runs: int
    me: int
    te: int
    message: str  # why the inputs are locked, and the values in use
    clear_label: str
    on_clear: Callable[[], None]  # runs as the clear button's callback


def render_run_inputs(
    language_code: str, lock: Optional[RunLock] = None
) -> tuple[int, int, int]:
    """Render the runs, ME and TE inputs for the selected product.

    With ``lock`` the inputs are disabled, under the lock's message and a
    button that clears it, and the locked values are returned. The inputs
    keep the user's own values, which apply again once the lock is cleared;
    the message is what shows the values in use.
    """
    locked = lock is not None
    if locked:
        st.sidebar.info(lock.message, icon=":material/lock:")
        st.sidebar.button(
            lock.clear_label, on_click=lock.on_clear, icon=":material/lock_open:",
            key="build_run_lock_clear",
        )
    runs = st.sidebar.number_input(
        translate_text(language_code, "build_costs.runs_label"),
        min_value=1,
        max_value=100000,
        value=1,
        disabled=locked,
        key="build_runs",
        persist_state="session",
    )
    me = st.sidebar.number_input(
        translate_text(language_code, "build_costs.me_label"),
        min_value=0,
        max_value=10,
        value=0,
        disabled=locked,
        key="build_me",
        persist_state="session",
    )
    te = st.sidebar.number_input(
        translate_text(language_code, "build_costs.te_label"),
        min_value=0,
        max_value=20,
        value=0,
        disabled=locked,
        key="build_te",
        persist_state="session",
    )
    if locked:
        return lock.runs, lock.me, lock.te
    return runs, me, te


def order_by_jumps(structures: list, jumps: Optional[dict[int, int]]) -> list:
    """Structures nearest the origin first, then by name. By name alone when the filter is off.

    With the filter on, every structure must be in a system in ``jumps``
    (the structure reads take ``in_systems`` from the same filter).
    """
    if jumps is None:
        return sorted(structures, key=lambda s: s.structure)
    return sorted(structures, key=lambda s: (jumps[s.system_id], s.structure))


def structure_label(structure, jumps: Optional[dict[int, int]]) -> str:
    """The structure's name, followed by its distance when the filter is on: ``Name (3j)``."""
    if jumps is None:
        return structure.structure
    return f"{structure.structure} ({jumps[structure.system_id]}j)"


def structure_system_ids(
    names: dict[int, str], with_structures: frozenset[int]
) -> list[int]:
    """Systems that hold a structure and are in the jump data, ordered by name."""
    return sorted((s for s in with_structures if s in names), key=names.get)


def render_location_filter(language_code: str, include_closed: bool = False) -> LocationFilter:
    """Render the "near system" and "max jumps" inputs.

    Only systems that hold a structure are offered; ``include_closed`` adds
    the systems whose structures are all closed. Returns an inactive filter
    when no system is chosen. When the jump data cannot be read the controls
    are replaced by a warning, and the filter is inactive rather than guessing.
    """
    try:
        graph = get_sde_repository().get_system_graph()
    except Exception as e:
        logger.error(f"Jump data unavailable: {e}")
        st.sidebar.warning(translate_text(language_code, "build_costs.jump_data_unavailable"))
        return LocationFilter()

    system_ids = structure_system_ids(
        graph.names, get_build_cost_service().get_structure_system_ids(include_closed)
    )
    origin_id = st.sidebar.selectbox(
        translate_text(language_code, "build_costs.near_system_label"),
        system_ids,
        index=None,
        format_func=graph.names.get,
        placeholder=translate_text(language_code, "build_costs.near_system_placeholder"),
        help=translate_text(language_code, "build_costs.near_system_help"),
        key="build_near_system",
        persist_state="session",
    )
    max_jumps = st.sidebar.number_input(
        translate_text(language_code, "build_costs.max_jumps_label"),
        min_value=0,
        max_value=100,
        value=SettingsService().default_max_jumps,
        disabled=origin_id is None,
        key="build_max_jumps",
        persist_state="session",
    )
    if origin_id is None:
        return LocationFilter()
    return LocationFilter(
        origin_id=origin_id,
        origin_name=graph.names[origin_id],
        max_jumps=max_jumps,
        jumps=graph.jumps_from(origin_id, max_jumps),
    )


def render_include_closed(language_code: str) -> bool:
    """Render the "show closed structures" checkbox."""
    return st.sidebar.checkbox(
        translate_text(language_code, "build_costs.show_closed_structures_label"),
        value=False,
        help=translate_text(language_code, "build_costs.show_closed_structures_help"),
        key="build_include_closed",
        persist_state="session",
    )


def ensure_industry_index() -> None:
    """Refresh the ESI cost-index cache once per session.

    A failure is logged and leaves the cache as it was; a job in a system
    with no cached index then fails with a clear error instead of a guess.
    """
    ss_init({"sci_expires": None, "sci_last_modified": None, "etag": None})
    if st.session_state.get("industry_index_checked"):
        return
    st.session_state.industry_index_checked = True
    try:
        last_modified, expires, etag = get_build_cost_service().check_and_update_industry_index(
            expires=st.session_state.sci_expires,
            etag=st.session_state.etag,
        )
    except Exception as e:
        logger.error(f"Error checking industry index expiry: {e}")
        return
    if last_modified is not None:
        st.session_state.sci_last_modified = last_modified
        st.session_state.sci_expires = expires
        st.session_state.etag = etag


def render_industry_index_timestamp(language_code: str) -> None:
    """Show when the cost indexes were last updated, if known."""
    last_modified = st.session_state.get("sci_last_modified")
    if last_modified:
        st.sidebar.divider()
        st.sidebar.caption(
            translate_text(
                language_code,
                "build_costs.industry_indexes_last_updated",
                timestamp=last_modified.strftime("%Y-%m-%d %H:%M:%S UTC"),
            )
        )
