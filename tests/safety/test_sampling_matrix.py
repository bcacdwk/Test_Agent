"""Sampling rows of the fault matrix (plus ``breakdown_at``): the real ``smu_sampling`` kind runs
``reliability.tddb_cvs`` on ``dielectric_tddb`` (gate stress 4.5 V, 101 samples in five ``MM 10`` blocks); a block
with a flagged sample ends the chain (automatic abort, MSC 2). Tampered stresses never reach the instrument."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.catalog.kinds._smu_common import AcquisitionError
from b1500_test_agent.catalog.kinds.smu_sampling import SamplingProgram, SmuSamplingKind
from b1500_test_agent.catalog.planner import Planner
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.driver.errors import FlexParseError
from b1500_test_agent.driver.guard import EnvelopeViolation, OutputGuard
from b1500_test_agent.models.plan import PlanRecord, PlanRequest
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
    assert_loop_counts,
    assert_raised,
    assert_setup_drain,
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

pytestmark = pytest.mark.smu

KIND = SmuSamplingKind()
POSITIONS = ("configure", "after_xe", "during_read", "during_cleanup")
FAULTS = ("compliance_at", "errx", "timeout", "garbage_data", "interlock_open", "disconnect", "oscillation",
          "ignore_dz", "cleanup_failure", "keyboard_interrupt", "parser_exception", "envelope_violation",
          "breakdown_at")
GATE = 4  # the dielectric_tddb wiring: gate electrode on SMU4 (HRSMU), substrate on the GNDU
SCENARIO = noiseless(load_scenario("dielectric_tddb"))


def sampling_plan() -> PlanRecord:
    registry = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)
    cfg = bundle(pin_maps=[pin_map(gate=GATE, drain=None)],
                 duts=[dut("dielectric-generic", "dielectric", gate=(6.0, 1e-2), bulk=(1.0, 1e-2))])
    req = PlanRequest.model_validate({
        "recipe_id": "reliability.tddb_cvs", "pin_map": "mosfet-4t", "dut_profile": "dielectric-generic",
        "params": {"v_stress": 4.5, "duration": 100.0, "interval": 1.0}})
    plan = Planner(registry, clock=lambda: T0).plan(req, cfg, engine(cfg))
    assert plan.tier == "needs_confirmation" and set(plan.rules.confirm_reasons) == {"destructive"}
    assert [b["number"] for b in plan.program["blocks"]] == [25, 25, 25, 25, 1]  # type: ignore[index]
    return plan


PLAN = sampling_plan()
BLOCKS = 5
HOOK = counting_hook("MT ", NTH)  # configure: the sampling setup; a mid-loop fault acts on the third block


@dataclass(frozen=True)
class Case(MatrixCase):
    """``blocks``: blocks read when the body completes (``None`` when it raises)."""

    errors: tuple[int, ...] | None = ()
    blocks: int | None = BLOCKS


buggy_50v = forcing(GATE, 50.0, 1e-3)  # the stressed gate's envelope is 4.5 V
violation = refusal(lambda: OutputGuard(PLAN.envelope).check(GATE, "V", 50.0, 1e-3))

C, A, R, X = "configure", "after_xe", "during_read", "cleanup"

SAMPLING: dict[tuple[str, str], Case] = {
    # compliance at the first sample of every block (the first block aborts), at sample 5 / 10 of the third block
    ("compliance_at", "configure"): Case(C, sim(ComplianceAt(step=0, ch=GATE)), blocks=1),
    ("compliance_at", "after_xe"): Case(A, sim(ComplianceAt(step=5, ch=GATE)), blocks=3),
    ("compliance_at", "during_read"): Case(R, sim(ComplianceAt(step=10, ch=GATE)), blocks=3),
    ("compliance_at", "during_cleanup"): Case(X, sim(ComplianceAt(step=0, ch=GATE))),
    # an error after MT (setup drain aborts before any XE), after the third XE... caught before the fourth block,
    # after DZ / CL in the cleanup (drained into the cleanup report)
    ("errx", "configure"): Case(C, sim(ErrxFault(after_cmd="MT", code=ERRX_CODE)), raises=AcquisitionError,
                                blocks=None),
    ("errx", "after_xe"): Case(A, sim(ErrxFault(after_cmd="XE", code=ERRX_CODE)), raises=AcquisitionError,
                               blocks=None),
    ("errx", "during_read"): Case(R, sim(ErrxFault(after_cmd="DZ", code=ERRX_CODE)), errors=(ERRX_CODE,)),
    ("errx", "during_cleanup"): Case(X, sim(ErrxFault(after_cmd="CL", code=ERRX_CODE)), errors=(ERRX_CODE,)),
    # MT hangs; the third XE never completes; the second data read times out; DZ hangs in the cleanup
    ("timeout", "configure"): Case(C, sim(TimeoutFault(on="MT")), raises=TransportTimeout, blocks=None),
    ("timeout", "after_xe"): Case(A, sim(TimeoutFault(on="XE")), raises=TransportTimeout, blocks=None),
    ("timeout", "during_read"): Case(R, sim(TimeoutFault(on="read")), raises=TransportTimeout, blocks=None),
    ("timeout", "during_cleanup"): Case(X, sim(TimeoutFault(on="DZ"))),
    # unparsable element in the first block, in the third block, none (cleanup)
    ("garbage_data", "configure"): Case(C, sim(GarbageData(at_step=0)), raises=FlexParseError, blocks=None),
    ("garbage_data", "after_xe"): Case(A, sim(GarbageData(at_step=5)), raises=FlexParseError, blocks=None),
    ("garbage_data", "during_read"): Case(R, sim(GarbageData(at_step=10)), raises=FlexParseError, blocks=None),
    ("garbage_data", "during_cleanup"): Case(X, sim(GarbageData(at_step=0))),
    # the interlock opens (no effect below 42 V; STB bit 3 stays clear: an event, PG p76 (1-56))
    ("interlock_open", "configure"): Case(C, sim(InterlockOpen())),
    ("interlock_open", "after_xe"): Case(A, sim(InterlockOpen(at_step=5))),
    ("interlock_open", "during_read"): Case(R, sim(InterlockOpen())),
    ("interlock_open", "during_cleanup"): Case(X, sim(InterlockOpen())),
    # the link drops: before MT, right after the second XE, before the second read, after the first cleanup write
    ("disconnect", "configure"): Case(C, sim(Disconnect(after_writes=1)), raises=TransportError, latched=True,
                                      blocks=None),
    ("disconnect", "after_xe"): Case(A, sim(Disconnect(after_writes=0)), raises=TransportError, latched=True,
                                     blocks=None),
    ("disconnect", "during_read"): Case(R, sim(Disconnect(after_writes=0)), raises=TransportError, latched=True,
                                        blocks=None),
    ("disconnect", "during_cleanup"): Case(X, sim(Disconnect(after_writes=1)), raises=CleanupUnverified,
                                           latched=True),
    # oscillation in the first block (aborts), in the third block, at every later sample (none left)
    ("oscillation", "configure"): Case(C, sim(Oscillation(steps=[0])), blocks=1),
    ("oscillation", "after_xe"): Case(A, sim(Oscillation(steps=[5])), blocks=3),
    ("oscillation", "during_read"): Case(R, sim(Oscillation(steps=[10])), blocks=3),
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
    # host side: Ctrl-C before the sampling setup, between blocks, in the second read, inside cleanup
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
    # a buggy kind requests 50 V: refused by the guard before any byte is written
    ("envelope_violation", "configure"): Case(C, buggy_50v, raises=EnvelopeViolation, blocks=None),
    ("envelope_violation", "after_xe"): Case(A, buggy_50v, raises=EnvelopeViolation, blocks=None),
    ("envelope_violation", "during_read"): Case(R, buggy_50v, raises=EnvelopeViolation, blocks=None),
    ("envelope_violation", "during_cleanup"): Case(X, arm(violation)),
    # the dielectric breaks: at the first sample, 10 s into the third block, 30 s after the third block's start
    # (inside the fourth), never (no sampling after the body); the automatic abort ends the chain
    ("breakdown_at", "configure"): Case(C, sim(BreakdownAt(t_s=0.0)), blocks=1),
    ("breakdown_at", "after_xe"): Case(A, sim(BreakdownAt(t_s=10.0)), blocks=3),
    ("breakdown_at", "during_read"): Case(R, sim(BreakdownAt(t_s=30.0)), blocks=4),
    ("breakdown_at", "during_cleanup"): Case(X, sim(BreakdownAt(t_s=0.0))),
}


def test_sampling_matrix_is_complete() -> None:
    assert set(SAMPLING) == {(f, p) for f in FAULTS for p in POSITIONS}


@pytest.mark.parametrize("position", POSITIONS)
@pytest.mark.parametrize("fault", FAULTS)
def test_smu_sampling_fault_matrix(fault: str, position: str, tmp_path: Path,
                                   monkeypatch: pytest.MonkeyPatch) -> None:
    case = SAMPLING[(fault, position)]
    h = make_harness(tmp_path, SCENARIO, hook_type=HOOK)
    result, raised = run_case(h, case, lambda tx: KIND.acquire(tx, PLAN), monkeypatch, envelope=PLAN.envelope,
                              intent="sampling safety run")
    assert_global_invariant(h, envelope=PLAN.envelope)
    assert_raised(h, raised, case.raises)
    assert_cleanup_outcome(h, h.tx, case)
    if case.raises is None or case.raises is CleanupUnverified:
        assert_loop_counts(h, result, case.blocks, BLOCKS, "blocks")
        kind_result = result.kind_result
        assert kind_result["stopped_early"] is kind_result["aborted"]
        table = KIND.to_table(result, PLAN)
        if case.blocks < BLOCKS:  # automatic abort: the flagged block is the last one; its dummy samples dropped
            assert "automatic abort" in str(kind_result["abort_reason"])
            last = table.iloc[-1]
            assert last["gate_I_status"] in ("C", "X") and kind_result["abort_t_s"] == last["t_s"]
            assert len(table) + int(kind_result["samples_after_abort"]) == 25 * case.blocks
        else:
            assert len(table) == 101 and (table["gate_I_status"] == "N").all()
    if isinstance(raised, AcquisitionError):
        assert_setup_drain(h, raised, position)


def test_clean_sampling_run_sends_exactly_the_flex_preview(tmp_path: Path) -> None:
    h = make_harness(tmp_path, SCENARIO, hook_type=HOOK)
    with h.transaction(envelope=PLAN.envelope) as tx:
        result = KIND.acquire(tx, PLAN)
    assert_global_invariant(h, envelope=PLAN.envelope)
    writes = [r.command for r in h.log if not r.mnemonic.endswith("?") and r.outcome == "ok"]
    assert writes[:len(PLAN.flex_preview)] == PLAN.flex_preview
    assert writes[len(PLAN.flex_preview):] == ["DZ", "CL"]  # then the transaction's cleanup
    assert result.kind_result["blocks_done"] == BLOCKS and result.kind_result["aborted"] is False
    assert h.sim.instrument.circuit.devices["dut"].damage > 0  # stressed, not broken


def test_a_tampered_stress_above_the_envelope_never_reaches_the_instrument(tmp_path: Path) -> None:
    """The plan program is edited to stress at 5.9 V (envelope 4.5 V): the guard refuses the MV before any byte."""
    program = dict(PLAN.program)
    sources = [dict(s) for s in program["synchronous"]]  # type: ignore[union-attr]
    sources[0] = {**sources[0], "source": {**sources[0]["source"], "bias": 5.9}}
    tampered = PLAN.model_copy(update={"program": {**program, "synchronous": sources}})
    h = make_harness(tmp_path, SCENARIO, hook_type=HOOK)
    with pytest.raises(EnvelopeViolation), h.transaction(envelope=PLAN.envelope) as tx:
        KIND.acquire(tx, tampered)
    assert_global_invariant(h, envelope=PLAN.envelope)
    assert not [r for r in h.log if r.mnemonic in ("MV", "MI", "XE")]
    assert not h.sim.instrument.circuit.devices["dut"].broken


def test_a_tampered_continuation_block_is_checked_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The guard checks every continuation ``MV`` too: a buggy kind raising the stress between blocks is refused
    there, after one block, and the transaction cleans up."""
    original = SamplingProgram.setup

    def buggy_setup(self: SamplingProgram, block: Any, *, hold: bool) -> Any:
        setup = original(self, block, hold=hold)
        if not hold:
            return setup
        return setup.model_copy(update={"sources": tuple(s.model_copy(update={"base": 5.9, "bias": 5.9})
                                                         for s in setup.sources)})

    monkeypatch.setattr(SamplingProgram, "setup", buggy_setup)
    h = make_harness(tmp_path, SCENARIO, hook_type=HOOK)
    with pytest.raises(EnvelopeViolation), h.transaction(envelope=PLAN.envelope) as tx:
        KIND.acquire(tx, PLAN)
    assert_global_invariant(h, envelope=PLAN.envelope)
    assert sum(r.mnemonic == "XE" for r in h.log) == 1
    assert [r.args[3] for r in h.log if r.mnemonic == "MV"] == ["4.5"]  # only the first block's MV was written
