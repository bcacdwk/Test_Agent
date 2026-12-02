"""``Transaction``: one locked, audited instrument transaction with guaranteed cleanup (blueprint 2.4, 2.7, 3).

``__enter__``: a fault latch this process holds is written if it can be now (``FaultLatch.flush``), fault-latch
check (a sourcing transaction refuses with ``fault_latched``, zero I/O), instrument lock,
bus open + exclusive lock (blueprint v2 2.4: per transaction; ``BusLocked`` when another client holds the bus, zero
I/O, marker untouched), simulator state load, the resource's in-flight marker ``<state_dir>/inflight-<resource
slug>.json`` (``session/inflight.py``); if a previous marker of the resource is still there (or a legacy
``inflight.json`` that names it) its transaction never finished (crash), so a recovery cleanup runs first (``AB``,
``DZ``, ``CL``, verify; audit ``recovery_cleanup``); then a baseline ``ERRX?`` drain. Markers of other resources in
the same state folder are never read, recovered or removed. The body uses ``tx.driver``, guarded by an ``OutputGuard``
of the plan's envelope (no envelope: no guard, so every source operation refuses).

``__exit__`` runs for ANY exit, ``BaseException`` and ``EnvelopeViolation`` included: 1-6 the cleanup sequence of
``session/cleanup.py`` (``run_cleanup``: abort, SPGU stop, WGFMU safe state, zero, routes, ``CL``, ``ERRX?`` drain,
verify; one retry after a device clear), then
7 still unverified (``DZ``, ``CL`` or the verification failed in the last attempt) -> fault latch written + audit
``cleanup_unverified``, then the ``on_cleanup`` hook with the report (a run's correction store; also after an
exception or interrupt) 8 save the simulator state, hand a run over to its archive (``finalizing-<run id>.json``
with the cleanup report, ``session/inflight.py``), settle the in-flight marker, unlock and close the bus
(``process`` mode: unlock only), release the lock.
Each step runs to its end: what is raised meanwhile (a second Ctrl-C during an audit write) is deferred until the
lock is released, also in a recovery. The marker goes only after a verified cleanup or a latch written to
``fault.json``, and for a transaction with a run only once its finalize record is written (else the marker stays, so
a recovery hands the run over again); when the latch cannot be written this process holds it (``FaultLatch.held``,
sourcing refused), the report says so (``latch_error``, ``latched_fault`` false) and the marker stays (an
unrecovered crashed transaction's own marker put back: its run and auto-calibration state), so every process on this
resource recovers first.
The original exception is never suppressed (a deferred one becomes a note on it). When the body succeeded,
``__exit__`` raises a deferred exception or interrupt, else ``CleanupUnverified`` if the cleanup is unverified.

Audit: every event of the transaction carries its ``tx`` id and intent; with a ``RunHandle`` the transport I/O and
the lifecycle events go to the run's sink (``audit.jsonl`` of the run folder) and every measurement read is handed to
``RunHandle.save_raw`` before it is parsed, so raw data survives parser errors and later failures. Without a run
they go to the session's sink (``<state_dir>/audit/YYYY-MM-DD.jsonl``).

Routes (blueprint v2 2.6, WP9.2): the ``OutputGuard`` knows the station's switches (their ``rest`` states may always
be restored); kinds switch with ``apply_routes(routes, phase=...)`` (one phase of the plan's ``routes_by_phase``:
guarded, ``ERMOD 1`` first, settle wait, read-back verified, audited as checkpoint ``routes``); ``snapshot`` fills
``LiveState.switch_states`` for the pre-execute rule R-ROUTE-01 (``ERMOD 1`` first when the station declares a
selector).

WGFMU (blueprint v2 0 #7, 2.6; WP10.3): ``with tx.wgfmu_phase() as wg:`` releases the FLEX exclusive lock, opens and
initializes the library session and yields the guarded ``WgfmuDriver``; its exit always runs step 3 and relocks
(``session/wgfmu_phase.py``). ``snapshot(wgfmu=True)`` reads the library's channel ids and the RSU states.

Runs (blueprint v2 2.6): kinds call ``checkpoint(done, total, phase, rows)`` between segments and long readback
loops call ``check_abort()``; with a ``RunControl`` (``session/runner.py``) this records the progress of an
asynchronous run and raises ``RunCancelled`` when ``safe_shutdown`` asked (any process, abort file), which the exit
path handles like any other exception: full cleanup, verified. ``suspend_auto_calibration`` (R-CAL-02) sends
``CM 0`` and makes the cleanup restore the state read before the run (``restore`` step after the verification;
skipped when the cleanup could not verify the outputs). The in-flight marker records that state first
(``auto_calibration_before``), so when the process dies mid-run (a harness that kills the MCP server, WP7.7) the next
transaction's recovery cleanup restores it too (WP11.1; bring-up L9 ``autocal_restored`` after the kill drill). When
that cleanup (the run's own or the recovery) cannot verify the safe state, the state stays off and the fault latch
keeps it (``FaultRecord.auto_calibration``); after ``b1500 fault clear`` the first transaction on the resource whose
cleanup is verified while no fault is latched restores it in one more ``restore`` step (``session/fault.py``). A
recovery cleanup of a stale in-flight marker is reported to ``Session.on_recovery`` for every crashed transaction it
stands for (the executor finalizes each orphaned run folder), after a finalize record for each crashed run is on disk
(a failed hook leaves the run to the sweep of ``catalog/running.py``); until then the recovering transaction's own
marker lists them (``InflightMarker.recovering``), so a crash during the recovery loses no run.

``LOP?`` positive control (blueprint v2 10.2 row 6.2; v1 ATV-1, ATV-23): on hardware a kind calls
``lop_positive_control(channels)`` right after ``CN`` (outputs on at 0 V, before any level): ``LOP?`` must report a
non-``00`` code for every slot it switched on. The reading goes to the audit (``checkpoint``
``lop_positive_control``) and into ``CleanupReport.positive_control`` (the run manifest), next to the cleanup's
all-``00`` reading, as the evidence behind ``verified: lop``. A slot reading ``00`` raises ``PositiveControlFailed``
before any level is applied, and the cleanup then cannot verify (``LOP?`` has shown that it does not see the output
switches), so the fault latches. The simulator needs no control (its cleanup reads the simulated state).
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
    AutoCalibrationRestore,
    AutoCalibrationState,
    CleanupReport,
    CleanupStep,
    LockHolder,
    PositiveControl,
)
from b1500_test_agent.models.station import InstrumentError, LiveState, channel_slot
from b1500_test_agent.session.cleanup import run_cleanup, sim_instrument, spgu_installed
from b1500_test_agent.session.fault import (
    CleanupUnverified,
    FaultLatched,
    PositiveControlFailed,
    latch_not_written,
    read_restore,
    restore_path,
)
from b1500_test_agent.session.inflight import (
    FinalizeRecord,
    InflightMarker,
    crashed_markers,
    merge_markers,
    new_tx_id,
    read_inflight,
    write_finalizing,
    write_inflight,
)
from b1500_test_agent.session.raw_capture import RawCapture
from b1500_test_agent.session.routes import apply_phase, cleanup_scope, read_states
from b1500_test_agent.session.wgfmu_phase import WgfmuLink, WgfmuPhase
from b1500_test_agent.transport.audit import AuditingTransport, AuditSink, hold_audit
from b1500_test_agent.transport.base import Transport, state_hooks

if TYPE_CHECKING:
    from b1500_test_agent.session.runner import RowsSource, RunControl
    from b1500_test_agent.session.session import Session

STATE_SAVE_INTERVAL_S = 1.0
"""Least wall time between two saves of the simulator state at checkpoints (the persisted state then shows what a
killed run left on, as the real instrument would, without a save per segment of a fast simulated run)."""

_DETAIL_LIMIT = 500

_T = TypeVar("_T")


# -- The run seen from a transaction --------------------------------------------------------------------------------


@runtime_checkable
class RunHandle(Protocol):
    """What a transaction needs from a run folder; implemented by the archive (WP1.7).

    ``run_id`` is stamped on every audit event; ``audit`` is the run's own sink (``<run>/audit.jsonl``), which
    receives the transport I/O and lifecycle events of the transaction; ``save_raw`` stores the exact text of one
    measurement read (``raw/block-NNN.txt``) and returns where it went (run-relative path). It is called for every
    read after ``XE``, before parsing, so raw data is kept even when parsing or the rest of the run fails.
    """

    run_id: str
    audit: AuditSink

    def save_raw(self, raw: str) -> str:
        """Store one raw measurement response; returns its run-relative path."""
        ...


# -- Live state -------------------------------------------------------------------------------------------------------


def read_live_state(driver: B1500Driver, *, backend: Backend, resource: str,
                    earlier_errors: list[InstrumentError] | None = None, switches: Sequence[SwitchSpec] = (),
                    set_selector_control: bool = False) -> LiveState:
    """Snapshot through ``driver``: ``*IDN?``, ``UNT?``, ``ERRX?`` drain, ``*STB?``, ``LOP?`` and, when the station
    declares switches, their states (``switch_states``: the outputs that could be read, ``session/routes.py``).

    ``earlier_errors`` (e.g. a transaction's baseline drain) are listed before the newly drained ones. Read-only
    unless ``set_selector_control`` (a transaction's pre-execute snapshot), which sends ``ERMOD 1`` first when a
    declared selector's control mode is off, since ``ERSSP?`` is defined only with it (R-ROUTE-01 pre).
    """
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
    """``*LRN?`` of every ``flex.PERSISTENT_LRN_TYPES`` type (filter, series resistor, range mode, ADC and ADC zero,
    wait times, time stamp: the settings that outlive a transaction), each answer as received, keyed by its query.
    Queries only; a link error propagates (a missing answer must not shift the answers of later queries)."""
    return {flex.lrn_q(kind): driver.learn(kind) for kind in flex.PERSISTENT_LRN_TYPES}


def _codes_text(codes: dict[int, str]) -> str:
    """``slot 3 01, slot 4 01`` (``LOP?`` codes by slot) for audit details and messages."""
    return ", ".join(f"slot {slot} {code}" for slot, code in sorted(codes.items()))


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
    """__enter__: fault-latch check, lock, write <state_dir>/inflight-<resource slug>.json, recover if a previous
    inflight marker of the resource exists (AB, DZ, CL, verify), baseline ERRX drain. Body uses tx.driver (guarded).
    __exit__ runs for ANY exit incl. BaseException/EnvelopeViolation: 1 AB if XE issued and not complete
    (sent alone; on timeout device_clear then AB) 2 DZ (2b declared switches to rest, WP9.2) 3 CL 4 ERRX drain
    5 verify outputs off (LOP? on hw, sim_state on sim) and switches at rest 6 on any step error: device_clear, retry
    once 7 still unverified → fault latch written (or held by this process) +
    audit cleanup_unverified 8 remove inflight marker (verified or latch on disk only), unlock + close the bus,
    release lock. Interrupts inside the exit are deferred until it ends. Never suppresses the original exception.

    Created by ``Session.transaction`` (and, in ``shutdown`` mode, by ``Session.safe_shutdown``: no latch check,
    no recovery or baseline drain, cleanup with an unconditional ``AB`` when ``abort``, never raises
    ``CleanupUnverified``; ``after_cleanup`` gets the cleanup report before the release, under the lock, unless an
    interrupt arrived). ``on_cleanup`` gets the report of every cleanup that ran, under the lock, whatever ended the
    body (an exception or an interrupt included); what it raises is deferred like any step of the exit. Single use;
    not re-entrant.
    """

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
        """Report of the recovery cleanup run at ``__enter__`` for a stale inflight marker (else ``None``)."""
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
        """What kept the fault latch from being written to ``fault.json``, if anything (the report's ``latch_error``:
        the latch is held by this process and the in-flight marker stays)."""
        self._latch_durable = False
        self._unrecovered: InflightMarker | None = None
        """A crashed transaction's marker found at ``__enter__`` whose recovery has not been verified yet."""
        self._legacy_left = False
        """A legacy ``inflight.json`` naming this resource was recovered (its transactions are listed in this
        transaction's marker) but could not be removed yet."""
        self._deferring = False
        self._deferred: list[BaseException] = []
        """What the exit (or a recovery) caught while it ran its steps to their end; re-raised afterwards."""
        self.audit_failures: list[str] = []
        """Lifecycle events that could not be recorded (an audit failure never stops cleanup or release)."""
        self.auto_calibration_before: bool | None = None
        """Auto-calibration state read before ``suspend_auto_calibration`` (``None`` = unknown)."""
        self.positive_control: PositiveControl | None = None
        """The hardware ``LOP?`` positive control of this transaction (``lop_positive_control``), if one ran."""
        self._auto_calibration_suspended = False
        self._holder: LockHolder | None = None
        self._pending_restore: AutoCalibrationState | None = None
        """A crashed transaction's auto-calibration state not restored yet: carried in this transaction's marker until
        the recovery restored it, so a crash during the recovery itself does not lose it."""
        self._latched_restore: AutoCalibrationState | None = None
        """The auto-calibration state the fault latch this transaction wrote keeps for after a fault clear."""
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
        """Run one step of the exit or of a recovery to its end: what it raises is kept in ``_deferred`` (re-raised
        once the steps are done) and ``fallback`` returned instead."""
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
            # one open of the audit file for the whole transaction (each event still flushed at once): WP6.5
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
            legacy = session.legacy_marker()
            self.previous_marker = self._unrecovered = merge_markers(read_inflight(session.inflight_path), legacy)
            if self.previous_marker is not None:
                self._pending_restore = self.previous_marker.auto_calibration_before
            self._write_marker(holder)
            if legacy is not None:  # its transactions are in this transaction's marker now
                self._legacy_left = True
                self._remove_legacy()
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
        """This transaction's marker; while a crashed transaction's recovery is not verified it lists the crashed
        markers (``recovering``) and carries their auto-calibration state to restore."""
        self._holder = holder
        restore = _on_off(self.auto_calibration_before) if self._auto_calibration_suspended else self._pending_restore
        recovering = [] if self._unrecovered is None else crashed_markers(self._unrecovered)
        marker = InflightMarker(tx=self.tx_id, run=self.run_id, intent=self.intent, plan_id=self.plan_id,
                                resource=self._session.transport.resource, backend=self._session.backend,
                                pid=holder.pid, host=holder.host, adapter=holder.adapter, since=holder.since,
                                auto_calibration_before=restore, recovering=recovering)
        write_inflight(self._session.inflight_path, marker)
        self._marker_written = True

    def _remove_legacy(self) -> None:
        """Remove the recovered legacy ``inflight.json`` (its transactions are in this resource's marker); a failure
        is audited and retried when the marker is settled."""
        try:
            remove_file(self._session.legacy_inflight_path)
            self._legacy_left = False
        except OSError as exc:
            self._emit("checkpoint", {"label": "legacy_marker_remove_failed"}, error=f"{type(exc).__name__}: {exc}")

    def _spgu_hint(self) -> bool | None:
        """Whether an HV-SPGU is installed, from the inventory this transaction's driver or the session's last
        snapshot read (``None``: unknown, the cleanup reads ``UNT?``)."""
        known = spgu_installed(self.driver.last_inventory)
        if known is not None:
            return known
        live = self._session.last_live
        return spgu_installed(live.inventory if live is not None else None)

    def _recover(self, previous: InflightMarker) -> None:
        """The recovery of a crashed transaction's marker (``AB`` first, every installed family), its auto-calibration
        restore and ``Session.on_recovery``; each step runs to its end, interrupts are raised afterwards. Unverified:
        the fault latches (the crashed run named) and ``CleanupUnverified`` is raised."""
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
            return None  # interrupted outside a step: the exit cleans up, the crashed marker goes back (_settle_marker)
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
                lambda: self._latch(report, reason, previous.run, previous.auto_calibration_before), report)
            report = self.recovery = self.cleanup = self._defer(
                lambda: self._restore_previous_auto_calibration(previous, report), report)
            self._defer(lambda: self._notify_recovery(previous, report), None)
            what = "fault latched" if report.latched_fault else latch_not_written(report.latch_error or "unknown")
            return CleanupUnverified(report, f"inflight recovery could not verify the safe state; {what}")
        report = self.recovery = self._defer(lambda: self._restore_previous_auto_calibration(previous, report), report)
        if not self._defer(lambda: self._notify_recovery(previous, report), False):
            return None  # a crashed run's finalize record is not on disk: the marker keeps it for the next recovery
        self._unrecovered = None
        if self._holder is not None:  # recovered, restored and handed over: this transaction's marker drops them
            self._pending_restore = None
            self._write_marker(self._holder)
        return None

    def _notify_recovery(self, previous: InflightMarker, report: CleanupReport) -> bool:
        """Hand a recovery over once per crashed transaction with a run (the found marker and those it was
        recovering): its finalize record with the recovery's report first, then ``Session.on_recovery`` (the executor
        archives the orphaned run and removes the record; when that fails the record stays for the sweep). Returns
        whether every such run's record is on disk; never raises an ``Exception``. A marker whose run is no run id
        (edited by hand) names no run folder: it is audited and skipped, so it cannot keep the marker forever."""
        hook = self._session.on_recovery
        recorded = True
        for crashed in crashed_markers(previous):
            if crashed.run is None:
                continue
            try:
                record = FinalizeRecord.of(crashed, crashed.run, report, recovered=True)
            except ValueError:
                self._emit("checkpoint", {"label": "finalize_record_skipped", "previous_run": crashed.run[:80]},
                           error="the marker's run is not a run id")
                continue
            try:
                write_finalizing(self._session.state_dir, record)
            except OSError as exc:
                recorded = False
                self._emit("checkpoint", {"label": "finalize_record_failed", "previous_run": crashed.run},
                           error=f"{type(exc).__name__}: {exc}")
            if hook is None:
                continue
            try:
                hook(crashed, report)
            except Exception as exc:  # noqa: BLE001 - archiving an orphan must never stop a recovery
                self._emit("checkpoint", {"label": "orphan_finalize_failed", "previous_run": crashed.run},
                           error=f"{type(exc).__name__}: {exc}")
        return recorded

    def _latch(self, report: CleanupReport, reason: str, run_id: str | None,
               restore: AutoCalibrationState | None = None) -> CleanupReport:
        """Step 7: write the fault latch for an unverified cleanup (``latched_fault``), keeping ``restore``, the
        auto-calibration state the cleanup cannot put back (``FaultRecord.auto_calibration``). When ``fault.json``
        cannot be written the latch is held by this process, ``latch_error`` says why and the marker stays
        (``_settle_marker``); the report never claims a latch that is not on disk."""
        latch = self._session.fault_latch
        kept = None if restore is None else AutoCalibrationRestore(resource=self._session.transport.resource,
                                                                    before=restore, run_id=run_id)
        write = latch.write(reason, run_id, auto_calibration=kept)
        self._latch_durable = write.durable
        if write.durable and not write.already_latched:
            self._latched_restore = restore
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

    # -- body helpers -----------------------------------------------------------------------------------------------

    def checkpoint(self, done: int, total: int, phase: str = "", rows: RowsSource = None) -> None:
        """A segment of the run ended (``done`` of ``total`` checkpoint units, e.g. steps of a stepped sweep): audit
        it and, with a ``RunControl``, record progress and the segment's ``rows`` (asynchronous runs), then raise
        ``RunCancelled`` when an abort was requested. ``rows`` may be a callable (built only when recorded)."""
        self._emit("checkpoint", {"label": "progress", "done": done, "total": total, "phase": phase})
        if self.control is not None:
            self._save_state_now()
            self.control.checkpoint(done, total, phase, rows, warn=self._warn)

    def _save_state_now(self) -> None:
        """Persist the simulator state mid-run (throttled; no-op on hardware) so that other processes see the outputs
        a killed run leaves on until the in-flight recovery (blueprint v2 2.6 residual); never raises."""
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
        """The ``LOP?`` positive control (module docstring): call right after ``CN`` of ``channels`` (SMU or MFCMU
        channels; Table 4-26 has no code for SPGU/WGFMU slots, ATV-23) and before any source level. Returns ``None``
        on the simulator (no I/O) and the first result when called again in the same transaction.

        Raises:
            PositiveControlFailed: If a slot of ``channels`` reads ``00`` (output switch apparently off).
        """
        if self.positive_control is not None:
            return self.positive_control
        if sim_instrument(self.driver.transport) is not None or not channels:
            return None
        states = self.driver.output_state()
        slots = sorted({channel_slot(int(ch)) for ch in channels})
        codes = {slot: states[slot].state if slot in states else "missing" for slot in slots}
        off = [slot for slot in slots if slot not in states or not states[slot].output_on]
        listed = ", ".join(str(ch) for ch in channels)
        detail = (f"{_codes_text(codes)} with the output switches of channels {listed} on" if not off else
                  f"slot(s) {', '.join(str(slot) for slot in off)} read 00 although the run had switched on the "
                  f"output switches of channels {listed} ({_codes_text(codes)})")
        control = PositiveControl(channels=[int(ch) for ch in channels], codes=codes, ok=not off, detail=detail)
        self.positive_control = control
        self._emit("checkpoint", {"label": "lop_positive_control", "ok": control.ok, "detail": detail},
                   error=None if control.ok else f"PositiveControlFailed: {detail}")
        if not control.ok:
            raise PositiveControlFailed(control)
        return control

    def _warn(self, what: str, exc: BaseException) -> None:
        self._emit("checkpoint", {"label": what}, error=f"{type(exc).__name__}: {exc}")

    def suspend_auto_calibration(self, before: bool | None) -> None:
        """R-CAL-02 (asynchronous runs): send ``CM 0`` now and restore ``before`` (the state read before the run;
        ``None`` = unknown, left off) in the cleanup, after the outputs are verified off. The in-flight marker records
        ``before`` first, so a recovery after a crash restores it as well (module docstring)."""
        self.auto_calibration_before = before
        self._auto_calibration_suspended = True
        if self._marker_written and self._holder is not None:
            self._write_marker(self._holder)
        self.driver.set_auto_calibration(False)
        self._emit("checkpoint", {"label": "auto_calibration_off", "before": _on_off(before)})

    def _restore_previous_auto_calibration(self, previous: InflightMarker, report: CleanupReport) -> CleanupReport:
        """The ``restore`` step of a recovery cleanup: the auto-calibration state the crashed transaction had
        suspended (its marker's ``auto_calibration_before``); nothing when it had not."""
        if previous.auto_calibration_before is None:
            return report
        before = _SWITCH.get(previous.auto_calibration_before)
        return self._restore_auto_calibration(report, before, source="recovery of the crashed run")

    def _restore_auto_calibration(self, report: CleanupReport, before: bool | None = None, *,
                                  source: str | None = None) -> CleanupReport:
        """The ``restore`` step: put the auto-calibration switch back as it was before the run (only after a verified
        cleanup; an unverified one leaves it off, the safer state while a human investigates, and the fault latch
        keeps it for after a fault clear). ``source`` names whose state ``before`` is when it is not this
        transaction's own run (a crashed transaction's marker, a cleared fault latch); it prefixes the detail."""
        if source is None:
            before = self.auto_calibration_before
        attempt = max((s.attempt for s in report.steps), default=1)
        error: str | None = None
        if report.verified == "unverified":
            ok, detail = False, "skipped: cleanup unverified; auto-calibration stays off (CM 0)"
            if self._latched_restore is not None:
                detail += (f"; the fault latch keeps the state to restore ({self._latched_restore}) for the first "
                           "verified transaction after a fault clear")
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
        """Live state under this transaction's lock (for pre-execute rules); its ``errors`` start with the baseline
        drain of ``__enter__``. Queries only, except ``ERMOD 1`` when a declared selector's control mode is off
        (``switch_states`` needs ``ERSSP?``; WP9.2). On visa it carries the WGFMU library probe (``wgfmu_library``);
        ``wgfmu=True`` (a plan with WGFMU roles) also reads the library's channel ids (``wgfmu_channels``) through a
        short library session while the FLEX link is released (its exclusive lock, or the whole link with
        ``wgfmu.flex_during_phase: close``; R-WG-01 pre-execute; WP10.2), and the states of the declared RSUs as the
        library accepts their rest path (``switch_states``; WP10.3). It reads the settings that outlive a transaction
        first (``persistent_settings``: what an earlier run or another program left before the run sets them; an error
        those queries cause is in ``errors``)."""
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
        """Switch one phase of routes (a list of the plan's ``routes_by_phase``) through the guarded driver, wait the
        selector settle time and verify the read-back (``routes.apply_phase``); audited as checkpoint ``routes``.
        Returns the states read back. The cleanup returns every declared switch to rest whatever happens.

        Raises:
            EnvelopeViolation: If a route is neither one of the plan's nor a rest state (nothing of the phase sent).
            RouteNotVerified: If an output does not read the state just set.
            ValueError: If a route names an undeclared switch or output, an RSU, or one output twice.
        """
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
        """How the FLEX link made room in each WGFMU phase of this transaction (``unlocked``, ``closed``, ``unlocked
        (flex_io)``); the run manifest lists them (ATV-14)."""
        return [] if self._wgfmu is None else list(self._wgfmu.phases)

    def wgfmu_phase(self, *, flex_io: bool = False) -> WgfmuPhase:
        """``with tx.wgfmu_phase() as wg:`` (blueprint v2 2.6): FLEX lock released (or the link closed with
        ``settings.wgfmu.flex_during_phase: close`` unless ``flex_io``, a kind that sends FLEX commands inside the
        phase), library session opened and initialized, the guarded ``WgfmuDriver`` yielded; the exit always runs
        cleanup step 3 and relocks (``session/wgfmu_phase.py``).

        Raises:
            WgfmuError: If no library is available (nothing was released) or the library fails on entry.
            WgfmuSafeStateFailed: At the exit of a successful body when the safe state could not be confirmed.
        """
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
        """Steps 1-7: the cleanup sequence, then the latch (unverified) or ``cleanup_verified``, the auto-calibration
        restore and, in ``shutdown`` mode, the recovery of a crashed transaction's marker; ``self.cleanup`` follows
        every step, each of which runs to its end (``_defer``)."""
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
                reason += f"; LOP? positive control failed: {self.positive_control.detail} (v1 ATV-1)"
            restore = (_on_off(self.auto_calibration_before) if self._auto_calibration_suspended else
                       previous.auto_calibration_before if self.mode == "shutdown" and previous is not None else None)
            report = self.cleanup = self._defer(lambda: self._latch(report, reason, self.run_id, restore), report)
        else:
            self._emit("cleanup_verified", {"method": report.verified, "errors": len(report.errors)})
        if self._auto_calibration_suspended:
            report = self.cleanup = self._defer(lambda: self._restore_auto_calibration(report), report)
        if self.mode == "shutdown" and previous is not None:
            report = self.cleanup = self._defer(lambda: self._restore_previous_auto_calibration(previous, report),
                                                report)
            self._emit_recovery(previous, report)
            recorded = self._defer(lambda: self._notify_recovery(previous, report), False)
            if report.verified != "unverified" and recorded:
                self._unrecovered = None
        if self.mode == "transaction" and report.verified != "unverified" and self._unrecovered is None:
            report = self.cleanup = self._defer(lambda: self._restore_after_fault_clear(report), report)

    def _restore_after_fault_clear(self, report: CleanupReport) -> CleanupReport:
        """The auto-calibration state a cleared fault latch handed on for this resource (``session/fault.py``): put
        back by this verified cleanup while no fault is latched, then the file goes, so it is restored once (a failed
        ``CM 1`` keeps it for the next verified transaction)."""
        session = self._session
        resource = session.transport.resource
        path = restore_path(session.state_dir, resource)
        waiting = read_restore(path, resource)
        if waiting is None or session.fault_latch.get() is not None:
            return report
        run = f", run {waiting.run_id}" if waiting.run_id else ""
        report = self._restore_auto_calibration(report, _SWITCH.get(waiting.before),
                                                source=f"after the fault clear ({waiting.before} before{run})")
        if report.steps[-1].ok:
            try:
                remove_file(path)
            except OSError as exc:  # the next verified transaction restores it again (the same CM state)
                self._emit("checkpoint", {"label": "auto_calibration_restore_kept"},
                           error=f"{type(exc).__name__}: {exc}")
        return report

    def _emit_recovery(self, previous: InflightMarker, report: CleanupReport) -> None:
        data: dict[str, object] = {"previous_tx": previous.tx, "previous_run": previous.run,
                                   "previous_pid": previous.pid, "previous_intent": previous.intent,
                                   "verified": report.verified}
        earlier = crashed_markers(previous)[1:]  # a transaction that crashed while it recovered these
        if earlier:
            data["also_recovered"] = ", ".join(m.tx + (f" (run {m.run})" if m.run else "") for m in earlier)
        self._emit("recovery_cleanup", data)

    def _release(self, *, save_state: bool) -> None:
        """Step 8: save the simulator state, settle the in-flight marker (``_settle_marker``), unlock and close the bus,
        release the lock (each step attempted even when an earlier one fails or is interrupted; the bus events still
        go to this transaction's sink)."""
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
        """Hand this transaction's run over to its archive (``_hand_over``), then remove this resource's in-flight
        marker only after a verified cleanup (with any crashed transaction found at the start recovered) or a fault
        latch written to ``fault.json``, and only once the run's finalize record is on disk. Otherwise it stays: the
        crashed transaction's own marker goes back in place when its recovery was not verified, so the next
        transaction of any process on this resource recovers it (its run, plan, auto-calibration state and the
        transactions it was recovering included); this transaction's own marker stays when its run's record could
        not be written, so the recovery hands the run over again. A recovered legacy ``inflight.json`` goes in every
        case (its transactions are in this resource's marker)."""
        path = self._session.inflight_path
        if self._legacy_left:
            self._remove_legacy()
        handed = self._hand_over()
        cleanup = self.cleanup
        verified = cleanup is not None and cleanup.verified != "unverified" and self._unrecovered is None
        if (verified or self._latch_durable) and handed:
            try:
                remove_file(path)
                self._marker_written = False
            except OSError as exc:
                self._emit("checkpoint", {"label": "inflight_remove_failed"}, error=str(exc))
            return
        kept = self._unrecovered
        try:
            if kept is not None:
                write_inflight(path, kept)
        except OSError as exc:  # this transaction's own marker stays: a recovery still runs first
            self._emit("checkpoint", {"label": "inflight_restore_failed"}, error=f"{type(exc).__name__}: {exc}")
            kept = None
        self._emit("checkpoint", {"label": "inflight_marker_kept", "marker_tx": kept.tx if kept else self.tx_id})

    def _hand_over(self) -> bool:
        """Write this transaction's run's finalize record (``finalizing-<run id>.json`` with the cleanup report,
        ``session/inflight.py``): the run's archive is written after the lock is released, so the record keeps the run
        findable until its manifest and index line exist. True when the transaction has no run or the record is on
        disk."""
        if self.run is None or self._holder is None:
            return True
        holder = self._holder
        marker = InflightMarker(tx=self.tx_id, run=self.run_id, intent=self.intent, plan_id=self.plan_id,
                                resource=self._session.transport.resource, backend=self._session.backend,
                                pid=holder.pid, host=holder.host, adapter=holder.adapter, since=holder.since)
        try:
            write_finalizing(self._session.state_dir,
                             FinalizeRecord.of(marker, self.run.run_id, self.cleanup, recovered=False))
        except (OSError, ValueError) as exc:  # the marker stays: a recovery hands the run over again
            self._emit("checkpoint", {"label": "finalize_record_failed"}, error=f"{type(exc).__name__}: {exc}")
            return False
        return True
