"""Tests for the Build Calculator domain model (domain/build_plan.py)."""

import pytest

from domain.build_plan import (
    MANUFACTURING,
    REACTION,
    STAGE_COMPONENTS,
    STAGE_COMPOSITE_REACTIONS,
    STAGE_FINAL,
    STAGE_FUEL_BLOCKS,
    STAGE_INTERMEDIATE_REACTIONS,
    STAGE_OTHER_MANUFACTURING,
    STAGE_OTHER_REACTIONS,
    BuildPlan,
    BuildPlanResult,
    JobChoice,
    JobResult,
    MaterialLine,
    Recipe,
    allocate_loaded_costs,
    base_material_quantity,
    build_tree,
    critical_path_seconds,
    estimate_plan,
    runs_for,
    shopping_list,
    stage_for,
)

# Type IDs for a small tree:
#   SHIP <- 2 x PART_A, 3 x PART_B, 100 x ORE
#   PART_A <- 10 x GOO          PART_B <- 10 x GOO, 5 x FUEL
#   GOO (reaction, 200 per run) <- 100 x ORE, 5 x FUEL
#   FUEL (40 per run) <- 50 x ORE
SHIP, PART_A, PART_B, GOO, FUEL, ORE = 1, 2, 3, 4, 5, 9


def _recipe(product, materials, activity=MANUFACTURING, units=1):
    return Recipe(product, product + 1000, activity, units, tuple(materials))


RECIPES = {
    SHIP: _recipe(SHIP, [(PART_A, 2), (PART_B, 3), (ORE, 100)]),
    PART_A: _recipe(PART_A, [(GOO, 10)]),
    PART_B: _recipe(PART_B, [(GOO, 10), (FUEL, 5)]),
    GOO: _recipe(GOO, [(ORE, 100), (FUEL, 5)], REACTION, 200),
    FUEL: _recipe(FUEL, [(ORE, 50)], units=40),
}


def _plan(runs=1, **overrides):
    tree = build_tree(SHIP, RECIPES)
    choices = {t: JobChoice(build=True, structure_id=1) for t in tree.nodes}
    choices.update(overrides.pop("choices", {}))
    return BuildPlan(tree=tree, runs=runs, choices=choices, material_prices="SRC")


def _job(type_id, *, units=1, needed=1.0, job_cost=0.0, bought=(), built=None, time=None):
    return JobResult(
        type_id=type_id, activity=MANUFACTURING, structure_id=1, structure_name="S",
        runs=1, units=units, units_needed=needed, job_cost=job_cost, other_cost=0.0,
        time_seconds=time, bought=list(bought), built_inputs=dict(built or {}),
    )


class TestBuildTree:
    def test_unknown_root_returns_none(self):
        assert build_tree(ORE, RECIPES) is None

    def test_includes_every_buildable_type_and_no_raw_material(self):
        tree = build_tree(SHIP, RECIPES)
        assert set(tree.nodes) == {SHIP, PART_A, PART_B, GOO, FUEL}

    def test_depth_is_the_longest_path_from_the_root(self):
        tree = build_tree(SHIP, RECIPES)
        depths = {t: n.depth for t, n in tree.nodes.items()}
        # FUEL is 2 below the root through PART_B but 3 through GOO.
        assert depths == {SHIP: 0, PART_A: 1, PART_B: 1, GOO: 2, FUEL: 3}

    def test_by_depth_lists_the_root_first(self):
        levels = build_tree(SHIP, RECIPES).by_depth()
        assert [sorted(n.type_id for n in level) for level in levels] == [
            [SHIP], [PART_A, PART_B], [GOO], [FUEL]
        ]

    def test_cycle_raises(self):
        recipes = {1: _recipe(1, [(2, 1)]), 2: _recipe(2, [(1, 1)])}
        with pytest.raises(ValueError, match="cycle"):
            build_tree(1, recipes)


class TestQuantities:
    @pytest.mark.parametrize("needed,per_run,expected", [(150, 200, 1), (200, 200, 1),
                                                         (201, 200, 2), (0.5, 1, 1)])
    def test_runs_for_rounds_up(self, needed, per_run, expected):
        assert runs_for(needed, per_run) == expected

    def test_manufacturing_applies_me_and_rounds_up(self):
        assert base_material_quantity(437, 1, 2, MANUFACTURING) == 429  # 428.26

    def test_manufacturing_never_drops_below_one_per_run(self):
        assert base_material_quantity(1, 10, 10, MANUFACTURING) == 10

    def test_reactions_ignore_me(self):
        assert base_material_quantity(100, 3, 10, REACTION) == 300


class TestEstimatePlan:
    def test_demand_is_summed_across_parents_before_rounding_runs(self):
        estimates = estimate_plan(_plan(runs=1))
        # PART_A needs 2 x 10 and PART_B 3 x 10 GOO: 50 units, one 200-unit run.
        # Rounding each parent's demand separately would give two runs.
        assert estimates[GOO].units_needed == 50
        assert estimates[GOO].runs == 1
        # FUEL: 3 PART_B x 5 + 1 GOO run x 5 = 20 units, one 40-unit run.
        assert estimates[FUEL].units_needed == 20
        assert estimates[FUEL].runs == 1

    def test_a_bought_input_has_no_runs_and_hides_its_own_inputs(self):
        plan = _plan(choices={GOO: JobChoice(build=False)})
        estimates = estimate_plan(plan)
        assert estimates[GOO].runs is None
        assert estimates[GOO].units_needed == 50
        # FUEL is still needed by PART_B (15), but no longer by GOO.
        assert estimates[FUEL].units_needed == 15

    def test_an_input_only_a_bought_parent_needs_is_absent(self):
        plan = _plan(choices={PART_A: JobChoice(build=False), PART_B: JobChoice(build=False)})
        estimates = estimate_plan(plan)
        assert set(estimates) == {PART_A, PART_B}

    def test_root_me_reduces_input_demand(self):
        plan = _plan(runs=10, choices={SHIP: JobChoice(build=True, structure_id=1, me=10)})
        estimates = estimate_plan(plan)
        assert estimates[PART_A].units_needed == 18  # 2 x 10 x 0.9
        assert estimates[PART_B].units_needed == 27


class TestResultTotals:
    def _result(self):
        result = BuildPlanResult(root_id=SHIP)
        result.jobs[SHIP] = _job(
            SHIP, units=2, needed=2, job_cost=10.0,
            bought=[MaterialLine(ORE, 100, 1.0, "SRC")], built={PART_A: 4.0},
        )
        result.jobs[PART_A] = _job(
            PART_A, units=4, needed=4, job_cost=6.0,
            bought=[MaterialLine(ORE, 10, 1.0, "SRC")], built={GOO: 40.0},
        )
        result.jobs[GOO] = _job(
            GOO, units=200, needed=40, job_cost=4.0,
            bought=[MaterialLine(ORE, 100, 1.0, "SRC")],
        )
        return result

    def test_total_is_the_sum_of_own_costs(self):
        result = self._result()
        assert result.total_cost == 110 + 16 + 104
        assert result.cost_per_unit == 115

    def test_root_loaded_cost_equals_the_total(self):
        result = self._result()
        allocate_loaded_costs(result, build_tree(SHIP, RECIPES))
        assert result.jobs[SHIP].loaded_cost == pytest.approx(result.total_cost)

    def test_unit_cost_charges_whole_runs_to_the_units_consumed(self):
        result = self._result()
        allocate_loaded_costs(result, build_tree(SHIP, RECIPES))
        goo = result.jobs[GOO]
        assert goo.leftover == 160
        assert goo.unit_cost == pytest.approx(104 / 40)

    def test_loaded_cost_is_shared_by_consumption(self):
        result = self._result()
        result.jobs[SHIP].built_inputs[PART_B] = 6.0
        result.jobs[PART_B] = _job(PART_B, units=6, needed=6, built={GOO: 60.0})
        result.jobs[GOO].units_needed = 100
        allocate_loaded_costs(result, build_tree(SHIP, RECIPES))
        assert result.jobs[PART_A].loaded_cost == pytest.approx(16 + 104 * 0.4)
        assert result.jobs[PART_B].loaded_cost == pytest.approx(104 * 0.6)

    def test_an_unpriced_material_withholds_the_total(self):
        result = self._result()
        result.jobs[GOO].bought.append(MaterialLine(77, 5, None, "SRC"))
        allocate_loaded_costs(result, build_tree(SHIP, RECIPES))
        assert result.unpriced == {77}
        assert not result.complete
        assert result.total_cost is None
        assert result.cost_per_unit is None
        assert result.jobs[GOO].own_cost is None
        # Everything built from the unpriced job is unknown too.
        assert result.jobs[SHIP].loaded_cost is None

    def test_a_failed_job_withholds_the_total(self):
        result = self._result()
        result.errors[GOO] = "boom"
        assert not result.complete
        assert result.total_cost is None

    def test_a_missing_root_job_is_not_complete(self):
        result = BuildPlanResult(root_id=SHIP)
        assert not result.complete
        assert result.units == 0


class TestShoppingList:
    def test_sums_a_material_across_jobs_per_source(self):
        result = BuildPlanResult(root_id=SHIP)
        result.jobs[SHIP] = _job(SHIP, bought=[
            MaterialLine(ORE, 100, 2.0, "SRC", volume=1.0),
            MaterialLine(GOO, 5, 9.0, "OTHER"),
        ])
        result.jobs[PART_A] = _job(PART_A, bought=[MaterialLine(ORE, 50, 2.0, "SRC", volume=0.5)])
        lines = {(line.type_id, line.price_source): line for line in shopping_list(result)}
        assert lines[(ORE, "SRC")].quantity == 150
        assert lines[(ORE, "SRC")].volume == 1.5
        assert lines[(ORE, "SRC")].cost == 300
        assert lines[(GOO, "OTHER")].quantity == 5
        # The source lines are untouched.
        assert result.jobs[SHIP].bought[0].quantity == 100


class TestCriticalPath:
    def test_is_the_longest_chain_of_job_times(self):
        result = BuildPlanResult(root_id=SHIP)
        result.jobs[SHIP] = _job(SHIP, time=10.0, built={PART_A: 1, PART_B: 1})
        result.jobs[PART_A] = _job(PART_A, time=5.0, built={GOO: 1})
        result.jobs[PART_B] = _job(PART_B, time=30.0)
        result.jobs[GOO] = _job(GOO, time=20.0)
        assert critical_path_seconds(result, build_tree(SHIP, RECIPES)) == 40.0

    def test_is_none_when_a_job_on_the_path_has_no_time(self):
        result = BuildPlanResult(root_id=SHIP)
        result.jobs[SHIP] = _job(SHIP, time=10.0, built={PART_A: 1})
        result.jobs[PART_A] = _job(PART_A, time=None)
        assert critical_path_seconds(result, build_tree(SHIP, RECIPES)) is None


class TestStageFor:
    @pytest.mark.parametrize("activity,group,is_root,expected", [
        (MANUFACTURING, "Heavy Assault Cruiser", True, STAGE_FINAL),
        (REACTION, "Composite", True, STAGE_FINAL),
        (REACTION, "Intermediate Materials", False, STAGE_INTERMEDIATE_REACTIONS),
        (REACTION, "Composite", False, STAGE_COMPOSITE_REACTIONS),
        (REACTION, "Hybrid Polymers", False, STAGE_OTHER_REACTIONS),
        (MANUFACTURING, "Fuel Block", False, STAGE_FUEL_BLOCKS),
        (MANUFACTURING, "Construction Components", False, STAGE_COMPONENTS),
        (MANUFACTURING, "Capital Construction Components", False, STAGE_COMPONENTS),
        (MANUFACTURING, "Cruiser", False, STAGE_OTHER_MANUFACTURING),
    ])
    def test_classifies(self, activity, group, is_root, expected):
        assert stage_for(activity, group, is_root) == expected
