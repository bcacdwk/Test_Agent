"""``Transaction``: one locked, audited instrument transaction with guaranteed cleanup.

Enter (no I/O before both locks are held): fault-latch check (a sourcing transaction refuses with ``fault_latched``),
instrument lock, bus open and lock, this resource's in-flight marker (a stale one is recovered first), baseline
``ERRX?`` drain. The body drives ``tx.driver`` behind an ``OutputGuard`` of the plan's envelope; without one every
source operation refuses. ANY exit runs the cleanup (``session/cleanup.py``), latches the fault if it stays unverified,
then releases; each step runs to its end and an interrupt waits for the release. The marker goes only after a verified
cleanup or a latch on disk (unwritable: the latch is held by this process, ``latch_error``, and the marker stays). The
body's exception is never suppressed; an unverified cleanup after a clean body raises ``CleanupUnverified``.
"""

from __future__ import annotations

import math
import os
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from types import TracebackType
from typing import TYPE_CHECKING, Literal, Protocol, Self, TypeVar, runtime_checkable

from b1500_test_agent.driver import flex
from b1500_test_agent.driver.b1500 import B1500Driver
from b1500_test_agent.driver.errors import DriverError
from b1500_test_agent.driver.guard import EnvelopeViolation, OutputGuard
from b1500_test_agent.fsio import host_name, remove_file
from b1500_test_agent.models.audit import AuditEvent, AuditEventName
from b1500_test_agent.models.common import Backend, JsonScalar
from b1500_test_agent.models.plan import CompiledEnvelope
from b1500_test_agent.models.routing import Route, SwitchSpec, SwitchState
from b1500_test_agent.models.run import (
    AutoCalibrationState,
    CleanupReport,
    CleanupStep,
    LockHolder,
    PositiveControl,
)
from b1500_test_agent.models.station import (
    MODULE_TYPE_BY_MODEL,
    TWO_SLOT_TYPES,
    InstrumentError,
    LiveState,
    ModuleInventory,
    channel_slot,
)
from b1500_test_agent.session.cleanup import run_cleanup, sim_instrument, spgu_installed
from b1500_test_agent.session.fault import (
    CleanupUnverified,
    FaultLatched,
    PositiveControlFailed,
    latch_not_written,
)
from b1500_test_agent.session.inflight import InflightMarker, new_tx_id, read_inflight, write_inflight
from b1500_test_agent.session.raw_capture import RawCapture
from b1500_test_agent.session.routes import apply_phase, cleanup_scope, read_states
from b1500_test_agent.session.wgfmu_phase import WgfmuLink, WgfmuPhase, wgfmu_installed
from b1500_test_agent.transport.audit import AuditingTransport, AuditSink, hold_audit
from b1500_test_agent.transport.base import Transport, state_hooks

if TYPE_CHECKING:
    from b1500_test_agent.session.runner import RowsSource, RunControl
    from b1500_test_agent.session.session import Session

STATE_SAVE_INTERVAL_S = 1.0
"""Least wall time between two mid-run saves of the simulator state (other processes see what a killed run left on)."""

_DETAIL_LIMIT = 500

_T = TypeVar("_T")


# -- The run seen from a transaction --------------------------------------------------------------------------------


@runtime_checkable
class RunHandle(Protocol):
    """What a transaction needs from a run folder (``archive.store.RunFolder``): ``run_id`` stamps every audit event,
    ``audit`` takes the I/O and lifecycle events, ``save_raw`` keeps every measurement read before it is parsed."""

    run_id: str
    audit: AuditSink

    def save_raw(self, raw: str) -> str:
        """Store one raw measurement response; returns its run-relative path."""
        ...


# -- Live state -------------------------------------------------------------------------------------------------------


def read_live_state(driver: B1500Driver, *, backend: Backend, resource: str,
                    earlier_errors: list[InstrumentError] | None = None, switches: Sequence[SwitchSpec] = (),
                    set_selector_control: bool = False) -> LiveState:
    """Snapshot through ``driver``: ``*IDN?``, ``UNT?``, ``ERRX?`` drain (after ``earlier_errors``), ``*STB?``,
    ``LOP?`` and the declared switches' readable states. Read-only unless ``set_selector_control``, which sends
    ``ERMOD 1`` first when a declared selector's control mode is off (``ERSSP?`` needs it)."""
    identity = driver.identify()
    inventory = driver.modules()
    errors = [*(earlier_errors or []), *driver.errors(drain=True)]
    status = driver.status_byte()
    outputs = driver.output_state()
    states: dict[str, SwitchState] | None = None
    scope = cleanup_scope(switches)
    if scope:
        try:
            states = read_states(driver, scope, set_control=set_selector_control)
        except DriverError:
            states = None  # not read: R-ROUTE-01 blocks plans that route, other plans are unaffected
    return LiveState(backend=backend, resource=resource, taken_at=datetime.now(UTC), identity=identity,
                     inventory=inventory, errors=errors, status_byte=status, outputs=outputs, switch_states=states)


def read_persistent_settings(driver: B1500Driver) -> dict[str, str]:
    """``*LRN?`` of every ``flex.PERSISTENT_LRN_TYPES`` type (the settings that outlive a transaction), keyed by
    query. Queries only; a link error propagates, so a missing answer never shifts the later ones."""
    return {flex.lrn_q(kind): driver.learn(kind) for kind in flex.PERSISTENT_LRN_TYPES}


def _codes_text(codes: dict[int, str]) -> str:
    """``slot 3 01, slot 4 01`` (``LOP?`` codes by slot) for audit details and messages."""
    return ", ".join(f"slot {slot} {code}" for slot, code in sorted(codes.items()))


def lop_slot(channel: int, inventory: ModuleInventory | None) -> tuple[int, str | None]:
    """The ``LOP?`` slot that reports ``channel``'s output switch and, for a two-slot module, its type. A two-slot
    module (``TWO_SLOT_TYPES``, named by its smaller slot) answers ``00`` in that slot and its status in the higher one
    (PG p447 (4-129), stated for the HPSMU; TODO(verify)[L1.A4]: the HCSMU and HVSMU are assumed to answer the same).
    The type comes from the ``UNT?`` model in the channel's slot; an unknown inventory reads the channel's own slot,
    which fails closed on a two-slot module (``00``)."""
    slot = channel_slot(channel)
    model = inventory.model_in_slot(slot) if inventory is not None else None
    module = MODULE_TYPE_BY_MODEL.get(model) if model is not None else None
    if module in TWO_SLOT_TYPES:
        return slot + 1, module
    return slot, None


# -- Transaction ------------------------------------------------------------------------------------------------------


def _on_off(state: bool | None) -> AutoCalibrationState:
    """An auto-calibration state as the marker and the audit spell it."""
    return "unknown" if state is None else ("on" if state else "off")


_SWITCH = {"on": True, "off": False}


def _scalar(value: object) -> JsonScalar:
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return value if value is None or isinstance(value, bool | int | float | str) else str(value)


class Transaction:
    """One instrument transaction, single use (``Session.transaction``). ``shutdown`` mode (``Session.safe_shutdown``):
    no latch check, a found marker recovered in the exit, ``AB`` always when ``abort``, never ``CleanupUnverified``.
    Under the lock, ``after_cleanup`` gets the report unless an interrupt arrived, ``on_cleanup`` always."""

    driver: B1500Driver
    cleanup: CleanupReport | None

    def __init__(self, session: Session, *, intent: str, envelope: CompiledEnvelope | None, run: RunHandle | None,
                 lock_timeout_s: float = 5.0, plan_id: str | None = None,
                 mode: Literal["transaction", "shutdown"] = "transaction", abort: bool = True,
                 control: RunControl | None = None,
                 after_cleanup: Callable[[CleanupReport], None] | None = None,
                 on_cleanup: Callable[[CleanupReport], None] | None = None) -> None:
        self._session = session
        self._after_cleanup = after_cleanup
        self._on_cleanup = on_cleanup
        self.intent = intent
        self.envelope = envelope
        self.run = run
        self.control = control
        """Checkpoint state of the run (progress, abort watch); ``None`` = checkpoints only audit."""
        self.lock_timeout_s = lock_timeout_s
        self.plan_id = plan_id
        self.mode = mode
        self._always_abort = mode == "shutdown" and abort
        self.tx_id = new_tx_id()
        self.cleanup = None
        self.recovery: CleanupReport | None = None
        """Report of the recovery cleanup run at enter for a stale marker."""
        self.previous_marker: InflightMarker | None = None
        self.baseline_errors: list[InstrumentError] = []
        self._stack: ExitStack | None = None
        self._sink: AuditSink | None = None
        self._transport: AuditingTransport | None = None
        self._marker_written = False
        self._bus_begun = False
        self._cleanup_done = False
        self._used = False
        self.latch_error: Exception | None = None
        """What kept the latch out of ``fault.json`` (it is then held by this process and the marker stays)."""
        self._latch_durable = False
        self._deferring = False
        self._deferred: list[BaseException] = []
        """What the exit or a recovery caught while running its steps; re-raised afterwards."""
        self.audit_failures: list[str] = []
        """Lifecycle events that could not be recorded (an audit failure never stops cleanup or release)."""
        self.auto_calibration_before: bool | None = None
        """Auto-calibration state read before ``suspend_auto_calibration`` (``None`` = unknown)."""
        self.positive_control: PositiveControl | None = None
        """The hardware ``LOP?`` positive control of this transaction (``lop_positive_control``), if one ran."""
        self._auto_calibration_suspended = False
        self._holder: LockHolder | None = None
        self._state_saved_at: float | None = None
        self._wgfmu: WgfmuLink | None = None

    # -- audit ------------------------------------------------------------------------------------------------------

    @property
    def run_id(self) -> str | None:
        return None if self.run is None else self.run.run_id

    def _emit(self, ev: AuditEventName, data: dict[str, object] | None = None, *, error: str | None = None) -> None:
        sink = self._sink or self._session.audit
        try:
            payload = None if data is None else {key: _scalar(value) for key, value in data.items()}
            sink.emit(AuditEvent.now(ev, self._session.backend, run=self.run_id, tx=self.tx_id, intent=self.intent,
                                     data=payload, error=error))
        except Exception as exc:  # noqa: BLE001 - auditing must never block cleanup or the lock release
            self.audit_failures.append(f"{ev}: {type(exc).__name__}: {exc}")
        except BaseException as exc:  # an interrupt during the exit or a recovery waits for its end
            if not self._deferring:
                raise
            self._deferred.append(exc)
            self.audit_failures.append(f"{ev}: {type(exc).__name__} (deferred)")

    def _defer(self, action: Callable[[], _T], fallback: _T) -> _T:
        """Run one exit or recovery step to its end: what it raises goes to ``_deferred``; ``fallback`` is returned."""
        try:
            return action()
        except BaseException as exc:  # noqa: BLE001 - the remaining steps must run; re-raised afterwards
            self._deferred.append(exc)
            return fallback

    def _pop_deferred(self) -> BaseException | None:
        """The first deferred interrupt (else the first deferred exception), the others added to it as notes."""
        deferred, self._deferred = self._deferred, []
        if not deferred:
            return None
        first = next((d for d in deferred if not isinstance(d, Exception)), deferred[0])
        for other in deferred:
            if other is not first:
                first.add_note(f"also deferred: {type(other).__name__}: {other}")
        return first

    def mark(self, label: str) -> None:
        """Audit checkpoint ``label`` (event ``checkpoint``)."""
        self._emit("checkpoint", {"label": label})

    @contextmanager
    def _bind(self, transport: AuditingTransport) -> Iterator[None]:
        previous = transport.sink
        if self.run is not None:
            transport.sink = self.run.audit
        self._sink = transport.sink
        try:
            # one open of the audit file for the whole transaction (each event still flushed at once)
            with hold_audit(self._sink), transport.bind(run=self.run_id, tx=self.tx_id, intent=self.intent):
                yield
        finally:
            transport.sink = previous

    # -- enter ------------------------------------------------------------------------------------------------------

    def __enter__(self) -> Self:
        if self._used:
            raise RuntimeError("a Transaction can be entered only once")
        self._used = True
        session = self._session
        session.fault_latch.flush()
        if self.mode == "transaction" and self.envelope is not None:
            record = session.fault_latch.get()
            if record is not None:
                raise FaultLatched(record)
        transport = session.transport
        self._transport = transport
        holder = LockHolder(pid=os.getpid(), host=host_name(), adapter=session.adapter, plan_id=self.plan_id,
                            since=datetime.now(UTC))
        stack = ExitStack()
        stack.enter_context(session.lock.acquire(holder, timeout_s=self.lock_timeout_s))
        self._stack = stack
        try:
            stack.enter_context(self._bind(transport))
            self._emit("lock_acquired", {"resource": transport.resource, "pid": holder.pid, "host": holder.host,
                                         "adapter": holder.adapter, "plan_id": holder.plan_id})
            if self.mode == "transaction" and self.envelope is not None:
                record = session.fault_latch.get()  # re-checked under the lock
                if record is not None:
                    raise FaultLatched(record)
            session._bus_begin()
            self._bus_begun = True
            hooks = state_hooks(transport)
            if hooks is not None:
                hooks.load_state()
            target: Transport = transport if self.run is None else RawCapture(transport, self.run, self._emit)
            guard = None if self.envelope is None else OutputGuard(self.envelope, switches=session.switches)
            self.driver = B1500Driver(target, guard)
        except BaseException:
            self._release(save_state=False)
            raise
        try:
            self.previous_marker = read_inflight(session.inflight_path)
            if self.previous_marker is not None:  # its run may have left a WGFMU sequencer running
                self.wgfmu_link.assume_driven()
            latched = session.fault_latch.get()
            if latched is not None and latched.wgfmu_unconfirmed:  # a cleanup since left the WGFMU unconfirmed
                self.wgfmu_link.assume_driven()
            self._write_marker(holder)
            if self.mode == "transaction":
                if self.previous_marker is not None:
                    self._recover(self.previous_marker)
                self.baseline_errors = self.driver.errors(drain=True)
                for item in self.baseline_errors:
                    self._emit("instrument_error", {"code": item.code, "message": item.message, "phase": "baseline"})
        except BaseException as exc:
            self.__exit__(type(exc), exc, exc.__traceback__)
            raise
        return self

    def _write_marker(self, holder: LockHolder) -> None:
        """This transaction's marker (with the auto-calibration state once ``suspend_auto_calibration`` ran)."""
        self._holder = holder
        restore = _on_off(self.auto_calibration_before) if self._auto_calibration_suspended else None
        marker = InflightMarker(tx=self.tx_id, run=self.run_id, intent=self.intent, plan_id=self.plan_id,
                                resource=self._session.transport.resource, backend=self._session.backend,
                                pid=holder.pid, host=holder.host, adapter=holder.adapter, since=holder.since,
                                auto_calibration_before=restore)
        write_inflight(self._session.inflight_path, marker)
        self._marker_written = True

    def _spgu_hint(self) -> bool | None:
        """Whether an HV-SPGU is installed, from this driver's or the session's last inventory (``None``: unknown)."""
        known = spgu_installed(self.driver.last_inventory)
        if known is not None:
            return known
        live = self._session.last_live
        return spgu_installed(live.inventory if live is not None else None)

    def _recover(self, previous: InflightMarker) -> None:
        """Recover a crashed transaction's marker: cleanup (``AB`` first), its auto-calibration restore and
        ``Session.on_recovery``, each to its end. Unverified: the fault latches and ``CleanupUnverified`` is raised."""
        self._deferring = True
        try:
            failure = self._recover_steps(previous)
        finally:
            self._deferring = False
        deferred = self._pop_deferred()
        if deferred is not None:
            if failure is not None:
                deferred.add_note(str(failure))
            raise deferred
        if failure is not None:
            raise failure

    def _recover_steps(self, previous: InflightMarker) -> CleanupUnverified | None:
        outcome = self._defer(lambda: run_cleanup(self.driver, always_abort=True, emit=self._emit,
                                                  spgu=self._spgu_hint(), switches=self._session.switches,
                                                  wgfmu=self.wgfmu_link, shutdown=True), None)
        if outcome is None:
            return None  # interrupted outside a step: the exit cleans up
        if outcome.deferred is not None:
            self._deferred.append(outcome.deferred)
        report = outcome.report
        self._emit_recovery(previous, report)
        if report.verified == "unverified":
            self.recovery = self.cleanup = report
            self._cleanup_done = True
            run = f", run {previous.run}" if previous.run else ""
            reason = f"inflight recovery unverified (stale transaction {previous.tx}{run})"
            report = self.recovery = self.cleanup = self._defer(
                lambda: self._latch(report, reason, previous.run, all_channels=True), report)
            report = self.recovery = self.cleanup = self._defer(
                lambda: self._restore_previous_auto_calibration(previous, report), report)
            self._defer(lambda: self._notify_recovery(previous, report), None)
            what = "fault latched" if report.latched_fault else latch_not_written(report.latch_error or "unknown")
            return CleanupUnverified(report, f"inflight recovery could not verify the safe state; {what}")
        report = self.recovery = self._defer(lambda: self._restore_previous_auto_calibration(previous, report), report)
        self._defer(lambda: self._notify_recovery(previous, report), None)
        return None

    def _notify_recovery(self, previous: InflightMarker, report: CleanupReport) -> None:
        """Hand a recovered run to ``Session.on_recovery`` (archives it); a failure is audited, never raised."""
        hook = self._session.on_recovery
        if hook is None or previous.run is None:
            return
        try:
            hook(previous, report)
        except Exception as exc:  # noqa: BLE001 - archiving an orphan must never stop a recovery
            self._emit("checkpoint", {"label": "orphan_finalize_failed", "previous_run": previous.run[:80]},
                       error=f"{type(exc).__name__}: {exc}")

    def _latch(self, report: CleanupReport, reason: str, run_id: str | None, *, all_channels: bool) -> CleanupReport:
        """Latch the fault for an unverified cleanup (``all_channels``: a shutdown or recovery cleanup) with its
        ``wgfmu_unconfirmed`` (``_wgfmu_unconfirmed``); a latch already set keeps its record and only gains that flag.
        When ``fault.json`` cannot be written the latch is held by this process, ``latch_error`` says why and the
        marker stays: the report never claims a latch that is not on disk."""
        latch = self._session.fault_latch
        unconfirmed = self._wgfmu_unconfirmed(report, all_channels=all_channels)
        write = latch.write(reason, run_id, wgfmu_unconfirmed=unconfirmed)
        self._latch_durable = write.durable
        if write.durable:
            report = report.model_copy(update={"latched_fault": True})
        else:
            self.latch_error = write.error
            report = report.model_copy(update={"latch_error": (write.error_text or "")[:_DETAIL_LIMIT]})
        self._emit("cleanup_unverified", {"outputs": str(report.outputs_after), "fault_latched": write.durable})
        if not write.durable:
            self._emit("checkpoint", {"label": "fault_latch_write_failed"}, error=write.error_text)
        try:
            latch.announce(write)
        except BaseException as exc:  # noqa: BLE001 - auditing never decides the latch; an interrupt waits
            if not isinstance(exc, Exception):
                self._deferred.append(exc)
            self.audit_failures.append(f"fault: {type(exc).__name__}: {exc}")
        return report

    def _wgfmu_unconfirmed(self, report: CleanupReport, *, all_channels: bool) -> bool:
        """Whether ``report`` leaves the WGFMU safe state unconfirmed: its last ``wgfmu`` step failed, the link still
        has a phase open or unconfirmed, or (``all_channels``) no ``wgfmu`` step ran although the mainframe may have a
        WGFMU (unknown inventory: assumed; no loadable library: the step could not run). A transaction-mode cleanup
        without a ``wgfmu`` step had nothing to confirm: no phase ran, or its exit confirmed the safe state."""
        steps = [step for step in report.steps if step.step == "wgfmu"]
        if steps:
            return not steps[-1].ok
        link = self._wgfmu
        if link is not None and (link.pending or link.session_open or link.released is not None):
            return True
        if not all_channels:
            return False
        inventory = self.driver.last_inventory
        if inventory is None and self._session.last_live is not None:
            inventory = self._session.last_live.inventory
        return wgfmu_installed(inventory) is not False

    # -- body helpers -----------------------------------------------------------------------------------------------

    def checkpoint(self, done: int, total: int, phase: str = "", rows: RowsSource = None) -> None:
        """A segment ended (``done`` of ``total`` checkpoint units): audit it and, with a ``RunControl``, record
        progress and the segment's ``rows`` (or a callable building them), then ``RunCancelled`` on an abort."""
        self._emit("checkpoint", {"label": "progress", "done": done, "total": total, "phase": phase})
        if self.control is not None:
            self._save_state_now()
            self.control.checkpoint(done, total, phase, rows, warn=self._warn)

    def _save_state_now(self) -> None:
        """Persist the simulator state mid-run (throttled, no-op on hardware), so other processes see the outputs a
        killed run leaves on until the recovery; never raises."""
        hooks = state_hooks(self._transport) if self._transport is not None else None
        if hooks is None:
            return
        now = time.monotonic()
        if self._state_saved_at is not None and now - self._state_saved_at < STATE_SAVE_INTERVAL_S:
            return
        self._state_saved_at = now
        try:
            hooks.save_state()
        except Exception as exc:  # noqa: BLE001 - recorded; the run goes on
            self._emit("checkpoint", {"label": "save_state_failed"}, error=f"{type(exc).__name__}: {exc}")

    def check_abort(self) -> None:
        """Raise ``RunCancelled`` when an abort was requested (readback loops call this at least once a second)."""
        if self.control is not None:
            self.control.check_abort()

    def lop_positive_control(self, channels: Sequence[int]) -> PositiveControl | None:
        """The hardware ``LOP?`` positive control: call right after ``CN`` of ``channels`` (SMU or MFCMU; Table 4-26
        has no code for SPGU/WGFMU slots) and before any source level; ``None`` on the simulator (no I/O), the first
        result again when called twice. A two-slot module is read at its higher slot (``lop_slot``).
        ``PositiveControlFailed`` when a slot of ``channels`` reads ``00``, which leaves the cleanup unverified
        (latch)."""
        if self.positive_control is not None:
            return self.positive_control
        if sim_instrument(self.driver.transport) is not None or not channels:
            return None
        inventory = self._inventory()
        read = {int(ch): lop_slot(int(ch), inventory) for ch in channels}
        states = self.driver.output_state()
        slots = sorted({slot for slot, _ in read.values()})
        codes = {slot: states[slot].state if slot in states else "missing" for slot in slots}
        off = [slot for slot in slots if slot not in states or not states[slot].output_on]
        listed = ", ".join(str(ch) for ch in channels)
        higher = "".join(f"; slot {slot} reports the {module} of channel {ch} (its higher slot)"
                         for ch, (slot, module) in sorted(read.items()) if module is not None)
        detail = (f"{_codes_text(codes)} with the output switches of channels {listed} on{higher}" if not off else
                  f"slot(s) {', '.join(str(slot) for slot in off)} read 00 although the run had switched on the "
                  f"output switches of channels {listed} ({_codes_text(codes)}{higher})")
        control = PositiveControl(channels=[int(ch) for ch in channels], codes=codes, ok=not off, detail=detail)
        self.positive_control = control
        self._emit("checkpoint", {"label": "lop_positive_control", "ok": control.ok, "detail": detail},
                   error=None if control.ok else f"PositiveControlFailed: {detail}")
        if not control.ok:
            raise PositiveControlFailed(control)
        return control

    def _inventory(self) -> ModuleInventory | None:
        """This driver's or the session's last ``UNT?`` inventory, else ``UNT?`` read now (a query; an unreadable
        answer leaves it unknown, so a two-slot module's control fails closed)."""
        if self.driver.last_inventory is not None:
            return self.driver.last_inventory
        live = self._session.last_live
        if live is not None and live.inventory is not None:
            return live.inventory
        try:
            return self.driver.modules()
        except DriverError as exc:
            self._warn("lop_inventory_unreadable", exc)
            return None

    def _warn(self, what: str, exc: BaseException) -> None:
        self._emit("checkpoint", {"label": what}, error=f"{type(exc).__name__}: {exc}")

    def suspend_auto_calibration(self, before: bool | None) -> None:
        """R-CAL-02 (asynchronous runs): send ``CM 0`` now and restore ``before`` (``None`` = unknown, left off) after
        a verified cleanup. The marker records ``before`` first, so a recovery after a crash restores it too."""
        self.auto_calibration_before = before
        self._auto_calibration_suspended = True
        if self._marker_written and self._holder is not None:
            self._write_marker(self._holder)
        self.driver.set_auto_calibration(False)
        self._emit("checkpoint", {"label": "auto_calibration_off", "before": _on_off(before)})

    def _restore_previous_auto_calibration(self, previous: InflightMarker, report: CleanupReport) -> CleanupReport:
        """The recovery's ``restore`` step: the auto-calibration state the crashed transaction's marker recorded."""
        if previous.auto_calibration_before is None:
            return report
        before = _SWITCH.get(previous.auto_calibration_before)
        return self._restore_auto_calibration(report, before, source="recovery of the crashed run")

    def _restore_auto_calibration(self, report: CleanupReport, before: bool | None = None, *,
                                  source: str | None = None) -> CleanupReport:
        """The ``restore`` step: auto-calibration back as before the run, only after a verified cleanup (else it stays
        off). ``source`` names the crashed transaction whose ``before`` this is and prefixes the detail."""
        if source is None:
            before = self.auto_calibration_before
        attempt = max((s.attempt for s in report.steps), default=1)
        error: str | None = None
        if report.verified == "unverified":
            ok, detail = False, "skipped: cleanup unverified; auto-calibration stays off (CM 0)"
        elif before is None:
            ok, detail = True, "auto-calibration state before the run unknown; left off (CM 0, initial setting)"
        elif not before:
            ok, detail = True, "auto-calibration stays off (it was off before the run)"
        else:
            command = flex.cm(1)
            try:
                self.driver.set_auto_calibration(True)
                ok, detail = True, f"{command}: auto-calibration restored to on"
            except Exception as exc:  # noqa: BLE001 - recorded; the outputs are already verified off
                ok, detail = False, f"{command} failed ({type(exc).__name__}: {exc}); auto-calibration stays off"
                error = detail
        if source is not None:
            detail = f"{source}: {detail}"
        step = CleanupStep(step="restore", ok=ok, attempt=attempt, detail=detail[:_DETAIL_LIMIT])
        self._emit("cleanup_step", {"step": "restore", "ok": ok, "attempt": attempt, "detail": step.detail},
                   error=error)
        return report.model_copy(update={"steps": [*report.steps, step]})

    def snapshot(self, *, wgfmu: bool = False) -> LiveState:
        """Live state under this transaction's lock for the pre-execute rules: the persistent settings first (what an
        earlier run or program left), then ``read_live_state``. On visa it carries the WGFMU library probe;
        ``wgfmu=True`` also reads the library's channel ids and the declared RSUs' rest states (R-WG-01)."""
        session = self._session
        settings = read_persistent_settings(self.driver)
        live = read_live_state(self.driver, backend=session.backend, resource=session.transport.resource,
                               earlier_errors=self.baseline_errors, switches=session.switches,
                               set_selector_control=True)
        library = session.wgfmu_library()
        update: dict[str, object] = {"persistent_settings": settings}
        if library is not None:
            update["wgfmu_library"] = library
        if wgfmu:
            read = self.wgfmu_link.read_live()
            update["wgfmu_channels"] = read.channels
            if read.rsu_states:
                update["switch_states"] = {**(live.switch_states or {}), **read.rsu_states}
        live = live.model_copy(update=update)
        session.last_live = live
        return live

    def apply_routes(self, routes: Sequence[Route], *, phase: str) -> dict[str, SwitchState]:
        """Switch one phase of the plan's routes through the guarded driver, wait the selector settle time and verify
        the read-back (``routes.apply_phase``), audited as checkpoint ``routes``; returns the states read back. A route
        that is neither one of the plan's nor a rest state raises ``EnvelopeViolation`` before anything is sent."""
        listed = ", ".join(str(r) for r in routes)
        try:
            states = apply_phase(self.driver, routes, {s.id: s for s in self._session.switches})
        except Exception as exc:
            self._emit("checkpoint", {"label": "routes", "phase": phase, "routes": listed},
                       error=f"{type(exc).__name__}: {exc}")
            raise
        self._emit("checkpoint", {"label": "routes", "phase": phase, "routes": listed,
                                  "readback": ", ".join(f"{t} {s}" for t, s in sorted(states.items()))})
        return states

    @property
    def wgfmu_link(self) -> WgfmuLink:
        """The WGFMU side of this transaction (library session, FLEX release, safe state; created on first use)."""
        if self._wgfmu is None:
            self._wgfmu = WgfmuLink(self)
        return self._wgfmu

    @property
    def wgfmu_phases(self) -> list[str]:
        """How the FLEX link made room in each WGFMU phase (``unlocked``, ``closed``, ``unlocked (flex_io)``)."""
        return [] if self._wgfmu is None else list(self._wgfmu.phases)

    def wgfmu_phase(self, *, flex_io: bool = False) -> WgfmuPhase:
        """``with tx.wgfmu_phase() as wg:`` FLEX lock released (or the link closed with ``wgfmu.flex_during_phase:
        close`` unless ``flex_io``: a kind that sends FLEX inside the phase), library session opened and initialized,
        the guarded ``WgfmuDriver`` yielded; the exit always runs the safe-state step and relocks. ``WgfmuError``
        without an available library (nothing was released), ``WgfmuSafeStateFailed`` when the exit of a successful
        body cannot confirm the safe state."""
        how = self._session.settings.wgfmu.flex_during_phase
        return WgfmuPhase(self.wgfmu_link, self.driver.guard, how=how, flex_io=flex_io)

    # -- exit -------------------------------------------------------------------------------------------------------

    def _note_exception(self, exc: BaseException) -> None:
        text = f"{type(exc).__name__}: {exc}"
        if isinstance(exc, EnvelopeViolation):
            self._emit("envelope_violation", {"reason": exc.reason, "channel": exc.channel, "quantity": exc.quantity,
                                              "level": exc.level, "compliance": exc.compliance, "limit": exc.limit},
                       error=text)
        else:
            self._emit("checkpoint", {"label": "exception", "type": type(exc).__name__}, error=text)

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: TracebackType | None) -> Literal[False]:
        self._deferring = True
        try:
            if exc is not None:
                self._defer(lambda: self._note_exception(exc), None)
            if not self._cleanup_done:
                self._cleanup_done = True
                self._defer(self._exit_cleanup, None)
                then, report = self._after_cleanup, self.cleanup
                interrupted = exc is not None or any(not isinstance(d, Exception) for d in self._deferred)
                if then is not None and report is not None and not interrupted:
                    self._defer(lambda: then(report), None)
            hook, report = self._on_cleanup, self.cleanup
            if hook is not None and report is not None:
                self._on_cleanup = None  # once per transaction (a recovery that failed already ran the cleanup)
                self._defer(lambda: hook(report), None)
        finally:
            self._release(save_state=True)
        deferred = self._pop_deferred()
        if exc is not None:
            text = latch_not_written(self.cleanup.latch_error) if self.cleanup and self.cleanup.latch_error else None
            if text and text not in str(exc) and not any(text in note for note in getattr(exc, "__notes__", ())):
                exc.add_note(f"cleanup unverified; {text}")
            if deferred is not None:
                exc.add_note(f"{type(deferred).__name__} during the exit, deferred until cleanup and release had run: "
                             f"{deferred}")
            return False
        if deferred is not None:
            raise deferred
        if self.mode == "transaction" and self.cleanup is not None and self.cleanup.verified == "unverified":
            raise CleanupUnverified(self.cleanup)
        return False

    def _exit_cleanup(self) -> None:
        """The cleanup, then the latch (unverified) or ``cleanup_verified``, the auto-calibration restore and, in
        ``shutdown`` mode, the recovery of a found marker; each step runs to its end."""
        outcome = run_cleanup(self.driver, always_abort=self._always_abort, emit=self._emit,
                              positive=self.positive_control, spgu=self._spgu_hint(),
                              switches=self._session.switches, wgfmu=self.wgfmu_link, shutdown=self.mode == "shutdown")
        if outcome.deferred is not None:
            self._deferred.append(outcome.deferred)
        report = self.cleanup = outcome.report
        previous = self.previous_marker
        if report.verified == "unverified":
            reason = (f"safe shutdown unverified ({self.intent})" if self.mode == "shutdown"
                      else f"cleanup unverified after '{self.intent}' (transaction {self.tx_id})")
            if self.positive_control is not None and not self.positive_control.ok:
                reason += f"; LOP? positive control failed: {self.positive_control.detail}"
            report = self.cleanup = self._defer(
                lambda: self._latch(report, reason, self.run_id, all_channels=self.mode == "shutdown"), report)
        else:
            self._emit("cleanup_verified", {"method": report.verified, "errors": len(report.errors)})
        if self._auto_calibration_suspended:
            report = self.cleanup = self._defer(lambda: self._restore_auto_calibration(report), report)
        if self.mode == "shutdown" and previous is not None:
            report = self.cleanup = self._defer(lambda: self._restore_previous_auto_calibration(previous, report),
                                                report)
            self._emit_recovery(previous, report)
            self._defer(lambda: self._notify_recovery(previous, report), None)

    def _emit_recovery(self, previous: InflightMarker, report: CleanupReport) -> None:
        self._emit("recovery_cleanup", {"previous_tx": previous.tx, "previous_run": previous.run,
                                        "previous_pid": previous.pid, "previous_intent": previous.intent,
                                        "verified": report.verified})

    def _release(self, *, save_state: bool) -> None:
        """Save the simulator state, settle the marker, unlock and close the bus, release the lock; each step is tried
        even when an earlier one fails or is interrupted."""
        stack, self._stack = self._stack, None
        if stack is None:
            return
        try:
            if save_state and self._transport is not None:
                self._defer(self._save_state, None)
            if self._marker_written:
                self._defer(self._settle_marker, None)
            if self._bus_begun:
                self._bus_begun = False
                self._defer(self._session._bus_end, None)
            self._emit("lock_released", {"resource": self._session.transport.resource})
        finally:
            stack.close()

    def _save_state(self) -> None:
        hooks = state_hooks(self._transport)
        if hooks is not None:
            try:
                hooks.save_state()
            except Exception as exc:  # noqa: BLE001 - recorded; the lock must still be released
                self._emit("checkpoint", {"label": "save_state_failed"}, error=f"{type(exc).__name__}: {exc}")

    def _settle_marker(self) -> None:
        """Remove the marker after a verified cleanup or a latch on disk; otherwise it stays, so the next transaction
        of any process on this resource recovers first."""
        cleanup = self.cleanup
        if (cleanup is not None and cleanup.verified != "unverified") or self._latch_durable:
            try:
                remove_file(self._session.inflight_path)
                self._marker_written = False
            except OSError as exc:
                self._emit("checkpoint", {"label": "inflight_remove_failed"}, error=str(exc))
            return
        self._emit("checkpoint", {"label": "inflight_marker_kept", "marker_tx": self.tx_id})
