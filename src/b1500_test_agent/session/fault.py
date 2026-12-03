"""Persistent fault latch ``<state_dir>/fault.json`` and the session's refusal errors (blueprint 2.4, 4.3 point 5).

The latch is set when a cleanup cannot verify the safe state (transaction cleanup, inflight recovery or
``safe_shutdown``). While it is set every sourcing transaction refuses with ``fault_latched``; read-only work
(snapshots) and ``safe_shutdown`` still run. Only ``FaultLatch.clear`` removes it, and only with the report of a
verified safe shutdown: verification succeeded, every output reads off/zero, the error queue was read successfully
and was empty (``b1500 fault clear``, WP1.8, is the human entry point). Because the shutdown drains the queue, a
refused clear that listed errors succeeds when repeated after the human has reviewed them.

A ``fault.json`` that cannot be read (an I/O error, bytes that are not UTF-8, JSON that is not a fault record) counts
as a latched fault (fail safe), stamped with the file's modification time (``set_at`` stays the same while the file
does). On Windows an open that meets another process publishing or removing the file (a sharing violation) is retried
first (``fsio.read_text``), so that moment is not read as a latch.

A clear removes only the latch it was asked to clear (``clear(expected=...)``: the same ``set_at``), and the service
runs it in the same hold of the instrument lock as the verified shutdown that allows it: no transaction of that
resource runs in between, and a latch replaced meanwhile (another clear, then a new fault) is never wiped. The latch
is station-wide while a clear verifies one resource: another resource's unverified cleanup that finds a latch set
adds no record of its own (the first cause stays), so that clear ends it too.

When ``fault.json`` cannot be written (a disk or permission error, or a file that a sync client or virus scanner
holds open past the write retry), the latch is held in memory by this ``FaultLatch`` (``held``): ``get`` reports it
while no file exists, so this process keeps refusing sourcing, and ``flush`` (at the start of every transaction) and
every later write try to put it on disk. The transaction that could not write it also keeps its in-flight marker,
so every process runs a recovery cleanup before anything else (``session/transaction.py``).

The auto-calibration state an unverified cleanup could not restore (``CM 0`` stays, the safer state while a human
investigates) is kept in the latch record (``FaultRecord.auto_calibration``). ``clear`` hands it to
``<state_dir>/autocal-restore-<resource slug>.json`` (``restore_path``; a state file, no instrument command), and the
first transaction on that resource whose cleanup is verified while no fault is latched restores it and removes the
file. A latch held in memory never carries it (the in-flight marker that stays does), and a fault latched already
keeps its record (the first cause): a later cause's state is then not carried and auto-calibration stays off.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

from pydantic import ValidationError

from b1500_test_agent.errors import B1500Error
from b1500_test_agent.fsio import atomic_write_json, read_text, remove_file
from b1500_test_agent.models.audit import AuditEvent
from b1500_test_agent.models.common import Backend, ErrorCode
from b1500_test_agent.models.run import AutoCalibrationRestore, CleanupReport, FaultRecord, PositiveControl
from b1500_test_agent.session.lock import resource_slug
from b1500_test_agent.transport.audit import AuditSink

OUTPUT_OFF_STATES: frozenset[str] = frozenset({"00", "off"})
"""``CleanupReport.outputs_after`` values meaning output off at 0 V: ``LOP?`` code ``00`` (hardware) or ``off``
(simulator state)."""
RESTORE_PREFIX = "autocal-restore-"


def restore_path(state_dir: Path, resource: str) -> Path:
    """``<state_dir>/autocal-restore-<resource slug>.json``: the auto-calibration state a cleared fault latch handed
    on for ``resource`` (the slug of its instrument lock)."""
    return Path(state_dir) / f"{RESTORE_PREFIX}{resource_slug(resource)}.json"


def read_restore(path: Path, resource: str) -> AutoCalibrationRestore | None:
    """The auto-calibration state waiting at ``path`` for ``resource``, ``None`` without one. A file that cannot be
    read or is not a record counts as state ``unknown`` (restoring it leaves auto-calibration off, the safe side)."""
    try:
        text = read_text(path)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):  # unreadable, or bytes that are not UTF-8
        return AutoCalibrationRestore(resource=resource, before="unknown")
    try:
        return AutoCalibrationRestore.model_validate_json(text)
    except (ValueError, ValidationError):
        return AutoCalibrationRestore(resource=resource, before="unknown")


def latch_not_written(error: str) -> str:
    """What every report says when the fault latch could not be written (never "the fault latch is set")."""
    return (f"the fault latch could NOT be written to fault.json ({error}): this process refuses sourcing and the "
            "in-flight marker stays, so the next transaction of any process recovers first")


class FaultLatched(B1500Error):
    """A sourcing action was refused because the fault latch is set (result code ``fault_latched``)."""

    code: ClassVar[ErrorCode] = "fault_latched"

    def __init__(self, record: FaultRecord, message: str | None = None) -> None:
        self.record = record
        super().__init__(message or f"fault latched since {record.set_at.isoformat()}: {record.reason}")


class CleanupUnverified(B1500Error):
    """A cleanup could not verify the safe state (result code ``cleanup_unverified``): the fault latch is set or, when
    ``fault.json`` could not be written (``report.latch_error``), held by this process with the in-flight marker
    kept."""

    code: ClassVar[ErrorCode] = "cleanup_unverified"

    def __init__(self, report: CleanupReport, message: str | None = None) -> None:
        self.report = report
        if message is None:
            message = ("cleanup could not verify the safe state; the fault latch is set" if report.latch_error is None
                       else f"cleanup could not verify the safe state; {latch_not_written(report.latch_error)}")
        super().__init__(message)


class PositiveControlFailed(B1500Error):
    """The hardware ``LOP?`` positive control failed: a slot whose output switch the run had just turned on read
    ``00`` (result code ``cleanup_unverified``, because ``LOP?`` then cannot prove the outputs off). Raised before
    any source level is applied; the transaction's cleanup stays unverified and latches the fault (v1 ATV-1)."""

    code: ClassVar[ErrorCode] = "cleanup_unverified"

    def __init__(self, control: PositiveControl) -> None:
        self.control = control
        super().__init__(f"LOP? positive control failed: {control.detail}; LOP? cannot prove that the outputs are "
                         "off on this instrument (v1 ATV-1), so the run stopped before applying any level and its "
                         "cleanup stays unverified (fault latched)")


class FaultClearRefused(B1500Error):
    """``FaultLatch.clear`` refused: the shutdown report does not prove the safe state (``reasons`` lists why)."""

    code: ClassVar[ErrorCode] = "cleanup_unverified"

    def __init__(self, reasons: list[str]) -> None:
        self.reasons = list(reasons)
        super().__init__("fault clear refused: " + "; ".join(self.reasons))


def outputs_zero(outputs: Mapping[int, str]) -> bool:
    """True when ``outputs`` is non-empty and every entry reads off at 0 V (``OUTPUT_OFF_STATES``)."""
    return bool(outputs) and all(state in OUTPUT_OFF_STATES for state in outputs.values())


def clear_refusals(shutdown: CleanupReport) -> list[str]:
    """Why ``shutdown`` cannot clear the fault latch (empty when it can)."""
    reasons: list[str] = []
    if shutdown.verified == "unverified":
        reasons.append("the safe shutdown could not verify the outputs")
    if shutdown.latched_fault:
        reasons.append("the safe shutdown itself latched a fault")
    if not outputs_zero(shutdown.outputs_after):
        on = {ch: state for ch, state in shutdown.outputs_after.items() if state not in OUTPUT_OFF_STATES}
        reasons.append(f"outputs are not all off at 0 V: {on}" if on else "no output state was read back")
    if not any(step.step == "drain_errors" and step.ok for step in shutdown.steps):
        reasons.append("ERRX? could not be read")
    if shutdown.errors:
        listed = ", ".join(f"{e.code} {e.message}".strip() for e in shutdown.errors)
        reasons.append(f"ERRX? was not empty ({listed}); review the errors, then run fault clear again")
    return reasons


@dataclass(frozen=True)
class LatchWrite:
    """What ``FaultLatch.write`` did: the fault it was asked to latch (``record``), whether a fault was latched
    already (that record stays, the first cause) and, when ``fault.json`` could not be written, the ``error`` (the
    latch is then held by this process only)."""

    record: FaultRecord
    already_latched: bool
    error: Exception | None = None

    @property
    def durable(self) -> bool:
        """True when ``fault.json`` holds a latch now (written here or by an earlier cause)."""
        return self.error is None

    @property
    def error_text(self) -> str | None:
        """``Type: message`` of ``error``; ``None`` for a durable latch."""
        return None if self.error is None else f"{type(self.error).__name__}: {self.error}"


class FaultLatch:
    """The fault latch of one ``state_dir`` (blueprint 2.4); ``audit`` receives ``fault``/``fault_cleared``."""

    def __init__(self, state_dir: Path, *, audit: AuditSink, backend: Backend) -> None:
        self.path = Path(state_dir) / "fault.json"
        self.audit = audit
        self.backend = backend
        self._held: FaultRecord | None = None
        self._held_error = ""

    @property
    def held(self) -> FaultRecord | None:
        """The latch this process set but could not write to ``fault.json`` (module docstring), ``None`` without one.
        ``clear`` drops it, and so does a ``fault.json`` that is present (that file is then the latch)."""
        return self._held

    def get(self) -> FaultRecord | None:
        """The latched fault, or ``None``. An unreadable or corrupt ``fault.json`` is reported as a latched fault;
        without the file, the latch this process holds (``held``), if any."""
        try:
            text = read_text(self.path)
        except FileNotFoundError:
            if self._held is None:
                return None
            return self._held.model_copy(update={"reason": f"{self._held.reason} (held by this process: fault.json "
                                                           f"could not be written: {self._held_error})"})
        except OSError as exc:
            self._held = None
            return FaultRecord(reason=f"fault.json unreadable: {exc}", set_at=self._stamp())
        except ValueError as exc:  # UnicodeDecodeError: the bytes are not UTF-8
            self._held = None
            return FaultRecord(reason=f"fault.json is corrupt (not UTF-8: {exc}); treated as latched",
                               set_at=self._stamp())
        self._held = None
        try:
            return FaultRecord.model_validate_json(text)
        except (ValueError, ValidationError) as exc:
            first = str(exc).splitlines()[0]
            return FaultRecord(reason=f"fault.json is corrupt ({first}); treated as latched", set_at=self._stamp())

    def _stamp(self) -> datetime:
        """``set_at`` of a ``fault.json`` that holds no readable record: its modification time (the same on every read
        until the file changes), now when even that cannot be read."""
        try:
            return datetime.fromtimestamp(self.path.stat().st_mtime, UTC)
        except OSError:
            return datetime.now(UTC)

    def write(self, reason: str, run_id: str | None, *,
              auto_calibration: AutoCalibrationRestore | None = None) -> LatchWrite:
        """Latch a fault without auditing it (``announce`` audits; ``set`` does both). A fault already latched keeps
        its record (the first cause), and a latch this process holds is written first, as the first cause. When
        ``fault.json`` cannot be written the latch is held by this process (``held``, without ``auto_calibration``:
        the in-flight marker that then stays carries that state) and the result carries the error. Never raises an
        ``Exception``."""
        record = FaultRecord(reason=reason.strip() or "unspecified fault", run_id=run_id, set_at=datetime.now(UTC),
                             auto_calibration=auto_calibration)
        already = self._held is not None
        if os.path.lexists(self.path):  # whatever the file holds counts as latched (get)
            self._held = None
            return LatchWrite(record, already_latched=True)
        first = self._held or record
        try:
            atomic_write_json(self.path, first.model_dump(mode="json"), exclusive=True)
        except FileExistsError:
            already = True  # another process latched meanwhile: its record is the first cause
        except Exception as exc:  # noqa: BLE001 - disk, permission or sharing error: held in memory and reported
            if self._held is None:
                self._held = record.model_copy(update={"auto_calibration": None})
                self._held_error = f"{type(exc).__name__}: {exc}"
            return LatchWrite(record, already_latched=already, error=exc)
        self._held = None
        return LatchWrite(record, already_latched=already)

    def announce(self, write: LatchWrite) -> None:
        """Audit ``write`` as event ``fault``: the reason, whether a fault was latched already and, for a latch held by
        this process, the error that kept it off the disk."""
        error = None if write.durable else f"fault.json not written ({write.error_text}); latch held by this process"
        self.audit.emit(AuditEvent.now("fault", self.backend, run=write.record.run_id, error=error, data={
            "reason": write.record.reason, "already_latched": write.already_latched}))

    def set(self, reason: str, run_id: str | None) -> None:
        """Latch a fault and audit it (``write``, then ``announce``). A fault that is already latched keeps its
        original record (the first cause); the new reason is still audited.

        Raises:
            Exception: What kept ``fault.json`` from being written (the latch is then held by this process).
        """
        write = self.write(reason, run_id)
        self.announce(write)
        if write.error is not None:
            raise write.error

    def flush(self) -> None:
        """Write the latch this process holds to ``fault.json`` if that works now (no-op without one; a failure leaves
        it held). Never raises an ``Exception``."""
        held = self._held
        if held is None:
            return
        try:
            atomic_write_json(self.path, held.model_dump(mode="json"), exclusive=True)
        except FileExistsError:
            pass  # a latch is on disk already: that file is the latch now
        except Exception:  # noqa: BLE001 - still not writable: the latch stays held
            return
        self._held = None

    def adopt(self, other: FaultLatch) -> None:
        """Take over the latch ``other`` holds for the same ``fault.json`` (a session rebuilt in this process)."""
        if other.path == self.path and other.held is not None and self._held is None:
            self._held, self._held_error = other.held, other._held_error

    def clear(self, *, by: str, shutdown: CleanupReport, expected: FaultRecord | None = None) -> None:
        """Clear the latch (the file and a latch this process holds) with the report of a safe shutdown run just
        before (``Session.safe_shutdown``; the service clears inside that shutdown's hold of the instrument lock).
        ``expected``: the latch the caller read before the shutdown; a latch with another ``set_at`` (replaced
        meanwhile) is not cleared (compare and delete). An auto-calibration state the latch record kept is handed on
        first (``restore_path``, module docstring); no instrument command is sent here.

        Does nothing when no fault is latched.

        Raises:
            FaultClearRefused: Unless the shutdown is verified, all outputs are off at 0 V and ``ERRX?`` was read
                and empty; when the latch is not ``expected`` any more; or when the auto-calibration state could not
                be handed on (the latch then stays).
        """
        record = self.get()
        if record is None:
            return
        if expected is not None and record.set_at != expected.set_at:
            changed = (f"the fault latch changed during the clear (set {expected.set_at.isoformat()} when read, now "
                       f"set {record.set_at.isoformat()}: {record.reason[:200]}); nothing was cleared: review the new "
                       "fault, then clear again")
            raise FaultClearRefused([changed])
        reasons = clear_refusals(shutdown)
        if reasons:
            raise FaultClearRefused(reasons)
        restore = record.auto_calibration
        if restore is not None:
            try:
                atomic_write_json(restore_path(self.path.parent, restore.resource), restore.model_dump(mode="json"))
            except (OSError, ValueError) as exc:
                why = (f"the auto-calibration state to restore ({restore.before} on {restore.resource}) could not "
                       f"be kept ({type(exc).__name__}: {exc}); nothing was cleared, run fault clear again")
                raise FaultClearRefused([why]) from exc
        remove_file(self.path)
        self._held = None
        self.audit.emit(AuditEvent.now("fault_cleared", self.backend, run=record.run_id, data={
            "by": by, "reason": record.reason, "set_at": record.set_at.isoformat(), "verified": shutdown.verified,
            "auto_calibration": None if restore is None else f"{restore.before} on {restore.resource}",
        }))
