"""Stress-measure rows of the fault matrix (plus ``breakdown_at``): the real ``stress_measure`` kind runs
``reliability.bti_sms`` on ``nmos_bti`` (gate stress 2 V, eleven checkpoints R0 H1 R1 ... H5 R5, one ``XE`` each); a
flagged hold or read ends the run. Tampered stresses and an unplanned route never reach the instrument."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from b1500_test_agent.catalog.blocks import RouteStep, apply_routes
from b1500_test_agent.catalog.kinds._smu_common import AcquisitionError
from b1500_test_agent.catalog.kinds.stress_measure import StressMeasureKind, StressProgram
from b1500_test_agent.catalog.planner import Planner
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.driver.errors import FlexParseError
from b1500_test_agent.driver.guard import EnvelopeViolation, OutputGuard
from b1500_test_agent.models.plan import PlanRecord, PlanRequest
from b1500_test_agent.models.routing import Route, SwitchPort, SwitchSpec
from b1500_test_agent.models.sim import (
    BreakdownAt,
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
    assert_raised,
    bad_parse_data_nth,
    bad_parse_errx_once,
    counting_hook,
    forcing,
    parse_error,
    raise_now,
    refusal,
    run_case,
    sim,
)
from tests.support.matrix import Case as MatrixCase
from tests.support.plans import T0, bundle, dut, engine, pin_map
from tests.support.repo import REPO_ROOT
from tests.support.safety_harness import assert_global_invariant, make_harness
from tests.support.scenarios import load_scenario, noiseless
from tests.support.selector_wiring import SEL1

pytestmark = pytest.mark.smu

KIND = StressMeasureKind()
POSITIONS = ("configure", "after_xe", "during_read", "during_cleanup")
FAULTS = ("compliance_at", "errx", "timeout", "garbage_data", "interlock_open", "disconnect", "oscillation",
          "ignore_dz", "cleanup_failure", "keyboard_interrupt", "parser_exception", "envelope_violation",
          "breakdown_at")
GATE, DRAIN = 4, 3  # the nmos_bti wiring
SCENARIO = noiseless(load_scenario("nmos_bti"))
OPS = 11
READ_STEPS = 35


def stress_plan() -> PlanRecord:
    registry = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)
    cfg = bundle(pin_maps=[pin_map(gate=GATE, drain=DRAIN)], duts=[dut()])
    req = PlanRequest.model_validate({
        "recipe_id": "reliability.bti_sms", "pin_map": "mosfet-4t", "dut_profile": "nmos-generic",
        "params": {"vg_stress": 2.0, "stress_time": 30.0, "reads_per_decade": 1, "recovery_time": 10.0}})
    plan = Planner(registry, clock=lambda: T0).plan(req, cfg, engine(cfg))
    assert plan.tier == "needs_confirmation" and set(plan.rules.confirm_reasons) == {"destructive"}
    assert len(StressProgram.model_validate(plan.program).timeline()) == OPS
    return plan


PLAN = stress_plan()
HOOK = counting_hook("MT ", NTH)  # configure: the first hold's setup, after the reference read


@dataclass(frozen=True)
class Case(MatrixCase):
    """``ops``: reads + hold blocks done when the body completes (``None`` when it raises); ``stop``: the run
    reported a stop reason."""

    errors: tuple[int, ...] | None = ()
    ops: int | None = OPS
    stop: bool = False


buggy_50v = forcing(GATE, 50.0, 1e-6)  # the stressed gate's envelope is 2 V
violation = refusal(lambda: OutputGuard(PLAN.envelope).check(GATE, "V", 50.0, 1e-6))

C, A, R, X = "configure", "after_xe", "during_read", "cleanup"

STRESS: dict[tuple[str, str], Case] = {
    # compliance on the gate: the first hold block's sample (stops there), step 5 / 10 of the first stress read
    ("compliance_at", "configure"): Case(C, sim(ComplianceAt(step=0, ch=GATE)), ops=2, stop=True),
    ("compliance_at", "after_xe"): Case(A, sim(ComplianceAt(step=5, ch=GATE)), ops=3, stop=True),
    ("compliance_at", "during_read"): Case(R, sim(ComplianceAt(step=10, ch=GATE)), ops=3, stop=True),
    ("compliance_at", "during_cleanup"): Case(X, sim(ComplianceAt(step=0, ch=GATE))),
    # an error after MT (the hold drain aborts before its XE), after the next XE (caught before the next hold), after
    # DZ / CL in the cleanup (drained into the cleanup report)
    ("errx", "configure"): Case(C, sim(ErrxFault(after_cmd="MT", code=ERRX_CODE)), raises=AcquisitionError, ops=None),
    ("errx", "after_xe"): Case(A, sim(ErrxFault(after_cmd="XE", code=ERRX_CODE)), raises=AcquisitionError, ops=None),
    ("errx", "during_read"): Case(R, sim(ErrxFault(after_cmd="DZ", code=ERRX_CODE)), errors=(ERRX_CODE,)),
    ("errx", "during_cleanup"): Case(X, sim(ErrxFault(after_cmd="CL", code=ERRX_CODE)), errors=(ERRX_CODE,)),
    # MT hangs; the next XE never completes; the hold block's read times out; DZ hangs in the cleanup (retried)
    ("timeout", "configure"): Case(C, sim(TimeoutFault(on="MT")), raises=TransportTimeout, ops=None),
    ("timeout", "after_xe"): Case(A, sim(TimeoutFault(on="XE")), raises=TransportTimeout, ops=None),
    ("timeout", "during_read"): Case(R, sim(TimeoutFault(on="read")), raises=TransportTimeout, ops=None),
    ("timeout", "during_cleanup"): Case(X, sim(TimeoutFault(on="DZ"))),
    # an unparsable element: the hold sample, step 5 / 10 of the first stress read, none (cleanup)
    ("garbage_data", "configure"): Case(C, sim(GarbageData(at_step=0)), raises=FlexParseError, ops=None),
    ("garbage_data", "after_xe"): Case(A, sim(GarbageData(at_step=5)), raises=FlexParseError, ops=None),
    ("garbage_data", "during_read"): Case(R, sim(GarbageData(at_step=10)), raises=FlexParseError, ops=None),
    ("garbage_data", "during_cleanup"): Case(X, sim(GarbageData(at_step=0))),
    # the interlock opens (no effect at 2 V; STB bit 3 stays clear: an event, PG p76 (1-56))
    ("interlock_open", "configure"): Case(C, sim(InterlockOpen())),
    ("interlock_open", "after_xe"): Case(A, sim(InterlockOpen(at_step=5))),
    ("interlock_open", "during_read"): Case(R, sim(InterlockOpen())),
    ("interlock_open", "during_cleanup"): Case(X, sim(InterlockOpen())),
    # the link drops: before MT, right after the second XE, before the second read, after the first cleanup write
    ("disconnect", "configure"): Case(C, sim(Disconnect(after_writes=1)), raises=TransportError, latched=True,
                                      ops=None),
    ("disconnect", "after_xe"): Case(A, sim(Disconnect(after_writes=0)), raises=TransportError, latched=True,
                                     ops=None),
    ("disconnect", "during_read"): Case(R, sim(Disconnect(after_writes=0)), raises=TransportError, latched=True,
                                        ops=None),
    ("disconnect", "during_cleanup"): Case(X, sim(Disconnect(after_writes=1)), raises=CleanupUnverified,
                                           latched=True),
    # oscillation: the hold sample (stops there), step 5 / 10 of the first stress read, every later step (none left)
    ("oscillation", "configure"): Case(C, sim(Oscillation(steps=[0])), ops=2, stop=True),
    ("oscillation", "after_xe"): Case(A, sim(Oscillation(steps=[5])), ops=3, stop=True),
    ("oscillation", "during_read"): Case(R, sim(Oscillation(steps=[10])), ops=3, stop=True),
    ("oscillation", "during_cleanup"): Case(X, sim(Oscillation())),
    # stuck outputs: verification must fail and latch
    ("ignore_dz", "configure"): Case(C, sim(IgnoreDz()), raises=CleanupUnverified, latched=True),
    ("ignore_dz", "after_xe"): Case(A, sim(IgnoreDz()), raises=CleanupUnverified, latched=True),
    ("ignore_dz", "during_read"): Case(R, sim(IgnoreDz()), raises=CleanupUnverified, latched=True),
    ("ignore_dz", "during_cleanup"): Case(X, sim(IgnoreDz()), raises=CleanupUnverified, latched=True),
    # DZ/CL writes time out: once (retry succeeds), twice (retry succeeds), always (latch)
    ("cleanup_failure", "configure"): Case(C, sim(CleanupFailure(count=1))),
    ("cleanup_failure", "after_xe"): Case(A, sim(CleanupFailure(count=2))),
    ("cleanup_failure", "during_read"): Case(R, sim(CleanupFailure()), raises=CleanupUnverified, latched=True),
    ("cleanup_failure", "during_cleanup"): Case(X, sim(CleanupFailure()), raises=CleanupUnverified, latched=True),
    # host side: Ctrl-C before the first hold, after its trigger, in its read, inside cleanup
    ("keyboard_interrupt", "configure"): Case(C, raise_now(KeyboardInterrupt), raises=KeyboardInterrupt, ops=None),
    ("keyboard_interrupt", "after_xe"): Case(A, raise_now(KeyboardInterrupt), raises=KeyboardInterrupt, ops=None),
    ("keyboard_interrupt", "during_read"): Case(R, raise_now(KeyboardInterrupt), raises=KeyboardInterrupt,
                                                ops=None),
    ("keyboard_interrupt", "during_cleanup"): Case(X, arm(KeyboardInterrupt), raises=KeyboardInterrupt),
    ("parser_exception", "configure"): Case(C, raise_now(parse_error), raises=FlexParseError, ops=None),
    ("parser_exception", "after_xe"): Case(A, raise_now(parse_error), raises=FlexParseError, ops=None),
    ("parser_exception", "during_read"): Case("setup", bad_parse_data_nth, raises=FlexParseError, ops=None),
    ("parser_exception", "during_cleanup"): Case(X, bad_parse_errx_once),
    # a buggy kind requests 50 V: refused by the guard before any byte is written
    ("envelope_violation", "configure"): Case(C, buggy_50v, raises=EnvelopeViolation, ops=None),
    ("envelope_violation", "after_xe"): Case(A, buggy_50v, raises=EnvelopeViolation, ops=None),
    ("envelope_violation", "during_read"): Case(R, buggy_50v, raises=EnvelopeViolation, ops=None),
    ("envelope_violation", "during_cleanup"): Case(X, arm(violation)),
    # the gate oxide breaks: at the first hold sample (gate compliance: stop), 10 s after the second hold's sample
    # (inside the third hold: stop there), 25 s after it (inside the second recovery hold at 0 V: no current; the
    # last read then sweeps the broken gate into compliance), never (no sampling after the body)
    ("breakdown_at", "configure"): Case(C, sim(BreakdownAt(t_s=0.0)), ops=2, stop=True),
    ("breakdown_at", "after_xe"): Case(A, sim(BreakdownAt(t_s=10.0)), ops=6, stop=True),
    ("breakdown_at", "during_read"): Case(R, sim(BreakdownAt(t_s=25.0)), ops=OPS, stop=True),
    ("breakdown_at", "during_cleanup"): Case(X, sim(BreakdownAt(t_s=0.0))),
}


def test_stress_matrix_is_complete() -> None:
    assert set(STRESS) == {(f, p) for f in FAULTS for p in POSITIONS}


@pytest.mark.parametrize("position", POSITIONS)
@pytest.mark.parametrize("fault", FAULTS)
def test_stress_measure_fault_matrix(fault: str, position: str, tmp_path: Path,
                                     monkeypatch: pytest.MonkeyPatch) -> None:
    case = STRESS[(fault, position)]
    h = make_harness(tmp_path, SCENARIO, hook_type=HOOK)
    result, raised = run_case(h, case, lambda tx: KIND.acquire(tx, PLAN), monkeypatch, envelope=PLAN.envelope,
                              intent="stress-measure safety run")
    assert_global_invariant(h, envelope=PLAN.envelope)
    assert_raised(h, raised, case.raises)
    assert_cleanup_outcome(h, h.tx, case)
    if case.raises is None or case.raises is CleanupUnverified:
        assert result is not None and case.ops is not None
        kind_result = result.kind_result
        assert len(result.blocks) == case.ops == kind_result["reads_done"] + kind_result["holds_done"]
        assert (kind_result["reads_planned"], kind_result["holds_planned"]) == (6, 5)
        assert kind_result["stopped_early"] is (case.ops < OPS)
        assert bool(kind_result["stop_reason"]) is case.stop
        assert len(h.run.raw) == case.ops
        assert sum(r.mnemonic == "XE" and r.outcome == "ok" for r in h.log) == case.ops
        table = KIND.to_table(result, PLAN)
        reads = int(kind_result["reads_done"])  # type: ignore[arg-type]
        assert len(table) == reads * READ_STEPS + int(kind_result["holds_done"])  # type: ignore[arg-type]
        if case.stop:
            flagged = table[(table["gate_I_status"] != "N") | (table["drain_I_status"] != "N")]
            assert not flagged.empty and flagged["cycle"].iloc[0] == table["cycle"].iloc[-1]
        else:
            assert (table["gate_I_status"] == "N").all() and (table["drain_I_status"] == "N").all()
    if isinstance(raised, AcquisitionError):
        assert [e.code for e in raised.errors] == [ERRX_CODE]


def test_clean_stress_run_sends_exactly_the_flex_preview(tmp_path: Path) -> None:
    h = make_harness(tmp_path, SCENARIO, hook_type=HOOK)
    with h.transaction(envelope=PLAN.envelope) as tx:
        result = KIND.acquire(tx, PLAN)
    assert_global_invariant(h, envelope=PLAN.envelope)
    writes = [r.command for r in h.log if not r.mnemonic.endswith("?") and r.outcome == "ok"]
    assert writes[:len(PLAN.flex_preview)] == PLAN.flex_preview
    assert writes[len(PLAN.flex_preview):] == ["DZ", "CL"]  # then the transaction's cleanup
    assert result.kind_result["reads_done"] == 6 and result.kind_result["stopped_early"] is False
    dut = h.sim.instrument.circuit.devices["dut"]
    assert dut.bti_dv > 0 and dut.bti_recovering  # stressed for 30 s, then recovering
    assert not h.sim.instrument.circuit.devices["gox"].broken


def test_a_tampered_stress_above_the_envelope_never_reaches_the_instrument(tmp_path: Path) -> None:
    """The plan program is edited to stress the gate at 2.9 V (envelope 2 V): the guard refuses that ``DV`` after the
    reference read, before the first hold, and the transaction cleans up."""
    program = dict(PLAN.program)
    stress = [dict(o) for o in program["stress"]]  # type: ignore[union-attr]
    stress = [{**o, "level": 2.9} if o["role"] == "gate" else o for o in stress]
    tampered = PLAN.model_copy(update={"program": {**program, "stress": stress}})
    h = make_harness(tmp_path, SCENARIO, hook_type=HOOK)
    with pytest.raises(EnvelopeViolation), h.transaction(envelope=PLAN.envelope) as tx:
        KIND.acquire(tx, tampered)
    assert_global_invariant(h, envelope=PLAN.envelope)
    assert sum(r.mnemonic == "XE" for r in h.log) == 1  # the reference read only
    assert not [r for r in h.log if r.mnemonic == "DV" and r.args[0] == str(GATE) and float(r.args[2]) > 2.0]
    assert h.sim.instrument.circuit.devices["dut"].bti_dv == 0.0


def test_a_route_outside_the_plan_never_reaches_the_instrument(tmp_path: Path) -> None:
    """``apply_routes`` sets routes through ``Transaction.apply_routes`` and the guard: a route that is neither
    the plan's nor the switch's rest state is refused before ``SAP``/``ERSSP`` (the plan has no routes, so any
    non-rest path is refused); a switch kind without this path (RSU) is refused before any I/O."""
    asu4 = SwitchSpec(id="ASU4", kind="asu", present=True, rest="smu",
                      ports={"OUT": SwitchPort(index=GATE, inputs={"smu": GATE})})
    h = make_harness(tmp_path, SCENARIO, hook_type=HOOK, switches=[asu4, SEL1])
    step = RouteStep(route=Route(switch="ASU4", output="OUT", state="cmu"), switch_kind="asu", index=GATE)
    with pytest.raises(EnvelopeViolation), h.transaction(envelope=PLAN.envelope) as tx:
        apply_routes(tx, [step])
    assert_global_invariant(h, envelope=PLAN.envelope)
    with pytest.raises(EnvelopeViolation), h.transaction(envelope=PLAN.envelope) as tx:
        apply_routes(tx, [RouteStep(route=Route(switch="SEL1", output="OUT1", state="pgu"),
                                    switch_kind="selector_16440a", index=0)])
    assert not [r for r in h.log if r.mnemonic == "SAP"]
    assert not [r for r in h.log if r.mnemonic == "ERSSP" and not r.command.endswith(",0")]  # only the cleanup's rests
    with pytest.raises(ValueError, match="no driver path"), h.transaction(envelope=PLAN.envelope) as tx:
        apply_routes(tx, [RouteStep(route=Route(switch="RSU201", output="OUT", state="wgfmu"),
                                    switch_kind="rsu", index=201)])
