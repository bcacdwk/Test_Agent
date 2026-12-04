"""``RecipeRegistry``: the committed tree is clean, every problem class is reported, the backends a recipe runs on
(``runnable``), the confirmations the committed recipes always need, and the listing."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from b1500_test_agent.catalog.kinds import default_kinds
from b1500_test_agent.catalog.registry import RecipeRegistry, UnknownRecipeError
from tests.support.repo import REPO_ROOT

RECIPES = REPO_ROOT / "recipes"

ALWAYS_CONFIRM = {
    "reliability.tddb_cvs": ["destructive"], "reliability.bti_sms": ["destructive"],
    "igzo.bias_stress": ["destructive"], "reliability.hci": ["destructive"], "reliability.silc": ["destructive"],
    "basic.breakdown_search": ["destructive"], "dielectric.bdv": ["destructive"], "wgfmu.fast_bti": ["destructive"],
    "cmu.phase_compensation": ["physical_setup"], "cmu.correction_open": ["physical_setup"],
    "cmu.correction_short": ["physical_setup"], "cmu.correction_load": ["physical_setup"],
    "spgu.program_smu_read": ["adhoc_recipe"],
    "system.self_test": ["system_self_test"], "system.self_cal": ["system_self_cal"],
    "system.wgfmu_self_test": ["system_self_test"], "system.wgfmu_self_cal": ["system_self_cal"],
}
"""The reasons these committed recipes always need a human confirmation (R-ALWAYS-01)."""


def minimal(recipe_id: str = "basic.thing", **changes: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": recipe_id, "version": 1, "title": "t", "family": "smu", "kind": "smu_staircase", "status": "draft",
        "card": None,
        "device_types": [], "roles": {"sweep": {"function": "sweep_v", "measure": ["I"],
                                                "settings": {"start": "$a", "stop": 1.0, "points": 11,
                                                             "icomp": 1e-3}}},
        "params": {"a": {"unit": "V", "default": 0.0, "range": [-1, 1]}}, "quality": {},
        "provenance": {"sources": ["test"]},
    }
    data.update(changes)
    return data


def tree(tmp_path: Path, files: dict[str, Any]) -> RecipeRegistry:
    root = tmp_path / "recipes"
    for rel, data in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return RecipeRegistry.load(root, repo_root=tmp_path)


def test_committed_tree_is_clean() -> None:
    registry = RecipeRegistry.load(RECIPES, repo_root=REPO_ROOT)
    assert registry.problems() == []
    assert {"mosfet.idvg", "mosfet.idvd", "generic.smu_staircase", "system.self_test", "system.self_cal"} \
        <= set(registry.ids())


def test_every_committed_recipe_runs_on_both_backends() -> None:
    """Every recipe's kind has a code path on the simulator and on hardware; the rest of a recipe's standing is
    checked where it is decided (promotion rule, model-truth coverage, skill lint, ``b1500 dev coverage``)."""
    registry = RecipeRegistry.load(RECIPES, repo_root=REPO_ROOT)
    assert [r for r in registry.ids() if not (registry.runnable(r, "sim") and registry.runnable(r, "visa"))] == []
    assert all(kind.implemented_on == {"sim", "visa"} for kind in default_kinds().values())


def test_the_confirmations_the_committed_recipes_always_need() -> None:
    registry = RecipeRegistry.load(RECIPES, repo_root=REPO_ROOT)
    assert {r: registry.get(r).always_confirm for r in ALWAYS_CONFIRM} == ALWAYS_CONFIRM


@pytest.mark.parametrize(("files", "expected"), [
    ({"basic/thing.yaml": "id: [unclosed"}, "not valid UTF-8 YAML"),
    ({"basic/thing.yaml": "- a list"}, "top level must be a mapping"),
    ({"basic/thing.yaml": minimal(sha256="0" * 64)}, "sha256 is computed at load"),
    ({"basic/thing.yaml": minimal(version=0)}, "version"),
    ({"basic/thing.yaml": minimal(kind="warp_drive")}, "unknown kind 'warp_drive'"),
    ({"basic/thing.yaml": minimal(card="cards/missing.md")}, "dangling card path"),
    ({"basic/thing.yaml": minimal(card="../outside.md")}, "repository-relative"),
    ({"basic/thing.yaml": minimal(analysis_defaults=[{"method": "magic"}])}, "unknown analysis method 'magic'"),
    ({"basic/thing.yaml": minimal(analysis_defaults=[{"method": "memory_window"}])}, "does not apply"),
    ({"basic/thing.yaml": minimal("generic.x", analysis_defaults=[
        {"method": "vth_linear_extrapolation", "options": {"bogus": 1}}])}, "no option(s) ['bogus']"),
    ({"basic/thing.yaml": minimal(params={})}, "reference undeclared parameters ['a']"),
    ({"basic/thing.yaml": minimal("basic.other")}, "does not match its file name (expected basic.thing)"),
    ({"basic/thing.yaml": minimal(), "basic/thing2.yaml": minimal()}, "duplicate recipe id basic.thing"),
    ({"basic/thing.yaml": minimal(status="not" + "_implemented")}, "status"),
    ({"basic/thing.yaml": minimal(preconditions=["a"])}, "preconditions"),
])
def test_problems_are_reported(tmp_path: Path, files: dict[str, Any], expected: str) -> None:
    problems = tree(tmp_path, files).problems()
    assert any(expected in p for p in problems), problems
    assert all(p.startswith("recipes/") for p in problems)


def test_a_bad_file_does_not_hide_the_good_ones(tmp_path: Path) -> None:
    registry = tree(tmp_path, {"basic/thing.yaml": minimal(), "basic/broken.yaml": minimal("basic.broken", kind=1)})
    assert registry.ids() == ["basic.thing"] and len(registry.problems()) == 1
    with pytest.raises(UnknownRecipeError, match="known: basic.thing"):
        registry.get("basic.broken")


class SimOnlyKind:
    """A registered kind with a simulator code path only (a kind under development; R-REC-01 blocks it on visa)."""

    kind_id = "sim_only"
    implemented_on = frozenset({"sim"})

    def compile(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover - never compiled here
        raise AssertionError("not compiled in these tests")

    def acquire(self, *args: Any) -> Any:  # pragma: no cover
        raise AssertionError("not run in these tests")

    def to_table(self, *args: Any) -> None:  # pragma: no cover
        return None


def test_existing_card_and_listing(tmp_path: Path) -> None:
    (tmp_path / "cards").mkdir()
    (tmp_path / "cards" / "c.md").write_text("card", encoding="utf-8")
    files = {
        "basic/thing.yaml": minimal(card="cards/c.md", device_types=["nmos"]),
        "basic/other.yaml": minimal("basic.other", device_types=["diode"]),
        "generic/any.yaml": minimal("generic.any"),
        "basic/later.yaml": minimal("basic.later", kind="sim_only"),
    }
    tree(tmp_path, files)
    registry = RecipeRegistry.load(tmp_path / "recipes", {**default_kinds(), "sim_only": SimOnlyKind()},
                                   repo_root=tmp_path)
    assert registry.problems() == []
    # recipes without device types (basic.later, generic.any) match every device type
    assert [s.id for s in registry.list(device_type="nmos")] == ["basic.later", "basic.thing", "generic.any"]
    listing = {s.id: s for s in registry.list()}
    assert listing["basic.thing"].card == "cards/c.md" and listing["basic.later"].status == "draft"
    assert registry.runnable("basic.later", "sim") and not registry.runnable("basic.later", "visa")
    assert registry.runnable("basic.thing", "visa")
    assert registry.source("basic.thing") == "recipes/basic/thing.yaml"
    unknown = tree(tmp_path / "other", {"basic/thing.yaml": minimal(kind="warp_drive")})
    assert not unknown.runnable("basic.thing", "sim") and unknown.problems()  # an unknown kind runs nowhere


def test_reload_if_changed(tmp_path: Path) -> None:
    root = tmp_path / "recipes"
    shutil.copytree(RECIPES, root)
    registry = RecipeRegistry.load(root, repo_root=REPO_ROOT)
    assert registry.reload_if_changed() is registry
    path = root / "mosfet" / "idvg.yaml"
    path.write_text(path.read_text(encoding="utf-8") + "# edit\n", encoding="utf-8")
    fresh = registry.reload_if_changed()
    assert fresh is not registry and fresh.get("mosfet.idvg").sha256 != registry.get("mosfet.idvg").sha256
