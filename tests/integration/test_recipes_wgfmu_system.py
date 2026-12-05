"""``system.wgfmu_self_test`` and ``system.wgfmu_self_cal`` (kind ``system`` through the WGFMU library): tier
``needs_confirmation`` with no FLEX command, a WGFMU phase between FLEX unlock and relock, a library failure failing
the run with the WGFMU safe state verified, and a scenario without a WGFMU blocked (R-WG-01). The facts carry the
library's detail string (empty on the simulator). Also: the CLI plan text of a WGFMU waveform plan shows no
``max |I| 0 A``."""

from __future__ import annotations

import json

import pytest
import yaml

from b1500_test_agent.adapters.cli.core import plan_lines
from b1500_test_agent.analysis.dataset import find_run
from tests.support.async_runs import run_events
from tests.support.world import REPO_ROOT, World, plan, run

pytestmark = pytest.mark.wgfmu

CASES = [("system.wgfmu_self_test", "system_self_test", "self_test", "wgfmu_self_test"),
         ("system.wgfmu_self_cal", "system_self_cal", "self_calibration", "wgfmu_self_cal")]


def library_calls(world: World, run_id: str) -> list[str]:
    return [str((e.data or {}).get("fn")) for e in run_events(world, run_id) if e.ev == "wgfmu_call"]


@pytest.mark.parametrize(("recipe_id", "reason", "call", "operation"), CASES)
@pytest.mark.sim_truth("system.wgfmu_self_test", "system.wgfmu_self_cal")
def test_wgfmu_system_recipes_on_the_simulator(world: World, recipe_id: str, reason: str, call: str,
                                               operation: str) -> None:
    world.use_scenario("nmos_bti")
    executor = world.executor()
    record = plan(executor, recipe_id=recipe_id, pin_map="mosfet-wgfmu", dut_profile=None)
    assert record.tier == "needs_confirmation" and record.rules.confirm_reasons == [reason]
    assert record.flex_preview == [] and record.envelope.channels == {}
    assert record.program["sources"]["library"] is True
    size = {"system.wgfmu_self_test": "~120 s", "system.wgfmu_self_cal": "~60 s"}[recipe_id]  # nothing measured
    assert record.summary == (f"{recipe_id}@1 | no outputs | DUT none | pins mosfet-wgfmu | sim | {size} | "
                              f"R-ALWAYS-01 {reason}")
    assert run(executor, record.plan_id).error_code == "confirmation_required"
    result = run(executor, record.plan_id, record.summary)
    assert result.ok and result.outcome == "completed" and result.cleanup_verified == "sim_state", result.message
    assert result.quality_verdict is None and result.analyses == []
    folder = find_run(result.run_id, data_root=world.data)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["kind_result"] == {"operation": operation, "result": 0, "failed_units": "",
                                       "via": "WGFMU instrument library", "detail": ""}
    assert not (folder / "data.csv").exists()
    pre = next(r for r in manifest["rules"] if r["phase"] == "pre_execute")
    assert not [f for f in pre["findings"] if f["rule_id"] == "R-WG-01" and f["severity"] == "block"]
    calls = library_calls(world, result.run_id)
    phase = calls[calls.index("open_session", calls.index("close_session")):]  # after the snapshot's channel read
    assert phase[:3] == ["open_session", "initialize", call]
    assert phase[-1] == "close_session" and {"abort", "initialize"} <= set(phase[3:])
    assert manifest["assumptions"] and any("WGFMU phase" in a or "unlocked" in a for a in manifest["assumptions"])
    assert not [r for r in world.sim_log("nmos_bti") if r.command.startswith(("CN", "DV", "*TST?", "*CAL?"))]


def test_a_library_failure_during_the_self_test_fails_the_run_with_a_safe_state(world: World) -> None:
    scenario = yaml.safe_load((REPO_ROOT / "config/sim/scenarios/nmos_bti.yaml").read_text(encoding="utf-8"))
    scenario["faults"] = "selftest_error"
    world.write_config("sim/faults/selftest_error.yaml", {"description": "test", "faults": [
        {"kind": "wgfmu_error", "fn": "self_test", "code": -11}]})
    world.write_config("sim/scenarios/nmos_bti_selftest.yaml", scenario)
    world.use_scenario("nmos_bti_selftest")
    executor = world.executor()
    record = plan(executor, recipe_id="system.wgfmu_self_test", pin_map="mosfet-wgfmu", dut_profile=None)
    result = run(executor, record.plan_id, record.summary)
    assert not result.ok and result.outcome == "failed" and result.cleanup_verified == "sim_state", result.message
    calls = library_calls(world, result.run_id)
    assert calls[-1] == "close_session" and "abort" in calls[calls.index("self_test"):]


def test_a_mainframe_without_a_wgfmu_is_blocked_before_execution(world: World) -> None:
    """R-WG-01 for a library plan: the pre-execute snapshot lists no WGFMU channel (no B1530A on this mainframe)."""
    scenario = yaml.safe_load((REPO_ROOT / "config/sim/scenarios/nmos_bti.yaml").read_text(encoding="utf-8"))
    scenario["slots"] = [s for s in scenario["slots"] if s["model"] != "B1530A"]
    scenario.pop("rsu_smu")
    scenario["wiring"]["dut"].update(gate=4, drain=3)
    scenario["wiring"]["gox"]["top"] = 4
    world.write_config("sim/scenarios/nmos_no_wgfmu.yaml", scenario)
    world.use_scenario("nmos_no_wgfmu")
    executor = world.executor()
    record = plan(executor, recipe_id="system.wgfmu_self_test", pin_map="mosfet-4t", dut_profile=None)
    result = run(executor, record.plan_id, record.summary)
    assert not result.ok and result.error_code in ("blocked_by_rules", "precondition_failed"), result
    assert "R-WG-01" in (result.message or "")


def test_the_cli_plan_text_of_a_wgfmu_plan_shows_no_zero_current(world: World) -> None:
    """A WGFMU waveform plan sets no ``max_i``: the CLI prints ``n/a (WGFMU, range <irange>)``, not ``0 A``; an SMU
    plan keeps its number."""
    validation = world.service().validate_plan(recipe_id="wgfmu.pulsed_iv", pin_map="mosfet-wgfmu")
    assert validation.resolved is not None and validation.resolved.max_i == 0
    (line,) = [x for x in plan_lines(validation) if x.startswith("channels:")]
    assert "WGFMU1(WGFMU)" in line and "max |I| n/a (WGFMU, range 1ma);" in line and "0 A" not in line
    smu = world.service().validate_plan(recipe_id="mosfet.idvg", pin_map="mosfet-4t")
    assert any("max |I| 0.001 A;" in x for x in plan_lines(smu))
