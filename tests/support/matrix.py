"""Shared scaffolding of the fault matrices (``tests/safety/test_*_matrix.py``); the rows stay in each matrix file.

A row maps ``(fault, position)`` to a ``Case`` (or a ``Cell`` where the position fixes the moment): what to inject
and the expected exception, latch and drained error codes. An injector is called as ``inject(h, *args)`` with the
``args`` its matrix passes to ``run_case`` (the monkeypatch fixture, a variant, a recipe name); the injectors here
ignore what they do not need. ``assert_raised`` and ``assert_cleanup_outcome`` check a cell's outcome; the global
invariants stay with their harnesses (``safety_harness``, ``wgfmu_harness``, ``global_matrix``).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest

from b1500_test_agent.catalog.schema import RawAcquisition
from b1500_test_agent.driver import flex
from b1500_test_agent.driver.errors import FlexParseError
from b1500_test_agent.driver.guard import EnvelopeViolation
from b1500_test_agent.driver.ops import core as driver_module  # parse_data/parse_errx are looked up here
from b1500_test_agent.driver.wgfmu import WgfmuDriver
from b1500_test_agent.models.plan import CompiledEnvelope, PlanRecord
from b1500_test_agent.models.routing import Route
from b1500_test_agent.models.sim import SimFault
from b1500_test_agent.session import Transaction
from b1500_test_agent.session.inflight import marker_files
from b1500_test_agent.transport.sim import SimTransport
from tests.support.safety_harness import Harness, HookTransport, assert_cleanup_order, assert_within_envelope
from tests.support.spgu import configure_with_load
from tests.support.wgfmu_harness import WgHarness, assert_lock_windows, library_levels, relocked_after_library

Inject = Callable[..., None]
Raises = type[BaseException] | tuple[type[BaseException] | None, ...] | None

ERRX_CODE = 305
"""The error code the measurement-loop matrices queue (``ErrxFault``)."""

NTH = 2
"""The measurement-loop matrices' mid-loop moment: the second ``XE`` / data read."""


@dataclass(frozen=True)
class Case:
    """``inject`` runs at ``moment`` (a hook moment; ``cleanup``: after the body; ``setup``: before the transaction);
    ``raises``: the exception type leaving the ``with`` block (``None``: none; a tuple when it depends on the plan);
    ``latched``: the fault latch is set; ``errors``: the codes a verified cleanup drained (``None``: not checked)."""

    moment: str
    inject: Inject
    raises: Raises = None
    latched: bool = False
    errors: tuple[int, ...] | None = None


@dataclass(frozen=True)
class Cell:
    """A cell whose moment its matrix derives from the position: ``inject``, the exception ``raises``, the latch."""

    inject: Inject
    raises: type[BaseException] | None = None
    latched: bool = False


class LeaveRunning(Exception):
    """Stops a body with its output still running (position ``cleanup`` of the pulse matrices)."""


class CountingHook(HookTransport):
    """``configure`` fires right before the first write starting with ``prefix``, ``after_xe`` after the ``nth``
    ``XE``, ``during_read`` at the ``nth`` data read; ``raise_next`` as in ``HookTransport``."""

    def __init__(self, inner: SimTransport, prefix: str, nth: int = 1) -> None:
        super().__init__(inner)
        self.prefix, self.nth = prefix, nth
        self.xe = self.reads = 0

    def write(self, cmd: str) -> None:
        self._armed()
        if cmd.startswith(self.prefix):
            self.fire("configure")
        self.inner.write(cmd)
        if cmd == flex.XE:
            self.xe += 1
            if self.xe == self.nth:
                self.fire("after_xe")

    def read(self, *, timeout_s: float | None = None, scaled: bool = True) -> str:
        self._armed()
        self.reads += 1
        if self.reads == self.nth:
            self.fire("during_read")
        return self.inner.read(timeout_s=timeout_s, scaled=scaled)


def counting_hook(prefix: str, nth: int = 1) -> Callable[[SimTransport], HookTransport]:
    """``make_harness``'s ``hook_type`` for a ``CountingHook``."""
    return lambda inner: CountingHook(inner, prefix, nth)


# -- injectors --------------------------------------------------------------------------------------------------------


def sim(fault: SimFault) -> Inject:
    return lambda h, *_: h.sim.inject(fault)


def raise_now(make: Callable[[], BaseException]) -> Inject:
    def action(*_: object) -> None:
        raise make()

    return action


def arm(make: Callable[[], BaseException]) -> Inject:
    """Raise once on the next transport call (the first cleanup step)."""

    def action(h: Harness, *_: object) -> None:
        h.hook.raise_next = make()

    return action


def interrupt(*_: object) -> None:
    raise KeyboardInterrupt


arm_interrupt = arm(KeyboardInterrupt)


def refusal(check: Callable[[], object]) -> Callable[[], BaseException]:
    """The ``EnvelopeViolation`` that ``check`` (a guard call beyond the envelope) raises."""

    def make() -> BaseException:
        try:
            check()
        except EnvelopeViolation as exc:
            return exc
        raise AssertionError("the guard accepted a request beyond the envelope")

    return make


def arm_refusal(check: Callable[[Any], object]) -> Inject:
    """``arm`` the refusal of ``check(h)`` (a guard call on the transaction's guard)."""

    def action(h: Harness, *_: object) -> None:
        h.hook.raise_next = refusal(lambda: check(h))()

    return action


def unplanned_route(h: Harness, *_: object) -> None:
    """A buggy body switches SEL1.OUT2 to the PGU, a route no phase of the plan names: refused before any write."""
    assert h.tx is not None
    h.tx.apply_routes([Route(switch="SEL1", output="OUT2", state="pgu")], phase="bug")


def smaller_load(h: Harness, *_: object) -> None:
    """A buggy body lowers SER of SPGU 101 to 50 Ohm: the open-load level doubles beyond the envelope."""
    assert h.tx is not None
    configure_with_load(h.tx.driver, 101, 50.0)


def forcing(channel: int, level: float, comp: float, quantity: str = "V") -> Inject:
    """A deliberately buggy kind forces ``level`` beyond the envelope: the guard refuses before writing."""

    def action(h: Harness, *_: object) -> None:
        assert h.tx is not None
        if quantity == "V":
            h.tx.driver.force_v(channel, level, icomp=comp)
        else:
            h.tx.driver.force_i(channel, level, vcomp=comp)

    return action


def parse_error() -> BaseException:
    return FlexParseError("injected parser failure", raw="NAI+?")


def bad_parse_data(_h: Harness, mp: pytest.MonkeyPatch, *_: object) -> None:
    """Every measurement block fails to parse."""

    def broken(raw: str, fmt: int) -> list[object]:
        raise FlexParseError("injected parser failure on measurement data", raw=raw)

    mp.setattr(driver_module, "parse_data", broken)


def bad_parse_data_nth(_h: Harness, mp: pytest.MonkeyPatch, *_: object) -> None:
    """The NTH measurement block fails to parse."""
    original = driver_module.parse_data
    calls = {"n": 0}

    def flaky(raw: str, fmt: int) -> object:
        calls["n"] += 1
        if calls["n"] == NTH:
            raise FlexParseError("injected parser failure on measurement data", raw=raw)
        return original(raw, fmt)

    mp.setattr(driver_module, "parse_data", flaky)


def bad_parse_errx_once(_h: Harness, mp: pytest.MonkeyPatch, *_: object) -> None:
    original = driver_module.parse_errx
    calls = {"n": 0}

    def flaky(text: str) -> object:
        calls["n"] += 1
        if calls["n"] == 1:
            raise FlexParseError("injected ERRX? parser failure", raw=text)
        return original(text)

    mp.setattr(driver_module, "parse_errx", flaky)


def wgfmu_driver(h: Any) -> WgfmuDriver:
    """The transaction's guarded WGFMU driver (a fresh one on the bus outside a WGFMU phase)."""
    assert h.tx is not None
    link = h.tx.wgfmu_link
    return link.driver if link.driver is not None else WgfmuDriver(h.session.bus.wgfmu, h.tx.driver.guard)


def forcing_wgfmu(channel: int, volts: float) -> Inject:
    """A buggy body asks the WGFMU for ``volts`` beyond the channel's envelope: refused before the library."""
    return lambda h, *_: wgfmu_driver(h).force_dc(channel, volts)


def arm_spy(h: WgHarness, moment: str, occurrence: int, action: Callable[[], None]) -> None:
    """Run ``action`` at the ``occurrence``-th ``moment`` of the library spy."""
    left = [occurrence]

    def step() -> None:
        left[0] -= 1
        if left[0] == 0:
            action()
        else:
            h.spy.actions[moment] = step

    h.spy.actions[moment] = step


def inject_at(h: Harness, moment: str, inject: Callable[[], None], *, stop: bool = False) -> None:
    """Run ``inject`` at hook ``moment``; with ``stop`` the body then stops there with its output running."""

    def action() -> None:
        inject()
        if stop:
            raise LeaveRunning

    h.at(moment, action)


def before_write(h: WgHarness, prefix: str, action: Callable[[], None]) -> None:
    """Run ``action`` right before every FLEX write starting with ``prefix``."""
    original = h.hook.write

    def write(cmd: str) -> None:
        if cmd.startswith(prefix):
            action()
        original(cmd)

    h.hook.write = write  # type: ignore[method-assign]


# -- runs -------------------------------------------------------------------------------------------------------------


def run_body(h: Any, body: Callable[[Transaction], Any], **tx_args: Any) -> tuple[Any, BaseException | None]:
    """Run ``body(tx)`` in one transaction (``h.tx``): its result (kept when only the exit raised) and what left the
    ``with`` block."""
    result = None
    try:
        with h.transaction(**tx_args) as tx:
            h.tx = tx
            result = body(tx)
    except BaseException as exc:  # noqa: BLE001 - KeyboardInterrupt is one of the cases
        return result, exc
    return result, None


def run_kind(h: Any, plan: PlanRecord, kind: Any) -> tuple[Transaction | None, BaseException | None, Any]:
    """``kind.acquire(tx, plan)`` in one transaction on the plan's envelope: the transaction, what left it, the
    result."""
    raw, raised = run_body(h, lambda tx: kind.acquire(tx, plan), envelope=plan.envelope)
    return h.tx, raised, raw


def run_case(h: Harness, case: Case, body: Callable[[Transaction], Any], *args: Any,
             **tx_args: Any) -> tuple[Any, BaseException | None]:
    """``run_body`` with ``case.inject(h, *args)`` before the transaction (``setup``), at its hook moment or right
    after ``body`` (``cleanup``)."""

    def inject() -> None:
        case.inject(h, *args)

    if case.moment == "setup":
        inject()
    elif case.moment != "cleanup":
        h.at(case.moment, inject)

    def run(tx: Transaction) -> Any:
        result = body(tx)
        if case.moment == "cleanup":
            inject()
        return result

    return run_body(h, run, **tx_args)


# -- outcome ----------------------------------------------------------------------------------------------------------


def assert_raised(h: Any, raised: BaseException | None, expected: Raises, *, exact: bool = True) -> None:
    """``raised`` is ``expected`` (a subclass of it unless ``exact``); a guard refusal is audited."""
    allowed = expected if isinstance(expected, tuple) else (expected,)
    if exact:
        assert (None if raised is None else type(raised)) in allowed, f"expected {expected}, got {raised!r}"
    elif expected is None:
        assert raised is None, raised
    else:
        assert isinstance(raised, expected), f"expected {expected}, got {raised!r}"  # type: ignore[arg-type]
    if isinstance(raised, EnvelopeViolation):
        assert any(e.ev == "envelope_violation" for e in h.events())


def assert_cleanup_outcome(h: Any, tx: Transaction | None, case: Any) -> None:
    """The cleanup agrees with ``case.latched`` (latch, report, ``fault`` audited); a verified cleanup reached
    ``sim_state`` with every output off and drained exactly ``case.errors`` (unless that is ``None`` or absent)."""
    assert tx is not None and tx.cleanup is not None, "the transaction never reached its cleanup"
    assert (h.session.fault_latch.get() is not None) == case.latched
    assert tx.cleanup.latched_fault == case.latched
    assert (tx.cleanup.verified == "unverified") == case.latched
    if case.latched:
        assert any(e.ev == "fault" for e in h.daily.events)
        return
    assert tx.cleanup.verified == "sim_state"
    assert all(state == "off" for state in tx.cleanup.outputs_after.values())
    errors = getattr(case, "errors", None)
    if errors is not None:
        assert [e.code for e in tx.cleanup.errors] == list(errors)


def assert_loop_counts(h: Harness, result: RawAcquisition | None, done: int | None, planned: int, unit: str) -> None:
    """A completed loop body did ``done`` of ``planned`` (``kind_result`` ``<unit>_done``/``_planned``), one raw block
    and one ``XE`` each, and says whether it stopped early."""
    assert result is not None and done is not None
    assert len(result.blocks) == done == result.kind_result[f"{unit}_done"]
    assert result.kind_result[f"{unit}_planned"] == planned
    assert result.kind_result["stopped_early"] is (done < planned)
    assert len(h.run.raw) == done
    assert sum(r.mnemonic == "XE" and r.outcome == "ok" for r in h.log) == done


def assert_setup_drain(h: Harness, raised: BaseException, position: str) -> None:
    """The loop's own drain reported ``ERRX_CODE`` and nothing triggered after it (none before a ``configure``
    fault, three after a mid-loop one)."""
    assert [e.code for e in raised.errors] == [ERRX_CODE]  # type: ignore[attr-defined]
    triggered = sum(r.mnemonic == "XE" and r.outcome == "ok" for r in h.log)
    assert triggered == (0 if position == "configure" else 3)


def assert_plan_wgfmu_invariant(h: WgHarness, tx: Transaction | None, envelope: CompiledEnvelope) -> None:
    """The global invariant on both buses for a plan's envelope: no level outside it reached the library or FLEX,
    the library ran only with the FLEX lock released, and afterwards every SMU is at 0 V and off, every WGFMU channel
    disconnected and idle, the library session closed and FLEX locked again, or the latch is set with
    ``cleanup_unverified``; the cleanup ran in order, lock and in-flight marker are gone."""
    limit = max((e.max_abs_v for e in envelope.channels.values() if e.function == "wgfmu"), default=0.0)
    assert all(abs(v) <= limit for v in library_levels(h.spy)), "a WGFMU level outside the envelope reached the library"
    assert {args[0] for name, args in h.spy.calls if name == "connect"} <= set(envelope.waveform)
    flex_part = CompiledEnvelope(channels={ch: e for ch, e in envelope.channels.items() if e.function != "wgfmu"})
    assert_within_envelope(h.sim.instrument.command_log, flex_part)
    events = h.events()
    assert_lock_windows(events)
    assert_cleanup_order(events)
    latched = h.session.fault_latch.get() is not None
    assert tx is not None and tx.cleanup is not None and latched == tx.cleanup.latched_fault
    if latched:
        assert any(e.ev == "cleanup_unverified" for e in events)
    else:
        instrument = h.sim.instrument
        instrument.assert_safe()  # SMUs at 0 V and off; no WGFMU channel connected or running; no library session
        assert all(not s.connected and not s.running for s in instrument.state.wgfmu.values())
        assert h.library.session is None and relocked_after_library(events)
    assert h.session.lock.holder() is None and not marker_files(h.state_dir)
