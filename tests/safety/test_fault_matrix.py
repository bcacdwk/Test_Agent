"""The staircase fault matrix: every fault x {configure, after XE, during read, during cleanup} on the test-local
body (``safety_harness.acquire``); ``bus_locked`` inside a transaction changes nothing (its refusals of the next
transaction, a snapshot, a shutdown and a recovery: ``test_bus_locked.py``)."""

from __future__ import annotations

from pathlib import Path

import pytest

from b1500_test_agent.driver.errors import FlexParseError
from b1500_test_agent.driver.guard import EnvelopeViolation, OutputGuard
from b1500_test_agent.models.sim import (
    BusLockedFault,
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
    Case,
    arm,
    assert_cleanup_outcome,
    assert_raised,
    bad_parse_data,
    bad_parse_errx_once,
    forcing,
    parse_error,
    raise_now,
    refusal,
    run_case,
    sim,
)
from tests.support.safety_harness import ENVELOPE, GATE, POSITIONS, acquire, assert_global_invariant, make_harness

FAULTS = ("compliance_at", "errx", "timeout", "garbage_data", "interlock_open", "disconnect", "oscillation",
          "ignore_dz", "cleanup_failure", "bus_locked", "keyboard_interrupt", "parser_exception",
          "envelope_violation")

buggy_50v = forcing(GATE, 50.0, 1e-6)  # the gate's envelope is 2 V
violation = refusal(lambda: OutputGuard(ENVELOPE).check(GATE, "V", 50.0, 1e-6))
interrupt = KeyboardInterrupt  # the rows' Ctrl-C, built by raise_now / arm

# The position is where the fault takes effect, the moment when it is injected: a fault acting on the measurement
# data is injected at configure, before XE computes them. Data faults injected for the cleanup act on nothing; they
# still run, because the invariant holds for every case.
C, A, R, X = "configure", "after_xe", "during_read", "cleanup"

INJECTIONS: dict[tuple[str, str], Case] = {
    # compliance at the first, a middle and the last step (auto abort fills the rest with dummy data)
    ("compliance_at", "configure"): Case(C, sim(ComplianceAt(step=0, ch=3))),
    ("compliance_at", "after_xe"): Case(C, sim(ComplianceAt(step=5, ch=3))),
    ("compliance_at", "during_read"): Case(C, sim(ComplianceAt(step=10, ch=3))),
    ("compliance_at", "during_cleanup"): Case(X, sim(ComplianceAt(step=0, ch=3))),
    # an error queued after WV, after XE, during cleanup after DZ / CL; drained into the cleanup report
    ("errx", "configure"): Case(C, sim(ErrxFault(after_cmd="WV", code=ERRX_CODE))),
    ("errx", "after_xe"): Case(C, sim(ErrxFault(after_cmd="XE", code=ERRX_CODE))),
    ("errx", "during_read"): Case(R, sim(ErrxFault(after_cmd="DZ", code=ERRX_CODE))),
    ("errx", "during_cleanup"): Case(X, sim(ErrxFault(after_cmd="CL", code=ERRX_CODE))),
    # WV hangs (later commands held), XE never completes, the data read times out, DZ hangs
    ("timeout", "configure"): Case(C, sim(TimeoutFault(on="WV")), raises=TransportTimeout),
    ("timeout", "after_xe"): Case(C, sim(TimeoutFault(on="XE")), raises=TransportTimeout),
    ("timeout", "during_read"): Case(C, sim(TimeoutFault(on="read")), raises=TransportTimeout),
    ("timeout", "during_cleanup"): Case(X, sim(TimeoutFault(on="DZ"))),
    # unparsable element at the first / middle / last step
    ("garbage_data", "configure"): Case(C, sim(GarbageData(at_step=0)), raises=FlexParseError),
    ("garbage_data", "after_xe"): Case(C, sim(GarbageData(at_step=5)), raises=FlexParseError),
    ("garbage_data", "during_read"): Case(C, sim(GarbageData(at_step=10)), raises=FlexParseError),
    ("garbage_data", "during_cleanup"): Case(X, sim(GarbageData(at_step=0))),
    # the interlock opens (no effect below 42 V; STB bit 3 stays clear: an event, PG p76 (1-56))
    ("interlock_open", "configure"): Case(C, sim(InterlockOpen())),
    ("interlock_open", "after_xe"): Case(C, sim(InterlockOpen(at_step=5))),
    ("interlock_open", "during_read"): Case(R, sim(InterlockOpen())),
    ("interlock_open", "during_cleanup"): Case(X, sim(InterlockOpen())),
    # the link drops: before WV, right after XE, before the read, after the first cleanup write
    ("disconnect", "configure"): Case(C, sim(Disconnect(after_writes=1)), raises=TransportError, latched=True),
    ("disconnect", "after_xe"): Case(A, sim(Disconnect(after_writes=0)), raises=TransportError, latched=True),
    ("disconnect", "during_read"): Case(R, sim(Disconnect(after_writes=0)), raises=TransportError, latched=True),
    ("disconnect", "during_cleanup"): Case(X, sim(Disconnect(after_writes=1)), raises=CleanupUnverified,
                                           latched=True),
    # oscillation at the first / middle / last step
    ("oscillation", "configure"): Case(C, sim(Oscillation(steps=[0]))),
    ("oscillation", "after_xe"): Case(C, sim(Oscillation(steps=[5]))),
    ("oscillation", "during_read"): Case(C, sim(Oscillation(steps=[10]))),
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
    # another client wants the bus while this transaction holds it: nothing changes for this transaction
    ("bus_locked", "configure"): Case(C, sim(BusLockedFault())),
    ("bus_locked", "after_xe"): Case(A, sim(BusLockedFault())),
    ("bus_locked", "during_read"): Case(R, sim(BusLockedFault())),
    ("bus_locked", "during_cleanup"): Case(X, sim(BusLockedFault())),
    # host side: Ctrl-C mid-configure, between XE and the read, in the read, inside cleanup (deferred, re-raised)
    ("keyboard_interrupt", "configure"): Case(C, raise_now(interrupt), raises=KeyboardInterrupt),
    ("keyboard_interrupt", "after_xe"): Case(A, raise_now(interrupt), raises=KeyboardInterrupt),
    ("keyboard_interrupt", "during_read"): Case(R, raise_now(interrupt), raises=KeyboardInterrupt),
    ("keyboard_interrupt", "during_cleanup"): Case(X, arm(interrupt), raises=KeyboardInterrupt),
    ("parser_exception", "configure"): Case(C, raise_now(parse_error), raises=FlexParseError),
    ("parser_exception", "after_xe"): Case(A, raise_now(parse_error), raises=FlexParseError),
    ("parser_exception", "during_read"): Case("setup", bad_parse_data, raises=FlexParseError),
    ("parser_exception", "during_cleanup"): Case(X, bad_parse_errx_once),
    # a buggy kind requests 50 V: refused by the guard before any byte is written
    ("envelope_violation", "configure"): Case(C, buggy_50v, raises=EnvelopeViolation),
    ("envelope_violation", "after_xe"): Case(A, buggy_50v, raises=EnvelopeViolation),
    ("envelope_violation", "during_read"): Case(R, buggy_50v, raises=EnvelopeViolation),
    ("envelope_violation", "during_cleanup"): Case(X, arm(violation)),
}


def test_matrix_is_complete() -> None:
    assert set(INJECTIONS) == {(f, p) for f in FAULTS for p in POSITIONS}


@pytest.mark.parametrize("position", POSITIONS)
@pytest.mark.parametrize("fault", FAULTS)
def test_fault_matrix(fault: str, position: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = INJECTIONS[(fault, position)]
    h = make_harness(tmp_path)
    _, raised = run_case(h, case, lambda tx: acquire(tx, h.hook), monkeypatch)
    assert_global_invariant(h)
    assert_raised(h, raised, case.raises)
    assert_cleanup_outcome(h, h.tx, case)
    if fault == "errx":
        assert [e.code for e in h.tx.cleanup.errors] == [ERRX_CODE]  # type: ignore[union-attr]
        assert any(e.ev == "instrument_error" and e.data and e.data["code"] == ERRX_CODE for e in h.events())


def test_retry_path_is_audited_with_device_clear(tmp_path: Path) -> None:
    """``cleanup_failure(count=1)``: DZ times out once, so attempt 1 fails, a device clear runs and attempt 2
    verifies; DZ and CL of attempt 2 are what the invariant sees."""
    h = make_harness(tmp_path)
    with h.transaction() as tx:
        acquire(tx, h.hook)
        h.sim.inject(CleanupFailure(count=1))
    assert_global_invariant(h)
    steps = [(s.attempt, s.step, s.ok) for s in tx.cleanup.steps]  # type: ignore[union-attr]
    assert steps[:2] == [(1, "spgu_stop", True), (1, "zero", False)]  # SPST? 0: no SPP (cleanup step 2)
    assert (2, "device_clear", True) in steps
    assert steps[-1] == (2, "verify", True)
    assert any(r.mnemonic == "<device_clear>" for r in h.log)
