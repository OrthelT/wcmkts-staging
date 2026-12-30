"""
SDE Repository

Encapsulates all Static Data Export (SDE) database access: type lookups,
group/category queries, and table exports.

Absorbs functions from:
- type_info.py: get_type_name(), get_type_id_from_sde()
- db_handler.py: get_groups_for_category(), get_types_for_group(), extract_sde_info()

Design:
- _impl() functions take engine param for testability
- @st.cache_resource cached wrappers (SDE data is immutable at runtime)
- Module-level get_type_name() convenience function for models.py import
"""

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import pandas as pd
from sqlalchemy.sql import bindparam
import streamlit as st
from sqlalchemy import text

from config import DatabaseConfig
from init_db import verify_db_content
from domain.build_plan import MANUFACTURING, REACTION, Decryptor, Recipe
from logging_config import setup_logging
from repositories.base import BaseRepository

logger = setup_logging(__name__, log_file="sde_repo.log")

# SDE industry activity IDs for the two activities the Build Calculator prices.
_ACTIVITY_BY_ID = {1: MANUFACTURING, 11: REACTION}

# "Generic Decryptor": the eight decryptors in use. The racial decryptor
# groups (728-735, 979) are legacy items.
DECRYPTOR_GROUP_ID = 1304
# dgmTypeAttributes attribute IDs for a decryptor's invention modifiers.
_DECRYPTOR_ATTRIBUTES = {
    1112: "probability_multiplier",
    1113: "me_modifier",
    1114: "te_modifier",
    1124: "run_modifier",
}

# CSV of group IDs that define the "Build Components (Commodity)" category (id 17).
_COMMODITY_GROUPS_CSV = (
    Path(__file__).resolve().parent.parent / "csvfiles" / "build_commodity_groups.csv"
)

# Stargate adjacency for every system that has a stargate: system_id,
# system_name, neighbors (space-separated system IDs). Generated from the SDE
# source files mapSolarSystems.jsonl (English name) and mapStargates.jsonl
# (solarSystemID -> destination.solarSystemID); regenerate after an SDE update
# that changes the map. Player jump bridges are not in the SDE.
_SYSTEM_JUMPS_CSV = Path(__file__).resolve().parent.parent / "csvfiles" / "system_jumps.csv"

# Allowlist of valid SDE table names for get_sde_table (prevents SQL injection)
VALID_SDE_TABLES = frozenset({
    "_sde",
    "agtAgentTypes",
    "agtAgents",
    "agtAgentsInSpace",
    "agtResearchAgents",
    "certCerts",
    "certMasteries",
    "dgmTypeAttributes",
    "industryActivityProducts",
    "industryBlueprints",
    "invCategories",
    "invGroups",
    "invMetaGroups",
    "invMetaTypes",
    "invTypeMaterials",
    "invTypeReactions",
    "invTypes",
    "localizations",
    "sdetypes",
})


@dataclass(frozen=True)
class SystemGraph:
    """Stargate connections between solar systems."""

    names: dict[int, str]
    neighbors: dict[int, tuple[int, ...]]

    def jumps_from(self, origin: int, max_jumps: int) -> dict[int, int]:
        """Stargate jumps from ``origin`` to every system within ``max_jumps``.

        Breadth-first, so each count is the shortest route. An ``origin``
        outside the graph returns an empty dict.
        """
        if origin not in self.neighbors:
            return {}
        distances = {origin: 0}
        frontier = [origin]
        for jumps in range(1, max_jumps + 1):
            next_frontier = []
            for system_id in frontier:
                for neighbor in self.neighbors.get(system_id, ()):
                    if neighbor not in distances:
                        distances[neighbor] = jumps
                        next_frontier.append(neighbor)
            if not next_frontier:
                break
            frontier = next_frontier
        return distances


# =============================================================================
# Implementation Functions (non-cached, for testability)
# =============================================================================

def _get_type_name_impl(engine, type_id: int) -> Optional[str]:
    """Look up a type name by ID from invTypes."""
    with engine.connect() as conn:
        result = conn.execute(
            text("SELECT typeName FROM invTypes WHERE typeID = :type_id"),
            {"type_id": type_id},
        )
        row = result.fetchone()
        return row[0] if row is not None else None


def _get_type_id_impl(engine, type_name: str) -> Optional[int]:
    """Look up a type ID by name from invTypes."""
    with engine.connect() as conn:
        result = conn.execute(
            text("SELECT typeID FROM invTypes WHERE typeName = :type_name"),
            {"type_name": type_name},
        )
        row = result.fetchone()
        return row[0] if row is not None else None


def _get_groups_for_category_impl(engine, category_id: int) -> pd.DataFrame:
    """Fetch groups for a given category ID.

    Special cases:
    - category_id 17: reads from CSV (build commodity groups)
    - category_id 4: filters to group 1136 only
    """
    if category_id == 17:
        return pd.read_csv("csvfiles/build_commodity_groups.csv")

    if category_id == 4:
        query = text(
            "SELECT DISTINCT groupID, groupName FROM invGroups "
            "WHERE categoryID = :category_id AND groupID = 1136"
        )
    else:
        query = text(
            "SELECT DISTINCT groupID, groupName FROM invGroups "
            "WHERE categoryID = :category_id"
        )

    with engine.connect() as conn:
        return pd.read_sql_query(query, conn, params={"category_id": category_id})

def _get_types_for_category_impl(repo: BaseRepository, category_id: int) -> pd.DataFrame:
    """Fetch types (typeID, typeName, groupID) for a category ID via repo.read_df().

    Special cases:
    - category_id 17 (Build Components / Commodity): uses the group IDs in
      build_commodity_groups.csv, then returns the sdetypes in those groups that
      are manufacturable (have a row in industryActivityProducts).
    - category_id 4 (Fuel Blocks): filters to group 1136 (Fuel Block) only.
    """
    if category_id == 17:
        try:
            group_df = pd.read_csv(_COMMODITY_GROUPS_CSV)
            groups = group_df["groupID"].dropna().astype(int).tolist()
        except (FileNotFoundError, pd.errors.EmptyDataError, KeyError) as e:
            logger.error(f"Failed to read commodity groups CSV {_COMMODITY_GROUPS_CSV}: {e}")
            return pd.DataFrame(columns=["typeID", "typeName", "groupID"])
        query = text("""
            SELECT DISTINCT s.typeID, s.typeName, s.groupID
            FROM sdetypes s
            WHERE s.groupID IN :groups
            AND EXISTS (
                SELECT p.productTypeID FROM industryActivityProducts p
                WHERE s.typeID = p.productTypeID
            )
        """).bindparams(bindparam("groups", expanding=True))
        params = {"groups": groups}
    elif category_id == 4:
        query = text(
            "SELECT DISTINCT typeID, typeName, groupID FROM sdetypes "
            "WHERE categoryID = :category_id AND groupID = 1136"
        ).bindparams(bindparam("category_id"))
        params = {"category_id": category_id}
    else:
        query = text(
            "SELECT DISTINCT typeID, typeName, groupID FROM sdetypes "
            "WHERE categoryID = :category_id"
        ).bindparams(bindparam("category_id"))
        params = {"category_id": category_id}

    try:
        return repo.read_df(query, params=params)
    except Exception as e:
        logger.error(f"Error fetching types for category {category_id}: {e}")
        return pd.DataFrame(columns=["typeID", "typeName", "groupID"])

def _get_types_for_group_impl(repo: BaseRepository, group_id: int) -> pd.DataFrame:
    """Fetch types for a group ID, with malformed-DB recovery via repo.

    Joins invTypes with industryActivityProducts to find manufacturable items.
    Special case: group 332 filters to R.A.M./R.Db items only.
    """
    query = text("""
        SELECT DISTINCT t.typeID, t.typeName
        FROM invTypes t
        JOIN industryActivityProducts iap ON t.typeID = iap.productTypeID
        WHERE t.groupID = :group_id
        AND iap.activityID = 1
        ORDER BY t.typeName
    """)

    try:
        df = repo.read_df(query, params={"group_id": group_id})
    except Exception as e:
        logger.error(f"Error fetching types for group {group_id}: {e}")
        return pd.DataFrame(columns=["typeID", "typeName"])

    if group_id == 332 and not df.empty:
        df = df[df["typeName"].str.contains("R.A.M.") | df["typeName"].str.contains("R.Db")]
        df = df.reset_index(drop=True)

    return df


def _get_sde_table_impl(engine, table_name: str) -> pd.DataFrame:
    """Fetch an entire SDE table by name.

    Validates table_name against VALID_SDE_TABLES allowlist to prevent
    SQL injection (table names cannot be parameterized in SQL).
    """
    if table_name not in VALID_SDE_TABLES:
        raise ValueError(
            f"Invalid SDE table name: {table_name!r}. "
            f"Valid tables: {sorted(VALID_SDE_TABLES)}"
        )

    with engine.connect() as conn:
        df = pd.read_sql_query(f"SELECT * FROM {table_name}", conn)
    return df.reset_index(drop=True)


def _get_tech2_type_ids_impl(engine) -> list[int]:
    """Fetch type IDs for Tech 2 items (metaGroupID = 2)."""
    with engine.connect() as conn:
        df = pd.read_sql_query(
            "SELECT typeID FROM sdeTypes WHERE metaGroupID = 2", conn
        )
    return df["typeID"].tolist()


def _get_faction_type_ids_impl(engine) -> set[int]:
    """Fetch type IDs for Faction items (metaGroupID = 4)."""
    with engine.connect() as conn:
        df = pd.read_sql_query(
            "SELECT typeID FROM sdeTypes WHERE metaGroupID = 4", conn
        )
    return set(df["typeID"].tolist())


def _get_buildable_flags_impl(repo: BaseRepository) -> dict[int, bool]:
    """Fetch ``is_buildable`` per type ID from sdetypes via repo.read_df().

    A type with a NULL flag is left out. A failed read raises, so the cached
    wrapper does not store an empty result for the life of the process.
    """
    df = repo.read_df(
        text("SELECT typeID, is_buildable FROM sdetypes WHERE is_buildable IS NOT NULL")
    )
    return dict(
        zip(df["typeID"].astype(int).tolist(), df["is_buildable"].astype(bool).tolist())
    )


def _get_sde_version_impl(repo: BaseRepository) -> Optional[dict]:
    """Return ``{"build", "releaseDate"}`` from the SDE ``_sde`` table via repo.read_df().

    Returns None when the local replica is not initialized or the table is
    empty. The content check runs first because opening the sync-dialect
    engine against a missing file would create an empty ``.db`` as a side
    effect. A failed read raises.
    """
    if not verify_db_content(repo.db.path):
        logger.warning(f"SDE replica not ready at {repo.db.path}; skipping version lookup")
        return None
    df = repo.read_df(text("SELECT buildNumber, releaseDate FROM _sde LIMIT 1"))
    if df.empty:
        return None
    row = df.iloc[0]
    return {"build": int(row["buildNumber"]), "releaseDate": row["releaseDate"]}


def _get_decryptors_impl(repo: BaseRepository) -> list[Decryptor]:
    """Fetch the published decryptors (group DECRYPTOR_GROUP_ID) with their modifiers.

    A decryptor missing one of the four modifier attributes is left out: a
    missing modifier is not assumed to be zero.
    """
    query = text(
        """
        SELECT t.typeID, t.typeName, a.attributeID,
               COALESCE(a.valueFloat, a.valueInt) AS value
        FROM sdetypes t
        JOIN dgmTypeAttributes a ON a.typeID = t.typeID
        WHERE t.groupID = :group_id AND t.published = 1 AND a.attributeID IN :attributes
        """
    ).bindparams(bindparam("attributes", expanding=True))
    df = repo.read_df(
        query,
        params={"group_id": DECRYPTOR_GROUP_ID, "attributes": list(_DECRYPTOR_ATTRIBUTES)},
    )
    decryptors = []
    for (type_id, name), rows in df.groupby(["typeID", "typeName"]):
        values = {
            _DECRYPTOR_ATTRIBUTES[int(attribute)]: value
            for attribute, value in zip(rows["attributeID"], rows["value"])
            if pd.notna(value)
        }
        if len(values) < len(_DECRYPTOR_ATTRIBUTES):
            logger.error(f"Decryptor {type_id} is missing a modifier attribute; left out")
            continue
        decryptors.append(
            Decryptor(
                type_id=int(type_id),
                name=name,
                probability_multiplier=float(values["probability_multiplier"]),
                me_modifier=int(values["me_modifier"]),
                te_modifier=int(values["te_modifier"]),
                run_modifier=int(values["run_modifier"]),
            )
        )
    return sorted(decryptors, key=lambda d: d.name)


def _get_industry_recipes_impl(repo: BaseRepository) -> dict[int, Recipe]:
    """Fetch every manufacturing and reaction recipe, keyed by product type ID.

    Manufacturing recipes need a published product and a published blueprint,
    which also leaves one blueprint per product. Reaction products come from
    invTypeReactions (``input = 0``): industryActivityProducts has no reaction
    rows. A failed read raises, so the cached wrapper stores nothing.
    """
    products = repo.read_df(text("""
        SELECT p.productTypeID AS product_id, p.typeID AS blueprint_id,
               1 AS activity_id, p.quantity AS quantity
        FROM industryActivityProducts p
        JOIN sdetypes t ON t.typeID = p.productTypeID AND t.published = 1
        JOIN sdetypes b ON b.typeID = p.typeID AND b.published = 1
        WHERE p.activityID = 1
        UNION ALL
        SELECT r.typeID, r.reactionTypeID, 11, r.quantity
        FROM invTypeReactions r
        WHERE r.input = 0
        ORDER BY product_id, blueprint_id
    """))
    materials = repo.read_df(text("""
        SELECT typeID AS blueprint_id, activityID AS activity_id,
               materialTypeID AS material_id, quantity
        FROM industryActivityMaterials
        WHERE activityID IN (1, 11)
        ORDER BY blueprint_id, materialTypeID
    """))
    by_blueprint: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for row in materials.to_dict("records"):
        by_blueprint.setdefault(
            (int(row["blueprint_id"]), int(row["activity_id"])), []
        ).append((int(row["material_id"]), int(row["quantity"])))

    recipes: dict[int, Recipe] = {}
    for row in products.to_dict("records"):
        product_id = int(row["product_id"])
        key = (int(row["blueprint_id"]), int(row["activity_id"]))
        if product_id in recipes or key not in by_blueprint:
            continue
        recipes[product_id] = Recipe(
            product_id=product_id,
            blueprint_id=key[0],
            activity=_ACTIVITY_BY_ID[key[1]],
            units_per_run=int(row["quantity"]),
            materials=tuple(by_blueprint[key]),
        )
    return recipes


def _get_system_graph_impl(csv_path: Path = _SYSTEM_JUMPS_CSV) -> "SystemGraph":
    """Load the stargate graph from ``csv_path``. Raises when it cannot be read."""
    df = pd.read_csv(csv_path, dtype={"system_id": int, "system_name": str, "neighbors": str})
    names = dict(zip(df["system_id"].tolist(), df["system_name"].tolist()))
    neighbors = {
        system_id: tuple(int(n) for n in linked.split())
        for system_id, linked in zip(df["system_id"].tolist(), df["neighbors"].tolist())
    }
    return SystemGraph(names=names, neighbors=neighbors)


def _get_type_details_impl(repo: BaseRepository, type_ids: tuple[int, ...]) -> pd.DataFrame:
    """Fetch typeID, typeName, groupID, groupName, categoryID for ``type_ids``."""
    query = text(
        "SELECT typeID, typeName, groupID, groupName, categoryID "
        "FROM sdetypes WHERE typeID IN :ids"
    ).bindparams(bindparam("ids", expanding=True))
    return repo.read_df(query, params={"ids": list(type_ids)})



def _get_localized_name_impl(engine, type_id: int, language: str) -> Optional[str]:
    """Look up a localized type name by ID and language from localizations.

    Falls back to English if the requested language has no entry.
    """
    with engine.connect() as conn:
        result = conn.execute(
            text(
                "SELECT COALESCE(req.type_name, en.type_name) "
                "FROM localizations en "
                "LEFT JOIN localizations req "
                "  ON req.type_id = en.type_id AND req.language = :language "
                "WHERE en.type_id = :type_id AND en.language = 'en'"
            ),
            {"type_id": type_id, "language": language},
        )
        row = result.fetchone()
        return row[0] if row is not None else None


def _get_localized_names_impl(
    engine, type_ids: list[int], language: str
) -> dict[int, str]:
    """Batch lookup of localized names for multiple type IDs in one language.

    Falls back to English for any type_id missing the requested language.
    """
    if not type_ids:
        return {}
    placeholders = ", ".join(f":id_{i}" for i in range(len(type_ids)))
    params = {f"id_{i}": tid for i, tid in enumerate(type_ids)}
    params["language"] = language
    with engine.connect() as conn:
        result = conn.execute(
            text(
                f"SELECT en.type_id, COALESCE(req.type_name, en.type_name) "
                f"FROM localizations en "
                f"LEFT JOIN localizations req "
                f"  ON req.type_id = en.type_id AND req.language = :language "
                f"WHERE en.type_id IN ({placeholders}) AND en.language = 'en'"
            ),
            params,
        )
        return {row[0]: row[1] for row in result.fetchall()}


def _get_all_translations_impl(engine, type_id: int) -> dict[str, str]:
    """Get all language translations for a single type ID."""
    with engine.connect() as conn:
        result = conn.execute(
            text(
                "SELECT language, type_name FROM localizations "
                "WHERE type_id = :type_id"
            ),
            {"type_id": type_id},
        )
        return {row[0]: row[1] for row in result.fetchall()}


# =============================================================================
# Cached Wrappers (SDE data is immutable at runtime - no TTL needed)
# =============================================================================

@st.cache_resource
def _get_sde_db_cached(_cache_key: str) -> DatabaseConfig:
    """Return the shared SDE database config for cached repository reads."""
    return DatabaseConfig("sde")

@st.cache_resource
def _get_type_name_cached(_cache_key: str, type_id: int) -> Optional[str]:
    db = _get_sde_db_cached(_cache_key)
    return _get_type_name_impl(db.engine, type_id)

@st.cache_resource
def _get_type_id_cached(_cache_key: str, type_name: str) -> Optional[int]:
    db = _get_sde_db_cached(_cache_key)
    return _get_type_id_impl(db.engine, type_name)

@st.cache_resource
def _get_groups_for_category_cached(_cache_key: str, category_id: int) -> pd.DataFrame:
    db = _get_sde_db_cached(_cache_key)
    return _get_groups_for_category_impl(db.engine, category_id)

@st.cache_resource
def _get_types_for_category_cached(_cache_key: str, category_id: int) -> pd.DataFrame:
    db = _get_sde_db_cached(_cache_key)
    return _get_types_for_category_impl(BaseRepository(db, logger), category_id)

@st.cache_resource
def _get_types_for_group_cached(_cache_key: str, group_id: int) -> pd.DataFrame:
    db = _get_sde_db_cached(_cache_key)
    return _get_types_for_group_impl(BaseRepository(db, logger), group_id)

@st.cache_resource
def _get_sde_table_cached(_cache_key: str, table_name: str) -> pd.DataFrame:
    db = _get_sde_db_cached(_cache_key)
    return _get_sde_table_impl(db.engine, table_name)

@st.cache_resource
def _get_tech2_type_ids_cached(_cache_key: str) -> list[int]:
    db = _get_sde_db_cached(_cache_key)
    return _get_tech2_type_ids_impl(db.engine)

@st.cache_resource
def _get_faction_type_ids_cached(_cache_key: str) -> set[int]:
    db = _get_sde_db_cached(_cache_key)
    return _get_faction_type_ids_impl(db.engine)

@st.cache_resource
def _get_buildable_flags_cached(_cache_key: str) -> dict[int, bool]:
    db = _get_sde_db_cached(_cache_key)
    return _get_buildable_flags_impl(BaseRepository(db, logger))

@st.cache_resource
def _get_decryptors_cached(_cache_key: str) -> list[Decryptor]:
    db = _get_sde_db_cached(_cache_key)
    return _get_decryptors_impl(BaseRepository(db, logger))

@st.cache_resource
def _get_industry_recipes_cached(_cache_key: str) -> dict[int, Recipe]:
    db = _get_sde_db_cached(_cache_key)
    return _get_industry_recipes_impl(BaseRepository(db, logger))

@st.cache_resource
def _get_system_graph_cached() -> "SystemGraph":
    return _get_system_graph_impl()

@st.cache_resource
def _get_type_details_cached(_cache_key: str, type_ids: tuple[int, ...]) -> pd.DataFrame:
    db = _get_sde_db_cached(_cache_key)
    return _get_type_details_impl(BaseRepository(db, logger), type_ids)

@st.cache_resource
def _get_localized_name_cached(
    _cache_key: str, type_id: int, language: str
) -> Optional[str]:
    db = _get_sde_db_cached(_cache_key)
    return _get_localized_name_impl(db.engine, type_id, language)

@st.cache_resource
def _get_localized_names_cached(
    _cache_key: str, type_ids: tuple[int, ...], language: str
) -> dict[int, str]:
    db = _get_sde_db_cached(_cache_key)
    return _get_localized_names_impl(db.engine, list(type_ids), language)

@st.cache_resource
def _get_all_translations_cached(_cache_key: str, type_id: int) -> dict[str, str]:
    db = _get_sde_db_cached(_cache_key)
    return _get_all_translations_impl(db.engine, type_id)


# =============================================================================
# Module-level convenience function (for models.py backward compat)
# =============================================================================

def get_type_name(type_id: int) -> Optional[str]:
    """Look up a type name by ID. Used by models.py ORM event listeners.

    This is a module-level convenience so models.py can do:
        from repositories.sde_repo import get_type_name
    without going through the class.
    """
    try:
        db = DatabaseConfig("sde")
        return _get_type_name_impl(db.engine, type_id)
    except Exception as e:
        logger.error(f"Error getting type name for type_id={type_id}: {e}")
        return None


# =============================================================================
# SDERepository Class
# =============================================================================

class SDERepository(BaseRepository):
    """Repository for SDE (Static Data Export) database access.

    Provides cached lookups for type names/IDs, group/category queries,
    and full table exports. SDE data is immutable at runtime so all caches
    use @st.cache_resource with no TTL.
    """

    def __init__(self, db: DatabaseConfig, logger_instance: Optional[logging.Logger] = None):
        super().__init__(db, logger_instance)
        self._cache_key = getattr(db, "url", "sde")

    def get_type_name(self, type_id: int) -> Optional[str]:
        """Get type name by ID (cached)."""
        return _get_type_name_cached(self._cache_key, type_id)

    def get_type_id(self, type_name: str) -> Optional[int]:
        """Get type ID by name (cached)."""
        return _get_type_id_cached(self._cache_key, type_name)

    def get_groups_for_category(self, category_id: int) -> pd.DataFrame:
        """Get groups for a category ID (cached).

        Returns DataFrame with columns: groupID, groupName.
        Category 17 reads from CSV. Category 4 filters to group 1136.
        """
        return _get_groups_for_category_cached(self._cache_key, category_id)

    def get_types_for_group(self, group_id: int) -> pd.DataFrame:
        """Get types for a group ID (cached).

        Returns DataFrame with columns: typeID, typeName.
        Joins with industryActivityProducts to find manufacturable items.
        Group 332 filters to R.A.M./R.Db items.
        """
        return _get_types_for_group_cached(self._cache_key, group_id)

    def get_types_for_category(self, category_id: int) -> pd.DataFrame:
        """Get types for a category ID (cached).

        Returns a DataFrame with columns: typeID, typeName, groupID.
        Category 17 (Build Components / Commodity) returns manufacturable
        sdetypes whose groupID is listed in build_commodity_groups.csv.
        Category 4 (Fuel Blocks) filters to group 1136 (Fuel Block).
        """
        return _get_types_for_category_cached(self._cache_key, category_id)

    def get_sde_table(self, table_name: str) -> pd.DataFrame:
        """Get full SDE table by name (cached).

        Validates table_name against allowlist to prevent SQL injection.
        """
        return _get_sde_table_cached(self._cache_key, table_name)

    def get_tech2_type_ids(self) -> list[int]:
        """Get all Tech 2 type IDs (cached)."""
        return _get_tech2_type_ids_cached(self._cache_key)

    def get_faction_type_ids(self) -> set[int]:
        """Get all Faction type IDs (metaGroupID=4, cached)."""
        return _get_faction_type_ids_cached(self._cache_key)

    def get_buildable_flags(self) -> dict[int, bool]:
        """Get ``sdetypes.is_buildable`` per type ID (cached).

        True means the type is the product of a published manufacturing
        blueprint. A type absent from the result has no flag. Raises when the
        read fails, e.g. against an SDE replica that predates the column.
        """
        return _get_buildable_flags_cached(self._cache_key)

    def get_sde_version(self) -> Optional[dict]:
        """Get ``{"build", "releaseDate"}`` of the local SDE, or None when not ready.

        Not cached here: the footer caches it with a TTL. Raises when the read fails.
        """
        return _get_sde_version_impl(self)

    def get_decryptors(self) -> list[Decryptor]:
        """Get the decryptors with their invention modifiers, by name (cached).

        Raises when the read fails.
        """
        return _get_decryptors_cached(self._cache_key)

    def get_industry_recipes(self) -> dict[int, Recipe]:
        """Get every manufacturing and reaction recipe by product type ID (cached).

        Raises when the read fails.
        """
        return _get_industry_recipes_cached(self._cache_key)

    def get_system_graph(self) -> "SystemGraph":
        """Get the stargate graph: system names and neighbours (cached).

        Raises when the data file cannot be read.
        """
        return _get_system_graph_cached()

    def get_type_details(self, type_ids: list[int]) -> pd.DataFrame:
        """Get typeID, typeName, groupID, groupName, categoryID for types (cached)."""
        return _get_type_details_cached(self._cache_key, tuple(sorted(set(type_ids))))

    def get_localized_name(self, type_id: int, language: str) -> Optional[str]:
        """Get localized type name by ID and language code (cached)."""
        return _get_localized_name_cached(self._cache_key, type_id, language)

    def get_localized_names(
        self, type_ids: list[int], language: str
    ) -> dict[int, str]:
        """Batch lookup of localized names (cached).

        Returns {type_id: localized_name} for items found.
        """
        return _get_localized_names_cached(self._cache_key, tuple(type_ids), language)

    def get_all_translations(self, type_id: int) -> dict[str, str]:
        """Get all language translations for a type ID (cached).

        Returns {language_code: localized_name}.
        """
        return _get_all_translations_cached(self._cache_key, type_id)


# =============================================================================
# Factory Function
# =============================================================================

def get_sde_repository() -> SDERepository:
    """Get or create an SDERepository instance.

    Uses state.get_service for session state persistence across reruns.
    Falls back to direct instantiation if state module unavailable.
    """
    def _create() -> SDERepository:
        db = DatabaseConfig("sde")
        return SDERepository(db)

    try:
        from state import get_service
        return get_service("sde_repository", _create)
    except ImportError:
        logger.debug("state module unavailable, creating new SDERepository instance")
        return _create()
