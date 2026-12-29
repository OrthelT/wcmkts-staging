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

# Stages in build order: a stage's inputs come from the stages before it.
STAGE_INTERMEDIATE_REACTIONS = "intermediate_reactions"
STAGE_OTHER_REACTIONS = "other_reactions"
STAGE_COMPOSITE_REACTIONS = "composite_reactions"
STAGE_FUEL_BLOCKS = "fuel_blocks"
STAGE_COMPONENTS = "components"
STAGE_OTHER_MANUFACTURING = "other_manufacturing"
STAGE_FINAL = "final"
STAGE_ORDER = (
    STAGE_INTERMEDIATE_REACTIONS,
    STAGE_OTHER_REACTIONS,
    STAGE_COMPOSITE_REACTIONS,
    STAGE_FUEL_BLOCKS,
    STAGE_COMPONENTS,
    STAGE_OTHER_MANUFACTURING,
    STAGE_FINAL,
)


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
class BuildPlan:
    """A complete request: the tree, the runs, and a choice for every node."""

    tree: BuildTree
    runs: int
    choices: Mapping[int, JobChoice]
    material_prices: str  # price source for raw materials and default buys


@dataclass(frozen=True)
class Estimate:
    """Pre-calculation estimate for one buildable input."""

    units_needed: int
    runs: Optional[int]  # None when the input is bought


@dataclass
class MaterialLine:
    """One bought input of a job. ``unit_price`` is None when unavailable."""

    type_id: int
    quantity: float
    unit_price: Optional[float]
    price_source: str
    volume: float = 0.0

    @property
    def cost(self) -> Optional[float]:
        return None if self.unit_price is None else self.quantity * self.unit_price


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
    # Own cost plus the cost of every built input, allocated by consumption.
    loaded_cost: Optional[float] = None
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
    def own_cost(self) -> Optional[float]:
        materials = self.materials_cost
        return None if materials is None else materials + self.job_cost + self.other_cost

    @property
    def unit_cost(self) -> Optional[float]:
        """Loaded cost per unit this plan consumes (leftovers are not credited)."""
        if self.loaded_cost is None or self.units_needed <= 0:
            return None
        return self.loaded_cost / self.units_needed


@dataclass
class BuildPlanResult:
    """Result of pricing a plan. ``jobs`` is keyed by product type_id."""

    root_id: int
    jobs: dict[int, JobResult] = field(default_factory=dict)
    errors: dict[int, str] = field(default_factory=dict)  # type_id -> message
    # The cost API's invention estimate for a T2 product. Not part of any total.
    invention_cost_per_unit: Optional[float] = None

    @property
    def unpriced(self) -> set[int]:
        """Bought materials that have no price at their source."""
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
    def total_cost(self) -> Optional[float]:
        """Cost of every job; None unless the result is complete."""
        if not self.complete:
            return None
        return sum(job.own_cost for job in self.jobs.values())

    @property
    def units(self) -> int:
        root = self.jobs.get(self.root_id)
        return root.units if root else 0

    @property
    def cost_per_unit(self) -> Optional[float]:
        total = self.total_cost
        return None if total is None or self.units <= 0 else total / self.units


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
                units = math.ceil(needed[node.type_id])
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


def allocate_loaded_costs(result: BuildPlanResult, tree: BuildTree) -> None:
    """Set ``loaded_cost`` on every job, deepest first.

    A job's loaded cost is its own cost plus each built input's loaded cost
    in proportion to the share of that input the job consumes. The root's
    loaded cost therefore equals the plan total. Jobs whose own cost or an
    input's loaded cost is unknown are left at None.
    """
    for level in reversed(tree.by_depth()):
        for node in level:
            job = result.jobs.get(node.type_id)
            if job is None:
                continue
            loaded = job.own_cost
            for input_id, quantity in job.built_inputs.items():
                input_job = result.jobs.get(input_id)
                if loaded is None or input_job is None or input_job.loaded_cost is None:
                    loaded = None
                    break
                loaded += input_job.loaded_cost * quantity / input_job.units_needed
            job.loaded_cost = loaded


def stage_for(activity: str, group_name: str, is_root: bool) -> str:
    """Classify a job into a display stage from its activity and SDE group."""
    if is_root:
        return STAGE_FINAL
    if activity == REACTION:
        if group_name == "Intermediate Materials":
            return STAGE_INTERMEDIATE_REACTIONS
        if group_name == "Composite":
            return STAGE_COMPOSITE_REACTIONS
        return STAGE_OTHER_REACTIONS
    if group_name == "Fuel Block":
        return STAGE_FUEL_BLOCKS
    if "Construction Components" in group_name:
        return STAGE_COMPONENTS
    return STAGE_OTHER_MANUFACTURING


def shopping_list(result: BuildPlanResult) -> list[MaterialLine]:
    """Every bought material, summed across jobs per (type, price source)."""
    lines: dict[tuple[int, str], MaterialLine] = {}
    for job in result.jobs.values():
        for line in job.bought:
            key = (line.type_id, line.price_source)
            if key in lines:
                lines[key].quantity += line.quantity
                lines[key].volume += line.volume
            else:
                lines[key] = MaterialLine(
                    line.type_id, line.quantity, line.unit_price, line.price_source, line.volume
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
