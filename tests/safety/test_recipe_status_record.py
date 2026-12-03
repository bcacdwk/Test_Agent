"""A recipe's ``hw_validated`` status counts on hardware only with its reviewed record (review-v3 T21, R9-2).

The repro of the review: a copy of ``recipes/`` in which ``mosfet.idvg`` says ``status: hw_validated`` and no record
exists. On the visa loop the plan lost its ``first_hw_run`` confirmation and ``run_plan`` ran it on "hardware" with no
human in the loop. Now the server honours ``hw_validated`` only with ``validation/hw/<recipe_id>.yaml`` that is
reviewed, passing, lists hardware runs and pins the recipe's current definition digest
(``RecipeRegistry.hw_record``, rule R-REC-01); otherwise the recipe is treated as ``sim_validated`` and a warning names
the record. Records here are synthetic and live in the test's temporary clone only, never in ``validation/hw/``.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from b1500_test_agent.catalog.registry import RecipeRegistry
from tests.support.visa_cases import case_of, correct, prepare
from tests.support.visa_world import REPO_ROOT, VisaWorld, make_visa_world

RECIPE = "mosfet.idvg"
RECORD = f"validation/hw/{RECIPE}.yaml"
CARDS = Path(".agents") / "skills" / "b1500-test" / "cards"


def promoted_clone(root: Path) -> Path:
    """``recipes/`` (and the cards it names) copied under ``root`` with ``mosfet.idvg`` edited to ``hw_validated``
    and nothing else changed; returns the recipe folder."""
    recipes = root / "recipes"
    shutil.copytree(REPO_ROOT / "recipes", recipes)
    shutil.copytree(REPO_ROOT / CARDS, root / CARDS)
    target = recipes / "mosfet" / "idvg.yaml"
    text = target.read_text(encoding="utf-8")
    edited, count = re.subn(r"(?m)^status: sim_validated$", "status: hw_validated", text)
    assert count == 1
    target.write_text(edited, encoding="utf-8")
    return recipes


def write_record(root: Path, digest: str, **changes: Any) -> Path:
    record: dict[str, Any] = {
        "stage": "L4", "recipe_id": RECIPE, "recipe_version": 1, "recipe_sha256": digest, "backend": "visa",
        "runs": ["H20261201T093012Z-1a2b"], "result": "pass", "operator": "test", "date": "2026-12-01",
        "reviewer": "test reviewer", "reviewed_on": "2026-12-02",
    }
    record.update(changes)
    path = root / RECORD
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(record, sort_keys=False), encoding="utf-8")
    return path


@pytest.fixture
def world(tmp_path: Path) -> Any:
    found = make_visa_world(tmp_path)
    yield found
    found.close()


def validate(world: VisaWorld, registry: RecipeRegistry) -> tuple[Any, Any]:
    recipe = registry.get(RECIPE)
    case = case_of(RECIPE).case
    prepare(world, recipe, case)
    bus = world.bus(case["scenario"])
    service = world.service(bus, registry=registry)
    correct(service, recipe, case)
    return service, service.validate_plan(recipe_id=RECIPE, **case["request"])


def status_warnings(validation: Any) -> list[str]:
    return [f.message for f in validation.findings if f.rule_id == "R-REC-01" and f.severity == "warn"]


def test_a_status_only_edit_keeps_the_hardware_confirmation(world: VisaWorld) -> None:
    """R9-2: before the fix this plan was tier ``ok`` and ``run_plan`` completed."""
    registry = RecipeRegistry.load(promoted_clone(world.root), repo_root=world.root)
    assert registry.problems() == [] and registry.get(RECIPE).status == "hw_validated"
    service, validation = validate(world, registry)
    assert validation.ok and validation.backend == "visa", validation.message
    assert validation.tier == "needs_confirmation" and "first_hw_run" in validation.confirm_reasons
    [warning] = status_warnings(validation)
    assert f"{RECORD} does not count (it does not exist)" in warning and "treated as sim_validated" in warning
    refused = service.run_plan(validation.plan_id)
    assert not refused.ok and refused.run_id is None and refused.error_code == "confirmation_required"
    assert not (world.data / "runs").exists() or not any((world.data / "runs").rglob("manifest.json"))


def test_a_reviewed_matching_record_promotes_the_recipe(world: VisaWorld) -> None:
    recipes = promoted_clone(world.root)
    digest = RecipeRegistry.load(recipes, repo_root=world.root).entry(RECIPE).definition_sha256
    write_record(world.root, digest)
    registry = RecipeRegistry.load(recipes, repo_root=world.root)
    assert registry.hw_record(RECIPE).valid
    service, validation = validate(world, registry)
    assert validation.tier == "ok" and "first_hw_run" not in validation.confirm_reasons, validation.message
    assert status_warnings(validation) == []
    ran = service.run_plan(validation.plan_id)
    assert ran.ok and ran.outcome == "completed", ran.message


@pytest.mark.parametrize(
    ("changes", "why"),
    [
        ({"reviewer": "", "reviewed_on": None}, "reviewer is empty"),
        ({"result": "fail"}, "result is fail"),
        ({"recipe_sha256": "0" * 64}, "it pins another recipe definition"),
        ({"runs": []}, "lists its hardware runs"),
        ({"recipe_id": "mosfet.idvd"}, "is named mosfet.idvd.yaml"),
    ],
    ids=["unreviewed", "failed", "stale", "no-runs", "other-recipe"],
)
def test_a_record_that_does_not_count_keeps_the_confirmation(world: VisaWorld, changes: dict[str, Any],
                                                             why: str) -> None:
    recipes = promoted_clone(world.root)
    digest = RecipeRegistry.load(recipes, repo_root=world.root).entry(RECIPE).definition_sha256
    write_record(world.root, digest, **changes)
    registry = RecipeRegistry.load(recipes, repo_root=world.root)
    _, validation = validate(world, registry)
    assert validation.tier == "needs_confirmation" and "first_hw_run" in validation.confirm_reasons
    [warning] = status_warnings(validation)
    assert RECORD in warning and why in warning, warning


def test_an_unreadable_record_keeps_the_confirmation(world: VisaWorld) -> None:
    recipes = promoted_clone(world.root)
    (world.root / RECORD).parent.mkdir(parents=True)
    (world.root / RECORD).write_bytes(b"\xff\xfe not yaml")
    _, validation = validate(world, RecipeRegistry.load(recipes, repo_root=world.root))
    assert "first_hw_run" in validation.confirm_reasons
    [warning] = status_warnings(validation)
    assert "not a validation record" in warning


def test_the_registry_reloads_when_a_record_appears_or_goes(tmp_path: Path) -> None:
    """A record added or removed after the server loaded the recipes takes effect at the next call (fingerprint)."""
    recipes = promoted_clone(tmp_path)
    registry = RecipeRegistry.load(recipes, repo_root=tmp_path)
    assert registry.reload_if_changed() is registry and not registry.hw_record(RECIPE).valid
    record = write_record(tmp_path, registry.entry(RECIPE).definition_sha256)
    reloaded = registry.reload_if_changed()
    assert reloaded is not registry and reloaded.hw_record(RECIPE).valid
    record.unlink()
    again = reloaded.reload_if_changed()
    assert again is not reloaded and again.hw_record(RECIPE).problem == "it does not exist"


def test_the_committed_recipes_promise_nothing_without_a_record() -> None:
    """Every committed ``hw_validated`` recipe has a counting record (none today: the rule holds vacuously until the
    first promotion, which ``b1500 dev recipe-check`` and this test then cover together)."""
    registry = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)
    for recipe_id in registry.ids():
        if registry.get(recipe_id).status == "hw_validated":
            assert registry.hw_record(recipe_id).valid, recipe_id
