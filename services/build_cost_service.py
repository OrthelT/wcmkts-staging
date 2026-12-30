"""
Build Cost Service

Pure business logic for build cost calculations: URL construction, async cost
fetching, industry index management. No Streamlit imports.
"""

import asyncio
import datetime
from dataclasses import dataclass
from typing import Iterable, Protocol, Optional

import httpx
import pandas as pd
import requests

from domain.build_plan import Invention
from logging_config import setup_logging

logger = setup_logging(__name__, log_file="build_cost_service.log")


# =============================================================================
# Constants
# =============================================================================

PRICE_SOURCE_MAP = {
    "ESI Average": "ESI_AVG",
    "Jita Sell": "FUZZWORK_JITA_SELL_MIN",
    "Jita Buy": "FUZZWORK_JITA_BUY_MAX",
}

SUPER_GROUP_IDS = [30, 659]
# Groups built on the Capital Shipyard assembly line (SDE industryAssemblyLines
# 176), other than supers. A Supercapital Shipyard also runs that line.
CAPITAL_GROUP_IDS = [485, 547, 883, 1538, 4594, 5120]

API_TIMEOUT = 20.0
MAX_CONCURRENCY = 6
USER_AGENT = (
    "WCMKTS-BuildCosts/1.0 "
    "(https://github.com/OrthelT/wcmkts_production; orthel.toralen@gmail.com)"
)
ESI_USER_AGENT = (
    "WC Markets v0.6.7"
    "(admin contact: Orthel.Toralen@gmail.com; "
    "+https://github.com/OrthelT/wcmkts_new"
)


# =============================================================================
# Protocol
# =============================================================================

# Cost API skill parameters that set the invention chance: the encryption
# methods and the datacore sciences. A wrong name is rejected with HTTP 400.
INVENTION_SKILL_PARAMS = (
    *(
        f"{faction}_encryption_methods"
        for faction in (
            "amarr", "caldari", "gallente", "minmatar", "sleeper", "triglavian", "upwell"
        )
    ),
    *(
        f"{faction}_starship_engineering"
        for faction in ("amarr", "caldari", "gallente", "minmatar", "upwell")
    ),
    "electromagnetic_physics",
    "electronic_engineering",
    "graviton_physics",
    "high_energy_physics",
    "hydromagnetic_physics",
    "laser_physics",
    "mechanical_engineering",
    "molecular_engineering",
    "nanite_engineering",
    "nuclear_physics",
    "plasma_physics",
    "quantum_physics",
    "rocket_science",
    "triglavian_quantum_engineering",
    *(
        f"{kind}_subsystem_technology"
        for kind in ("core", "defensive", "offensive", "propulsion")
    ),
)


class ProgressCallback(Protocol):
    def __call__(self, current: int, total: int, message: str) -> None: ...


def _noop_progress(current: int, total: int, message: str) -> None:
    """Default no-op progress callback."""
    pass


# =============================================================================
# Domain Model
# =============================================================================

@dataclass
class BuildCostJob:
    """Parameters for a build cost calculation job."""
    item: str
    item_id: int
    group_id: int
    runs: int
    me: int
    te: int
    system_cost_bonus: float = 0.0
    material_prices: str = "ESI_AVG"
    include_closed: bool = False
    # Limit the comparison to structures in these systems; None means all.
    in_systems: Optional[frozenset[int]] = None

    @property
    def is_super(self) -> bool:
        return self.group_id in SUPER_GROUP_IDS



# =============================================================================
# Build Cost Service
# =============================================================================

class BuildCostService:
    """Service for build cost calculations.

    Args:
        repo: BuildCostRepository instance for data access.
        no_capital_structure_ids: Structures left out of standard capital
            builds (settings.toml ``[build_costs].no_capital_structure_ids``).
    """

    def __init__(self, repo, no_capital_structure_ids: Iterable[int] = ()):
        self._repo = repo
        self._no_capital_structure_ids = frozenset(no_capital_structure_ids)

    def get_structures(
        self,
        group_id: int,
        include_closed: bool = False,
        in_systems: Optional[frozenset[int]] = None,
    ) -> list:
        """Structures that can build items in ``group_id``.

        Filters on the required service-module flags, then drops
        ``no_capital_structure_ids`` for standard capital groups. When
        ``in_systems`` is given, only structures in those systems are returned.
        """
        structures = self._repo.get_all_structures(
            self.module_flags_for_group(group_id), include_closed=include_closed
        )
        if group_id in CAPITAL_GROUP_IDS:
            structures = [
                s for s in structures
                if s.structure_id not in self._no_capital_structure_ids
            ]
        return self._in_systems(structures, in_systems)

    def get_component_structures(
        self, include_closed: bool = False, in_systems: Optional[frozenset[int]] = None
    ) -> list:
        """Structures with a manufacturing plant, for component and other standard jobs."""
        return self._in_systems(
            self._repo.get_all_structures(
                ("has_manufacturing_plant",), include_closed=include_closed
            ),
            in_systems,
        )

    def get_reaction_structures(
        self, include_closed: bool = False, in_systems: Optional[frozenset[int]] = None
    ) -> list:
        """Structures that can run reactions (refineries).

        The structures table has no reactor flag, so a refinery without a
        reactor module is still listed.
        """
        return self._in_systems(
            self._repo.get_reaction_structures(include_closed=include_closed), in_systems
        )

    def get_structure_system_ids(self, include_closed: bool = False) -> frozenset[int]:
        """Systems that hold a structure of any kind (no service-module filter)."""
        return frozenset(self._repo.get_structure_system_ids(include_closed=include_closed))

    @staticmethod
    def _in_systems(structures: list, in_systems: Optional[frozenset[int]]) -> list:
        if in_systems is None:
            return structures
        return [s for s in structures if s.system_id in in_systems]

    # -----------------------------------------------------------------
    # URL Construction
    # -----------------------------------------------------------------

    def build_urls(self, job: BuildCostJob) -> list[tuple[str, str, str]]:
        """Build API URLs for all structures.

        Returns:
            List of (url, structure_name, structure_type) tuples.
        """
        structures = self.get_structures(
            job.group_id, include_closed=job.include_closed, in_systems=job.in_systems
        )
        rig_ids = self._repo.get_structure_rig_ids()
        urls = []

        for structure in structures:
            url = self.cost_url(
                job.item_id,
                job.runs,
                job.me,
                job.te,
                structure,
                rig_ids.get(structure.structure_id, []),
                material_prices=job.material_prices,
                system_cost_bonus=job.system_cost_bonus,
            )
            urls.append((url, structure.structure, structure.structure_type))

        return urls

    def cost_url(
        self,
        product_id: int,
        runs: int,
        me: int,
        te: int,
        structure,
        rig_ids: Iterable[int],
        *,
        activity: str = "manufacturing",
        material_prices: str = "ESI_AVG",
        system_cost_bonus: float = 0.0,
        invention: Optional[Invention] = None,
    ) -> str:
        """Construct an EverRef cost URL for one job in ``structure``.

        ``rig_ids`` are the structure's rigs (``get_structure_rig_ids()``).
        ``activity`` is "manufacturing" or "reaction" and selects the cost
        index sent. ``system_id`` lets the API resolve the system's security
        class, which scales rig bonuses, and the invention cost index, which
        the app does not send. ``invention`` sets the skill level and the
        decryptor of the response's invention estimate; it does not change
        the job itself. Raises ValueError when the system has no cost index
        for the activity.
        """
        system_cost_index = self._repo.get_cost_index(structure.system_id, activity)
        formatted_rigs = "".join(f"&rig_id={rig_id}" for rig_id in rig_ids)
        return (
            f"https://api.everef.net/v1/industry/cost?"
            f"product_id={product_id}&runs={runs}&me={me}&te={te}"
            f"&structure_type_id={structure.structure_type_id}"
            f"&system_id={structure.system_id}{formatted_rigs}"
            f"&system_cost_bonus={system_cost_bonus}"
            f"&{activity}_cost={system_cost_index}"
            f"&facility_tax={structure.tax}"
            f"&material_prices={material_prices}"
            f"{self.invention_params(invention)}"
        )

    @staticmethod
    def invention_params(invention: Optional[Invention]) -> str:
        """Query-string suffix for an invention estimate; empty when ``invention`` is None.

        Every skill in INVENTION_SKILL_PARAMS is sent at the same level: the
        API uses the ones the blueprint needs.
        """
        if invention is None:
            return ""
        params = "".join(f"&{skill}={invention.skill_level}" for skill in INVENTION_SKILL_PARAMS)
        if invention.decryptor_id is not None:
            params += f"&decryptor_id={invention.decryptor_id}"
        return params

    def invention_url(self, product_id: int, invention: Invention) -> str:
        """A cost URL with no structure, for reading the invented blueprint copy.

        The copy's ME, TE and runs depend on the decryptor alone.
        """
        return (
            f"https://api.everef.net/v1/industry/cost?product_id={product_id}&runs=1"
            f"{self.invention_params(invention)}"
        )

    # -----------------------------------------------------------------
    # HTTP
    # -----------------------------------------------------------------

    @staticmethod
    def http_client() -> httpx.AsyncClient:
        """Async client for the cost API. Use as ``async with``."""
        limits = httpx.Limits(
            max_connections=MAX_CONCURRENCY,
            max_keepalive_connections=MAX_CONCURRENCY,
        )
        return httpx.AsyncClient(http2=True, limits=limits, headers={"User-Agent": USER_AGENT})

    @staticmethod
    async def fetch_cost(
        client: httpx.AsyncClient, url: str, activity: str, product_id: int
    ) -> tuple[dict | None, str | None]:
        """Fetch one job's cost response: ``(response, None)`` or ``(None, error)``.

        A response is returned only when it holds the job's block, at
        ``response[activity][str(product_id)]``.
        """
        try:
            r = await client.get(url, timeout=API_TIMEOUT)
            if r.status_code == 400:
                # The API explains a rejected request in the body.
                return None, str(r.json().get("message", r.text))
            r.raise_for_status()
            data = r.json()
        except Exception as e:
            return None, str(e) or type(e).__name__
        if str(product_id) not in data.get(activity, {}):
            return None, f"No {activity} data found for {product_id}"
        return data, None

    def structure_rig_ids(self) -> dict[int, list[int]]:
        """Rig type IDs per structure ID, for ``cost_url``."""
        return self._repo.get_structure_rig_ids()

    def can_build(self, structure, group_id: int) -> bool:
        """Whether ``structure`` can manufacture items in ``group_id``."""
        if group_id in CAPITAL_GROUP_IDS and (
            structure.structure_id in self._no_capital_structure_ids
        ):
            return False
        return any(getattr(structure, flag) for flag in self.module_flags_for_group(group_id))

    # -----------------------------------------------------------------
    # Cost Fetching
    # -----------------------------------------------------------------

    def get_costs(
        self,
        job: BuildCostJob,
        progress_callback: Optional[ProgressCallback] = None,
    ) -> tuple[dict, dict]:
        """Fetch build costs from the EverRef API using async HTTP.

        Args:
            job: Build cost job parameters.
            progress_callback: Optional callback(current, total, message).

        Returns:
            (results_dict, status_log) tuple.
        """
        cb = progress_callback or _noop_progress
        return asyncio.run(self._get_costs_async(job, cb))

    async def _get_costs_async(
        self, job: BuildCostJob, progress_callback: ProgressCallback
    ) -> tuple[dict, dict]:
        """Asynchronous cost fetching."""
        urls = self.build_urls(job)
        status_log = {
            "req_count": 0,
            "success_count": 0,
            "error_count": 0,
            "success_log": {},
            "error_log": {},
        }
        results = {}
        total = len(urls)

        semaphore = asyncio.Semaphore(MAX_CONCURRENCY)

        async def fetch_with_semaphore(client, url, sname, stype):
            async with semaphore:
                data, error = await self.fetch_cost(client, url, "manufacturing", job.item_id)
            if data is None:
                return sname, None, error
            block = data["manufacturing"][str(job.item_id)]
            return sname, self._parse_cost_result(block, stype), None

        progress_callback(0, total, f"Fetching data from {total} structures...")

        async with self.http_client() as client:
            tasks = [
                fetch_with_semaphore(client, url, sname, stype)
                for url, sname, stype in urls
            ]

            for i, coro in enumerate(asyncio.as_completed(tasks), start=1):
                structure_name, result, error = await coro
                status = f"Fetching {i} of {total} structures: {structure_name}"
                progress_callback(i, total, status)
                status_log["req_count"] += 1

                if result:
                    results[structure_name] = result
                    status_log["success_count"] += 1
                    status_log["success_log"][structure_name] = (result, None)
                if error:
                    status_log["error_count"] += 1
                    status_log["error_log"][structure_name] = (None, error)

        if status_log["error_count"] > 0:
            for s, e in status_log["error_log"].items():
                logger.error(f"Error fetching {s}: {e}")

        logger.info("=" * 80)
        logger.info(f"Results of {total} structures:")
        logger.info(f"Results count: {status_log['success_count']}")
        logger.info(f"Errors count: {status_log['error_count']}")
        logger.info("=" * 80)

        return results, status_log

    @staticmethod
    def _parse_cost_result(data2: dict, structure_type: str) -> dict:
        """Parse API response into a cost result dict."""
        return {
            "structure_type": structure_type,
            "units": data2["units"],
            "total_cost": data2["total_cost"],
            "total_cost_per_unit": data2["total_cost_per_unit"],
            "total_material_cost": data2["total_material_cost"],
            "facility_tax": data2["facility_tax"],
            "scc_surcharge": data2["scc_surcharge"],
            "system_cost_index": data2["system_cost_index"],
            "total_job_cost": data2["total_job_cost"],
            "materials": data2["materials"],
        }

    # -----------------------------------------------------------------
    # Industry Index Management
    # -----------------------------------------------------------------

    def check_and_update_industry_index(
        self,
        expires: Optional[datetime.datetime],
        etag: Optional[str],
    ) -> tuple[
        Optional[datetime.datetime],
        Optional[datetime.datetime],
        Optional[str],
    ]:
        """Check if the industry index needs updating and refresh if expired.

        Args:
            expires: Current expiry timestamp (None = never fetched).
            etag: Current ETag for conditional request.

        Returns:
            (last_modified, expires, etag) if updated, or (None, None, None) if current.
        """
        now = datetime.datetime.now().astimezone(datetime.UTC)
        if expires is not None and expires >= now:
            logger.info("Industry index still current, skipping update")
            return None, None, None

        logger.info("Industry index expired or missing, updating")
        return self._fetch_and_store_industry_index(etag)

    def _fetch_and_store_industry_index(
        self, etag: Optional[str]
    ) -> tuple[
        Optional[datetime.datetime],
        Optional[datetime.datetime],
        Optional[str],
    ]:
        """Fetch industry indices from ESI and store in DB.

        Returns:
            (last_modified, expires, new_etag) if updated, (None, None, None) if 304.
        """
        url = "https://esi.evetech.net/latest/industry/systems/?datasource=tranquility"

        headers = {
            "Accept": "application/json",
            "User-Agent": ESI_USER_AGENT,
        }
        if etag:
            headers["If-None-Match"] = etag

        response = requests.get(url, headers=headers, timeout=API_TIMEOUT)
        logger.debug(f"ESI status: {response.status_code}")

        new_etag = response.headers.get("ETag")

        if response.status_code == 304:
            logger.info("Industry index current (304)")
            return None, None, None

        elif response.status_code == 200:
            systems_data = response.json()
            last_modified = datetime.datetime.strptime(
                response.headers.get("Last-Modified"),
                "%a, %d %b %Y %H:%M:%S GMT",
            ).replace(tzinfo=datetime.timezone.utc)
            new_expires = datetime.datetime.strptime(
                response.headers.get("Expires"),
                "%a, %d %b %Y %H:%M:%S GMT",
            ).replace(tzinfo=datetime.timezone.utc)

            logger.info(f"SCI last modified: {last_modified}")
            logger.info(f"SCI expires: {new_expires}")

            df = self._parse_industry_data(systems_data)
            self._repo.write_industry_index(df)

            current_time = datetime.datetime.now().astimezone(datetime.UTC)
            logger.info(f"Industry index updated at {current_time}")

            return last_modified, new_expires, new_etag
        else:
            response.raise_for_status()
            return None, None, None  # unreachable, but satisfies type checker

    @staticmethod
    def _parse_industry_data(systems_data: list[dict]) -> pd.DataFrame:
        """Parse ESI industry systems response into a DataFrame."""
        flat_records = []
        for system in systems_data:
            system_id = system["solar_system_id"]
            for activity_info in system["cost_indices"]:
                flat_records.append({
                    "system_id": system_id,
                    "activity": activity_info["activity"],
                    "cost_index": activity_info["cost_index"],
                })

        df = pd.DataFrame(flat_records)
        df = df.pivot(index="system_id", columns="activity", values="cost_index")
        df.reset_index(inplace=True)
        df.rename(columns={"system_id": "solar_system_id"}, inplace=True)
        return df

    # -----------------------------------------------------------------
    # Static Utilities
    # -----------------------------------------------------------------

    @staticmethod
    def is_super_group(group_id: int) -> bool:
        """Check if a group_id is a supercapital group."""
        return group_id in SUPER_GROUP_IDS

    @staticmethod
    def module_flags_for_group(group_id: int) -> tuple[str, ...]:
        """Return the structures flag columns that can build ``group_id``.

        A structure qualifies when any returned flag is set.
        """
        if group_id in SUPER_GROUP_IDS:
            return ("has_supercapital_shipyard",)
        if group_id in CAPITAL_GROUP_IDS:
            return ("has_capital_shipyard", "has_supercapital_shipyard")
        return ("has_manufacturing_plant",)


# =============================================================================
# Factory Function
# =============================================================================

def get_build_cost_service() -> BuildCostService:
    """Get or create a BuildCostService instance.

    Uses state.get_service for session persistence. Falls back to
    direct instantiation if state module is unavailable.
    """
    def _create() -> BuildCostService:
        from repositories.build_cost_repo import get_build_cost_repository
        from settings_service import SettingsService

        repo = get_build_cost_repository()
        return BuildCostService(
            repo, no_capital_structure_ids=SettingsService().no_capital_structure_ids
        )

    try:
        from state import get_service
        return get_service("build_cost_service", _create)
    except ImportError:
        return _create()
