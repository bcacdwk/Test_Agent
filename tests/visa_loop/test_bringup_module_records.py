"""Records of the module stages L7 (SPGU, selectors) and L8 (WGFMU) from visa-loop runs (``H...``): every check the
stage file names for a recipe finds its value in a run and passes; the stage record leaves the human's observations
open."""

from __future__ import annotations

from typing import Any

import pytest

from b1500_test_agent.bringup import ledger as bringup_ledger
from b1500_test_agent.bringup import records as bringup_records
from b1500_test_agent.models.validation import ValidationRecord
from b1500_test_agent.service import B1500Admin, B1500Service
from tests.support.ledger import with_bringup_files
from tests.support.selector_wiring import recorded_station
from tests.support.visa_world import REPO_ROOT, VisaWorld
from tests.support.world import run_to_end

NOT_MEASURED = "not measured in the given runs"
FEFET = {"pin_map": "fefet-sel", "dut_profile": "fefet-lab"}
MOSFET = {"pin_map": "mosfet-wgfmu", "dut_profile": "nmos-wgfmu"}
CASES: dict[str, list[dict[str, Any]]] = {
    "L7": [
        {"recipe_id": "system.selector_check", "scenario": "fefet_lab",
         "request": {"params": {"dwell_s": 0.0}, "pin_map": "fefet-sel"}},
        {"recipe_id": "spgu.pulse_train", "scenario": "fefet_lab", "request": {"params": {}, **FEFET}},
        {"recipe_id": "spgu.alwg_sequence", "scenario": "fefet_lab", "request": {"params": {}, **FEFET}},
        {"recipe_id": "fefet.dual_sweep_mw", "scenario": "fefet_basic",
         "request": {"params": {}, "pin_map": "mosfet-4t", "dut_profile": "fefet-generic"}},
        {"recipe_id": "fefet.pulse_write_read", "scenario": "fefet_lab", "request": {"params": {}, **FEFET},
         "references": ["pulse_mw=1.0"]},
        {"recipe_id": "spgu.program_smu_read", "scenario": "fefet_lab",
         "request": {"params": {"cycles": 1}, **FEFET}},
        {"recipe_id": "fefet.switching_kinetics", "scenario": "fefet_lab",
         "request": {"params": {"amplitudes": [3.6, 4.4], "widths": [1e-8, 1e-7, 1e-6, 1e-5], "precycles": 100},
                     **FEFET}},
        {"recipe_id": "mosfet.charge_pumping", "scenario": "nmos_cv",
         "request": {"params": {"frequency": [1e4, 1e5, 1e6]}, "pin_map": "mosfet-cp", "dut_profile": "nmos-cv"}},
    ],
    "L8": [
        {"recipe_id": "system.wgfmu_self_test", "scenario": "nmos_wgfmu", "request": {"pin_map": "mosfet-wgfmu"}},
        {"recipe_id": "system.wgfmu_self_cal", "scenario": "nmos_wgfmu", "request": {"pin_map": "mosfet-wgfmu"}},
        {"recipe_id": "wgfmu.dc_spot", "scenario": "resistor_100k",
         "request": {"params": {}, "pin_map": "resistor-wgfmu", "dut_profile": "resistor-generic"},
         "references": ["r_wgfmu=1e5"]},
        {"recipe_id": "wgfmu.pulsed_iv", "scenario": "nmos_wgfmu", "request": {"params": {}, **MOSFET}},
        {"recipe_id": "wgfmu.fast_iv", "scenario": "nmos_wgfmu", "request": {"params": {}, **MOSFET}},
        {"recipe_id": "wgfmu.pulse_train", "scenario": "nmos_wgfmu",
         "request": {"params": {"count": 20, "samples": 3}, **MOSFET}},
        {"recipe_id": "wgfmu.custom_waveform", "scenario": "nmos_rtn", "request": {"params": {}, **MOSFET}},
        {"recipe_id": "wgfmu.custom_waveform_2t", "scenario": "resistor_100k",
         "request": {"params": {}, "pin_map": "resistor-wgfmu", "dut_profile": "resistor-generic"},
         "references": ["r_2t=1e5"]},
        {"recipe_id": "wgfmu.rtn", "scenario": "nmos_rtn", "request": {"params": {"points": 20000}, **MOSFET}},
        {"recipe_id": "wgfmu.lfn", "scenario": "nmos_rtn", "request": {"params": {"points": 150000}, **MOSFET}},
        {"recipe_id": "fecap.pund", "scenario": "fecap_basic",
         "request": {"params": {}, "pin_map": "fecap-wgfmu", "dut_profile": "fecap-generic"}},
        {"recipe_id": "fefet.fast_program_read", "scenario": "fefet_lab",
         "request": {"params": {}, "pin_map": "fefet-wgfmu", "dut_profile": "fefet-lab"},
         "references": ["fast_mw=0.9"]},
    ],
}
"""Every recipe of the stage with its card example (smaller grids where the visa-loop suite uses them). L7 runs with
the selector wiring recorded, the selector check on the FeFET landing cabled like ``lab_station``, no dwell; L8's
system recipes run on the WGFMU MOSFET landing."""
MARKS = {"L7": pytest.mark.spgu, "L8": pytest.mark.wgfmu}
DC_REFERENCE = {"recipe_id": "mosfet.idvg", "scenario": "nmos_wgfmu",
                "request": {"pin_map": "mosfet-4t", "dut_profile": "nmos-wgfmu",
                            "params": {"vd": 1.0, "vg_start": 0.0, "vg_stop": 2.0, "vg_points": 21,
                                       "icomp_drain": 1e-3}}}
"""L8 agent step 4: the DC Id-Vg of the same landing through the RSUs' SMU inputs, at the pulsed plan's levels."""


@pytest.fixture
def lab(world: VisaWorld) -> VisaWorld:
    with_bringup_files(world.root)
    return world


def _hardware_run(world: VisaWorld, stage: str, case: dict[str, Any]) -> tuple[B1500Service, str]:
    if stage == "L7":  # stage L7 physical step 2: the selector wiring recorded
        world.write_local("station.yaml", recorded_station())
    service = world.service(world.bus(case["scenario"], **({"chunk_size": 16} if stage == "L7" else {})))
    _validation, result = run_to_end(service, case)
    assert result.ok and result.outcome == "completed", result.message
    assert result.backend == "visa" and (result.run_id or "").startswith("H") and result.cleanup_verified == "lop"
    return service, result.run_id or ""


def _measured(record: ValidationRecord, check_id: str) -> Any:
    return next(m for m in record.measurements if m.check == check_id)


@pytest.mark.parametrize("stage", list(CASES))
def test_the_cases_are_exactly_the_stage_recipes(stage: str) -> None:
    _path, front, problem = bringup_ledger.load_stage(REPO_ROOT, stage)
    assert front is not None, problem
    assert [c["recipe_id"] for c in CASES[stage]] == front.recipes


@pytest.mark.parametrize(("stage", "case"), [
    pytest.param(stage, case, id=f"{stage}-{case['recipe_id']}", marks=MARKS[stage])
    for stage, cases in CASES.items() for case in cases])
def test_every_check_of_a_recipe_finds_its_value_in_a_hardware_run(stage: str, case: dict[str, Any],
                                                                   lab: VisaWorld) -> None:
    recipe_id = case["recipe_id"]
    if recipe_id == "wgfmu.pulsed_iv":
        _service, dc_run = _hardware_run(lab, stage, DC_REFERENCE)
    service, run_id = _hardware_run(lab, stage, case)
    if recipe_id == "wgfmu.pulsed_iv":  # agent step 4: the agent's own comparison with the DC reference
        assert service.analyze_run(run_id, "pulsed_vs_dc", {"reference_run": dc_run}).ok
    if recipe_id == "wgfmu.custom_waveform_2t":  # agent step 13: the agent's own resistance analysis of the run
        assert service.analyze_run(run_id, "resistance").ok
    front = bringup_ledger.load_stage(lab.root, stage)[1]
    assert front is not None
    draft = bringup_records.record(service, stage, [run_id], references=case.get("references", []), operator="owner")
    assert draft.ok and draft.record is not None, draft.message
    record = draft.record
    assert record.recipe_id == recipe_id and record.runs == [run_id] and record.reviewer == ""
    checks = front.checks_for(recipe_id)
    assert checks
    for check in checks:
        found = _measured(record, check.id)
        assert found.observed != NOT_MEASURED, (check.id, found)
        if check.quantity == "cleanup" or check.tolerance is not None:
            assert found.passed is True, (check.id, found.value, found.reference, found.observed)
    assert record.result == "pass", [(m.check, m.passed) for m in record.measurements if m.check]
    if recipe_id == "fefet.pulse_write_read":
        assert _measured(record, "pulse_routes").observed.endswith("end rest SEL1.OUT1->open")
        assert _measured(record, "pulse_mw").reference == 1.0
    if recipe_id == "system.selector_check":
        assert _measured(record, "selector_states").value == 14  # 4 states on CH 1 outputs, 3 on CH 2, 2 selectors
    if recipe_id == "wgfmu.dc_spot":  # I(R) through the RSU: the 100 kOhm standard within 3 %
        assert _measured(record, "r_wgfmu").value == pytest.approx(1e5, rel=0.03)
    if recipe_id == "wgfmu.pulsed_iv":  # 1 % duty: pulsed = DC
        assert _measured(record, "pulsed_vs_dc").value == pytest.approx(1.0, abs=0.02)
    if recipe_id == "wgfmu.custom_waveform":  # the committed lwp sample: 2 x 55,200 event values
        assert _measured(record, "lwp_values").value == 110400
    if recipe_id == "wgfmu.custom_waveform_2t":  # I(R) of the default waveform's plateau: the 100 kOhm standard
        assert _measured(record, "r_2t").value == pytest.approx(1e5, rel=0.03)
    if recipe_id.startswith("system.wgfmu"):
        assert _measured(record, recipe_id.removeprefix("system.") + "_result").value == 0


@pytest.mark.spgu
def test_the_l7_stage_record_keeps_the_humans_observations_open(lab: VisaWorld) -> None:
    service, selector_run = _hardware_run(lab, "L7", CASES["L7"][0])
    _service, pulse_run = _hardware_run(lab, "L7", CASES["L7"][1])
    draft = bringup_records.record(service, "L7", [selector_run, pulse_run], operator="owner")
    assert draft.ok and draft.record is not None, draft.message
    record = draft.record
    assert record.recipe_id is None and record.runs == [selector_run, pulse_run]
    human = ("relays_observed", "erssp_negative", "wiring_recorded", "pulse_level_1meg", "pulse_level_ser50",
             "pulse_edges", "relay_settle", "read_window")
    assert {m.check: m.observed for m in record.measurements if m.check} == {c: NOT_MEASURED for c in human}
    assert record.result == ""


@pytest.mark.wgfmu
def test_the_l8_stage_record_takes_the_session_probe_and_leaves_the_observations_open(lab: VisaWorld) -> None:
    service, dc_spot_run = _hardware_run(lab, "L8", CASES["L8"][2])
    report = B1500Admin(service).probe(wgfmu_session=True)
    assert report.ok and report.record is not None, report.message
    self_test = {**CASES["L8"][0], "scenario": "resistor_100k", "request": {"pin_map": "resistor-wgfmu"}}
    _service, self_test_run = _hardware_run(lab, "L8", self_test)
    draft = bringup_records.record(service, "L8", [dc_spot_run, self_test_run], probe="latest", operator="owner")
    assert draft.ok and draft.record is not None, draft.message
    record = draft.record
    assert record.recipe_id is None and record.runs == [dc_spot_run, self_test_run]
    session = _measured(record, "session_probe")
    assert session.passed is True and session.observed.startswith("PASS"), session
    human = ("lock_cycle", "rsu_vmonitor", "pg_level", "no_fw_errors", "smu_bias_held", "pund_rate")
    assert {m.check: m.observed for m in record.measurements if m.check in human} == {c: NOT_MEASURED for c in human}
