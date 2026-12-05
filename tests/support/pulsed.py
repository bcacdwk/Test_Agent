"""``smu_pulsed`` plans compiled by the kind against the example station (``compile_recipe``; default pin map
``MOSFET``, gate SMU4 and drain SMU3)."""

from __future__ import annotations

from typing import Any

from b1500_test_agent.catalog.kinds.smu_pulsed import SmuPulsedKind
from b1500_test_agent.catalog.planner import bind_roles, resolve_params
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.models.recipe import Recipe
from tests.support.plans import example_station, pin_map
from tests.support.repo import REPO_ROOT

REGISTRY = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)

STATION = example_station()

KIND = SmuPulsedKind()

MOSFET = pin_map(gate=4, drain=3)


def compile_recipe(rec: Recipe | str, pm: Any = MOSFET, **values: Any):
    rec = REGISTRY.get(rec) if isinstance(rec, str) else rec
    binding = bind_roles(rec, pm, STATION, pm.name)
    return KIND.compile(rec, resolve_params(rec, values)[0], binding, STATION)
