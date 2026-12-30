"""
Build Plan Domain Models

Models and pure functions for the Build Calculator: an item's production
tree, the user's build-or-buy choice per input, and the priced result.
Stdlib only.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Mapping, Optional

MANUFACTURING = "manufacturing"
REACTION = "reaction"

# Stages in build order. Each one runs in its own default structure: reactions
# in the reaction structure, every manufactured input in the component
# structure, and the product itself in the final structure.
STAGE_REACTIONS = "reactions"
STAGE_COMPONENTS = "components"
STAGE_FINAL = "final"
STAGE_ORDER = (STAGE_REACTIONS, STAGE_COMPONENTS, STAGE_FINAL)


@dataclass(frozen=True)
class Recipe:
    """One blueprint or reaction formula: what a run consumes and produces."""

    product_id: int
    blueprint_id: int
    activity: str
    units_per_run: int
    materials: tuple[tuple[int, int], ...]  # (type_id, quantity per run)


@dataclass(frozen=True)
class TreeNode:
    type_id: int
    recipe: Recipe
    depth: int  # longest path from the root, so every parent has a lower depth


@dataclass(frozen=True)
class BuildTree:
    """Every type that could be built on the way to ``root_id``, root included."""

    root_id: int
    nodes: Mapping[int, TreeNode]

    def by_depth(self) -> list[list[TreeNode]]:
        """Nodes grouped by depth, root first."""
        levels: dict[int, list[TreeNode]] = {}
        for node in self.nodes.values():
            levels.setdefault(node.depth, []).append(node)
        return [levels[d] for d in sorted(levels)]


@dataclass(frozen=True)
class JobChoice:
    """The user's decision for one buildable type.

    ``structure_id`` applies when ``build`` is True; ``price_source`` when it
    is False (None means the plan's default source).
    """

    build: bool
    structure_id: Optional[int] = None
    me: int = 0
    te: int = 0
    price_source: Optional[str] = None
    other_cost_per_unit: float = 0.0


@dataclass(frozen=True)
class Decryptor:
    """A decryptor and what it changes on the invented blueprint copy."""

    type_id: int
    name: str
    probability_multiplier: float
    me_modifier: int
    te_modifier: int
    run_modifier: int


@dataclass(frozen=True)
class Invention:
    """How the final product's blueprint copy is invented.

    Sent with the final job's cost request; it changes the invention
    estimate, not the manufacturing job.
    """

    skill_level: int  # every invention skill is assumed to be at this level
    decryptor_id: Optional[int] = None


@dataclass(frozen=True)
class InventedBlueprint:
    """The blueprint copy one successful invention yields."""

    me: int
    te: int
    runs: int


@dataclass(frozen=True)
class BuildPlan:
    """A complete request: the tree, the runs, and a choice for every node."""

    tree: BuildTree
    runs: int
    choices: Mapping[int, JobChoice]
    material_prices: str  # price source for raw materials and default buys
    # Units the user already holds, by type_id. They are used before anything
    # is bought or built.
    owned: Mapping[int, float] = field(default_factory=dict)
    # None prices invention with the cost API's defaults (all skills 5, no decryptor).
    invention: Optional[Invention] = None


@dataclass(frozen=True)
class Estimate:
    """Pre-calculation estimate for one buildable input."""

    units_needed: int  # after owned stock is deducted
    runs: Optional[int]  # None when the input is bought or owned stock covers it


@dataclass
class MaterialLine:
    """One input of a job that is not built for it.

    ``quantity`` is bought and ``owned_quantity`` comes from the user's own
    stock. ``unit_price`` is None when unavailable.
    """

    type_id: int
    quantity: float
    unit_price: Optional[float]
    price_source: str
    volume: float = 0.0  # of the bought quantity
    owned_quantity: float = 0.0

    @property
    def cost(self) -> Optional[float]:
        return None if self.unit_price is None else self.quantity * self.unit_price

    @property
    def owned_value(self) -> Optional[float]:
        """What the owned quantity would cost to buy."""
        return None if self.unit_price is None else self.owned_quantity * self.unit_price


@dataclass
class JobResult:
    """One priced job."""

    type_id: int
    activity: str
    structure_id: int
    structure_name: str
    runs: int
    units: int
    units_needed: float
    job_cost: float
    other_cost: float
    time_seconds: Optional[float]
    bought: list[MaterialLine] = field(default_factory=list)
    built_inputs: dict[int, float] = field(default_factory=dict)  # type_id -> quantity
    # Price of this product at the plan's default source, when a parent job
    # reported one. Lets the page compare building with buying.
    market_unit_price: Optional[float] = None

    @property
    def leftover(self) -> float:
        return self.units - self.units_needed

    @property
    def materials_cost(self) -> Optional[float]:
        """Cost of bought inputs; None when any of them has no price."""
        costs = [line.cost for line in self.bought]
        return None if any(c is None for c in costs) else sum(costs)

    @property
    def owned_value(self) -> Optional[float]:
        """Value of the owned stock this job uses; None when any of it has no price."""
        values = [line.owned_value for line in self.bought]
        return None if any(v is None for v in values) else sum(values)

    @property
    def own_cost(self) -> Optional[float]:
        """What this job costs to run: bought materials, job fees and other costs."""
        materials = self.materials_cost
        return None if materials is None else materials + self.job_cost + self.other_cost


@dataclass
class BuildPlanResult:
    """Result of pricing a plan. ``jobs`` is keyed by product type_id."""

    root_id: int
    jobs: dict[int, JobResult] = field(default_factory=dict)
    errors: dict[int, str] = field(default_factory=dict)  # type_id -> message
    # The cost API's invention estimate for a T2 product. summarize_costs()
    # adds it when asked to.
    invention_cost_per_unit: Optional[float] = None

    @property
    def unpriced(self) -> set[int]:
        """Bought or owned materials that have no price at their source."""
        return {
            line.type_id
            for job in self.jobs.values()
            for line in job.bought
            if line.unit_price is None
        }

    @property
    def complete(self) -> bool:
        """True when every job was priced and every bought input has a price."""
        return self.root_id in self.jobs and not self.errors and not self.unpriced

    @property
    def units(self) -> int:
        root = self.jobs.get(self.root_id)
        return root.units if root else 0


@dataclass(frozen=True)
class CostSummary:
    """What a priced plan costs, line by line. All amounts are ISK totals."""

    units: int  # of the final product
    materials: float  # bought
    job_fees: float
    other: float
    # Owned stock the plan uses, at the price it would cost to buy.
    owned_value: float
    owned_counted: bool
    invention: Optional[float]  # None when the cost API returned no estimate
    invention_counted: bool
    # Share of the costs above that sits in units no job consumed.
    leftover_value: float

    @property
    def outlay(self) -> float:
        """Every counted cost, before leftovers are credited."""
        total = self.materials + self.job_fees + self.other
        if self.owned_counted:
            total += self.owned_value
        if self.invention_counted and self.invention is not None:
            total += self.invention
        return total

    @property
    def build_cost(self) -> float:
        """Cost of the final units alone: the outlay less the leftovers."""
        return self.outlay - self.leftover_value

    @property
    def cost_per_unit(self) -> Optional[float]:
        return self.build_cost / self.units if self.units > 0 else None


def build_tree(root_id: int, recipes: Mapping[int, Recipe]) -> Optional[BuildTree]:
    """Resolve the production tree below ``root_id``.

    Returns None when ``root_id`` has no recipe. Raises ValueError on a
    recipe cycle.
    """
    if root_id not in recipes:
        return None

    order: list[int] = []  # children before parents
    state: dict[int, int] = {}  # 1 = on the stack, 2 = done
    stack: list[tuple[int, int]] = [(root_id, 0)]
    while stack:
        type_id, next_index = stack.pop()
        materials = recipes[type_id].materials
        if next_index == 0:
            state[type_id] = 1
        for index in range(next_index, len(materials)):
            child = materials[index][0]
            if child not in recipes or state.get(child) == 2:
                continue
            if state.get(child) == 1:
                raise ValueError(f"Recipe cycle through type {child}")
            stack.append((type_id, index + 1))
            stack.append((child, 0))
            break
        else:
            state[type_id] = 2
            order.append(type_id)

    depth = {root_id: 0}
    for type_id in reversed(order):  # parents before children
        for child, _ in recipes[type_id].materials:
            if child in recipes:
                depth[child] = max(depth.get(child, 0), depth[type_id] + 1)

    nodes = {t: TreeNode(type_id=t, recipe=recipes[t], depth=depth[t]) for t in order}
    return BuildTree(root_id=root_id, nodes=nodes)


def runs_for(units_needed: float, units_per_run: int) -> int:
    """Whole runs needed to produce at least ``units_needed``."""
    return max(1, math.ceil(units_needed / units_per_run))


def base_material_quantity(base_quantity: int, runs: int, me: int, activity: str) -> int:
    """Material quantity for a job before structure and rig bonuses.

    Manufacturing applies blueprint ME and never drops below one unit per
    run; reactions have no ME.
    """
    if activity != MANUFACTURING:
        return base_quantity * runs
    return max(runs, math.ceil(round(base_quantity * runs * (1 - me / 100), 2)))


def estimate_plan(plan: BuildPlan) -> dict[int, Estimate]:
    """Estimate units needed and runs for every input the plan reaches.

    Uses blueprint ME only, so real quantities are slightly lower once a
    structure's bonuses apply. An input absent from the result is not needed.
    Owned stock of an input is deducted from what it needs.
    """
    tree = plan.tree
    needed: dict[int, float] = {}
    estimates: dict[int, Estimate] = {}
    for level in tree.by_depth():
        for node in level:
            is_root = node.type_id == tree.root_id
            if not is_root and node.type_id not in needed:
                continue
            choice = plan.choices.get(node.type_id)
            builds = is_root or (choice is not None and choice.build)
            if is_root:
                runs = plan.runs
            else:
                owned = plan.owned.get(node.type_id, 0)
                units = max(0, math.ceil(needed[node.type_id] - owned))
                builds = builds and units > 0
                runs = runs_for(units, node.recipe.units_per_run) if builds else None
                estimates[node.type_id] = Estimate(units_needed=units, runs=runs)
            if not builds:
                continue
            me = choice.me if choice is not None else 0
            for material_id, base_quantity in node.recipe.materials:
                if material_id in tree.nodes:
                    needed[material_id] = needed.get(material_id, 0) + base_material_quantity(
                        base_quantity, runs, me, node.recipe.activity
                    )
    return estimates


def unit_costs(
    result: BuildPlanResult, tree: BuildTree, count_owned: bool = True
) -> dict[int, Optional[float]]:
    """Cost of one unit produced by each job, by product type_id.

    A job's cost is its own cost plus what its built inputs cost, spread
    over every unit it produces. A unit nothing consumes therefore carries
    its share, which is what summarize_costs() credits as leftovers.
    ``count_owned`` adds owned stock at its buy price. None for a job whose
    cost, or the cost of one of its inputs, is unknown.
    """
    costs: dict[int, Optional[float]] = {}
    for level in reversed(tree.by_depth()):
        for node in level:
            job = result.jobs.get(node.type_id)
            if job is None:
                continue
            total = job.own_cost
            if count_owned and total is not None:
                owned = job.owned_value
                total = None if owned is None else total + owned
            for input_id, quantity in job.built_inputs.items():
                unit = costs.get(input_id)
                if total is None or unit is None:
                    total = None
                    break
                total += unit * quantity
            costs[node.type_id] = None if total is None or job.units <= 0 else total / job.units
    return costs


def summarize_costs(
    result: BuildPlanResult,
    tree: BuildTree,
    count_owned: bool = True,
    include_invention: bool = True,
) -> Optional[CostSummary]:
    """Cost lines for a priced plan; None unless the result is complete.

    Whole runs are paid for, so a job can produce more than the plan uses.
    Each leftover unit is credited at that job's unit cost, which leaves the
    build cost as the cost of the final units alone.
    """
    if not result.complete:
        return None
    jobs = result.jobs.values()
    costs = unit_costs(result, tree, count_owned)
    invention = result.invention_cost_per_unit
    return CostSummary(
        units=result.units,
        materials=sum(job.materials_cost for job in jobs),
        job_fees=sum(job.job_cost for job in jobs),
        other=sum(job.other_cost for job in jobs),
        owned_value=sum(job.owned_value for job in jobs),
        owned_counted=count_owned,
        invention=None if invention is None else invention * result.units,
        invention_counted=include_invention,
        leftover_value=sum(job.leftover * costs[job.type_id] for job in jobs),
    )


def stage_for(activity: str, is_root: bool) -> str:
    """The stage a job belongs to, which is also the default structure it runs in."""
    if is_root:
        return STAGE_FINAL
    return STAGE_REACTIONS if activity == REACTION else STAGE_COMPONENTS


def material_totals(result: BuildPlanResult) -> list[MaterialLine]:
    """Every bought or owned material, summed across jobs per (type, price source)."""
    lines: dict[tuple[int, str], MaterialLine] = {}
    for job in result.jobs.values():
        for line in job.bought:
            key = (line.type_id, line.price_source)
            if key in lines:
                lines[key].quantity += line.quantity
                lines[key].volume += line.volume
                lines[key].owned_quantity += line.owned_quantity
            else:
                lines[key] = MaterialLine(
                    line.type_id, line.quantity, line.unit_price, line.price_source,
                    line.volume, line.owned_quantity,
                )
    return list(lines.values())


def critical_path_seconds(result: BuildPlanResult, tree: BuildTree) -> Optional[float]:
    """Time for the longest chain of jobs ending at the root, with unlimited slots.

    None when the root or any job on the way has no known duration.
    """
    finish: dict[int, Optional[float]] = {}
    for level in reversed(tree.by_depth()):
        for node in level:
            job = result.jobs.get(node.type_id)
            if job is None:
                continue
            inputs = [finish.get(i) for i in job.built_inputs]
            if job.time_seconds is None or any(t is None for t in inputs):
                finish[node.type_id] = None
            else:
                finish[node.type_id] = job.time_seconds + max(inputs, default=0.0)
    return finish.get(tree.root_id)
