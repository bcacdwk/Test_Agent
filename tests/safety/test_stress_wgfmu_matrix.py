"""WGFMU-path rows of the fault matrix, invariant on both buses: kind ``stress_measure`` runs ``wgfmu.fast_bti`` on
``nmos_bti`` (a reference execution, then a stress execution; with and without an SMU body bias on SMU5, one bulk
``XE`` between them), and kind ``system``'s WGFMU self-test runs through the same phase."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.catalog.kinds.stress_measure import StressMeasureKind
from b1500_test_agent.catalog.kinds.stress_wgfmu import WgfmuStressAcquisition
from b1500_test_agent.catalog.kinds.system import SystemKind
from b1500_test_agent.catalog.planner import Planner
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.driver.guard import EnvelopeViolation
from b1500_test_agent.driver.wgfmu import WgfmuSafeStateFailed
from b1500_test_agent.models.plan import PlanRecord, PlanRequest
from b1500_test_agent.models.policy import DutProfile, DutTerminal
from b1500_test_agent.models.sim import (
    ErrxFault,
    TimeoutFault,
    WgfmuDisconnectFails,
    WgfmuDllMissing,
    WgfmuErrorFault,
    WgfmuHang,
)
from b1500_test_agent.models.sources import SOURCE_PLAN_KEY
from b1500_test_agent.transport.base import TransportTimeout
from b1500_test_agent.transport.wgfmu import api
from b1500_test_agent.transport.wgfmu.api import WgfmuError
from tests.support.matrix import Cell as Case
from tests.support.matrix import (
    arm_spy,
    assert_cleanup_outcome,
    assert_plan_wgfmu_invariant,
    assert_raised,
    before_write,
    forcing_wgfmu,
    interrupt,
    run_kind,
    sim,
)
from tests.support.plans import T0, bundle, engine, lab_station, pin_map_exact
from tests.support.repo import REPO_ROOT
from tests.support.scenarios import load_scenario, noiseless
from tests.support.wgfmu_harness import WgHarness, make_wg_harness

pytestmark = pytest.mark.wgfmu

REGISTRY = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)
KIND = StressMeasureKind()
BODY = pin_map_exact("body", {"gate": "RSU201.OUT", "drain": "RSU202.OUT", "source": "GNDU", "bulk": 5})
THREE = pin_map_exact("three", {"gate": "RSU201.OUT", "drain": "RSU202.OUT", "source": "GNDU"})
DUT = DutProfile(name="nmos", device_type="nmos", terminals={
    "gate": DutTerminal(max_abs_v=5.0, max_abs_i=1e-3), "drain": DutTerminal(max_abs_v=3.0, max_abs_i=1e-2),
    "source": DutTerminal(max_abs_v=1.0, max_abs_i=1e-2), "bulk": DutTerminal(max_abs_v=2.0, max_abs_i=1e-3)})
GATE = 201


def make_plan(pin_map: str, **params: Any) -> PlanRecord:
    cfg = bundle(station_profile=lab_station(), pin_maps=[BODY, THREE], duts=[DUT])
    req = PlanRequest.model_validate({"recipe_id": "wgfmu.fast_bti", "pin_map": pin_map, "dut_profile": "nmos",
                                      "params": {"vg_stress": 2.0, "stress_time": 0.01, **params}})
    plan = Planner(REGISTRY, clock=lambda: T0).plan(req, cfg, engine(cfg))
    assert plan.tier == "needs_confirmation" and plan.rules.confirm_reasons == ["destructive"], plan.summary
    return plan


BIASED = make_plan("body", vb=-0.5)
PLAIN = make_plan("three")
PLANS = {"biased": BIASED, "plain": PLAIN}

MOMENTS = {"open": ("before:open_session", 1), "load": ("before:create_pattern", 1),
           "reference": ("after:execute", 1), "stress": ("after:execute", 2),
           "readback": ("before:measure_value_size", 2), "cleanup": ("before:abort", 1)}
"""Library positions: ``(spy moment, which occurrence)``; ``bias`` and ``between`` are FLEX moments."""
POSITIONS = ("bias", "open", "load", "reference", "stress", "readback", "between", "cleanup")


too_high_level = forcing_wgfmu(GATE, 5.0)  # the gate's envelope is 2 V


E, SSF, KI, EV, TO = WgfmuError, WgfmuSafeStateFailed, KeyboardInterrupt, EnvelopeViolation, TransportTimeout
STUCK = WgfmuDisconnectFails()
LIBRARY_POSITIONS = ("open", "load", "reference", "stress", "readback", "cleanup")
LIBRARY: dict[str, dict[str, Case]] = {
    "wgfmu_error": {"open": Case(sim(WgfmuErrorFault(fn="open_session", code=api.COMMUNICATION_ERROR)), E),
                    "load": Case(sim(WgfmuErrorFault(fn="add_vectors", code=api.PARAMETER_OUT_OF_RANGE)), E),
                    "reference": Case(sim(WgfmuErrorFault(fn="status", code=3050)), E),
                    "stress": Case(sim(WgfmuErrorFault(fn="status", code=3050)), E),
                    "readback": Case(sim(WgfmuErrorFault(fn="measure_values", code=3015)), E),
                    "cleanup": Case(sim(WgfmuErrorFault(fn="disconnect", code=3001)), SSF)},
    "wgfmu_hang": {"open": Case(sim(WgfmuHang(fn="initialize")), E),
                   "load": Case(sim(WgfmuHang(fn="execute")), E),
                   "reference": Case(sim(WgfmuHang(fn="status")), E),
                   "stress": Case(sim(WgfmuHang(fn="status")), E),
                   "readback": Case(sim(WgfmuHang(fn="measure_value_size")), E),
                   "cleanup": Case(sim(WgfmuHang(fn="abort")), SSF)},
    "wgfmu_disconnect_fails": {p: Case(sim(STUCK), SSF, latched=True) for p in LIBRARY_POSITIONS},
    "wgfmu_dll_missing": {"open": Case(sim(WgfmuDllMissing()), E), "load": Case(sim(WgfmuDllMissing())),
                          "reference": Case(sim(WgfmuDllMissing())), "stress": Case(sim(WgfmuDllMissing())),
                          "readback": Case(sim(WgfmuDllMissing())), "cleanup": Case(sim(WgfmuDllMissing()))},
    "keyboard_interrupt": {p: Case(interrupt, KI) for p in LIBRARY_POSITIONS},
    "envelope_violation": {**{p: Case(too_high_level, EV) for p in LIBRARY_POSITIONS if p != "cleanup"},
                           "cleanup": Case(too_high_level, SSF)},
}
"""Library-side faults."""
FLEX: dict[str, dict[str, Case]] = {
    "errx": {"bias": Case(sim(ErrxFault(after_cmd="DV", code=305)), Exception),
             "between": Case(sim(ErrxFault(after_cmd="XE", code=305)), Exception)},
    "timeout": {"bias": Case(sim(TimeoutFault(on="query:ERRX?")), TO),
                "between": Case(sim(TimeoutFault(on="query:ERRX?")), TO)},
}
"""SMU-side faults (``bias``: right before the bulk's ``DV``; ``between``: right before the bulk's ``XE``)."""


def case_for(plan: str, fault: str, position: str) -> Case | None:
    if position in ("bias", "between"):
        return FLEX[fault][position] if plan == "biased" and fault in FLEX else None
    if fault in FLEX:
        return None
    return LIBRARY[fault][position]


CASES = [(plan, fault, position) for plan in PLANS for fault in (*LIBRARY, *FLEX) for position in POSITIONS
         if case_for(plan, fault, position) is not None]


def harness(tmp_path: Path) -> WgHarness:
    return make_wg_harness(tmp_path, noiseless(load_scenario("nmos_bti")))


def test_stress_measure_wgfmu_matrix_is_complete() -> None:
    assert len(CASES) == 2 * 6 * 6 + 2 * 2  # both plans x six library faults x six positions + four SMU-side faults
    assert {"wgfmu_error", "wgfmu_hang", "wgfmu_disconnect_fails", "wgfmu_dll_missing"} <= set(LIBRARY)
    assert len(BIASED.program["runs"]) == 2  # the reference execution, then the stress execution


@pytest.mark.parametrize(("plan", "fault", "position"), CASES)
def test_stress_measure_wgfmu_fault_matrix(plan: str, fault: str, position: str, tmp_path: Path) -> None:
    case = case_for(plan, fault, position)
    assert case is not None
    h = harness(tmp_path)
    if position in ("bias", "between"):
        before_write(h, "DV 5," if position == "bias" else "XE", lambda: case.inject(h))
    else:
        moment, occurrence = MOMENTS[position]
        arm_spy(h, moment, occurrence, lambda: case.inject(h))
    tx, raised, _ = run_kind(h, PLANS[plan], KIND)
    assert_raised(h, raised, case.raises, exact=False)
    assert_cleanup_outcome(h, tx, case)
    assert_plan_wgfmu_invariant(h, tx, PLANS[plan].envelope)
    if case.raises is EV and position != "cleanup":
        assert all(args[1] != 5.0 for name, args in h.spy.calls if name == "dc_force_voltage")


@pytest.mark.parametrize("plan", sorted(PLANS))
def test_stress_measure_wgfmu_clean_run_leaves_both_buses_safe(plan: str, tmp_path: Path) -> None:
    h = harness(tmp_path)
    tx, raised, raw = run_kind(h, PLANS[plan], KIND)
    assert raised is None and tx is not None and isinstance(raw, WgfmuStressAcquisition)
    assert_plan_wgfmu_invariant(h, tx, PLANS[plan].envelope)
    assert tx.cleanup is not None and tx.cleanup.verified == "sim_state"
    assert len(raw.traces) == 2 and raw.kind_result["runs_done"] == 2
    log = [r.command for r in h.sim.instrument.command_log if r.outcome == "ok"]
    if plan == "biased":
        assert tx.wgfmu_phases == ["unlocked (flex_io)"]
        assert log.index("CN 5") < log.index("DV 5,0,-0.5,0.0001") < log.index("XE")
        names = h.spy.names()
        assert names.index("initialize") < names.index("execute")  # the bias follows initialize
    else:
        assert tx.wgfmu_phases == ["unlocked"] and "CN" not in {c.split(" ")[0] for c in log}


def test_stress_measure_wgfmu_tampered_program_is_refused_before_any_level(tmp_path: Path) -> None:
    data = PLAIN.model_dump(mode="json")
    data["program"][SOURCE_PLAN_KEY]["waveform"]["patterns"]["gate_h1"]["vectors"][1][1] = 3.5
    tampered = PlanRecord.model_validate(data)
    h = harness(tmp_path)
    tx, raised, _ = run_kind(h, tampered, KIND)
    assert isinstance(raised, EnvelopeViolation) and raised.reason == "level_exceeds_envelope"
    assert not {"create_pattern", "add_vectors", "connect", "execute"} & set(h.spy.names())
    assert tx is not None
    assert_plan_wgfmu_invariant(h, tx, PLAIN.envelope)


# -- kind system: the WGFMU library self-test and self-calibration ------------------------------------------------


SYSTEM_KIND = SystemKind()
SYSTEM_PLANS = {op: Planner(REGISTRY, clock=lambda: T0).plan(PlanRequest.model_validate(
    {"recipe_id": f"system.{op}", "pin_map": "three", "dut_profile": None, "params": {}}),
    (cfg := bundle(station_profile=lab_station(), pin_maps=[BODY, THREE], duts=[DUT])), engine(cfg))
    for op in ("wgfmu_self_test", "wgfmu_self_cal")}
SYSTEM_CASES = {
    "error": Case(sim(WgfmuErrorFault(fn="self_test", code=api.LIBRARY_ERROR)), E),
    "hang": Case(sim(WgfmuHang(fn="self_test")), E),
    "interrupt": Case(interrupt, KI),
}
"""Library faults during the self-test (no channel is connected, so a stuck RSU relay has nothing to open)."""


@pytest.mark.parametrize("fault", sorted(SYSTEM_CASES))
def test_system_wgfmu_self_test_faults_leave_both_buses_safe(fault: str, tmp_path: Path) -> None:
    plan = SYSTEM_PLANS["wgfmu_self_test"]
    case = SYSTEM_CASES[fault]
    h = harness(tmp_path)
    arm_spy(h, "before:self_test", 1, lambda: case.inject(h))
    tx, raised, _ = run_kind(h, plan, SYSTEM_KIND)
    assert_raised(h, raised, case.raises, exact=False)
    assert_cleanup_outcome(h, tx, case)
    assert_plan_wgfmu_invariant(h, tx, plan.envelope)
    assert not {"create_pattern", "add_vectors", "connect", "execute"} & set(h.spy.names())


@pytest.mark.parametrize("operation", sorted(SYSTEM_PLANS))
def test_system_wgfmu_maintenance_clean_run(operation: str, tmp_path: Path) -> None:
    plan = SYSTEM_PLANS[operation]
    h = harness(tmp_path)
    with h.transaction(envelope=plan.envelope) as tx:
        raw = SYSTEM_KIND.acquire(tx, plan)
    assert raw.ok and raw.kind_result["result"] == 0 and tx.wgfmu_phases == ["unlocked"]
    assert_plan_wgfmu_invariant(h, tx, plan.envelope)
    assert h.sim.instrument.command_log == [] or all(not r.source for r in h.sim.instrument.command_log)
