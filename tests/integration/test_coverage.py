"""Coverage closure (WP11.2; blueprint v2 0 row 1, 1.2, 3, 9 "Docs" ``coverage.md``, "Delete when done").

- that ``docs/coverage.md`` is current and the committed tree has no gap is the gate step ``dev coverage --check``
  (core tier); the CLI refuses ``--check --write``;
- every in-scope mode of ``devtools.coverage.MODES`` is reached: the named recipe's compiled plan shows it;
- every gap class fires on its own (one case per class: a broken recipe tree, a module or kind no recipe uses, a
  rule in no table or listed but not registered, a missing simulator file, each unreachable-mode class, a recipe
  without a card or stage file), card frontmatter problems stop generation and a stale page is drift;
- each family listing (``b1500 recipes --family <family> --json``) shows exactly the registry's recipes of the family
  with their own status and kind (the module closures' listing check, one case per family);
- the v1 reserved machinery is gone: no status vocabulary holds ``not_implemented`` (so no model loads it) and
  every kind runs on both backends.
"""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from b1500_test_agent.adapters.cli import app
from b1500_test_agent.catalog.kinds import default_kinds
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.devtools import coverage
from b1500_test_agent.devtools.skills.common import FAMILIES
from b1500_test_agent.models.common import ErrorCode, ResultStatus, ValidationStatus
from b1500_test_agent.models.plan import PlanRecord, PlanRequest
from b1500_test_agent.models.run import RunOutcome
from tests.support.world import REPO_ROOT, World

PROBES: dict[str, tuple[str, str, str | None, dict[str, Any]]] = {
    "spot (MM 1)": ("resistor_100k", "resistor-2t", "resistor-generic", {}),
    "staircase sweep (MM 2; WV/WI, WSV/WSI)": ("nmos_basic", "mosfet-4t", "nmos-generic", {}),
    "multi-channel sweep (MM 16; WNX)": ("resistor_100k", "resistor-2t", "resistor-generic", {}),
    "pulsed spot (MM 3)": ("resistor_100k", "resistor-2t", "resistor-generic", {}),
    "pulsed sweep (MM 4)": ("nmos_selfheat", "mosfet-4t", "nmos-pulsed", {"vd": 3.0}),
    "staircase with pulsed bias (MM 5)": ("nmos_selfheat", "mosfet-4t", "nmos-pulsed", {}),
    "multi-channel pulsed spot (MM 27; `points: 1`)": ("resistor_100k", "resistor-2t", "resistor-generic",
                                                       {"points": 1}),
    "multi-channel pulsed sweep (MM 28)": ("resistor_100k", "resistor-2t", "resistor-generic", {}),
    "sampling (MM 10; time stamps)": ("igzo_transient", "mosfet-4t", "nmos-generic", {"vd": 0.1}),
    "quasi-pulsed spot (MM 9; BDV)": ("dielectric_tddb", "mosfet-4t", "dielectric-generic", {"v_stop": 20.0}),
    "linear search (MM 14)": ("diode_basic", "diode-2t", "diode-generic", {"v_stop": -5.0}),
    "binary search (MM 15)": ("nmos_basic", "mosfet-4t", "nmos-generic", {}),
    "quasi-static C-V (MM 13)": ("moscap_dit", "moscap-scuu", "moscap-generic", {}),
    "spot C (MM 17)": ("capacitor_100p", "capacitor-cmu", "capacitor-100p", {}),
    "C-V (MM 18; DC bias sweep)": ("moscap_basic", "moscap-cmu", "moscap-generic", {}),
    "pulsed spot C (MM 19; `points: 1`)": ("moscap_basic", "moscap-cmu", "moscap-generic",
                                          {"points": 1, "v_stop": -2.5}),
    "pulsed C-V (MM 20)": ("moscap_basic", "moscap-cmu", "moscap-generic", {}),
    "C-f sweep (MM 22)": ("moscap_dit", "moscap-scuu", "moscap-generic", {}),
    "C-V (MM 23; AC level sweep)": ("moscap_basic", "moscap-cmu", "moscap-generic", {}),
    "C-t sampling (MM 26)": ("moscap_basic", "moscap-cmu", "moscap-generic", {}),
    "phase compensation (ADJ, ADJ?)": ("capacitor_100p", "capacitor-cmu", None, {}),
    "open/short/load correction data (CORR?, CORRST)": ("capacitor_100p", "capacitor-cmu", None, {}),
    "PG two-level (SIM 0, SPM mode 1)": ("fefet_lab", "fefet-sel", "fefet-lab", {}),
    "PG three-level (SPM 3; `three_level: true`)": ("fefet_lab", "fefet-sel", "fefet-lab", {"three_level": True}),
    "ALWG (SIM 1, ALW/ALS)": ("fefet_lab", "fefet-sel", "fefet-lab", {}),
    "selector states open, SMU, PGU, PGU open (ERSSP)": ("lab_station", "fefet-sel", None, {}),
    "DC (dcforceVoltage, dcmeasureValue)": ("resistor_100k", "resistor-wgfmu", "resistor-generic", {}),
    "Fast IV (patterns, measure events)": ("nmos_wgfmu", "mosfet-wgfmu", "nmos-wgfmu", {}),
    "PG (50 Ohm pulse output; `gate_mode: pg`)": ("nmos_wgfmu", "mosfet-wgfmu", "nmos-wgfmu", {"gate_mode": "pg"}),
    "WGFMU path (connect: RSU -> wgfmu)": ("nmos_wgfmu", "mosfet-wgfmu", "nmos-wgfmu", {}),
}
"""The request that compiles each mode's recipe (scenario, pin map, DUT profile, parameters)."""

NOT_IMPLEMENTED = "not_" + "implemented"
"""The retired v1 status, spelled so that this file does not contain it."""


@pytest.fixture(scope="module")
def sources() -> Any:
    src, problems = coverage.load_sources(REPO_ROOT)
    assert src is not None, problems
    return src


def test_the_cli_refuses_check_and_write_together() -> None:
    both = CliRunner().invoke(app, ["dev", "coverage", "--check", "--write", "--root", str(REPO_ROOT)])
    assert both.exit_code == 2  # decided before any work


@pytest.mark.parametrize("family", FAMILIES)
def test_each_family_listing_shows_the_registrys_recipes(family: str, sources: Any, world: World,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in world.env().items():
        monkeypatch.setenv(name, value)
    result = CliRunner().invoke(app, ["recipes", "--family", family, "--json"])
    assert result.exit_code == 0, result.output
    listing = {entry["id"]: (entry["status"], entry["kind"]) for entry in json.loads(result.stdout)["recipes"]}
    registry: RecipeRegistry = sources.registry
    expected = {r: (registry.get(r).status, registry.get(r).kind) for r in registry.ids()
                if registry.get(r).family == family}
    assert listing and listing == expected


def test_every_module_has_recipes_and_every_kind_a_module(sources: Any) -> None:
    _rows, members = coverage._module_rows(sources)
    assert all(members[m.name] for m in coverage.MODULES), {m: len(ids) for m, ids in members.items()}
    registry: RecipeRegistry = sources.registry
    assert set(registry.kinds) == set(default_kinds())
    covered = {registry.get(r).kind for ids in members.values() for r in ids}
    assert covered == set(registry.kinds)
    assert members["Mainframe (system)"] == [r for r in registry.ids() if registry.get(r).family == "system"]
    assert "system.selector_check" in members["16440A selector x2"]  # family spgu: the selector's own check
    assert "mosfet.gate_leakage" in members["ASU (if declared)"]
    assert "fefet.fast_program_read" in members["RSU"] and "fefet.fast_program_read" not in members[
        "16440A selector x2"]


def test_every_registered_rule_is_in_exactly_the_tables(sources: Any) -> None:
    listed = set(coverage.KERNEL_RULES).union(*coverage.MODULE_RULES.values())
    assert listed == set(sources.rules)
    assert set(coverage.MODULE_RULES) == {m.name for m in coverage.MODULES}
    assert not set(coverage.KERNEL_RULES) & set().union(*coverage.MODULE_RULES.values())


Members = dict[str, list[str]]
Gap = Callable[[Any, Members, pytest.MonkeyPatch], tuple[Any, Members]]


def _spare_kind(src: Any, members: Members, _mp: pytest.MonkeyPatch) -> tuple[Any, Members]:
    """A registered kind no recipe uses (the real registry, loaded with one more kind)."""
    kinds = default_kinds()
    registry = RecipeRegistry.load(REPO_ROOT / "recipes", {**kinds, "spare_kind": kinds["smu_spot"]},
                                   repo_root=REPO_ROOT)
    return replace(src, registry=registry), members


def _module_sim(src: Any, members: Members, mp: pytest.MonkeyPatch) -> tuple[Any, Members]:
    mp.setattr(coverage, "MODULES", tuple(replace(m, sim=(*m.sim, "units/gone.py")) if m.name == "GNDU" else m
                                          for m in coverage.MODULES))
    return src, members


def _mode(base: int = 0, **changes: str) -> Gap:
    """One more mode row: a copy of ``MODES[base]`` (0: the spot row; -1: the ``test:`` marker row) with ``changes``."""
    def gap(src: Any, members: Members, mp: pytest.MonkeyPatch) -> tuple[Any, Members]:
        mp.setattr(coverage, "MODES", (*coverage.MODES, replace(coverage.MODES[base], **changes)))
        return src, members
    return gap


GAPS: list[tuple[str, Gap, str]] = [
    ("module_without_recipe", lambda src, members, _mp: (src, {**members, "GNDU": []}),
     "module GNDU: no recipe uses it"),
    ("kind_without_recipe", _spare_kind, "kind spare_kind: no recipe uses it"),
    ("rule_in_no_table", lambda src, members, _mp: (replace(src, rules=[*src.rules, "R-NEW-01"]), members),
     "rule R-NEW-01: in no rule table (KERNEL_RULES or MODULE_RULES)"),
    ("rule_listed_not_registered",
     lambda src, members, _mp: (replace(src, rules=[r for r in src.rules if r != "R-GNDU-01"]), members),
     "rule R-GNDU-01: listed but not registered"),
    ("simulator_file_missing", _module_sim, "module GNDU: simulator file units/gone.py does not exist"),
    ("mode_unknown_module", _mode(module="Optics", mode="optical spot"), "mode optical spot: unknown module Optics"),
    ("mode_recipe_not_registered", _mode(recipe="generic.nothing"),
     "mode spot (MM 1): recipe generic.nothing is not registered"),
    ("mode_recipe_of_another_kind", _mode(kind="smu_staircase"),
     "mode spot (MM 1): recipe generic.smu_spot has kind smu_spot, not smu_staircase"),
    ("mode_marker_malformed", _mode(marker="grep:MM 1"),
     "mode spot (MM 1): marker 'grep:MM 1' is not flex:/wgfmu:/route:/test:"),
    ("mode_test_missing_in_file", _mode(-1, marker="test:tests/integration/test_coverage.py::test_gone"),
     f"mode {coverage.MODES[-1].mode}: test tests/integration/test_coverage.py::test_gone does not exist"),
    ("mode_test_file_missing", _mode(-1, marker="test:tests/integration/test_gone.py::test_x"),
     f"mode {coverage.MODES[-1].mode}: test tests/integration/test_gone.py::test_x does not exist"),
    ("recipe_without_card",
     lambda src, members, _mp: (replace(src, cards=[c for c in src.cards if c[1].id != "zero-check"]), members),
     "recipe system.zero_check: no card"),
    ("recipe_without_stage_file",
     lambda src, members, _mp: (replace(src, stage_recipes={stage: set(ids) - {"mosfet.idvg"}
                                                            for stage, ids in src.stage_recipes.items()}), members),
     "recipe mosfet.idvg: bring-up stage L4 has no stage file that runs it"),
]
"""One case per gap class of ``coverage_problems``: the change that opens the gap and the one problem it causes."""


@pytest.mark.parametrize(("change", "expected"), [(gap, expected) for _id, gap, expected in GAPS],
                         ids=[gap_id for gap_id, _gap, _expected in GAPS])
def test_each_gap_class_fires_on_its_own(sources: Any, monkeypatch: pytest.MonkeyPatch, change: Gap,
                                         expected: str) -> None:
    _rows, members = coverage._module_rows(sources)
    broken, broken_members = change(sources, members, monkeypatch)
    assert coverage.coverage_problems(broken, broken_members) == [expected]


def test_a_broken_recipe_tree_is_a_gap(sources: Any, tmp_path: Path) -> None:
    """The recipe registry's own problems (a recipe file that does not parse) are coverage problems."""
    shutil.copytree(REPO_ROOT / "recipes", tmp_path / "recipes")
    (tmp_path / "recipes" / "mosfet" / "zz_broken.yaml").write_text("id: [mosfet.zz\n", encoding="utf-8")
    registry = RecipeRegistry.load(tmp_path / "recipes", repo_root=REPO_ROOT)
    assert registry.problems() and registry.ids() == sources.registry.ids()
    _rows, members = coverage._module_rows(sources)
    problems = coverage.coverage_problems(replace(sources, registry=registry), members)
    assert problems == [f"recipe tree: {p}" for p in registry.problems()]
    assert all("zz_broken.yaml" in p for p in problems)


def test_card_frontmatter_problems_stop_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(coverage, "collect_cards", lambda _entry_dir: ([], ["smu/x.md: no frontmatter"]))
    src, problems = coverage.load_sources(REPO_ROOT)
    assert src is None and problems == ["card frontmatter: smu/x.md: no frontmatter"]
    report = coverage.coverage(REPO_ROOT, check=True)
    assert not report.ok and report.problems == problems and not report.drift
    assert coverage.format_report(report).startswith("coverage: 1 PROBLEMS (docs/coverage.md;")


def test_a_stale_page_is_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    """``--check`` compares the committed page with the generated text and writes nothing."""
    monkeypatch.setattr(coverage, "MARKER", coverage.MARKER + " ")
    report = coverage.coverage(REPO_ROOT, check=True)
    assert report.drift and not report.ok and not report.written and report.problems == []
    assert "DRIFT: regenerate with `uv run b1500 dev coverage --write`" in coverage.format_report(report)


def _plan(world: World, mode: coverage.Mode) -> PlanRecord:
    scenario, pin_map, dut, params = PROBES[mode.mode]
    world.use_scenario(scenario)
    request = PlanRequest(recipe_id=mode.recipe, pin_map=pin_map, dut_profile=dut, params=params)
    return world.executor().plan(request)


def _shows(world: World, plan: PlanRecord, marker: str) -> bool:
    kind, _, value = marker.partition(":")
    if kind == "flex":
        return any(re.search(value, line) for line in plan.flex_preview)
    if kind == "wgfmu":
        channels = plan.program.get("sources", {}).get("waveform", {}).get("channels", {})
        return any(setup.get("mode") == value for setup in channels.values())
    switch_kind, _, state = value.partition(":")
    station = world.executor().config.get().station
    kinds = {switch.id: switch.kind for switch in station.switches}
    return any(kinds.get(route.switch) == switch_kind and route.state == state for route in plan.envelope.routes)


@pytest.mark.parametrize("mode", [m for m in coverage.MODES if not m.marker.startswith("test:")],
                         ids=lambda m: m.mode)
def test_every_mode_is_reached_by_its_recipe(mode: coverage.Mode, world: World) -> None:
    """Blueprint v2 0 row 1: the named recipe's plan, compiled on the simulator from the committed example config,
    shows the mode (the tier does not matter here: CMU plans wait for corrections, a pulse needs a DUT envelope)."""
    plan = _plan(world, mode)
    assert plan.kind == mode.kind and plan.program, (plan.tier, plan.rules.findings)
    assert _shows(world, plan, mode.marker), (mode.marker, plan.flex_preview[:20])


def test_every_mode_has_a_probe_and_the_wgfmu_modes_cover_the_in_scope_list() -> None:
    compiled = {m.mode for m in coverage.MODES if not m.marker.startswith("test:")}
    assert compiled == set(PROBES)
    wgfmu = {m.marker for m in coverage.MODES if m.marker.startswith("wgfmu:")}
    assert wgfmu == {"wgfmu:dc", "wgfmu:fastiv", "wgfmu:pg"}  # SMU mode: the RSU SMU path (test: marker)
    mm = {int(n) for m in coverage.MODES for n in re.findall(r"^flex:\^MM (\d+)", m.marker)}
    assert mm == {1, 2, 3, 4, 5, 9, 10, 13, 14, 15, 16, 17, 18, 19, 20, 22, 23, 26, 27, 28}  # blueprint v2 1.2


# -- the v1 reserved machinery is gone (blueprint v2 7.2, 9 "Delete when done") ----------------------------------


def test_the_status_vocabularies_hold_no_retired_value() -> None:
    from typing import get_args

    for literal in (ValidationStatus, ResultStatus, ErrorCode, RunOutcome):
        assert NOT_IMPLEMENTED not in get_args(literal)
    assert get_args(ValidationStatus) == ("draft", "sim_validated", "hw_validated")


def test_every_kind_runs_on_both_backends() -> None:
    kinds = default_kinds()
    assert all(kind.implemented_on == {"sim", "visa"} for kind in kinds.values()), kinds
