"""``RecipeRegistry`` (blueprint 2.6): the committed tree is clean; every problem class is reported; the backends a
recipe runs on (``runnable``), kinds and confirmations, and listing."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from b1500_test_agent.catalog.kinds import default_kinds
from b1500_test_agent.catalog.registry import RecipeRegistry, UnknownRecipeError
from tests.support.repo import REPO_ROOT, VALIDATED

RECIPES = REPO_ROOT / "recipes"
CORRECTION_RECIPES = ("cmu.phase_compensation", "cmu.correction_open", "cmu.correction_short", "cmu.correction_load")
RETIRED_IDS = ("cmu.correction", "hspice.compare")
"""The two v1 reserved ids blueprint v2 3 retires (WP8.2: the four cmu.* correction recipes; WP7.7: compact models are
the analysis methods compact_model_fit, model_compare and export_spice_netlist). Every other v1 reserved id is a
recipe now (WP7.6 bti_sms, hci; WP8.3 moscap.cv, mosfet.cgd_cv; WP9.4 fefet.pulse_write_read, spgu.program_smu_read;
WP10.4 wgfmu.pulsed_iv; WP8.5 moscap.qscv; WP10.7 wgfmu.fast_bti; WP10.6 fecap.pund), and WP11.2 deleted the reserved
folder, the status and the declared-only kind."""
V1_RESERVED_IDS = ("reliability.bti_sms", "reliability.hci", "reliability.tddb_cvs", "moscap.cv", "mosfet.cgd_cv",
                   "fefet.pulse_write_read", "spgu.program_smu_read", "wgfmu.pulsed_iv", "moscap.qscv",
                   "wgfmu.fast_bti", "fecap.pund")
"""The v1 reserved ids blueprint v2 3 marks ``*`` (implemented under that id)."""
WGFMU_RECIPES = ("wgfmu.pulsed_iv", "wgfmu.fast_iv", "wgfmu.pulse_train", "wgfmu.custom_waveform", "wgfmu.dc_spot",
                 "wgfmu.rtn", "wgfmu.lfn")
"""Kind wgfmu_waveform (WP10.4; tests/integration/test_recipes_wgfmu.py; WP10.5 rtn, lfn:
tests/integration/test_recipes_noise.py)."""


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
    assert not (RECIPES / "reserved").exists() and not set(RETIRED_IDS) & set(registry.ids())
    assert set(V1_RESERVED_IDS) <= set(registry.ids())
    assert {registry.get(r).status for r in V1_RESERVED_IDS} <= VALIDATED


def test_every_committed_recipe_runs_on_both_backends() -> None:
    """Every recipe's kind has a code path on the simulator and on hardware (``runnable``). The rest of a recipe's
    standing is checked where it is decided: its status by the promotion rule (``hw_validated`` iff a reviewed record,
    ``tests/unit/test_recipe_check_promotion.py``), the model-truth test of every validated recipe by
    ``tests/unit/test_sim_truth_coverage.py``, its card (each way) by the skill lint (``card_recipe``,
    ``recipe_card``) and the coverage gaps (``b1500 dev coverage``)."""
    registry = RecipeRegistry.load(RECIPES, repo_root=REPO_ROOT)
    assert [r for r in registry.ids() if not (registry.runnable(r, "sim") and registry.runnable(r, "visa"))] == []


def test_kinds_families_and_confirmations_of_the_committed_recipes() -> None:
    """The kind (code path) and family of the recipes each kind was built for, and the reasons that always need a
    human confirmation (R-ALWAYS-01: destructive, physical setup, self-test/cal, ad-hoc)."""
    registry = RecipeRegistry.load(RECIPES, repo_root=REPO_ROOT)
    assert registry.get("reliability.tddb_cvs").always_confirm == ["destructive"]
    # WP7.1: kind smu_spot (tests/integration/test_recipes_spot.py)
    for recipe_id in ("system.zero_check", "generic.smu_spot", "resistor.kelvin_4w"):
        assert registry.get(recipe_id).kind == "smu_spot"
    assert registry.get("mosfet.idvd").kind == "smu_stepped"
    # WP8.2: kind cmu_correction (tests/integration/test_recipes_cmu_correction.py); always physical_setup
    for recipe_id in CORRECTION_RECIPES:
        assert registry.get(recipe_id).kind == "cmu_correction"
        assert registry.get(recipe_id).always_confirm == ["physical_setup"]
    # WP8.3: kind cmu_measure (tests/integration/test_recipes_cv.py)
    for recipe_id in ("cmu.spot", "moscap.cv", "mosfet.cgc_cv", "mosfet.cgd_cv"):
        assert registry.get(recipe_id).kind == "cmu_measure" and registry.get(recipe_id).family == "cmu"
    # WP8.4: the C-V variants of kind cmu_measure (tests/integration/test_recipes_cv_variants.py)
    for recipe_id in ("moscap.cv_ac_level", "moscap.pulsed_cv", "moscap.cf", "moscap.ct", "fecap.cv_butterfly"):
        assert registry.get(recipe_id).kind == "cmu_measure"
    assert registry.get("fecap.cv_butterfly").family == "nvm"
    # WP8.5: QSCV (kind smu_qscv) and the multi-frequency C-V (tests/integration/test_recipes_qscv.py)
    assert (registry.get("moscap.qscv").kind, registry.get("moscap.cv_multi_freq").kind) == ("smu_qscv", "cmu_measure")
    # WP9.2: kind spgu_pulse, mode route_only (tests/integration/test_recipes_selector.py)
    assert registry.get("system.selector_check").kind == "spgu_pulse"
    # WP9.3: kind spgu_pulse, modes pg/alwg (tests/integration/test_recipes_spgu_pulse.py, ..._charge_pumping.py)
    for recipe_id in ("spgu.pulse_train", "spgu.alwg_sequence", "mosfet.charge_pumping"):
        assert registry.get(recipe_id).kind == "spgu_pulse" and registry.get(recipe_id).family == "spgu"
    # WP9.4: kind pulse_read (tests/integration/test_recipes_pulse_read.py); the generic one is always confirmed
    for recipe_id in ("fefet.pulse_write_read", "spgu.program_smu_read"):
        assert registry.get(recipe_id).kind == "pulse_read" and registry.get(recipe_id).family == "nvm"
    assert registry.get("spgu.program_smu_read").always_confirm == ["adhoc_recipe"]
    # WP9.5: the pulse_read schedules grid, cycles with checkpoints, retention (tests/integration/
    # test_recipes_nvm_schedules.py)
    for recipe_id in ("fefet.switching_kinetics", "fefet.endurance", "fefet.retention"):
        assert registry.get(recipe_id).kind == "pulse_read" and registry.get(recipe_id).family == "nvm"
    # WP7.6: kind stress_measure (tests/integration/test_recipes_stress.py); destructive, always confirmed
    for recipe_id in ("reliability.bti_sms", "igzo.bias_stress", "reliability.hci", "reliability.silc"):
        assert registry.get(recipe_id).kind == "stress_measure"
        assert registry.get(recipe_id).always_confirm == ["destructive"]
    # WP7.3: kind smu_pulsed (tests/integration/test_recipes_pulsed.py)
    for recipe_id in ("mosfet.idvg_pulsed", "mosfet.idvd_pulsed", "basic.pulsed_spot", "generic.smu_multi_pulsed"):
        assert registry.get(recipe_id).kind == "smu_pulsed"
    # WP7.5: kind smu_search (tests/integration/test_recipes_search.py); the breakdown recipes are destructive
    for recipe_id in ("mosfet.vth_search", "basic.breakdown_search", "dielectric.bdv"):
        assert registry.get(recipe_id).kind == "smu_search"
    assert registry.get("basic.breakdown_search").always_confirm == registry.get("dielectric.bdv").always_confirm \
        == ["destructive"]
    # WP10.7: wgfmu.fast_bti = kind stress_measure (WGFMU path); the WGFMU library self-test/cal = kind system
    # (tests/integration/test_recipes_fast_bti.py, test_recipes_wgfmu_system.py)
    assert registry.get("wgfmu.fast_bti").kind == "stress_measure" and registry.get("wgfmu.fast_bti").family == \
        "reliability"
    assert registry.get("wgfmu.fast_bti").always_confirm == ["destructive"]
    for recipe_id, reason in (("system.wgfmu_self_test", "system_self_test"), ("system.wgfmu_self_cal",
                                                                             "system_self_cal")):
        assert registry.get(recipe_id).kind == "system" and registry.get(recipe_id).always_confirm == [reason]
    # WP10.6: tests/integration/test_recipes_pund.py
    for recipe_id, kind in (("fecap.pund", "wgfmu_waveform"), ("fefet.fast_program_read", "wgfmu_waveform"),
                            ("fecap.endurance_pund", "pulse_read")):
        assert registry.get(recipe_id).kind == kind and registry.get(recipe_id).family == "nvm"
    # WP10.4: kind wgfmu_waveform (tests/integration/test_recipes_wgfmu.py)
    for recipe_id in WGFMU_RECIPES:
        assert registry.get(recipe_id).kind == "wgfmu_waveform" and registry.get(recipe_id).family == "wgfmu"
    assert registry.get("system.self_test").always_confirm == ["system_self_test"]
    assert registry.get("system.self_cal").always_confirm == ["system_self_cal"]


def test_kinds() -> None:
    kinds = default_kinds()
    assert kinds["smu_staircase"].implemented_on == {"sim", "visa"}
    assert kinds["smu_stepped"].implemented_on == {"sim", "visa"}
    assert kinds["system"].implemented_on == {"sim", "visa"}  # WP6.2: self-test/cal on hardware
    assert kinds["smu_sampling"].implemented_on == {"sim", "visa"}
    assert kinds["smu_spot"].implemented_on == {"sim", "visa"}  # WP7.1
    assert kinds["cmu_correction"].implemented_on == {"sim", "visa"}
    assert kinds["stress_measure"].implemented_on == {"sim", "visa"} and "smu_stress_measure" not in kinds  # WP7.6
    assert kinds["smu_pulsed"].implemented_on == {"sim", "visa"}  # WP7.3
    assert kinds["cmu_measure"].implemented_on == {"sim", "visa"} and "cmu_cv" not in kinds  # WP8.3 replaced cmu_cv
    assert kinds["pulse_read"].implemented_on == {"sim", "visa"} and "spgu_program_read" not in kinds  # WP9.4
    assert kinds["smu_qscv"].implemented_on == {"sim", "visa"}  # WP8.5
    assert kinds["wgfmu_waveform"].implemented_on == {"sim", "visa"} and "wgfmu_pulsed_iv" not in kinds  # WP10.4
    assert "wgfmu_fast_bti" not in kinds  # WP10.7: wgfmu.fast_bti runs in stress_measure (WGFMU path)
    # WP11.2: every kind has both code paths; the declared-only wgfmu_pulse_sequence is retired (no blueprint v2 3
    # recipe names it: PUND runs in wgfmu_waveform, WGFMU program/read in pulse_read)
    assert "wgfmu_pulse_sequence" not in kinds
    assert all(kind.implemented_on == {"sim", "visa"} for kind in kinds.values())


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
    ({"reserved/x.y.yaml": minimal("x.y")}, "does not match its file name (expected reserved.x.y)"),
    ({"basic/thing.yaml": minimal(status="not" + "_implemented")}, "status"),  # the retired status (WP11.2)
    ({"basic/thing.yaml": minimal(preconditions=["a"])}, "preconditions"),  # the reserved slots' field is gone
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
