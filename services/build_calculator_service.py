"""
Build Calculator Service

Prices an item end to end: every job in its production tree, each in the
structure the user chose, with the inputs the user chose to buy priced at
market. No Streamlit imports.

Jobs are priced one tree level at a time, root first, because a job's exact
material quantities (after structure and rig bonuses) decide how many runs
its inputs need. Demand for an input is summed across all of its parents
before its runs are computed.

Stock the user already owns (``BuildPlan.owned``) is used before anything is
bought or built: a bought material is bought short by the owned quantity, and
a built input is built only for the demand its stock does not cover.
"""

import asyncio
import re
from typing import Mapping, Optional

from domain.build_plan import (
    MANUFACTURING,
    BuildPlan,
    BuildPlanResult,
    BuildTree,
    Invention,
    InventedBlueprint,
    JobResult,
    MaterialLine,
    build_tree,
    estimate_plan,
    runs_for,
)
from logging_config import setup_logging
from services.build_cost_service import (
    MAX_CONCURRENCY,
    BuildCostService,
    ProgressCallback,
    _noop_progress,
)

logger = setup_logging(__name__, log_file="build_cost_service.log")

_ISO_DURATION = re.compile(
    r"^P(?:(?P<d>\d+)D)?(?:T(?:(?P<h>\d+)H)?(?:(?P<m>\d+)M)?(?:(?P<s>\d+(?:\.\d+)?)S)?)?$"
)


def parse_duration(value: Optional[str]) -> Optional[float]:
    """Seconds in an ISO-8601 duration such as ``PT17H39M50S``; None if unparseable."""
    match = _ISO_DURATION.match(value or "")
    if not match or not any(match.groupdict().values()):
        return None
    parts = {k: float(v or 0) for k, v in match.groupdict().items()}
    return parts["d"] * 86400 + parts["h"] * 3600 + parts["m"] * 60 + parts["s"]


class BuildCalculatorService:
    """Resolves production trees and prices build plans.

    Args:
        sde_repo: SDERepository, for recipes.
        cost_service: BuildCostService, for cost URLs and HTTP.
    """

    def __init__(self, sde_repo, cost_service: BuildCostService):
        self._sde_repo = sde_repo
        self._cost = cost_service
        # (product_id, decryptor_id) -> the copy invention yields. Successful lookups only.
        self._invented: dict[tuple[int, Optional[int]], InventedBlueprint] = {}

    def get_tree(self, type_id: int) -> Optional[BuildTree]:
        """Production tree for ``type_id``; None when it has no recipe."""
        return build_tree(type_id, self._sde_repo.get_industry_recipes())

    def get_invented_blueprint(
        self, product_id: int, decryptor_id: Optional[int]
    ) -> InventedBlueprint:
        """ME, TE and runs of the blueprint copy invented for ``product_id``.

        Read from the cost API's invention estimate, because the SDE replica
        holds no invention data. Raises LookupError when the request fails or
        the product is not invented, so a caller cannot use other values by
        mistake.
        """
        key = (product_id, decryptor_id)
        if key not in self._invented:
            self._invented[key] = asyncio.run(self._fetch_invented(product_id, decryptor_id))
        return self._invented[key]

    async def _fetch_invented(
        self, product_id: int, decryptor_id: Optional[int]
    ) -> InventedBlueprint:
        # The copy does not depend on skills; 5 is the API's own default.
        url = self._cost.invention_url(product_id, Invention(5, decryptor_id))
        async with self._cost.http_client() as client:
            data, error = await self._cost.fetch_cost(client, url, MANUFACTURING, product_id)
        if data is None:
            raise LookupError(error or "Cost request failed")
        for block in (data.get("invention") or {}).values():
            try:
                return InventedBlueprint(
                    me=int(block["me"]), te=int(block["te"]), runs=int(block["runs_per_copy"])
                )
            except (KeyError, TypeError, ValueError) as e:
                raise LookupError(f"Unreadable invention data for {product_id}: {e}") from e
        raise LookupError(f"No invention data found for {product_id}")

    def calculate(
        self,
        plan: BuildPlan,
        structures: Mapping[int, object],
        progress_callback: Optional[ProgressCallback] = None,
    ) -> BuildPlanResult:
        """Price ``plan``.

        Args:
            plan: The tree, runs and a choice for every node.
            structures: Structure rows by structure_id, covering every
                structure a choice names.
            progress_callback: Optional callback(current, total, message).

        A job that cannot be priced is reported in ``result.errors`` and its
        inputs are not priced, so ``result.complete`` is False.
        """
        return asyncio.run(
            self._calculate_async(plan, structures, progress_callback or _noop_progress)
        )

    async def _calculate_async(
        self,
        plan: BuildPlan,
        structures: Mapping[int, object],
        progress: ProgressCallback,
    ) -> BuildPlanResult:
        tree = plan.tree
        result = BuildPlanResult(root_id=tree.root_id)
        needed: dict[int, float] = {}
        market_prices: dict[int, float] = {}
        stock = dict(plan.owned)  # units not yet used, by type_id

        def take(type_id: int, quantity: float) -> float:
            """Use up to ``quantity`` units of owned stock; returns the units used."""
            used = min(stock.get(type_id, 0.0), quantity)
            if used > 0:
                stock[type_id] -= used
            return used
        rig_ids = self._cost.structure_rig_ids()
        total = 1 + sum(1 for e in estimate_plan(plan).values() if e.runs is not None)
        done = 0
        semaphore = asyncio.Semaphore(MAX_CONCURRENCY)

        def builds(type_id: int) -> bool:
            choice = plan.choices.get(type_id)
            return type_id in tree.nodes and choice is not None and choice.build

        async def fetch(client, url, node):
            async with semaphore:
                return await self._cost.fetch_cost(
                    client, url, node.recipe.activity, node.type_id
                )

        progress(0, total, "")
        async with self._cost.http_client() as client:
            for level in tree.by_depth():
                prepared = []  # (node, runs, units_needed, choice, structure, {source: url})
                for node in level:
                    type_id = node.type_id
                    is_root = type_id == tree.root_id
                    if not is_root and not (type_id in needed and builds(type_id)):
                        continue
                    choice = plan.choices.get(type_id)
                    if choice is None:
                        result.errors[type_id] = "No build settings for this job"
                        continue
                    if is_root:
                        runs = plan.runs
                        units_needed = runs * node.recipe.units_per_run
                    else:
                        demand = needed[type_id]
                        from_stock = take(type_id, demand)
                        if from_stock > 0:
                            _supply_from_stock(
                                result, type_id, from_stock / demand,
                                market_prices.get(type_id), plan.material_prices,
                            )
                        units_needed = demand - from_stock
                        if units_needed <= 0:
                            continue
                        runs = runs_for(units_needed, node.recipe.units_per_run)
                    structure = structures.get(choice.structure_id)
                    if structure is None:
                        result.errors[type_id] = "No structure selected"
                        continue
                    sources = {plan.material_prices}
                    for material_id, _ in node.recipe.materials:
                        if material_id in tree.nodes and not builds(material_id):
                            sources.add(self._buy_source(plan, material_id))
                    try:
                        urls = {
                            source: self._cost.cost_url(
                                type_id,
                                runs,
                                choice.me,
                                choice.te,
                                structure,
                                rig_ids.get(structure.structure_id, []),
                                activity=node.recipe.activity,
                                material_prices=source,
                                invention=plan.invention if type_id == tree.root_id else None,
                            )
                            for source in sources
                        }
                    except ValueError as e:
                        result.errors[type_id] = str(e)
                        continue
                    prepared.append((node, runs, units_needed, choice, structure, urls))

                requests = [
                    (index, source, fetch(client, url, prepared[index][0]))
                    for index, job in enumerate(prepared)
                    for source, url in job[5].items()
                ]
                responses = await asyncio.gather(*(r[2] for r in requests))
                by_job: dict[int, dict[str, tuple]] = {}
                for (index, source, _), response in zip(requests, responses):
                    by_job.setdefault(index, {})[source] = response

                for index, (node, runs, units_needed, choice, structure, _) in enumerate(
                    prepared
                ):
                    done += 1
                    progress(done, total, structure.structure)
                    data, error = by_job[index][plan.material_prices]
                    if data is None:
                        result.errors[node.type_id] = error or "Cost request failed"
                        logger.error(f"Cost request failed for {node.type_id}: {error}")
                        continue
                    blocks = {
                        source: response[0][node.recipe.activity][str(node.type_id)]
                        for source, response in by_job[index].items()
                        if response[0] is not None
                    }
                    job = self._parse_job(
                        plan, node, runs, units_needed, choice, structure, blocks, builds, take
                    )
                    result.jobs[node.type_id] = job
                    for input_id, quantity in job.built_inputs.items():
                        needed[input_id] = needed.get(input_id, 0) + quantity
                    for material_id, material in blocks[plan.material_prices][
                        "materials"
                    ].items():
                        price = _price(material)
                        if price is not None:
                            market_prices[int(material_id)] = price
                    if node.type_id == tree.root_id:
                        result.invention_cost_per_unit = _invention_cost(data)

        for type_id, job in result.jobs.items():
            job.market_unit_price = market_prices.get(type_id)
        logger.info(
            f"Build plan for {tree.root_id}: {len(result.jobs)} jobs priced, "
            f"{len(result.errors)} errors, {len(result.unpriced)} unpriced materials"
        )
        return result

    @staticmethod
    def _buy_source(plan: BuildPlan, type_id: int) -> str:
        choice = plan.choices.get(type_id)
        return (choice.price_source if choice else None) or plan.material_prices

    def _parse_job(
        self, plan, node, runs, units_needed, choice, structure, blocks, builds, take
    ) -> JobResult:
        """Turn a job's cost blocks (one per price source) into a JobResult.

        ``take(type_id, quantity)`` draws on the owned stock for an input that
        is not built.
        """
        primary = blocks[plan.material_prices]
        units = int(primary["units"])
        job = JobResult(
            type_id=node.type_id,
            activity=node.recipe.activity,
            structure_id=structure.structure_id,
            structure_name=structure.structure,
            runs=runs,
            units=units,
            units_needed=units_needed,
            job_cost=float(primary["total_job_cost"]),
            other_cost=choice.other_cost_per_unit * units,
            time_seconds=parse_duration(primary.get("time")),
        )
        for material_id, material in primary["materials"].items():
            type_id = int(material_id)
            quantity = float(material["quantity"])
            if builds(type_id):
                job.built_inputs[type_id] = quantity
                continue
            source = (
                self._buy_source(plan, type_id)
                if type_id in plan.tree.nodes
                else plan.material_prices
            )
            # A failed request for an extra source leaves the price unknown.
            priced = blocks.get(source, {}).get("materials", {}).get(material_id)
            owned = take(type_id, quantity)
            bought = quantity - owned
            volume = float(material.get("volume") or 0)
            job.bought.append(
                MaterialLine(
                    type_id=type_id,
                    quantity=bought,
                    unit_price=_price(priced) if priced else None,
                    price_source=source,
                    volume=volume * bought / quantity if quantity else 0.0,
                    owned_quantity=owned,
                )
            )
        return job


def _supply_from_stock(
    result: BuildPlanResult,
    type_id: int,
    share: float,
    unit_price: Optional[float],
    price_source: str,
) -> None:
    """Record that owned stock covers ``share`` of every job's demand for a built input.

    Each consuming job gets an owned line for its part and keeps the rest as
    a built input, so the quantities left in ``built_inputs`` add up to what
    the input's own job has to supply.
    """
    for job in result.jobs.values():
        quantity = job.built_inputs.get(type_id)
        if not quantity:
            continue
        if share >= 1:
            del job.built_inputs[type_id]
        else:
            job.built_inputs[type_id] = quantity * (1 - share)
        job.bought.append(
            MaterialLine(
                type_id=type_id,
                quantity=0.0,
                unit_price=unit_price,
                price_source=price_source,
                owned_quantity=quantity * min(share, 1.0),
            )
        )


def _price(material: dict) -> Optional[float]:
    """A material's unit price; None when the API has none (missing or zero)."""
    price = material.get("cost_per_unit")
    return float(price) if price and price > 0 else None


def _invention_cost(data: dict) -> Optional[float]:
    """Average invention cost per unit from a T2 manufacturing response, if any."""
    for block in (data.get("invention") or {}).values():
        cost = block.get("avg_cost_per_unit")
        if cost:
            return float(cost)
    return None


# =============================================================================
# Factory Function
# =============================================================================

def get_build_calculator_service() -> BuildCalculatorService:
    """Get or create a BuildCalculatorService instance.

    Uses state.get_service for session persistence. Falls back to direct
    instantiation if the state module is unavailable.
    """
    def _create() -> BuildCalculatorService:
        from repositories.sde_repo import get_sde_repository
        from services.build_cost_service import get_build_cost_service

        return BuildCalculatorService(get_sde_repository(), get_build_cost_service())

    try:
        from state import get_service
        return get_service("build_calculator_service", _create)
    except ImportError:
        return _create()
