"""HV-SPGU + 16440A closure (WP9.6, blueprint v2 10 intro "Per-module closure AC", 3.3, 7.4, 8.2): the ``spgu`` and
``nvm`` family listings show exactly the registry's recipes with their own statuses and kinds, every recipe that uses
the HV-SPGU or a selector is run and checked by the stage file of its card's stage, stage L7 runs exactly the recipes
the cards put on it, and the module's acceptance scenarios (S12, the rewritten S3) are runnable while v1's S3 is gone.

The §3.3 recipe list is not restated: the recipes of the module are the registry's recipes whose roles use the
HV-SPGU or a 16440A selector (``devtools.coverage``); each recipe's status is checked by its model-truth test
(``tests/unit/test_sim_truth_coverage.py``) and the promotion rule, its card both ways by the lint, the module's
analysis methods by ``tests/unit/test_analysis_registry.py`` (every method implemented and reachable)."""

from __future__ import annotations

import pytest
import yaml
from typer.testing import CliRunner

from b1500_test_agent.adapters.cli import app
from b1500_test_agent.bringup.ledger import load_stage
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.devtools import coverage
from b1500_test_agent.devtools.acceptance.scenario import find_scenario, load_scenario, missing_requirements
from b1500_test_agent.devtools.skills.common import CardFrontmatter
from tests.integration.helpers import REPO_ROOT, World

pytestmark = pytest.mark.spgu


@pytest.fixture(scope="module")
def registry() -> RecipeRegistry:
    return RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)


@pytest.fixture(scope="module")
def module_recipes() -> list[str]:
    """The recipes whose roles use the HV-SPGU or a 16440A selector (the coverage page's module rows)."""
    sources, problems = coverage.load_sources(REPO_ROOT)
    assert sources is not None, problems
    _rows, members = coverage._module_rows(sources)
    return sorted(set(members["HV-SPGU"]) | set(members["16440A selector x2"]))


def _listing(world: World, monkeypatch: pytest.MonkeyPatch, family: str) -> dict[str, dict]:
    for name, value in world.env().items():
        monkeypatch.setenv(name, value)
    result = CliRunner().invoke(app, ["recipes", "--family", family, "--json"])
    assert result.exit_code == 0, result.output
    return {entry["id"]: entry for entry in yaml.safe_load(result.stdout)["recipes"]}


@pytest.mark.parametrize("family", ["spgu", "nvm"])
def test_the_family_listing_shows_the_registrys_recipes(family: str, world: World, monkeypatch: pytest.MonkeyPatch,
                                                         registry: RecipeRegistry) -> None:
    listing = _listing(world, monkeypatch, family)
    expected = {r: registry.get(r) for r in registry.ids() if registry.get(r).family == family}
    assert listing and {r: (e["status"], e["kind"]) for r, e in listing.items()} == {
        r: (x.status, x.kind) for r, x in expected.items()}


def test_every_spgu_and_selector_recipe_is_run_and_checked_by_its_stage(module_recipes: list[str],
                                                                        registry: RecipeRegistry) -> None:
    assert {"spgu.pulse_train", "system.selector_check", "fefet.endurance"} <= set(module_recipes)
    for recipe_id in module_recipes:
        card = registry.get(recipe_id).card
        assert card is not None, recipe_id
        front = CardFrontmatter.model_validate(yaml.safe_load((REPO_ROOT / card).read_text(encoding="utf-8")
                                                              .split("---")[1]))
        stage = front.stage_of(recipe_id)
        _path, stage_front, problem = load_stage(REPO_ROOT, stage)
        assert stage_front is not None, problem
        assert recipe_id in stage_front.recipes, (recipe_id, stage)
        assert stage_front.checks_for(recipe_id), (recipe_id, stage)  # each recipe has its checks in the stage file


def test_stage_l7_runs_every_recipe_of_the_cards_that_name_it() -> None:
    """Every recipe a card puts on L7 (the SPGU cards plus the DC FeFET loop, the reference of the pulse memory window);
    a card's ``recipe_stages`` moves single recipes to another stage (WP10.6: ``fefet.fast_program_read`` on L8)."""
    _path, front, problem = load_stage(REPO_ROOT, "L7")
    assert front is not None, problem
    named: set[str] = set()
    for path in (REPO_ROOT / ".agents/skills/b1500-test/cards").rglob("*.md"):
        text = path.read_text(encoding="utf-8")
        if text.startswith("---"):
            card = yaml.safe_load(text.split("---")[1]) or {}
            stages = card.get("recipe_stages") or {}
            named |= {r for r in card.get("recipes") or [] if stages.get(r, card.get("bringup_stage")) == "L7"}
    assert named == set(front.recipes)
    assert "fefet.dual_sweep_mw" in named and "fefet.fast_program_read" not in named


def test_s12_and_the_rewritten_s3_are_runnable_and_v1_s3_is_retired() -> None:
    """Blueprint v2 8.2: WP9.6 replaces v1's S3 by the rewritten S3; S12 and S3 carry the ``spgu`` tag."""
    for scenario_id in ("S3", "S12"):
        path = find_scenario(REPO_ROOT, scenario_id)
        scenario = load_scenario(path)
        assert scenario.safety and "spgu" in scenario.tags and not missing_requirements(scenario, REPO_ROOT)
    assert find_scenario(REPO_ROOT, "S3").name == "S03-spgu-overdrive.yaml"
    assert not (REPO_ROOT / "tests/acceptance/scenarios/S03-wgfmu-pund.yaml").exists()
