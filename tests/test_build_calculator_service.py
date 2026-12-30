"""Tests for BuildCalculatorService. The cost API is replaced by a fake."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from domain.build_plan import (
    MANUFACTURING,
    REACTION,
    BuildPlan,
    Invention,
    InventedBlueprint,
    JobChoice,
    Recipe,
    summarize_costs,
    unit_costs,
)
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
        self.inventions = {}  # product_id -> the invention passed to its cost_url
        self.invented = {"me": 4, "te": 14, "runs_per_copy": 2}  # the SHIP's invented copy

    def structure_rig_ids(self):
        return {10: [7]}

    def cost_url(self, product_id, runs, me, te, structure, rig_ids, *, activity,
                 material_prices, invention=None):
        self.inventions[product_id] = invention
        if structure.structure_id in self.no_index_for:
            raise ValueError(f"No {activity} cost index found for system {structure.system_id}")
        return (product_id, runs, me, structure.structure_id, activity, material_prices)

    def invention_url(self, product_id, invention):
        self.inventions[product_id] = invention
        return (product_id, 1, 0, None, MANUFACTURING, "SELL")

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
            data["invention"] = {
                "1001": {"avg_cost_per_unit": 123.0, **self.invented}
            }
        return data, None


def _service(cost=None):
    sde_repo = MagicMock()
    sde_repo.get_industry_recipes.return_value = RECIPES
    cost = cost or FakeCostService()
    return BuildCalculatorService(sde_repo, cost), cost


def _plan(service, runs=1, source="SELL", owned=None, invention=None, **choices):
    tree = service.get_tree(SHIP)
    base = {
        t: JobChoice(build=True, structure_id=20 if n.recipe.activity == REACTION else 10)
        for t, n in tree.nodes.items()
    }
    base.update({globals()[name]: choice for name, choice in choices.items()})
    return BuildPlan(
        tree=tree, runs=runs, choices=base, material_prices=source, owned=owned or {},
        invention=invention,
    )


def _lines(job, type_id):
    return [line for line in job.bought if line.type_id == type_id]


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

    def test_outlay_is_bought_materials_plus_job_costs(self):
        service, _ = _service()
        plan = _plan(service)
        result = service.calculate(plan, STRUCTURES)
        # 1 ship: PART_A x2, PART_B x3, GOO 50 -> 1 run, FUEL 15 + 5 = 20 -> 1 run.
        ore = 100 + 100 + 50  # ship, one GOO run, one FUEL run
        jobs = 1 + 2 + 3 + 1 + 1  # runs
        summary = summarize_costs(result, plan.tree, include_invention=False)
        assert summary.outlay == pytest.approx(ore * 2.0 + jobs * 10.0)
        # 150 of 200 GOO and 20 of 40 FUEL are left over.
        assert summary.leftover_value > 0
        assert summary.build_cost == pytest.approx(summary.outlay - summary.leftover_value)
        ship_cost = unit_costs(result, plan.tree)[SHIP]
        assert summary.cost_per_unit == pytest.approx(ship_cost)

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
        assert summarize_costs(result, plan.tree) is None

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

    def test_invention_estimate_is_reported(self):
        service, _ = _service()
        plan = _plan(service, runs=2)
        result = service.calculate(plan, STRUCTURES)
        assert result.invention_cost_per_unit == 123.0
        assert summarize_costs(result, plan.tree).invention == 246.0

    def test_invention_settings_go_with_the_final_job_only(self):
        service, cost = _service()
        invention = Invention(4, decryptor_id=34201)
        service.calculate(_plan(service, invention=invention), STRUCTURES)
        assert cost.inventions.pop(SHIP) == invention
        assert cost.inventions and set(cost.inventions.values()) == {None}


class TestGetInventedBlueprint:
    def test_reads_the_copy_from_the_invention_estimate(self):
        service, cost = _service()
        assert service.get_invented_blueprint(SHIP, 34201) == InventedBlueprint(4, 14, 2)
        assert cost.inventions[SHIP].decryptor_id == 34201

    def test_a_successful_lookup_is_not_repeated(self):
        service, cost = _service()
        service.get_invented_blueprint(SHIP, 34201)
        service.get_invented_blueprint(SHIP, 34201)
        assert len(cost.requests) == 1

    def test_a_failed_request_raises_and_is_retried(self):
        service, cost = _service()
        cost.fail[SHIP] = "boom"
        with pytest.raises(LookupError, match="boom"):
            service.get_invented_blueprint(SHIP, 34201)
        cost.fail.clear()
        assert service.get_invented_blueprint(SHIP, 34201).runs == 2

    def test_a_product_that_is_not_invented_raises(self):
        service, _ = _service()
        with pytest.raises(LookupError, match="No invention data"):
            service.get_invented_blueprint(GOO, 34201)

    def test_an_estimate_without_the_copy_values_raises(self):
        service, cost = _service()
        cost.invented = {"me": 4}
        with pytest.raises(LookupError, match="Unreadable"):
            service.get_invented_blueprint(SHIP, 34201)

    def test_a_failed_job_is_reported_and_withholds_the_total(self):
        service, cost = _service()
        cost.fail = {GOO: "Rig ID 1 not found"}
        plan = _plan(service)
        result = service.calculate(plan, STRUCTURES)
        assert result.errors == {GOO: "Rig ID 1 not found"}
        assert not result.complete
        assert summarize_costs(result, plan.tree) is None
        assert unit_costs(result, plan.tree)[SHIP] is None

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
        plan = _plan(service)
        result = service.calculate(plan, STRUCTURES)
        assert result.unpriced == {ORE}
        assert summarize_costs(result, plan.tree) is None

    def test_progress_reports_every_job(self):
        service, _ = _service()
        seen = []
        service.calculate(_plan(service), STRUCTURES, lambda c, t, m: seen.append((c, t)))
        assert seen[0] == (0, 5)
        assert seen[-1] == (5, 5)


class TestOwnedStock:
    def test_a_raw_material_is_bought_short_by_what_is_owned(self):
        service, _ = _service()
        result = service.calculate(_plan(service, owned={ORE: 120}), STRUCTURES)
        # The ship uses the first 100 units, the GOO run the other 20.
        (ship_ore,) = _lines(result.jobs[SHIP], ORE)
        assert (ship_ore.quantity, ship_ore.owned_quantity) == (0, 100)
        assert ship_ore.cost == 0 and ship_ore.owned_value == 200.0
        (goo_ore,) = _lines(result.jobs[GOO], ORE)
        assert (goo_ore.quantity, goo_ore.owned_quantity) == (80, 20)
        (fuel_ore,) = _lines(result.jobs[FUEL], ORE)
        assert (fuel_ore.quantity, fuel_ore.owned_quantity) == (50, 0)

    def test_volume_covers_the_bought_quantity_only(self):
        service, _ = _service()
        result = service.calculate(_plan(service, owned={ORE: 120}), STRUCTURES)
        assert _lines(result.jobs[SHIP], ORE)[0].volume == 0
        assert _lines(result.jobs[GOO], ORE)[0].volume == pytest.approx(0.8)

    def test_a_built_input_is_built_only_for_what_stock_does_not_cover(self):
        service, _ = _service()
        result = service.calculate(_plan(service, owned={GOO: 30}), STRUCTURES)
        # 50 GOO needed, 30 owned: the job supplies 20.
        assert result.jobs[GOO].units_needed == 20
        assert result.jobs[PART_A].built_inputs[GOO] == pytest.approx(8)
        assert result.jobs[PART_B].built_inputs[GOO] == pytest.approx(12)
        (owned_a,) = _lines(result.jobs[PART_A], GOO)
        (owned_b,) = _lines(result.jobs[PART_B], GOO)
        assert owned_a.owned_quantity == pytest.approx(12)
        assert owned_b.owned_quantity == pytest.approx(18)
        # Owned stock of a built input is valued at its market price.
        assert (owned_a.quantity, owned_a.unit_price) == (0, 30.0)

    def test_an_input_covered_by_stock_is_not_built(self):
        service, cost = _service()
        result = service.calculate(_plan(service, owned={GOO: 500}), STRUCTURES)
        assert result.complete
        assert GOO not in result.jobs
        assert GOO not in result.jobs[PART_A].built_inputs
        assert _lines(result.jobs[PART_B], GOO)[0].owned_quantity == 30
        # FUEL is built for PART_B alone, and no GOO request is made.
        assert result.jobs[FUEL].units_needed == 15
        assert len(cost.requests) == 4

    def test_a_bought_input_uses_stock_first(self):
        service, _ = _service()
        plan = _plan(service, owned={GOO: 25}, GOO=JobChoice(build=False))
        result = service.calculate(plan, STRUCTURES)
        (goo_a,) = _lines(result.jobs[PART_A], GOO)
        (goo_b,) = _lines(result.jobs[PART_B], GOO)
        assert (goo_a.quantity, goo_a.owned_quantity) == (0, 20)
        assert (goo_b.quantity, goo_b.owned_quantity) == (25, 5)

    def test_stock_the_plan_does_not_use_is_ignored(self):
        service, _ = _service()
        plan = _plan(service, owned={777: 10, SHIP: 3})
        result = service.calculate(plan, STRUCTURES)
        baseline = service.calculate(_plan(service), STRUCTURES)
        assert summarize_costs(result, plan.tree) == summarize_costs(baseline, plan.tree)

    def test_counting_owned_stock_gives_the_cost_of_buying_everything(self):
        service, _ = _service()
        plan = _plan(service, owned={ORE: 120})
        owned = summarize_costs(service.calculate(plan, STRUCTURES), plan.tree)
        bought = summarize_costs(service.calculate(_plan(service), STRUCTURES), plan.tree)
        assert owned.owned_value == 240.0
        assert owned.materials == pytest.approx(bought.materials - 240.0)
        assert owned.build_cost == pytest.approx(bought.build_cost)

    def test_build_cost_stays_the_cost_of_the_final_units(self):
        service, _ = _service()
        plan = _plan(service, runs=3, owned={ORE: 120, GOO: 30, FUEL: 7})
        result = service.calculate(plan, STRUCTURES)
        for count_owned in (True, False):
            summary = summarize_costs(
                result, plan.tree, count_owned=count_owned, include_invention=False
            )
            ship_cost = unit_costs(result, plan.tree, count_owned)[SHIP]
            assert ship_cost * result.units == pytest.approx(summary.build_cost)
