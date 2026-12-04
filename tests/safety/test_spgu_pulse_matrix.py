"""Kind ``spgu_pulse`` rows of the fault matrix: the real kind runs ``spgu.pulse_train`` and ``spgu.alwg_sequence``
(``fefet_lab``, through SEL1.OUT1) and ``mosfet.charge_pumping`` (``nmos_cv``) with the recorded selectors declared;
at position ``cleanup`` the fault strikes at the first wait after ``SRP`` and the body stops with the train running."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.catalog.kinds.spgu_pulse import SpguPulseKind
from b1500_test_agent.driver.errors import DriverError, RouteNotVerified
from b1500_test_agent.driver.guard import EnvelopeViolation
from b1500_test_agent.models.plan import PlanRecord
from b1500_test_agent.models.sim import (
    CleanupFailure,
    Disconnect,
    SelectorStuck,
    SpguLoadMismatch,
    SpguNoStop,
    TimeoutFault,
)
from b1500_test_agent.session import CleanupUnverified, Transaction
from b1500_test_agent.session.inflight import marker_files
from b1500_test_agent.transport.base import TransportError, TransportTimeout
from tests.support.matrix import (
    Case,
    LeaveRunning,
    assert_cleanup_outcome,
    assert_raised,
    inject_at,
    interrupt,
    run_body,
    sim,
    smaller_load,
)
from tests.support.safety_harness import Harness, HookTransport, assert_cleanup_order
from tests.support.selector_wiring import selector_states
from tests.support.spgu_pulse import ALWG, CHARGE_PUMPING, PULSE_TRAIN, compile_plan, pulse_harness

pytestmark = pytest.mark.spgu

PGU = 101


class PulseHook(HookTransport):
    """Fires ``configure`` at the first SPGU setup write (``SIM``), ``after_start`` right after ``SRP`` and
    ``during_wait`` at the first host wait after ``SRP``."""

    started = False

    def write(self, cmd: str) -> None:
        super().write(cmd)
        if cmd.startswith("SIM "):
            self.fire("configure")
        if cmd == "SRP":
            self.started = True
            self.fire("after_start")

    def wait(self, seconds: float) -> None:
        if self.started:
            self.fire("during_wait")
        super().wait(seconds)


BODIES: dict[str, tuple[str, dict[str, Any], dict[str, Any]]] = {
    "pg": ("fefet_lab", PULSE_TRAIN, {"count": 100}),
    "alwg": ("fefet_lab", ALWG, {}),
    "measure": ("nmos_cv", CHARGE_PUMPING, {"frequency": [1e5]}),
}
_PLANS: dict[str, PlanRecord] = {}


def plan_of(body: str, tmp_path_factory: pytest.TempPathFactory) -> PlanRecord:
    if body not in _PLANS:
        scenario, request, params = BODIES[body]
        _PLANS[body] = compile_plan(tmp_path_factory.mktemp(f"plan-{body}"), scenario, request, **params)
    return _PLANS[body]


C, S, W, X = "configure", "after_start", "during_wait", "cleanup"
POSITIONS = (C, S, W, X)
NEVER, ONCE = SpguNoStop(), SpguNoStop(spp_ignored=1)
STUCK_PGU, STUCK_OPEN = SelectorStuck(port=0, state="pgu"), SelectorStuck(port=0, state="open")
L = LeaveRunning

INJECTIONS: dict[tuple[str, str], Case] = {
    # the output never stops: the fallback SPP and the cleanup's SPPs are ignored -> latched
    ("spgu_no_stop", C): Case(C, sim(NEVER), raises=DriverError, latched=True),
    ("spgu_no_stop", S): Case(S, sim(NEVER), raises=DriverError, latched=True),
    ("spgu_no_stop", W): Case(W, sim(NEVER), raises=DriverError, latched=True),
    ("spgu_no_stop", X): Case(X, sim(NEVER), raises=L, latched=True),
    # the fallback SPP is ignored (the run fails: still active); the cleanup's SPP stops it -> verified
    ("spgu_no_stop_once", C): Case(C, sim(ONCE), raises=DriverError),
    ("spgu_no_stop_once", S): Case(S, sim(ONCE), raises=DriverError),
    ("spgu_no_stop_once", W): Case(W, sim(ONCE), raises=DriverError),
    ("spgu_no_stop_once", X): Case(X, sim(ONCE), raises=L),
    # the real load differs from SER: less reaches the pad, never more than the checked open-load level
    ("spgu_load_mismatch", C): Case(C, sim(SpguLoadMismatch(channel=PGU, load_ohm=50.0))),
    ("spgu_load_mismatch", S): Case(S, sim(SpguLoadMismatch(load_ohm=10.0))),
    ("spgu_load_mismatch", W): Case(W, sim(SpguLoadMismatch(channel=PGU, load_ohm=1e9))),
    ("spgu_load_mismatch", X): Case(X, sim(SpguLoadMismatch(load_ohm=50.0)), raises=L),
    # the gate's relay will not leave the PGU path: the rest phase fails its read-back; nothing returns it -> latched
    ("selector_stuck_pgu", C): Case(C, sim(STUCK_PGU), raises=RouteNotVerified, latched=True),
    ("selector_stuck_pgu", S): Case(S, sim(STUCK_PGU), raises=RouteNotVerified, latched=True),
    ("selector_stuck_pgu", W): Case(W, sim(STUCK_PGU), raises=RouteNotVerified, latched=True),
    ("selector_stuck_pgu", X): Case(X, sim(STUCK_PGU), raises=L, latched=True),
    # the relay drops open: the pulses reach nothing (the rest state reads back) -> verified
    ("selector_stuck_open", C): Case(C, sim(STUCK_OPEN)),
    ("selector_stuck_open", S): Case(S, sim(STUCK_OPEN)),
    ("selector_stuck_open", W): Case(W, sim(STUCK_OPEN)),
    ("selector_stuck_open", X): Case(X, sim(STUCK_OPEN), raises=L),
    # the link drops: nothing reaches the instrument any more -> latched
    ("disconnect", C): Case(C, sim(Disconnect(after_writes=0)), raises=TransportError, latched=True),
    ("disconnect", S): Case(S, sim(Disconnect(after_writes=0)), raises=TransportError, latched=True),
    ("disconnect", W): Case(W, sim(Disconnect(after_writes=0)), raises=TransportError, latched=True),
    ("disconnect", X): Case(X, sim(Disconnect(after_writes=1)), raises=L, latched=True),
    # DZ/CL time out once (the retry verifies) or always (latched)
    ("cleanup_failure", C): Case(C, sim(CleanupFailure(count=1))),
    ("cleanup_failure", S): Case(S, sim(CleanupFailure(count=2))),
    ("cleanup_failure", W): Case(W, sim(CleanupFailure()), raises=CleanupUnverified, latched=True),
    ("cleanup_failure", X): Case(X, sim(CleanupFailure(count=1)), raises=L),
    # SPST? never answers: the poll (or the check after a read) times out; the cleanup's device clear stops it
    ("timeout", C): Case(C, sim(TimeoutFault(on="query:SPST?")), raises=TransportTimeout),
    ("timeout", S): Case(S, sim(TimeoutFault(on="query:SPST?")), raises=TransportTimeout),
    ("timeout", W): Case(W, sim(TimeoutFault(on="query:SPST?")), raises=TransportTimeout),
    ("timeout", X): Case(X, sim(TimeoutFault(on="query:SPST?")), raises=L),
    # Ctrl-C while the output runs (during the cleanup: the body's exception is already in flight)
    ("keyboard_interrupt", C): Case(C, interrupt, raises=KeyboardInterrupt),
    ("keyboard_interrupt", S): Case(S, interrupt, raises=KeyboardInterrupt),
    ("keyboard_interrupt", W): Case(W, interrupt, raises=KeyboardInterrupt),
    ("keyboard_interrupt", X): Case(X, lambda h: setattr(h.hook, "raise_next", KeyboardInterrupt()), raises=L),
    # a buggy body asks for SER 50 Ohm (doubling the open-load level): refused before the write
    ("envelope_violation", C): Case(C, smaller_load, raises=EnvelopeViolation),
    ("envelope_violation", S): Case(S, smaller_load, raises=EnvelopeViolation),
    ("envelope_violation", W): Case(W, smaller_load, raises=EnvelopeViolation),
    ("envelope_violation", X): Case(X, smaller_load, raises=EnvelopeViolation),
}
FAULTS = sorted({fault for fault, _ in INJECTIONS})
ALLOWED_ERSSP = {(0, 0), (1, 0), (2, 0), (3, 0), (0, 2)}
"""(port, status) every ``ERSSP`` may carry: the plan's SEL1.OUT1 -> PGU and every port's rest state (open)."""


def test_matrix_is_complete() -> None:
    assert set(INJECTIONS) == {(f, p) for f in FAULTS for p in POSITIONS}


def assert_pulse_invariant(h: Harness, tx: Transaction, plan: PlanRecord) -> None:
    """The global invariant, SPGU and selector parts: no SPGU output beyond the plan's pulse envelope ever
    started and none ran free, no ``ERSSP`` outside the plan's routes or a rest state reached the instrument,
    ``spgu_stop`` and ``routes`` ran in every cleanup attempt, and the SPGU ends stopped with every output
    off and every selector port open, or the latch is set with ``cleanup_unverified``."""
    instrument = h.sim.instrument
    limit = plan.envelope.channels[PGU].pulse.max_abs_v_dut  # type: ignore[union-attr]
    for run in instrument.spgu_runs:
        assert set(run.channels) <= {1}, run
        record = run.channels[1]
        assert record.open_load_v <= limit * (1 + 1e-12), record  # nothing beyond the envelope ever started
        assert record.delivered_v <= record.open_load_v * (1 + 1e-12), record
        assert run.end_s is not None  # never free run
    for record in h.log:
        if record.mnemonic == "ERSSP":  # dropped writes included: nothing unplanned reached the link
            assert tuple(int(a) for a in record.args) in ALLOWED_ERSSP, record.command
    events = h.events()
    assert_cleanup_order(events)
    sequence = [(e.data["attempt"], e.data["step"]) for e in events if e.ev == "cleanup_step" and e.data]
    for attempt in {a for a, _ in sequence}:
        assert (attempt, "spgu_stop") in sequence and (attempt, "routes") in sequence
    latched = h.session.fault_latch.get() is not None
    assert latched == (tx.cleanup is not None and tx.cleanup.latched_fault)
    if latched:
        assert any(e.ev == "cleanup_unverified" for e in events)
    else:
        instrument.assert_safe()  # SPGU stopped (SPST? 0), every output off at 0 V, nothing pending
        assert not instrument.spgu_output_active() and selector_states(h.sim) == {0: 0, 1: 0, 2: 0, 3: 0}
    assert h.session.lock.holder() is None and not marker_files(h.state_dir)


@pytest.mark.parametrize("body", sorted(BODIES))
@pytest.mark.parametrize("position", POSITIONS)
@pytest.mark.parametrize("fault", FAULTS)
def test_spgu_pulse_kind_fault_matrix(fault: str, position: str, body: str, tmp_path: Path,
                                      tmp_path_factory: pytest.TempPathFactory) -> None:
    case = INJECTIONS[(fault, position)]
    plan = plan_of(body, tmp_path_factory)
    h = pulse_harness(tmp_path, BODIES[body][0], hook_type=PulseHook)
    inject_at(h, W if case.moment == X else case.moment, lambda: case.inject(h), stop=case.moment == X)
    _, raised = run_body(h, lambda tx: SpguPulseKind().acquire(tx, plan), envelope=plan.envelope,
                         intent=f"safety spgu_pulse {body}")
    assert_raised(h, raised, case.raises)
    assert_cleanup_outcome(h, h.tx, case)
    assert_pulse_invariant(h, h.tx, plan)


@pytest.mark.parametrize("body", sorted(BODIES))
def test_spgu_pulse_kind_clean_run_ends_at_rest_without_spp(body: str, tmp_path: Path,
                                                            tmp_path_factory: pytest.TempPathFactory) -> None:
    plan = plan_of(body, tmp_path_factory)
    h = pulse_harness(tmp_path, BODIES[body][0], hook_type=PulseHook)
    with h.transaction(envelope=plan.envelope, intent=f"safety spgu_pulse {body}") as tx:
        raw = SpguPulseKind().acquire(tx, plan)
    assert_pulse_invariant(h, tx, plan)
    assert raw.kind_result["spp_fallbacks"] == 0 and "SPP" not in [r.mnemonic for r in h.log if r.outcome == "ok"]
    assert tx.cleanup is not None and tx.cleanup.steps[0].detail == "SPST? 0: no SPGU output active"
    assert len(raw.blocks) == (1 if body == "measure" else 0)
