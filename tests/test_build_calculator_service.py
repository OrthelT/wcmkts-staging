"""Tests for BuildCalculatorService. The cost API is replaced by a fake."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from domain.build_plan import MANUFACTURING, REACTION, BuildPlan, JobChoice, Recipe
from services.build_calculator_service import BuildCalculatorService, parse_duration

# SHIP <- 2 x PART_A, 3 x PART_B, 100 x ORE
# PART_A <- 10 x GOO          PART_B <- 10 x GOO, 5 x FUEL
# GOO (reaction, 200 per run) <- 100 x ORE, 5 x FUEL
# FUEL (40 per run) <- 50 x ORE
SHIP, PART_A, PART_B, GOO, FUEL, ORE = 1, 2, 3, 4, 5, 9

RECIPES = {
    SHIP: Recipe(SHIP, 1001, MANUFACTURING, 1, ((PART_A, 2), (PART_B, 3), (ORE, 100))),
    PART_A: Recipe(PART_A, 1002, MANUFACTURING, 1, ((GOO, 10),)),
    PART_B: Recipe(PART_B, 1003, MANUFACTURING, 1, ((GOO, 10), (FUEL, 5))),
    GOO: Recipe(GOO, 1004, REACTION, 200, ((ORE, 100), (FUEL, 5))),
    FUEL: Recipe(FUEL, 1005, MANUFACTURING, 40, ((ORE, 50),)),
}

PRICES = {
    "SELL": {ORE: 2.0, FUEL: 100.0, GOO: 30.0, PART_A: 500.0, PART_B: 900.0},
    "BUY": {ORE: 1.0, FUEL: 80.0, GOO: 20.0, PART_A: 400.0, PART_B: 700.0},
}

FACTORY = SimpleNamespace(structure_id=10, structure="Factory", system_id=1)
REACTOR = SimpleNamespace(structure_id=20, structure="Reactor", system_id=2)
STRUCTURES = {10: FACTORY, 20: REACTOR}


class FakeCostService:
    """Prices a job from RECIPES and PRICES: no bonuses, 10 ISK job cost per run."""

    def __init__(self):
        self.requests = []  # (product_id, runs, me, structure_id, activity, source)
        self.fail = {}  # product_id -> error message
        self.fail_sources = set()  # (product_id, source)
        self.no_index_for = set()  # structure_id
        self.unpriced = set()  # type_id with no price at any source

    def structure_rig_ids(self):
        return {10: [7]}

    def cost_url(self, product_id, runs, me, te, structure, rig_ids, *, activity,
                 material_prices):
        if structure.structure_id in self.no_index_for:
            raise ValueError(f"No {activity} cost index found for system {structure.system_id}")
        return (product_id, runs, me, structure.structure_id, activity, material_prices)

    @asynccontextmanager
    async def _client(self):
        yield object()

    def http_client(self):
        return self._client()

    async def fetch_cost(self, client, url, activity, product_id):
        self.requests.append(url)
        _, runs, _, _, _, source = url
        if product_id in self.fail or (product_id, source) in self.fail_sources:
            return None, self.fail.get(product_id, "source down")
        recipe = RECIPES[product_id]
        materials = {}
        for type_id, base in recipe.materials:
            price = None if type_id in self.unpriced else PRICES[source][type_id]
            materials[str(type_id)] = {
                "quantity": float(base * runs), "cost_per_unit": price, "volume": 1.0,
            }
        block = {
            "units": recipe.units_per_run * runs,
            "total_job_cost": 10.0 * runs,
            "time": "PT1H",
            "materials": materials,
        }
        data = {activity: {str(product_id): block}}
        if product_id == SHIP:
            data["invention"] = {"1001": {"avg_cost_per_unit": 123.0}}
        return data, None


def _service(cost=None):
    sde_repo = MagicMock()
    sde_repo.get_industry_recipes.return_value = RECIPES
    cost = cost or FakeCostService()
    return BuildCalculatorService(sde_repo, cost), cost


def _plan(service, runs=1, source="SELL", **choices):
    tree = service.get_tree(SHIP)
    base = {
        t: JobChoice(build=True, structure_id=20 if n.recipe.activity == REACTION else 10)
        for t, n in tree.nodes.items()
    }
    base.update({globals()[name]: choice for name, choice in choices.items()})
    return BuildPlan(tree=tree, runs=runs, choices=base, material_prices=source)


class TestParseDuration:
    @pytest.mark.parametrize("value,expected", [
        ("PT17H39M50S", 17 * 3600 + 39 * 60 + 50),
        ("PT31.795S", 31.795),
        ("P2DT1H", 2 * 86400 + 3600),
        ("PT0S", 0.0),
    ])
    def test_parses(self, value, expected):
        assert parse_duration(value) == pytest.approx(expected)

    @pytest.mark.parametrize("value", [None, "", "P", "17 hours"])
    def test_unparseable_is_none(self, value):
        assert parse_duration(value) is None


class TestGetTree:
    def test_returns_none_for_a_type_with_no_recipe(self):
        service, _ = _service()
        assert service.get_tree(ORE) is None


class TestCalculate:
    def test_prices_every_job_when_everything_is_built(self):
        service, cost = _service()
        result = service.calculate(_plan(service), STRUCTURES)
        assert result.complete
        assert set(result.jobs) == {SHIP, PART_A, PART_B, GOO, FUEL}
        assert len(cost.requests) == 5

    def test_runs_come_from_demand_summed_across_parents(self):
        service, _ = _service()
        result = service.calculate(_plan(service, runs=10), STRUCTURES)
        # 10 ships: 20 PART_A + 30 PART_B, each 10 GOO: 500 GOO, 3 runs of 200.
        assert result.jobs[GOO].units_needed == 500
        assert result.jobs[GOO].runs == 3
        assert result.jobs[GOO].leftover == 100
        # FUEL: 30 PART_B x 5 + 3 GOO runs x 5 = 165 units, 5 runs of 40.
        assert result.jobs[FUEL].units_needed == 165
        assert result.jobs[FUEL].runs == 5

    def test_total_is_bought_materials_plus_job_costs(self):
        service, _ = _service()
        result = service.calculate(_plan(service), STRUCTURES)
        # 1 ship: PART_A x2, PART_B x3, GOO 50 -> 1 run, FUEL 15 + 5 = 20 -> 1 run.
        ore = 100 + 100 + 50  # ship, one GOO run, one FUEL run
        jobs = 1 + 2 + 3 + 1 + 1  # runs
        assert result.total_cost == pytest.approx(ore * 2.0 + jobs * 10.0)
        assert result.jobs[SHIP].loaded_cost == pytest.approx(result.total_cost)
        assert result.cost_per_unit == pytest.approx(result.total_cost)

    def test_each_job_uses_its_chosen_structure_and_settings(self):
        service, cost = _service()
        plan = _plan(service, SHIP=JobChoice(build=True, structure_id=10, me=4))
        result = service.calculate(plan, STRUCTURES)
        by_product = {r[0]: r for r in cost.requests}
        assert by_product[SHIP][2] == 4
        assert by_product[SHIP][3:5] == (10, MANUFACTURING)
        assert by_product[GOO][3:5] == (20, REACTION)
        assert result.jobs[GOO].structure_name == "Reactor"

    def test_a_bought_input_is_priced_and_its_inputs_are_not_built(self):
        service, cost = _service()
        plan = _plan(service, GOO=JobChoice(build=False))
        result = service.calculate(plan, STRUCTURES)
        assert result.complete
        assert GOO not in result.jobs
        bought = {line.type_id: line for line in result.jobs[PART_A].bought}
        assert bought[GOO].quantity == 20
        assert bought[GOO].unit_price == 30.0
        # FUEL is still built for PART_B, but only the 15 units it needs.
        assert result.jobs[FUEL].units_needed == 15

    def test_a_bought_input_can_use_its_own_price_source(self):
        service, cost = _service()
        plan = _plan(service, GOO=JobChoice(build=False, price_source="BUY"))
        result = service.calculate(plan, STRUCTURES)
        goo = next(line for line in result.jobs[PART_A].bought if line.type_id == GOO)
        assert (goo.unit_price, goo.price_source) == (20.0, "BUY")
        # Raw materials keep the plan's source.
        ore = next(line for line in result.jobs[SHIP].bought if line.type_id == ORE)
        assert (ore.unit_price, ore.price_source) == (2.0, "SELL")
        # PART_A and PART_B each needed one extra request for the BUY source.
        assert len(cost.requests) == 4 + 2

    def test_a_failed_extra_source_leaves_that_material_unpriced(self):
        service, cost = _service()
        cost.fail_sources = {(PART_A, "BUY")}
        plan = _plan(service, GOO=JobChoice(build=False, price_source="BUY"))
        result = service.calculate(plan, STRUCTURES)
        assert result.unpriced == {GOO}
        assert result.total_cost is None

    def test_other_cost_is_charged_per_unit_produced(self):
        service, _ = _service()
        plan = _plan(
            service, runs=2,
            SHIP=JobChoice(build=True, structure_id=10, other_cost_per_unit=1000.0),
        )
        result = service.calculate(plan, STRUCTURES)
        assert result.jobs[SHIP].other_cost == 2000.0

    def test_a_built_job_records_the_market_price_its_parent_reported(self):
        service, _ = _service()
        result = service.calculate(_plan(service), STRUCTURES)
        assert result.jobs[GOO].market_unit_price == 30.0
        assert result.jobs[SHIP].market_unit_price is None

    def test_invention_estimate_is_reported_but_not_totalled(self):
        service, _ = _service()
        result = service.calculate(_plan(service), STRUCTURES)
        assert result.invention_cost_per_unit == 123.0

    def test_a_failed_job_is_reported_and_withholds_the_total(self):
        service, cost = _service()
        cost.fail = {GOO: "Rig ID 1 not found"}
        result = service.calculate(_plan(service), STRUCTURES)
        assert result.errors == {GOO: "Rig ID 1 not found"}
        assert not result.complete
        assert result.total_cost is None
        assert result.jobs[SHIP].loaded_cost is None

    def test_a_job_with_no_structure_is_an_error(self):
        service, _ = _service()
        plan = _plan(service, GOO=JobChoice(build=True, structure_id=None))
        result = service.calculate(plan, STRUCTURES)
        assert result.errors == {GOO: "No structure selected"}

    def test_a_missing_cost_index_is_an_error(self):
        service, cost = _service()
        cost.no_index_for = {20}
        result = service.calculate(_plan(service), STRUCTURES)
        assert "cost index" in result.errors[GOO]

    def test_a_material_without_a_price_withholds_the_total(self):
        service, cost = _service()
        cost.unpriced = {ORE}
        result = service.calculate(_plan(service), STRUCTURES)
        assert result.unpriced == {ORE}
        assert result.total_cost is None

    def test_progress_reports_every_job(self):
        service, _ = _service()
        seen = []
        service.calculate(_plan(service), STRUCTURES, lambda c, t, m: seen.append((c, t)))
        assert seen[0] == (0, 5)
        assert seen[-1] == (5, 5)
