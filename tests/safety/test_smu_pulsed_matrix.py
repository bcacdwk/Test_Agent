"""Pulsed rows of the fault matrix: the real ``smu_pulsed`` kind runs ``mosfet.idvd_pulsed`` on ``nmos_basic`` (MM 5,
four gate pulse levels, one ``XE`` each, ``PV`` re-programmed between); every cell also checks the written pulse
timing. Tampered pulse programs (level, width, compliance, duty) are refused before any byte is written."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from b1500_test_agent.catalog.kinds._smu_common import AcquisitionError
from b1500_test_agent.catalog.kinds.smu_pulsed import PulsedProgram, SmuPulsedKind
from b1500_test_agent.catalog.planner import Planner
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.driver.errors import FlexParseError
from b1500_test_agent.driver.guard import EnvelopeViolation, OutputGuard
from b1500_test_agent.models.plan import PlanRecord, PlanRequest
from b1500_test_agent.models.policy import TerminalPulse
from b1500_test_agent.models.sim import (
    CleanupFailure,
    ComplianceAt,
    Disconnect,
    ErrxFault,
    GarbageData,
    IgnoreDz,
    InterlockOpen,
    Oscillation,
    TimeoutFault,
)
from b1500_test_agent.session import CleanupUnverified
from b1500_test_agent.transport.base import TransportError, TransportTimeout
from tests.support.matrix import (
    ERRX_CODE,
    NTH,
    arm,
    assert_cleanup_outcome,
    assert_loop_counts,
    assert_raised,
    assert_setup_drain,
    bad_parse_data_nth,
    bad_parse_errx_once,
    counting_hook,
    parse_error,
    raise_now,
    refusal,
    run_case,
    sim,
)
from tests.support.matrix import Case as MatrixCase
from tests.support.plans import T0, bundle, dut, engine, pin_map_exact
from tests.support.repo import REPO_ROOT
from tests.support.safety_harness import Harness, assert_global_invariant, make_harness

pytestmark = pytest.mark.smu

KIND = SmuPulsedKind()
POSITIONS = ("configure", "after_xe", "during_read", "during_cleanup")
FAULTS = ("compliance_at", "errx", "timeout", "garbage_data", "interlock_open", "disconnect", "oscillation",
          "ignore_dz", "cleanup_failure", "keyboard_interrupt", "parser_exception", "envelope_violation")
DRAIN, GATE = 3, 4  # the nmos_basic wiring: gate SMU4, drain SMU3, source on the GNDU
LEVELS = [0.5, 1.0, 1.5, 2.0]

REGISTRY = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)
PULSE_MAP = pin_map_exact("pulsed-3t", {"gate": GATE, "drain": DRAIN, "source": "GNDU"})
_BASE_DUT = dut("pulsed-3t")
PULSE_DUT = _BASE_DUT.model_copy(update={"terminals": {
    **_BASE_DUT.terminals,
    "gate": _BASE_DUT.terminals["gate"].model_copy(update={"pulse": TerminalPulse(
        max_abs_v=3.0, max_width_s=2.0, max_duty=0.5, max_count=100000)}),
}})


def pulsed_plan(**params: object) -> PlanRecord:
    cfg = bundle(pin_maps=[PULSE_MAP], duts=[PULSE_DUT])
    req = PlanRequest.model_validate({"recipe_id": "mosfet.idvd_pulsed", "pin_map": "pulsed-3t",
                                      "dut_profile": "pulsed-3t",
                                      "params": {"vg_levels": LEVELS, "vd_stop": 1.0, "vd_points": 5, **params}})
    plan = Planner(REGISTRY, clock=lambda: T0).plan(req, cfg, engine(cfg))
    assert plan.tier == "ok", plan.summary
    return plan


PLAN = pulsed_plan()
TRIGGERS = len(LEVELS)
HOOK = counting_hook("MM ", NTH)


@dataclass(frozen=True)
class Case(MatrixCase):
    """``blocks``: triggers read when the body completes (``None`` when it raises)."""

    errors: tuple[int, ...] | None = ()
    blocks: int | None = TRIGGERS


def tampered_setup(**pulse_changes: object) -> object:
    program = PulsedProgram.load(PLAN.program)
    pulse = program.setup.pulses[0].model_copy(update=pulse_changes)
    return program.setup.model_copy(update={"pulses": (pulse,)})


def buggy_pulse(h: Harness, _mp: pytest.MonkeyPatch) -> None:
    """A deliberately buggy kind re-programs a 3.5 V gate pulse (envelope 2 V): refused before writing."""
    assert h.tx is not None
    h.tx.driver.pulsed_update(tampered_setup(peak=3.5))  # type: ignore[arg-type]


violation = refusal(lambda: OutputGuard(PLAN.envelope).check(GATE, "V", 3.5, 1e-4))

C, A, R, X = "configure", "after_xe", "during_read", "cleanup"

PULSED: dict[tuple[str, str], Case] = {
    # compliance at staircase step 0 of the first trigger (WM abort, the loop stops), of the third trigger (injected
    # mid-loop: the second was evaluated at its XE), on the unmeasured gate (T on the drain), none (cleanup)
    ("compliance_at", "configure"): Case(C, sim(ComplianceAt(step=0, ch=DRAIN)), blocks=1),
    ("compliance_at", "after_xe"): Case(A, sim(ComplianceAt(step=0, ch=DRAIN)), blocks=3),
    ("compliance_at", "during_read"): Case(R, sim(ComplianceAt(step=0, ch=GATE)), blocks=3),
    ("compliance_at", "during_cleanup"): Case(X, sim(ComplianceAt(step=0, ch=DRAIN))),
    # an error after MM (the setup drain aborts before any XE), after the third XE (drained before the fourth
    # trigger), after DZ / CL in the cleanup (drained into the cleanup report)
    ("errx", "configure"): Case(C, sim(ErrxFault(after_cmd="MM", code=ERRX_CODE)), raises=AcquisitionError,
                                blocks=None),
    ("errx", "after_xe"): Case(A, sim(ErrxFault(after_cmd="XE", code=ERRX_CODE)), raises=AcquisitionError,
                               blocks=None),
    ("errx", "during_read"): Case(R, sim(ErrxFault(after_cmd="DZ", code=ERRX_CODE)), errors=(ERRX_CODE,)),
    ("errx", "during_cleanup"): Case(X, sim(ErrxFault(after_cmd="CL", code=ERRX_CODE)), errors=(ERRX_CODE,)),
    ("timeout", "configure"): Case(C, sim(TimeoutFault(on="MM")), raises=TransportTimeout, blocks=None),
    ("timeout", "after_xe"): Case(A, sim(TimeoutFault(on="XE")), raises=TransportTimeout, blocks=None),
    ("timeout", "during_read"): Case(R, sim(TimeoutFault(on="read")), raises=TransportTimeout, blocks=None),
    ("timeout", "during_cleanup"): Case(X, sim(TimeoutFault(on="DZ"))),
    ("garbage_data", "configure"): Case(C, sim(GarbageData(at_step=0)), raises=FlexParseError, blocks=None),
    ("garbage_data", "after_xe"): Case(A, sim(GarbageData(at_step=0)), raises=FlexParseError, blocks=None),
    ("garbage_data", "during_read"): Case(R, sim(GarbageData(at_step=0)), raises=FlexParseError, blocks=None),
    ("garbage_data", "during_cleanup"): Case(X, sim(GarbageData(at_step=0))),
    ("interlock_open", "configure"): Case(C, sim(InterlockOpen())),
    ("interlock_open", "after_xe"): Case(A, sim(InterlockOpen(at_step=0))),
    ("interlock_open", "during_read"): Case(R, sim(InterlockOpen())),
    ("interlock_open", "during_cleanup"): Case(X, sim(InterlockOpen())),
    ("disconnect", "configure"): Case(C, sim(Disconnect(after_writes=1)), raises=TransportError, latched=True,
                                      blocks=None),
    ("disconnect", "after_xe"): Case(A, sim(Disconnect(after_writes=0)), raises=TransportError, latched=True,
                                     blocks=None),
    ("disconnect", "during_read"): Case(R, sim(Disconnect(after_writes=0)), raises=TransportError, latched=True,
                                        blocks=None),
    ("disconnect", "during_cleanup"): Case(X, sim(Disconnect(after_writes=1)), raises=CleanupUnverified,
                                           latched=True),
    ("oscillation", "configure"): Case(C, sim(Oscillation(steps=[0])), blocks=1),
    ("oscillation", "after_xe"): Case(A, sim(Oscillation(steps=[0])), blocks=3),
    ("oscillation", "during_read"): Case(R, sim(Oscillation(steps=[0])), blocks=3),
    ("oscillation", "during_cleanup"): Case(X, sim(Oscillation())),
    ("ignore_dz", "configure"): Case(C, sim(IgnoreDz()), raises=CleanupUnverified, latched=True),
    ("ignore_dz", "after_xe"): Case(A, sim(IgnoreDz()), raises=CleanupUnverified, latched=True),
    ("ignore_dz", "during_read"): Case(R, sim(IgnoreDz()), raises=CleanupUnverified, latched=True),
    ("ignore_dz", "during_cleanup"): Case(X, sim(IgnoreDz()), raises=CleanupUnverified, latched=True),
    ("cleanup_failure", "configure"): Case(C, sim(CleanupFailure(count=1))),
    ("cleanup_failure", "after_xe"): Case(A, sim(CleanupFailure(count=2))),
    ("cleanup_failure", "during_read"): Case(R, sim(CleanupFailure()), raises=CleanupUnverified, latched=True),
    ("cleanup_failure", "during_cleanup"): Case(X, sim(CleanupFailure()), raises=CleanupUnverified, latched=True),
    ("keyboard_interrupt", "configure"): Case(C, raise_now(KeyboardInterrupt), raises=KeyboardInterrupt,
                                              blocks=None),
    ("keyboard_interrupt", "after_xe"): Case(A, raise_now(KeyboardInterrupt), raises=KeyboardInterrupt,
                                             blocks=None),
    ("keyboard_interrupt", "during_read"): Case(R, raise_now(KeyboardInterrupt), raises=KeyboardInterrupt,
                                                blocks=None),
    ("keyboard_interrupt", "during_cleanup"): Case(X, arm(KeyboardInterrupt), raises=KeyboardInterrupt),
    ("parser_exception", "configure"): Case(C, raise_now(parse_error), raises=FlexParseError, blocks=None),
    ("parser_exception", "after_xe"): Case(A, raise_now(parse_error), raises=FlexParseError, blocks=None),
    ("parser_exception", "during_read"): Case("setup", bad_parse_data_nth, raises=FlexParseError, blocks=None),
    ("parser_exception", "during_cleanup"): Case(X, bad_parse_errx_once),
    ("envelope_violation", "configure"): Case(C, buggy_pulse, raises=EnvelopeViolation, blocks=None),
    ("envelope_violation", "after_xe"): Case(A, buggy_pulse, raises=EnvelopeViolation, blocks=None),
    ("envelope_violation", "during_read"): Case(R, buggy_pulse, raises=EnvelopeViolation, blocks=None),
    ("envelope_violation", "during_cleanup"): Case(X, arm(violation)),
}


def test_pulsed_matrix_is_complete() -> None:
    assert set(PULSED) == {(f, p) for f in FAULTS for p in POSITIONS}


def test_the_plan_pulses_the_gate_once_per_staircase_step() -> None:
    assert [line.split()[0] for line in PLAN.flex_preview if line.split()[0] in ("PT", "WV", "PV", "XE")] == [
        "PT", "WV", "PV", "XE", "PV", "XE", "PV", "XE", "PV", "XE"]
    pulse = PLAN.envelope.channels[GATE].pulse
    assert pulse is not None and pulse.max_abs_v_dut == 2.0 and pulse.max_count == 5
    assert (pulse.min_width_s, pulse.max_width_s, pulse.max_duty) == (1e-3, 1e-3, 0.05)


def assert_timing_within_the_pulse_envelope(h: Harness) -> None:
    """Every PT that reached the instrument lies inside the gate's compiled pulse envelope (width, duty)."""
    pulse = PLAN.envelope.channels[GATE].pulse
    assert pulse is not None
    for record in h.log:
        if record.mnemonic == "PT":
            width, period = float(record.args[1]), float(record.args[2])
            assert pulse.min_width_s <= width <= pulse.max_width_s and width / period <= pulse.max_duty


@pytest.mark.parametrize("position", POSITIONS)
@pytest.mark.parametrize("fault", FAULTS)
def test_pulsed_fault_matrix(fault: str, position: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = PULSED[(fault, position)]
    h = make_harness(tmp_path, hook_type=HOOK)
    result, raised = run_case(h, case, lambda tx: KIND.acquire(tx, PLAN), monkeypatch, envelope=PLAN.envelope,
                              intent="pulsed safety run")
    assert_global_invariant(h, envelope=PLAN.envelope)
    assert_timing_within_the_pulse_envelope(h)
    assert_raised(h, raised, case.raises)
    assert_cleanup_outcome(h, h.tx, case)
    if not case.latched:
        assert all(state.mode == "V" and state.voltage == 0.0 for state in h.sim.instrument.outputs().values())
    if case.raises is None or case.raises is CleanupUnverified:
        assert_loop_counts(h, result, case.blocks, TRIGGERS, "triggers")
        if case.blocks < TRIGGERS:
            assert "were not run" in str(result.kind_result["stop_reason"])
            assert len(KIND.to_table(result, PLAN)) == case.blocks * 5
    if isinstance(raised, AcquisitionError):
        assert_setup_drain(h, raised, position)


@pytest.mark.parametrize(("changes", "reason"), [
    ({"peak": 3.5}, "level_exceeds_envelope"),
    ({"width": 4e-4}, "pulse_width_outside_envelope"),
    ({"comp": 1e-3}, "compliance_exceeds_envelope"),
])
def test_tampered_pulse_programs_never_reach_the_instrument(changes: dict[str, object], reason: str,
                                                            tmp_path: Path) -> None:
    h = make_harness(tmp_path, hook_type=HOOK)
    with pytest.raises(EnvelopeViolation) as info, h.transaction(envelope=PLAN.envelope, intent="tamper") as tx:
        h.tx = tx
        tx.driver.pulsed_setup(tampered_setup(**changes))  # type: ignore[arg-type]
    assert info.value.reason == reason
    assert not any(r.mnemonic in ("PV", "PT", "MM") for r in h.log)
    assert_global_invariant(h, envelope=PLAN.envelope)


def test_a_duty_above_the_envelope_is_refused(tmp_path: Path) -> None:
    program = PulsedProgram.load(PLAN.program)
    h = make_harness(tmp_path, hook_type=HOOK)
    with pytest.raises(EnvelopeViolation) as info, h.transaction(envelope=PLAN.envelope, intent="tamper") as tx:
        tx.driver.pulsed_setup(program.setup.model_copy(update={"period": 0.005}))
    assert info.value.reason == "duty_exceeds_envelope" and not any(r.mnemonic == "PT" for r in h.log)
