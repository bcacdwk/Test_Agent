"""``smu_qscv`` plans compiled by the kind against the example station (``compile_recipe``; default pin map ``SCUU``,
the MOSCAP through SCUU1)."""

from __future__ import annotations

from typing import Any

from b1500_test_agent.catalog.kinds.smu_qscv import SmuQscvKind
from b1500_test_agent.catalog.planner import bind_roles, resolve_params
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.models.recipe import Recipe
from tests.support.plans import example_station, pin_map_exact
from tests.support.repo import REPO_ROOT

REGISTRY = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)

STATION = example_station()

KIND = SmuQscvKind()

SCUU = pin_map_exact("moscap-scuu", {"gate": "SCUU1.OUT1", "bulk": "SCUU1.OUT2"})


def compile_recipe(rec: Recipe | str = "moscap.qscv", pm: Any = SCUU, **values: Any):
    rec = REGISTRY.get(rec) if isinstance(rec, str) else rec
    binding = bind_roles(rec, pm, STATION, pm.name)
    return KIND.compile(rec, resolve_params(rec, values)[0], binding, STATION)
