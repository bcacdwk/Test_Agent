"""``Session``: one per process; owns the instrument bus, the instrument lock, the fault latch and the audit sink.

Every transaction and snapshot holds the instrument lock, opens the audited FLEX link and takes its exclusive lock,
and releases both at its end, so no process holds the VISA session between calls (``visa.session: process`` keeps it
open and only locks per transaction); the simulator state is loaded after the lock and saved before the release.
Its files in ``state_dir``: ``locks/``, ``fault.json`` (one for every resource of the folder), ``inflight-<slug>.json``,
``abort-<slug>.json``, ``sim/`` and ``audit/YYYY-MM-DD.jsonl`` (events outside runs). A run is running while its
marker names it and the instrument lock is held (``running_marker``), visible to every process.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

from b1500_test_agent.driver.b1500 import B1500Driver
from b1500_test_agent.fsio import host_name
from b1500_test_agent.models.audit import AuditEvent
from b1500_test_agent.models.common import Backend
from b1500_test_agent.models.plan import CompiledEnvelope
from b1500_test_agent.models.routing import SwitchSpec
from b1500_test_agent.models.run import Adapter, CleanupReport, CleanupStep, LockHolder
from b1500_test_agent.models.station import DllProbe, LiveState, Settings
from b1500_test_agent.paths import Paths
from b1500_test_agent.session.abort import AbortFile
from b1500_test_agent.session.fault import FaultLatch
from b1500_test_agent.session.inflight import (
    InflightMarker,
    MarkerFile,
    marker_files,
    marker_path,
    new_tx_id,
    read_inflight,
)
from b1500_test_agent.session.lock import InstrumentLock
from b1500_test_agent.session.runner import RunControl
from b1500_test_agent.session.transaction import RunHandle, Transaction, read_live_state
from b1500_test_agent.session.wgfmu_live import SessionCheck, bound, check_session, library_probe
from b1500_test_agent.session.wgfmu_phase import wgfmu_installed
from b1500_test_agent.transport.audit import AuditingTransport, AuditSink, JsonlAuditSink
from b1500_test_agent.transport.base import Bus, BusLocked, Transport, TransportError, state_hooks
from b1500_test_agent.transport.readonly import ReadOnlyTransport
from b1500_test_agent.transport.wgfmu.api import LIBRARY_ERROR, WgfmuError, error_text

BusMode = Literal["transaction", "process"]
BusFactory = Callable[[], Bus | Transport]
RecoveryHook = Callable[[InflightMarker, CleanupReport], None]


class DailyAuditSink(JsonlAuditSink):
    """Appends each event to ``<audit_dir>/YYYY-MM-DD.jsonl`` by its UTC date, under the file lock ``append.lock``
    (every process of the station writes there)."""

    def __init__(self, audit_dir: Path) -> None:
        self.audit_dir = Path(audit_dir)
        super().__init__(self.path_for(datetime.now(UTC)), lock_path=self.audit_dir / DAILY_AUDIT_LOCK)

    def path_for(self, ts: datetime) -> Path:
        """The daily file that holds events stamped ``ts``."""
        return self.audit_dir / f"{ts.astimezone(UTC):%Y-%m-%d}.jsonl"

    def _record(self, event: AuditEvent) -> None:
        self.path = self.path_for(event.ts)
        super()._record(event)


DAILY_AUDIT_LOCK = "append.lock"
"""File lock beside the daily audit files, held while one line is appended."""


def state_audit_sink(state_dir: Path) -> DailyAuditSink:
    """The session audit sink of ``state_dir``: ``<state_dir>/audit/YYYY-MM-DD.jsonl``."""
    return DailyAuditSink(Path(state_dir) / "audit")


class Session:
    """One per process, lazy bus. ``bus_factory`` returns the ``Bus`` (or a bare FLEX ``Transport``); ``state_dir``
    defaults to the configured one; ``adapter`` is recorded as the lock holder's."""

    def __init__(self, settings: Settings, bus_factory: BusFactory, audit: AuditSink, *,
                 state_dir: Path | None = None, adapter: Adapter = "cli",
                 switches: Sequence[SwitchSpec] = ()) -> None:
        self.settings = settings
        self.audit = audit
        self.adapter: Adapter = adapter
        self.switches: tuple[SwitchSpec, ...] = tuple(switches)
        """The station's declared switches: every transaction's guard admits their ``rest`` states, its cleanup returns
        them to rest and verifies them, snapshots read them. Empty: no switch is touched."""
        self.state_dir = (Path(state_dir) if state_dir is not None
                          else Paths.from_env().with_settings(settings.paths).state_dir)
        self.fault_latch = FaultLatch(self.state_dir, audit=audit, backend=settings.backend)
        """``<state_dir>/fault.json``; a latch that could not be written there is held in this session and refuses
        sourcing like the file."""
        self.last_live: LiveState | None = None
        """The most recent snapshot (``snapshot(refresh=False)`` returns it)."""
        self.on_recovery: RecoveryHook | None = None
        """Called after the recovery cleanup of a stale marker that names a run (the executor archives the run as
        ``aborted``); exceptions are audited, never raised."""
        self._factory = bus_factory
        self._bus: Bus | None = None
        self._lock: InstrumentLock | None = None
        self._abort_file: AbortFile | None = None
        self._bus_open = False
        self._announced = False

    # -- plumbing ---------------------------------------------------------------------------------------------------

    @property
    def backend(self) -> Backend:
        return self._bus.flex.backend if self._bus is not None else self.settings.backend

    @property
    def bus(self) -> Bus:
        """The instrument bus (created by the factory on first use, not yet opened); ``flex`` is audited."""
        if self._bus is None:
            made = self._factory()
            bus = made if isinstance(made, Bus) else Bus(flex=made)
            flex = bus.flex if isinstance(bus.flex, AuditingTransport) else AuditingTransport(bus.flex, self.audit)
            self._bus = bus._replace(flex=flex)
        return self._bus

    @property
    def transport(self) -> AuditingTransport:
        """The audited FLEX link of the bus."""
        return cast(AuditingTransport, self.bus.flex)  # the bus property wraps it

    @property
    def bus_mode(self) -> BusMode:
        """``transaction`` (open/lock/unlock/close per transaction and snapshot) or ``process`` (``visa.session:
        process``: the VISA session stays open, the lock is per transaction); always ``transaction`` off visa."""
        return self.settings.visa.session if self.backend == "visa" else "transaction"

    @property
    def bus_open(self) -> bool:
        """True while the FLEX link is open (inside a transaction, or between transactions in ``process`` mode)."""
        return self._bus_open

    @property
    def lock(self) -> InstrumentLock:
        """The instrument lock of this session's resource."""
        if self._lock is None:
            self._lock = InstrumentLock(self.state_dir, self.transport.resource)
        return self._lock

    @property
    def abort_file(self) -> AbortFile:
        """``<state_dir>/abort-<resource slug>.json``: cancel requests to this resource's running run."""
        if self._abort_file is None:
            self._abort_file = AbortFile(self.state_dir, self.transport.resource)
        return self._abort_file

    @property
    def inflight_path(self) -> Path:
        """``<state_dir>/inflight-<resource slug>.json``: the in-flight marker of this session's resource."""
        return marker_path(self.state_dir, self.transport.resource)

    def inflight(self) -> InflightMarker | None:
        """This resource's in-flight marker, if present (a transaction on it is running or a process died in one)."""
        return read_inflight(self.inflight_path)

    def other_markers(self) -> list[MarkerFile]:
        """The in-flight markers of other resources in the state folder (file reads only)."""
        own = self.inflight_path.name
        return [m for m in marker_files(self.state_dir) if m.path.name != own]

    def running_marker(self) -> InflightMarker | None:
        """The in-flight marker of a run that is running now (in this or another process): the marker names a run
        and the instrument lock is held. File reads only, no instrument I/O."""
        marker = self.inflight()
        if marker is None or marker.run is None or not self.lock.is_held():
            return None
        return marker

    def _bus_begin(self) -> None:
        """Open (if needed) and lock the FLEX link for one transaction or snapshot; called under the instrument lock
        inside the audit binding. Raises ``BusLocked`` when another client holds the bus (the link is then closed
        again, except a ``process``-mode session, which stays open) and ``TransportError`` when it cannot open."""
        transport = self.transport
        if self._bus_open:  # process mode: the VISA session stayed open; take the lock again
            try:
                transport.lock()
                return
            except BusLocked:
                raise
            except Exception:  # noqa: BLE001 - a stale session (lost link, invalid session) is reopened below
                self._bus_close()
            except BaseException:
                self._bus_close()
                raise
        transport.open()
        self._bus_open = True
        try:
            self._announce()
            transport.lock()
        except BaseException:
            self._bus_close()
            raise

    def _bus_end(self) -> None:
        """Release the FLEX link after a transaction or snapshot: unlock, and close unless in ``process`` mode. Never
        raises an ``Exception`` (failures are audited by ``AuditingTransport``; the link is then closed)."""
        if not self._bus_open:
            return
        try:
            self.transport.unlock()
        except Exception:  # noqa: BLE001 - recorded as a failed bus_unlock; closing releases the lock anyway
            self._bus_close()
            return
        if self.bus_mode == "transaction":
            self._bus_close()

    def _bus_close(self) -> None:
        self._bus_open = False
        with contextlib.suppress(Exception):  # Transport.close never raises; a broken wrapper must not either
            self.transport.close()

    def _announce(self) -> None:
        """Audit ``session_open`` once per process (the first time the bus opens)."""
        if self._announced:
            return
        transport = self.transport
        self.audit.emit(AuditEvent.now("session_open", transport.backend, data={
            "resource": transport.resource, "adapter": self.adapter, "state_dir": self.state_dir.as_posix(),
            "bus": self.bus_mode,
        }))
        self._announced = True

    def close(self) -> None:
        """Close the bus if it is open (``process`` mode, or an interrupted call); a later action opens it again."""
        if self._bus is not None and self._bus_open:
            self._bus_close()

    def _holder(self, plan_id: str | None = None) -> LockHolder:
        return LockHolder(pid=os.getpid(), host=host_name(), adapter=self.adapter, plan_id=plan_id,
                          since=datetime.now(UTC))

    # -- public API -------------------------------------------------------------------------------------------------

    @contextlib.contextmanager
    def read_only(self, intent: str, *, lock_timeout_s: float = 5.0) -> Iterator[B1500Driver]:
        """A driver whose link passes single queries only (``ReadOnlyTransport``: any other command, a device clear or
        a serial poll raises ``ReadOnlyViolation``, nothing sent; ``transcript`` lists every exchange), under the
        instrument lock (``InstrumentBusy``), one audit transaction id and the bus lock; no guard. A stale marker is
        left for the next transaction. Used by ``snapshot`` and the bring-up probe."""
        transport = self.transport
        with (
            self.lock.acquire(self._holder(), timeout_s=lock_timeout_s),
            transport.bind(tx=new_tx_id(), intent=intent),
        ):
            self._bus_begin()
            try:
                hooks = state_hooks(transport)
                if hooks is not None:
                    hooks.load_state()
                try:
                    yield B1500Driver(ReadOnlyTransport(transport))
                finally:
                    if hooks is not None:
                        hooks.save_state()
            finally:
                self._bus_end()

    def snapshot(self, *, refresh: bool = True, lock_timeout_s: float = 5.0) -> LiveState:
        """IDN, UNT, ERRX drain, STB, outputs and the readable switch states through ``read_only`` (``InstrumentBusy``
        when the lock is held elsewhere); ``refresh=False`` returns the last snapshot without I/O when there is one."""
        if not refresh and self.last_live is not None:
            return self.last_live
        transport = self.transport
        with self.read_only("snapshot", lock_timeout_s=lock_timeout_s) as driver:
            live = read_live_state(driver, backend=transport.backend, resource=transport.resource,
                                   switches=self.switches)
        library = self.wgfmu_library()
        if library is not None:
            live = live.model_copy(update={"wgfmu_library": library})
        self.last_live = live
        return live

    def wgfmu_library(self) -> DllProbe | None:
        """The probe of the WGFMU library binding on visa (``WgfmuDll.probe``: a file read, never a load); ``None``
        on the simulator and without a library."""
        if self.backend != "visa":
            return None
        return library_probe(self.bus.wgfmu)

    def check_wgfmu_session(self, intent: str, *, lock_timeout_s: float = 5.0) -> SessionCheck:
        """The WGFMU library's own session, read only (``open_session`` -> ``channel_ids`` -> ``status`` ->
        ``close_session``), under the instrument lock with the FLEX link closed, audited in the session sink. Library
        failures are in the result, never raised."""
        wgfmu = self.bus.wgfmu
        if wgfmu is None:
            return SessionCheck(error=WgfmuError(LIBRARY_ERROR, error_text(LIBRARY_ERROR, "no WGFMU instrument "
                                                                           "library on this bus"),
                                                 function="open_session"))
        transport = self.transport
        with self.lock.acquire(self._holder(), timeout_s=lock_timeout_s):
            self.close()  # the library opens its own session to the B1500A: the FLEX link stays closed meanwhile
            hooks = state_hooks(transport)
            if hooks is not None:
                hooks.load_state()
            try:
                with bound(wgfmu, self.audit, tx=new_tx_id(), intent=intent):
                    return check_session(wgfmu, transport.resource)
            finally:
                if hooks is not None:
                    hooks.save_state()

    def transaction(self, *, intent: str, envelope: CompiledEnvelope | None, run: RunHandle | None,
                    lock_timeout_s: float = 5.0, plan_id: str | None = None,
                    control: RunControl | None = None,
                    on_cleanup: Callable[[CleanupReport], None] | None = None) -> Transaction:
        """A ``Transaction``. ``envelope=None``: no source operation allowed, and it runs while the fault latch is set.
        ``control``: the run's checkpoint state; ``on_cleanup`` gets the cleanup report under the lock."""
        return Transaction(self, intent=intent, envelope=envelope, run=run, lock_timeout_s=lock_timeout_s,
                           plan_id=plan_id, control=control, on_cleanup=on_cleanup)

    def safe_shutdown(self, *, reason: str, abort: bool = True, lock_timeout_s: float = 5.0,
                      then: Callable[[CleanupReport], None] | None = None) -> CleanupReport:
        """The full cleanup (``session/cleanup.py``, ``AB`` when ``abort``) under the instrument lock, never gated (also
        with a latched fault), recovering this resource's stale marker only; corrupt state files do not stop it. An
        unverified result latches the fault, as does a transport that cannot open or a bus another client holds
        (``BusLocked``: no cleanup ran, so ``wgfmu_unconfirmed`` unless the last inventory shows no WGFMU); an
        unwritable ``fault.json`` leaves the latch held here (``latch_error``) and the marker in place.
        ``InstrumentBusy`` after ``lock_timeout_s`` while another process's transaction still cleans up.
        ``then`` gets the report while the lock is still held (the fault clear); it does not run when no cleanup ran.
        """
        tx = Transaction(self, intent=f"safe_shutdown: {reason}", envelope=None, run=None,
                         lock_timeout_s=lock_timeout_s, mode="shutdown", abort=abort, after_cleanup=then)
        try:
            with tx:
                pass
        except TransportError as exc:
            if tx.cleanup is not None:
                raise
            detail = f"transport unavailable: {type(exc).__name__}: {exc}"
            inventory = self.last_live.inventory if self.last_live is not None else None
            write = self.fault_latch.write(f"safe shutdown unverified ({reason}): {detail}", None,
                                           wgfmu_unconfirmed=wgfmu_installed(inventory) is not False)
            report = CleanupReport(steps=[CleanupStep(step="verify", ok=False, detail=detail[:500])],
                                   verified="unverified", outputs_after={}, latched_fault=write.durable,
                                   latch_error=None if write.error_text is None else write.error_text[:500])
            self.audit.emit(AuditEvent.now("cleanup_unverified", self.backend, tx=tx.tx_id, intent=tx.intent,
                                           error=detail, data={"fault_latched": write.durable}))
            self.fault_latch.announce(write)
            return report
        if tx.cleanup is None:  # pragma: no cover - __exit__ always records a report in shutdown mode
            raise RuntimeError("safe shutdown produced no cleanup report")
        return tx.cleanup
