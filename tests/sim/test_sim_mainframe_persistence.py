"""The simulated mainframe keeps the settings that outlive a transaction (``transport/sim/state.py``
``SimMainframe``): one mainframe per data folder, whatever the scenario and the process, as the B1500A keeps them
until power-on, ``*RST`` or a device clear (PG p175 (2-87)); and every run sets them to their initial values before
it measures, so a setting an earlier run or another program left never reaches its data.

Regression tests of review-v3 T03 and T15 (R2-1, R2-2, R7-2, R11-2): on the parent commit a sampling run left
``TSC 1`` in one long-lived service and the next Id-Vg run failed after its sweep ("expected 303 elements ... got
505"; R7 ``carry.py``), while a new service per run (``carry2.py``) hid it because the simulator kept the setup in
process memory only.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.analysis.dataset import DATA_FILE, MANIFEST_FILE
from b1500_test_agent.driver import flex
from b1500_test_agent.models.run import RunManifest, RunSummary
from b1500_test_agent.models.sim import FAULT_KINDS, DirtyMainframe, ModulesOverride
from b1500_test_agent.models.station import SimSlot
from b1500_test_agent.service import B1500Service
from b1500_test_agent.transport.sim import SimTransport
from b1500_test_agent.transport.sim.state import SimMainframe, load_mainframe_file, sim_mainframe_file
from tests.integration.helpers import World, make_world
from tests.sim.helpers import load_scenario

SAMPLING: dict[str, Any] = {"recipe_id": "mosfet.id_t_sampling", "request": {
    "params": {"vd": 0.1, "points": 201}, "pin_map": "mosfet-4t", "dut_profile": "nmos-generic"}}
IDVG: dict[str, Any] = {"recipe_id": "mosfet.idvg", "request": {
    "params": {}, "pin_map": "mosfet-4t", "dut_profile": "nmos-generic"}}

LEFTOVERS = ["FMT 5,1", "TSC 1", "AAD 3,1", "AIT 1,2,3", "AZ 1", "FL 1,3", "SSR 4,1", "RM 3,2,60", "WAT 1,2.5,0.001",
             "PAD 1", "TM 2", "HSS 1"]
"""Every setting the simulated mainframe keeps, each away from its initial value (PG Table 2-13, PDF 180)."""

WORST_CASE = DirtyMainframe(fmt=21, time_stamp=True, adc=1, adc_zero=True, filter=True, series_resistor=True,
                            range_mode=3, wait_n=2.5, parallel=True, trigger_mode=4, fast_response=True)
"""Every leftover the ``dirty_mainframe`` fault can leave at once."""


def _run(service: B1500Service, case: dict[str, Any]) -> RunSummary:
    validation = service.validate_plan(recipe_id=case["recipe_id"], **case["request"])
    assert validation.ok and validation.plan_id is not None and validation.summary is not None, validation.message
    result = (service.run_plan(validation.plan_id) if validation.tier == "ok"
              else service.run_confirmed_plan(validation.plan_id, summary=validation.summary))
    assert result.outcome != "running", "the cases here run synchronously"
    return result


def _folder(world: World, result: RunSummary) -> Path:
    return next(p for p in world.runs_dir.rglob(str(result.run_id)) if p.is_dir())


def _sampling_then_idvg(tmp_path: Path, *, new_service: bool, forget_mainframe: bool = False) -> tuple[bytes, World]:
    """``mosfet.id_t_sampling`` then ``mosfet.idvg`` on ``igzo_transient``: in one service (one simulator in one
    process) or a new one for the second run (another process), optionally with the mainframe file removed in
    between (a mainframe at its initial settings: the reference). Returns the Id-Vg data."""
    world = make_world(tmp_path)
    world.use_scenario("igzo_transient")
    service = world.service()
    first = _run(service, SAMPLING)
    assert first.ok and first.outcome == "completed", first.message
    if new_service:
        service.close()
        if forget_mainframe:
            sim_mainframe_file(world.state_dir).unlink()
        service = world.service()
    second = _run(service, IDVG)
    assert second.ok and second.outcome == "completed", second.message
    service.close()
    return (_folder(world, second) / DATA_FILE).read_bytes(), world


def test_idvg_after_a_sampling_run_in_one_service_completes_with_the_data_of_a_fresh_mainframe(tmp_path: Path) -> None:
    """R7 ``carry.py``: one long-lived service (a Claude Code MCP server) runs the sampling, then the Id-Vg."""
    reference, _ = _sampling_then_idvg(tmp_path / "ref", new_service=True, forget_mainframe=True)
    data, world = _sampling_then_idvg(tmp_path / "one", new_service=False)
    assert data == reference
    log = [r.command for r in world.sim_log("igzo_transient") if r.outcome == "ok"]

    def last(command: str) -> int:
        return len(log) - 1 - log[::-1].index(command)

    assert last("TSC 1") < last("TSC 0") < last("XE")  # the Id-Vg set the time stamps off before its trigger


def test_idvg_after_a_sampling_run_of_another_process_completes_with_the_data_of_a_fresh_mainframe(
        tmp_path: Path) -> None:
    """R7 ``carry2.py``: a new process per run (the CLI, Codex headless) now sees the mainframe the sampling left (the
    mainframe file), and the Id-Vg still sets it back."""
    reference, _ = _sampling_then_idvg(tmp_path / "ref", new_service=True, forget_mainframe=True)
    data, world = _sampling_then_idvg(tmp_path / "new", new_service=True)
    assert data == reference
    saved = load_mainframe_file(sim_mainframe_file(world.state_dir))
    assert saved is not None and saved.time_stamp is False and saved.trigger_mode == 1


def _transport(state_dir: Path, scenario: str, **kwargs: Any) -> SimTransport:
    transport = SimTransport(load_scenario(scenario), state_file=None, mainframe_file=sim_mainframe_file(state_dir),
                             **kwargs)
    transport.open()
    return transport


def test_the_mainframe_keeps_its_settings_across_scenarios_and_processes(tmp_path: Path) -> None:
    first = _transport(tmp_path, "nmos_basic")
    for command in LEFTOVERS:
        first.write(command)
    assert first.instrument.errors == []
    first.save_state()
    left = first.instrument.export_mainframe()
    assert left != SimMainframe(layout=left.layout)  # every setting away from its initial value
    second = _transport(tmp_path, "resistor_100k")  # another scenario (another DUT), another simulator object
    assert second.instrument.export_mainframe() == left
    answers = {kind: second.query(flex.lrn_q(kind)) for kind in flex.PERSISTENT_LRN_TYPES}
    assert answers == {30: "FL0,4,5,6;FL1,3", 53: "SSR3,0;SSR4,1;SSR5,0;SSR6,0",
                       54: "RM3,2,60;RM4,1;RM5,1;RM6,1", 56: "AIT0,0,1;AIT1,2,3;AIT2,2,1;AZ1",
                       57: "WAT1,2.5,0.001;WAT2,1,0;WAT3,1,0", 60: "TSC1"}
    assert second.query(flex.lrn_q(flex.LRN_SETTINGS)).startswith("TM2;") and "FMT5,1" in second.query(
        flex.lrn_q(flex.LRN_SETTINGS))


@pytest.mark.parametrize("reset", ["*RST", "device clear"])
def test_rst_and_a_device_clear_return_the_settings_to_their_initial_values_except_the_response_mode(
        tmp_path: Path, reset: str) -> None:
    transport = _transport(tmp_path, "nmos_basic")
    for command in LEFTOVERS:
        transport.write(command)
    if reset == "*RST":
        transport.write("*RST")
    else:
        transport.device_clear()
    after = transport.instrument.export_mainframe()
    assert after == SimMainframe(layout=after.layout, fast_response=True)  # PG p438 (4-120): *RST keeps HSS 1


@pytest.mark.parametrize(("mode", "setup"), [(10, ["CN 3", "MM 10,3"]), (26, ["CN 7", "MM 26,7"])])
def test_mm_10_and_mm_26_return_the_response_mode_to_normal(tmp_path: Path, mode: int, setup: list[str]) -> None:
    transport = _transport(tmp_path, "nmos_basic")
    transport.write("HSS 1")
    for command in setup:
        transport.write(command)
    assert transport.instrument.errors == [] and not transport.instrument.export_mainframe().fast_response, mode


@pytest.mark.parametrize("closing", [["CL"], ["CL 3,4"], ["*TST?"]])
def test_cl_clears_the_ranges_and_the_filter_and_keeps_the_series_resistor(tmp_path: Path,
                                                                          closing: list[str]) -> None:
    """PG p378 (4-60): ``CL`` sets the filter off and leaves the series resistor; p501/p503: it clears ``RI``/``RV``
    (the self-test ends in the ``CL`` state)."""
    transport = _transport(tmp_path, "nmos_basic")
    for command in ["FL 1,3,4", "SSR 3,1", "RI 3,-11", "RV 4,-12"]:
        transport.write(command)
    for command in closing:
        if command.endswith("?"):
            transport.query(command)
        else:
            transport.write(command)
    instrument = transport.instrument
    assert instrument._ri == {} and instrument._rv == {}  # the simulator has no *LRN? 32 read-back of the ranges
    after = instrument.export_mainframe()
    assert after.filter == {} and after.series_resistor == {3: True}


def test_a_mainframe_saved_with_another_module_layout_is_not_taken_over(tmp_path: Path) -> None:
    first = _transport(tmp_path, "nmos_basic")
    first.write("TSC 1")
    first.save_state()
    other = [SimSlot(slot=s, model=m) for s, m in ((1, "B1511B"), (3, "B1517A"), (7, "B1520A"))]
    second = _transport(tmp_path, "nmos_basic", faults=[ModulesOverride(slots=other)])
    after = second.instrument.export_mainframe()
    assert after == SimMainframe(layout=after.layout) and after.layout == ["1:B1511B", "3:B1517A", "7:B1520A"]


def test_dirty_mainframe_leaves_settings_once_and_the_runs_set_them_back(tmp_path: Path) -> None:
    """The fault (lab script leftovers by default, here every leftover) is in the scenario's fault profile, so every
    process's simulator starts with it; the first run sets the plan's settings back, the mainframe file keeps that,
    and the next process loads it instead of the leftovers. The run's manifest keeps what it found."""
    assert "dirty_mainframe" in FAULT_KINDS and DirtyMainframe().model_dump(exclude={"kind"}) == {
        "fmt": 21, "fmt_mode": 0, "time_stamp": True, "ait": {0: (2, 1.0)}, "adc": None, "adc_zero": False,
        "filter": False, "series_resistor": False, "range_mode": None, "wait_n": None, "parallel": False,
        "trigger_mode": 1, "fast_response": False}  # lwp lib/IVt_sampling.m: *RST; FMT 21,0; TSC 1; AIT 0,2,1
    world = make_world(tmp_path)
    world.use_faults("dirty", [WORST_CASE.model_dump(mode="json")])
    service = world.service()
    result = _run(service, IDVG)
    service.close()
    assert result.ok and result.outcome == "completed", result.message
    manifest = RunManifest.model_validate_json((_folder(world, result) / MANIFEST_FILE).read_text(encoding="utf-8"))
    found = manifest.persistent_settings
    assert found is not None and set(found) == {flex.lrn_q(kind) for kind in flex.PERSISTENT_LRN_TYPES}
    assert found["*LRN? 60"] == "TSC1" and found["*LRN? 30"] == "FL1" and found["*LRN? 56"].endswith("AZ1")
    assert found["*LRN? 53"] == "SSR3,1;SSR4,1;SSR5,1;SSR6,1"
    settings = manifest.plan.settings
    assert settings is not None and settings.smu == [3, 4] and settings.series_resistor == [3, 4]
    saved = load_mainframe_file(sim_mainframe_file(world.state_dir))
    assert saved is not None
    assert (saved.trigger_mode, saved.adc_zero, saved.parallel, saved.fast_response) == (1, False, False, False)
    assert saved.wait_times == {3: (2.5, 0.0)}  # WAT 1/2 set back; the MFCMU's WAT 3 is no plan's here
    assert saved.series_resistor == {5: True, 6: True} and saved.range_mode == {5: (3, 50), 6: (3, 50)}
    assert saved.filter == {}  # the cleanup's CL sets every filter off
    again = world.service()
    second = _run(again, IDVG)
    again.close()
    found = RunManifest.model_validate_json(
        (_folder(world, second) / MANIFEST_FILE).read_text(encoding="utf-8")).persistent_settings
    assert found is not None and found["*LRN? 60"] == "TSC0" and found["*LRN? 56"].endswith("AZ0")


@pytest.mark.parametrize("command", ["TM 0", "TM 5", "HSS 2", "WAT 0,1", "WAT 4,1", "WAT 1,11", "WAT 1,1,2", "PAD 2"])
def test_the_settings_commands_refuse_values_outside_the_manual_domain(tmp_path: Path, command: str) -> None:
    """``TM`` 1-4 (PG p536 (4-218)), ``HSS`` 0/1 (p438 (4-120)), ``WAT`` type 1-3, N 0-10, offset 0-1 s (p548 (4-230)),
    ``PAD`` 0/1 (p482 (4-164)): anything else is error 120 and changes nothing."""
    transport = _transport(tmp_path, "nmos_basic")
    before = transport.instrument.export_mainframe()
    transport.write(command)
    assert transport.instrument.errors == [120] and transport.instrument.export_mainframe() == before
