"""SMU module closure (WP7.7, blueprint v2 10 intro "Per-module closure AC", 3.1, 7.4): the ``smu`` family listing
shows exactly the registry's SMU recipes with their own statuses, ``mosfet.idvg`` among them.

The other closure facts are checked where their data lives, for every recipe: the status of each validated recipe by
its model-truth test (``tests/unit/test_sim_truth_coverage.py``) and the promotion rule
(``tests/unit/test_recipe_check_promotion.py``), both code paths of every kind
(``tests/unit/test_catalog_registry.py``), each carded recipe on the stage that runs it
(``tests/skills/test_bringup_stages.py``, lint ``card_stage``, coverage), every analysis method implemented and
reachable (``tests/unit/test_analysis_registry.py``), the retired ``hspice.compare`` (``test_committed_tree_is_clean``).
"""

from __future__ import annotations

import pytest
import yaml
from typer.testing import CliRunner

from b1500_test_agent.adapters.cli import app
from b1500_test_agent.catalog.registry import RecipeRegistry
from tests.integration.helpers import REPO_ROOT, World

pytestmark = pytest.mark.smu


def test_recipes_family_smu_lists_the_registrys_smu_recipes(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in world.env().items():
        monkeypatch.setenv(name, value)
    result = CliRunner().invoke(app, ["recipes", "--family", "smu", "--json"])
    assert result.exit_code == 0, result.output
    listing = yaml.safe_load(result.stdout)
    statuses = {entry["id"]: entry["status"] for entry in listing["recipes"]}
    registry = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)
    assert statuses == {r: registry.get(r).status for r in registry.ids() if registry.get(r).family == "smu"}
    assert "mosfet.idvg" in statuses
