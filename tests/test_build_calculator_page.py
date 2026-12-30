"""Tests for the pure helpers in pages/build_calculator.py."""

from types import SimpleNamespace

import pandas as pd
import pytest

import pages.build_calculator as page
from domain.build_plan import (
    MANUFACTURING,
    REACTION,
    BuildPlan,
    BuildPlanResult,
    CostSummary,
    Decryptor,
    Invention,
    JobChoice,
    JobResult,
    MaterialLine,
    Recipe,
    build_tree,
    estimate_plan,
    unit_costs,
)

# SHIP <- 2 x PART, 4 x FUEL, 100 x ORE     PART <- 10 x GOO
# GOO (reaction, 200 per run) <- 100 x ORE, 5 x FUEL     FUEL (40 per run) <- 50 x ORE
SHIP, PART, GOO, FUEL, ORE = 1, 2, 4, 5, 9
JITA_SELL, JITA_BUY = "FUZZWORK_JITA_SELL_MIN", "FUZZWORK_JITA_BUY_MAX"
DETAILS = {
    SHIP: {"typeName": "Ship", "groupName": "Cruiser", "groupID": 26},
    PART: {"typeName": "Part", "groupName": "Construction Components", "groupID": 334},
    GOO: {"typeName": "Goo", "groupName": "Composite", "groupID": 429},
    FUEL: {"typeName": "Fuel", "groupName": "Fuel Block", "groupID": 1136},
}


def _tree():
    recipes = {
        SHIP: Recipe(SHIP, 1001, MANUFACTURING, 1, ((PART, 2), (FUEL, 4), (ORE, 100))),
        PART: Recipe(PART, 1002, MANUFACTURING, 1, ((GOO, 10),)),
        GOO: Recipe(GOO, 1004, REACTION, 200, ((ORE, 100), (FUEL, 5))),
        FUEL: Recipe(FUEL, 1005, MANUFACTURING, 40, ((ORE, 50),)),
    }
    return build_tree(SHIP, recipes)


def _frame(activity, preset="reactions"):
    structure = "Reactor" if activity == REACTION else "Forge"
    return page.pipeline_frame(_tree(), DETAILS, activity, preset, JITA_SELL, 10, 20, structure)


def _plan(manufacturing, reaction, runs=1, owned=None, invention=None):
    choices = {SHIP: JobChoice(build=True, structure_id=100)}
    choices.update(page.choices_from_frame(manufacturing, {"Forge": 100, "Annex": 101}))
    choices.update(page.choices_from_frame(reaction, {"Reactor": 200}))
    return BuildPlan(
        tree=_tree(), runs=runs, choices=choices, material_prices=JITA_SELL, owned=owned or {},
        invention=invention,
    )


class TestDefaultBuilds:
    @pytest.mark.parametrize(
        "preset, activity, group, expected",
        [
            ("none", MANUFACTURING, "Construction Components", False),
            ("components", MANUFACTURING, "Construction Components", True),
            ("components", MANUFACTURING, "Fuel Block", False),
            ("components", REACTION, "Composite", False),
            ("reactions", REACTION, "Composite", True),
            ("reactions", MANUFACTURING, "Fuel Block", False),
            ("all", MANUFACTURING, "Fuel Block", True),
        ],
    )
    def test_presets(self, preset, activity, group, expected):
        assert page.default_builds(preset, activity, group) is expected


class TestPipelineFrame:
    def test_lists_the_inputs_of_one_activity_without_the_root(self):
        assert _frame(MANUFACTURING).index.tolist() == [PART, FUEL]
        assert _frame(REACTION).index.tolist() == [GOO]

    def test_row_set_does_not_depend_on_the_preset(self):
        for preset in page.PRESETS:
            assert _frame(MANUFACTURING, preset).index.tolist() == [PART, FUEL]

    def test_default_source_follows_the_preset(self):
        frame = _frame(MANUFACTURING)
        assert frame.loc[PART, "source"] == page.SOURCE_BUILD
        assert frame.loc[FUEL, "source"] == JITA_SELL

    def test_component_efficiency_applies_to_manufacturing_only(self):
        assert _frame(MANUFACTURING).loc[PART, ["me", "te"]].tolist() == [10, 20]
        assert _frame(REACTION).loc[GOO, ["me", "te"]].tolist() == [0, 0]

    def test_an_activity_with_no_inputs_gives_an_empty_frame(self):
        tree = build_tree(FUEL, {FUEL: Recipe(FUEL, 1005, MANUFACTURING, 40, ((ORE, 50),))})
        frame = page.pipeline_frame(tree, DETAILS, REACTION, "all", JITA_SELL, 10, 20)
        assert frame.empty and "source" in frame.columns


class TestApplyEdits:
    def test_edits_are_applied_by_row_position(self):
        state = {"edited_rows": {1: {"source": page.SOURCE_BUILD, "me": 4}}}
        edited = page.apply_edits(_frame(MANUFACTURING), state)
        assert edited.loc[FUEL, ["source", "me"]].tolist() == [page.SOURCE_BUILD, 4]
        assert edited.loc[PART, "me"] == 10

    def test_no_editor_state_returns_the_base_values(self):
        base = _frame(MANUFACTURING)
        pd.testing.assert_frame_equal(page.apply_edits(base, None), base)

    def test_the_base_frame_is_not_modified(self):
        base = _frame(MANUFACTURING)
        page.apply_edits(base, {"edited_rows": {0: {"me": 0}}})
        assert base.loc[PART, "me"] == 10

    def test_a_read_only_column_is_ignored(self):
        edited = page.apply_edits(_frame(MANUFACTURING), {"edited_rows": {0: {"item": "x"}}})
        assert edited.loc[PART, "item"] == "Part"


class TestChoicesFromFrame:
    def test_a_built_row_uses_the_default_structure(self):
        choices = page.choices_from_frame(_frame(MANUFACTURING), {"Forge": 100})
        assert choices[PART] == JobChoice(build=True, structure_id=100, me=10, te=20)

    def test_a_bought_row_carries_its_price_source_and_no_structure(self):
        choices = page.choices_from_frame(_frame(MANUFACTURING), {"Forge": 100})
        assert choices[FUEL].build is False
        assert choices[FUEL].structure_id is None
        assert choices[FUEL].price_source == JITA_SELL

    def test_a_structure_override_replaces_the_default(self):
        frame = page.apply_edits(
            _frame(MANUFACTURING), {"edited_rows": {0: {"structure": "Annex"}}}
        )
        choices = page.choices_from_frame(frame, {"Forge": 100, "Annex": 101})
        assert choices[PART].structure_id == 101

    def test_an_unavailable_structure_does_not_fall_back_to_another(self):
        frame = page.apply_edits(
            _frame(MANUFACTURING), {"edited_rows": {0: {"structure": "Gone"}}}
        )
        choices = page.choices_from_frame(frame, {"Forge": 100})
        assert choices[PART].structure_id is None

    def test_a_blank_structure_gives_no_structure(self):
        frame = page.pipeline_frame(_tree(), DETAILS, MANUFACTURING, "all", JITA_SELL, 10, 20)
        choices = page.choices_from_frame(frame, {"Forge": 100})
        assert choices[PART].structure_id is None

    def test_an_emptied_number_cell_counts_as_zero(self):
        frame = page.apply_edits(
            _frame(MANUFACTURING), {"edited_rows": {0: {"me": None, "other": None}}}
        )
        choices = page.choices_from_frame(frame, {"Forge": 100})
        assert choices[PART].me == 0 and choices[PART].other_cost_per_unit == 0.0


class TestWithEstimates:
    def test_quantity_needed_for_built_and_bought_inputs(self):
        manufacturing = _frame(MANUFACTURING, "components")
        reaction = _frame(REACTION, "components")
        estimates = estimate_plan(_plan(manufacturing, reaction))
        shown = page.with_estimates(manufacturing, estimates)
        assert shown.loc[PART, "est_units"] == 2
        assert shown.loc[FUEL, "est_units"] == 4

    def test_an_input_below_a_bought_job_has_no_quantity(self):
        manufacturing = _frame(MANUFACTURING, "none")
        reaction = _frame(REACTION, "all")
        estimates = estimate_plan(_plan(manufacturing, reaction))
        shown = page.with_estimates(reaction, estimates)
        assert pd.isna(shown.loc[GOO, "est_units"])


class TestOwnedQuantities:
    def test_sums_a_type_pasted_twice_and_skips_unresolved_lines(self):
        items = [
            SimpleNamespace(type_id=ORE, quantity=100),
            SimpleNamespace(type_id=FUEL, quantity=4),
            SimpleNamespace(type_id=ORE, quantity=50),
            SimpleNamespace(type_id=None, quantity=9),
            SimpleNamespace(type_id=GOO, quantity=0),
        ]
        assert page.owned_quantities(items) == {ORE: 150, FUEL: 4}


class TestPlanSignature:
    def _signature(self, manufacturing, reaction, runs=1):
        plan = _plan(manufacturing, reaction, runs)
        return page.plan_signature(plan, estimate_plan(plan))

    def test_changes_with_runs_and_with_a_reached_choice(self):
        manufacturing, reaction = _frame(MANUFACTURING), _frame(REACTION)
        base = self._signature(manufacturing, reaction)
        assert self._signature(manufacturing, reaction, runs=2) != base
        edited = page.apply_edits(manufacturing, {"edited_rows": {0: {"me": 5}}})
        assert self._signature(edited, reaction) != base

    def test_ignores_an_edit_to_an_input_the_plan_does_not_reach(self):
        manufacturing, reaction = _frame(MANUFACTURING, "none"), _frame(REACTION, "none")
        base = self._signature(manufacturing, reaction)
        edited = page.apply_edits(reaction, {"edited_rows": {0: {"other": 5.0}}})
        assert self._signature(manufacturing, edited) == base

    def test_changes_with_owned_stock(self):
        manufacturing, reaction = _frame(MANUFACTURING), _frame(REACTION)
        plan = _plan(manufacturing, reaction, owned={ORE: 10})
        owned = page.plan_signature(plan, estimate_plan(plan))
        assert owned != self._signature(manufacturing, reaction)


    def test_changes_with_the_decryptor_and_the_invention_skill_level(self):
        manufacturing, reaction = _frame(MANUFACTURING), _frame(REACTION)

        def signature(invention):
            plan = _plan(manufacturing, reaction, invention=invention)
            return page.plan_signature(plan, estimate_plan(plan))

        base = signature(Invention(4))
        assert signature(Invention(4, decryptor_id=34201)) != base
        assert signature(Invention(5)) != base
        assert signature(Invention(4)) == base


class TestDecryptorLabel:
    def test_lists_the_modifiers_with_their_signs(self):
        decryptor = Decryptor(34203, "Augmentation Decryptor", 0.6, -2, 2, 9)
        assert page.decryptor_label(decryptor, "en") == (
            "Augmentation Decryptor (chance ×0.6, ME -2, TE +2, runs +9)"
        )

    def test_a_modifier_of_zero_is_shown(self):
        decryptor = Decryptor(34205, "Process Decryptor", 1.1, 3, 6, 0)
        assert page.decryptor_label(decryptor, "en").endswith("ME +3, TE +6, runs +0)")


class TestValidatePlan:
    def _invalid(self, plan, structures, reaction_ids=frozenset({200}), can_build=True):
        cost_service = SimpleNamespace(can_build=lambda structure, group_id: can_build)
        group_ids = {type_id: info["groupID"] for type_id, info in DETAILS.items()}
        return page.validate_plan(
            plan, estimate_plan(plan), structures, set(reaction_ids), group_ids, cost_service
        )

    def _structures(self, *ids):
        return {i: SimpleNamespace(structure_id=i) for i in ids}

    def test_a_valid_plan_has_no_invalid_jobs(self):
        plan = _plan(_frame(MANUFACTURING), _frame(REACTION))
        assert self._invalid(plan, self._structures(100, 200)) == []

    def test_a_missing_structure_is_invalid(self):
        plan = _plan(_frame(MANUFACTURING), _frame(REACTION))
        assert self._invalid(plan, self._structures(100)) == [GOO]

    def test_a_reaction_in_a_structure_that_is_not_a_refinery_is_invalid(self):
        plan = _plan(_frame(MANUFACTURING), _frame(REACTION))
        assert self._invalid(plan, self._structures(100, 200), reaction_ids=()) == [GOO]

    def test_a_structure_that_cannot_build_the_group_is_invalid(self):
        plan = _plan(_frame(MANUFACTURING), _frame(REACTION))
        invalid = self._invalid(plan, self._structures(100, 200), can_build=False)
        assert invalid == [SHIP, PART]

    def test_bought_and_unreached_jobs_are_not_validated(self):
        plan = _plan(_frame(MANUFACTURING, "none"), _frame(REACTION, "none"))
        assert self._invalid(plan, self._structures(100)) == []


def _job(type_id, activity, *, runs, units, needed, job_cost, bought=(), built=None,
         market=None):
    return JobResult(
        type_id=type_id,
        activity=activity,
        structure_id=1,
        structure_name="Forge",
        runs=runs,
        units=units,
        units_needed=needed,
        job_cost=job_cost,
        other_cost=0.0,
        time_seconds=60.0,
        bought=list(bought),
        built_inputs=dict(built or {}),
        market_unit_price=market,
    )


def _result():
    """SHIP 230 + PART 4 + GOO 206 = 440 spent; 180 of 200 GOO are left over."""
    return BuildPlanResult(
        root_id=SHIP,
        jobs={
            SHIP: _job(
                SHIP, MANUFACTURING, runs=1, units=1, needed=1, job_cost=10.0,
                built={PART: 2},
                bought=[
                    MaterialLine(ORE, 100, 2.0, JITA_SELL, 10.0),
                    MaterialLine(FUEL, 4, 5.0, JITA_BUY, 20.0),
                ],
            ),
            PART: _job(PART, MANUFACTURING, runs=2, units=2, needed=2, job_cost=4.0,
                       built={GOO: 20}, market=150.0),
            GOO: _job(
                GOO, REACTION, runs=1, units=200, needed=20, job_cost=6.0,
                bought=[MaterialLine(ORE, 100, 2.0, JITA_SELL, 10.0)],
            ),
        },
    )


def _jobs_frame(result):
    return page.jobs_frame(result, _tree(), DETAILS, unit_costs(result, _tree()))


class TestResultTables:
    def test_jobs_are_listed_deepest_first(self):
        jobs = _jobs_frame(_result())
        assert jobs["type_id"].tolist() == [GOO, PART, SHIP]
        assert jobs["stage"].tolist() == ["reactions", "components", "final"]

    def test_build_cost_is_compared_with_the_market_price(self):
        jobs = _jobs_frame(_result()).set_index("type_id")
        # PART: 4 ISK job cost plus 20 of 200 GOO (206 ISK a run), over 2 units.
        assert jobs.loc[PART, "unit_cost"] == pytest.approx((4 + 20.6) / 2)
        assert jobs.loc[PART, "vs_buy"] == pytest.approx(12.3 / 150 - 1)
        assert pd.isna(jobs.loc[GOO, "vs_buy"])

    def test_stage_subtotals_sum_to_what_was_spent(self):
        stages = page.stage_frame(_jobs_frame(_result()))
        assert stages["stage"].tolist() == ["reactions", "components", "final"]
        assert stages["own_cost"].tolist() == [206.0, 4.0, 230.0]
        assert stages["share"].sum() == pytest.approx(1.0)

    def test_a_stage_with_an_unpriced_material_has_no_subtotal(self):
        result = _result()
        result.jobs[GOO].bought[0] = MaterialLine(ORE, 100, None, JITA_SELL, 10.0)
        stages = page.stage_frame(_jobs_frame(result)).set_index("stage")
        assert pd.isna(stages.loc["reactions", "own_cost"])
        assert stages["share"].isna().all()

    def test_shopping_list_sums_a_material_and_sorts_by_cost(self):
        shopping = page.shopping_frame(_result(), {ORE: "Ore", FUEL: "Fuel"})
        assert shopping["type_name"].tolist() == ["Ore", "Fuel"]
        assert shopping["quantity"].tolist() == [200, 4]
        assert shopping["cost"].tolist() == [400.0, 20.0]

    def test_shopping_list_leaves_out_what_owned_stock_covers(self):
        result = _result()
        result.jobs[SHIP].bought = [
            MaterialLine(ORE, 70, 2.0, JITA_SELL, 7.0, owned_quantity=30),
            MaterialLine(FUEL, 0, 5.0, JITA_BUY, 0.0, owned_quantity=4),
        ]
        shopping = page.shopping_frame(result, {ORE: "Ore", FUEL: "Fuel"})
        assert shopping["type_name"].tolist() == ["Ore"]
        assert shopping["quantity"].tolist() == [170]

    def test_owned_materials_used_are_listed_with_their_value(self):
        result = _result()
        result.jobs[SHIP].bought = [
            MaterialLine(ORE, 70, 2.0, JITA_SELL, 7.0, owned_quantity=30),
            MaterialLine(FUEL, 0, 5.0, JITA_BUY, 0.0, owned_quantity=4),
        ]
        result.jobs[GOO].bought = [MaterialLine(ORE, 90, 2.0, JITA_SELL, 9.0, owned_quantity=10)]
        owned = page.owned_frame(result, {ORE: "Ore", FUEL: "Fuel"}).set_index("type_name")
        assert owned.index.tolist() == ["Ore", "Fuel"]
        assert owned.loc["Ore"].tolist() == [ORE, 40, 80.0]
        assert owned.loc["Fuel", "value"] == 20.0

    def test_no_owned_materials_gives_an_empty_frame(self):
        assert page.owned_frame(_result(), {}).empty

    def test_multibuy_has_one_line_per_item(self):
        shopping = pd.DataFrame(
            {"type_name": ["Ore", "Fuel", "Ore"], "quantity": [200, 4, 50]}
        )
        assert page.build_multibuy(shopping) == "Ore\t250\nFuel\t4"


def _summary(**overrides):
    values = dict(
        units=4, materials=800.0, job_fees=100.0, other=20.0, owned_value=60.0,
        owned_counted=True, invention=40.0, invention_counted=True, leftover_value=120.0,
    )
    return CostSummary(**(values | overrides))


class TestPnlFrame:
    LOCAL = page.Sale("Local", 500.0, sales_tax_pct=4.0, broker_fee_pct=1.0)
    JITA = page.Sale("Jita", None, sales_tax_pct=4.0, broker_fee_pct=2.0)

    def test_revenue_less_selling_costs(self):
        pnl = page.pnl_frame(_summary(), [self.LOCAL])["Local"]
        assert pnl["revenue"] == 2000.0
        assert (pnl["sales_tax"], pnl["broker_fee"]) == (-80.0, -20.0)
        assert pnl["net_revenue"] == pytest.approx(1900.0)

    def test_costs_are_negative_and_leftovers_are_credited(self):
        pnl = page.pnl_frame(_summary(), [self.LOCAL])["Local"]
        assert pnl[["materials", "owned", "job_fees", "other", "invention"]].tolist() == [
            -800.0, -60.0, -100.0, -20.0, -40.0
        ]
        assert pnl["outlay"] == -1020.0
        assert pnl["leftovers"] == 120.0
        assert pnl["build_cost"] == -900.0

    def test_profit_is_net_revenue_less_build_cost(self):
        pnl = page.pnl_frame(_summary(), [self.LOCAL])["Local"]
        assert pnl["profit"] == pytest.approx(1000.0)
        assert pnl["margin"] == pytest.approx(0.5)
        assert (pnl["unit_cost"], pnl["unit_profit"]) == (-225.0, pytest.approx(250.0))

    def test_the_lines_add_up(self):
        pnl = page.pnl_frame(_summary(), [self.LOCAL])["Local"]
        costs = pnl[["materials", "owned", "job_fees", "other", "invention"]].sum()
        assert costs == pytest.approx(pnl["outlay"])
        assert pnl["outlay"] + pnl["leftovers"] == pytest.approx(pnl["build_cost"])
        assert pnl["net_revenue"] + pnl["build_cost"] == pytest.approx(pnl["profit"])

    def test_uncounted_owned_materials_and_invention_are_zero_lines(self):
        summary = _summary(owned_counted=False, invention_counted=False)
        pnl = page.pnl_frame(summary, [self.LOCAL])["Local"]
        assert pnl["owned"] == 0 and pnl["invention"] == 0
        assert pnl["outlay"] == -920.0

    def test_no_invention_line_without_an_estimate(self):
        pnl = page.pnl_frame(_summary(invention=None), [self.LOCAL])
        assert "invention" not in pnl.index
        assert "owned" in pnl.index and "leftovers" in pnl.index

    def test_a_market_without_a_price_has_costs_but_no_profit(self):
        pnl = page.pnl_frame(_summary(), [self.LOCAL, self.JITA])
        assert pnl.columns.tolist() == ["Local", "Jita"]
        assert pnl.loc[["revenue", "net_revenue", "profit", "margin"], "Jita"].isna().all()
        assert pnl.loc["build_cost", "Jita"] == -900.0


class TestSale:
    def test_net_unit_price_deducts_sales_tax_and_broker_fee(self):
        sale = page.Sale("Local", 200.0, sales_tax_pct=4.0, broker_fee_pct=1.0)
        assert sale.tax_pct == 5.0
        assert sale.net_unit_price == pytest.approx(190.0)

    def test_no_price_gives_no_net_price(self):
        assert page.Sale("Local", None, 4.0, 1.0).net_unit_price is None


class TestFormatIsk:
    @pytest.mark.parametrize(
        "value, expected",
        [(1234567.4, "1,234,567"), (-1234.5, "(1,234)"), (0, "0"), (None, "–"),
         (float("nan"), "–")],
    )
    def test_format_isk(self, value, expected):
        assert page.format_isk(value) == expected


class TestProfitAndDuration:
    def test_net_profit_deducts_selling_costs_from_the_sell_price(self):
        profit, margin = page.net_profit(200.0, 150.0, 5.0)
        assert profit == pytest.approx(40.0)
        assert margin == pytest.approx(0.2)

    @pytest.mark.parametrize(
        "seconds, expected",
        [
            (59, "0m"),
            (42 * 60, "42m"),
            (5 * 3600 + 12 * 60, "5h 12m"),
            (3 * 86400 + 4 * 3600, "3d 4h"),
        ],
    )
    def test_format_duration(self, seconds, expected):
        assert page.format_duration(seconds) == expected
