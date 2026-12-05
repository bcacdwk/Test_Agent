"""Persistent fault latch ``<state_dir>/fault.json`` and the session's refusal errors.

A cleanup that cannot verify the safe state sets the latch; while it is set every sourcing transaction refuses
(``fault_latched``), snapshots and ``safe_shutdown`` still run. A ``fault.json`` that cannot be read counts as latched.
Only ``FaultLatch.clear`` removes it, with the report of a verified safe shutdown (outputs off at 0 V, ``ERRX?`` read
and empty) in the same hold of the instrument lock, and only the latch it read first. When ``fault.json`` cannot be
written this process holds the latch (``held``: sourcing refused, ``flush`` retries) and the in-flight marker stays.
A latch keeps its first record; only its ``wgfmu_unconfirmed`` flag can still turn true (a later latching cleanup that
left the WGFMU safe state unconfirmed), never back.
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
from b1500_test_agent.models.run import CleanupReport, FaultRecord, PositiveControl
from b1500_test_agent.transport.audit import AuditSink

OUTPUT_OFF_STATES: frozenset[str] = frozenset({"00", "off"})
"""``CleanupReport.outputs_after`` values meaning output off at 0 V: ``LOP?`` code ``00`` (hardware) or ``off``
(simulator state)."""

CLEAR_WHY_MAX = 300
"""Characters of the clear's reason (``why``) kept in the ``fault_cleared`` event."""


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
    ``00``, so ``LOP?`` cannot prove the outputs off (``cleanup_unverified``). Raised before any source level; the
    transaction's cleanup stays unverified and latches the fault."""

    code: ClassVar[ErrorCode] = "cleanup_unverified"

    def __init__(self, control: PositiveControl) -> None:
        self.control = control
        super().__init__(f"LOP? positive control failed: {control.detail}; LOP? cannot prove that the outputs are "
                         "off on this instrument, so the run stopped before applying any level and its "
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
    """What ``FaultLatch.write`` did: the fault to latch, whether one was latched already (that record stays, the
    first cause), the ``error`` that kept ``fault.json`` from being written (the latch is then held in memory) and,
    for a latch already set, ``upgraded``: how its ``wgfmu_unconfirmed`` turned true (``None``: unchanged)."""

    record: FaultRecord
    already_latched: bool
    error: Exception | None = None
    upgraded: str | None = None

    @property
    def durable(self) -> bool:
        """True when ``fault.json`` holds a latch now (written here or by an earlier cause)."""
        return self.error is None

    @property
    def error_text(self) -> str | None:
        """``Type: message`` of ``error``; ``None`` for a durable latch."""
        return None if self.error is None else f"{type(self.error).__name__}: {self.error}"


class FaultLatch:
    """The fault latch of one ``state_dir``; ``audit`` receives ``fault``/``fault_cleared``."""

    def __init__(self, state_dir: Path, *, audit: AuditSink, backend: Backend) -> None:
        self.path = Path(state_dir) / "fault.json"
        self.audit = audit
        self.backend = backend
        self._held: FaultRecord | None = None
        self._held_error = ""
        self._upgrade_held = False
        """A ``wgfmu_unconfirmed`` upgrade of the latch on disk that could not be written yet: ``get`` applies it to
        that latch (``_upgrade_set_at``; ``None``: to whatever latch it reads) and ``flush`` retries the rewrite."""
        self._upgrade_set_at: datetime | None = None

    @property
    def held(self) -> FaultRecord | None:
        """The latch this process set but could not write to ``fault.json``; ``clear`` drops it, and so does a
        ``fault.json`` that is present (that file is then the latch)."""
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
            return FaultRecord(reason=f"fault.json unreadable: {exc}", set_at=self._stamp(), wgfmu_unconfirmed=True)
        except ValueError as exc:  # UnicodeDecodeError: the bytes are not UTF-8
            self._held = None
            return FaultRecord(reason=f"fault.json is corrupt (not UTF-8: {exc}); treated as latched",
                               set_at=self._stamp(), wgfmu_unconfirmed=True)
        self._held = None
        try:
            record = FaultRecord.model_validate_json(text)
        except (ValueError, ValidationError) as exc:
            first = str(exc).splitlines()[0]
            return FaultRecord(reason=f"fault.json is corrupt ({first}); treated as latched", set_at=self._stamp(),
                               wgfmu_unconfirmed=True)
        return self._with_held_upgrade(record)

    def _with_held_upgrade(self, record: FaultRecord) -> FaultRecord:
        """``record`` with the upgrade this process could not write yet, when it is meant for that latch."""
        if (not self._upgrade_held or record.wgfmu_unconfirmed
                or (self._upgrade_set_at is not None and record.set_at != self._upgrade_set_at)):
            return record
        return record.model_copy(update={"wgfmu_unconfirmed": True})

    def _stamp(self) -> datetime:
        """``set_at`` of a ``fault.json`` that holds no readable record: its modification time (the same on every read
        until the file changes), now when even that cannot be read."""
        try:
            return datetime.fromtimestamp(self.path.stat().st_mtime, UTC)
        except OSError:
            return datetime.now(UTC)

    def write(self, reason: str, run_id: str | None, *, wgfmu_unconfirmed: bool = True) -> LatchWrite:
        """Latch a fault without auditing it (``announce`` audits; ``set`` does both). A latched fault keeps its record
        (the first cause); a held latch is written first; an unwritable ``fault.json`` leaves the latch held and the
        error in the result. ``wgfmu_unconfirmed`` (``FaultRecord``; true unless the caller knows the WGFMU safe state
        confirmed or no WGFMU) also upgrades a latch already set whose flag is false: ``fault.json`` is rewritten
        atomically with its first record otherwise unchanged (callers hold the instrument lock, as ``clear`` does), and
        a rewrite that fails is held by this process (``get`` applies it, ``flush`` retries). Never raises an
        ``Exception``."""
        record = FaultRecord(reason=reason.strip() or "unspecified fault", run_id=run_id, set_at=datetime.now(UTC),
                             wgfmu_unconfirmed=wgfmu_unconfirmed)
        already = self._held is not None
        if os.path.lexists(self.path):  # whatever the file holds counts as latched (get)
            self._held = None
            return LatchWrite(record, already_latched=True,
                              upgraded=self._upgrade() if wgfmu_unconfirmed else None)
        upgraded = None
        if self._held is not None and wgfmu_unconfirmed and not self._held.wgfmu_unconfirmed:
            self._held = self._held.model_copy(update={"wgfmu_unconfirmed": True})
            upgraded = "the latch held by this process"
        first = self._held or record
        try:
            atomic_write_json(self.path, first.model_dump(mode="json"), exclusive=True)
        except FileExistsError:
            already = True  # another process latched meanwhile: its record is the first cause
            upgraded = self._upgrade() if wgfmu_unconfirmed else None
        except Exception as exc:  # noqa: BLE001 - disk, permission or sharing error: held in memory and reported
            if self._held is None:
                self._held = record
                self._held_error = f"{type(exc).__name__}: {exc}"
            return LatchWrite(record, already_latched=already, error=exc, upgraded=upgraded)
        self._held = None
        return LatchWrite(record, already_latched=already, upgraded=upgraded)

    def _upgrade(self) -> str | None:
        """Turn ``wgfmu_unconfirmed`` of the latch on disk true (its first record otherwise kept); ``None`` when it is
        true already, also for a file without a readable record (``get`` reports that one as true). A rewrite that
        fails is held by this process. Never raises an ``Exception``."""
        try:
            record = FaultRecord.model_validate_json(read_text(self.path))
        except FileNotFoundError:
            return None  # cleared meanwhile: nothing to upgrade
        except (ValueError, ValidationError):
            return None  # no readable record (not UTF-8, invalid): get reports it as unconfirmed
        except OSError as exc:  # unreadable now (a sharing error may pass): held for whatever latch get reads
            self._upgrade_held, self._upgrade_set_at = True, None
            return f"held by this process: fault.json could not be read ({type(exc).__name__}: {exc})"
        if record.wgfmu_unconfirmed:
            return None
        if self._rewrite(record):
            return "fault.json rewritten"
        self._upgrade_held, self._upgrade_set_at = True, record.set_at
        return "held by this process: fault.json could not be rewritten"

    def _rewrite(self, record: FaultRecord) -> bool:
        """Write ``record`` with ``wgfmu_unconfirmed`` true over ``fault.json``; ``False`` when that fails."""
        try:
            atomic_write_json(self.path, record.model_copy(update={"wgfmu_unconfirmed": True}).model_dump(mode="json"))
        except Exception:  # noqa: BLE001 - reported by the caller; the upgrade stays held
            return False
        self._upgrade_held, self._upgrade_set_at = False, None
        return True

    def announce(self, write: LatchWrite) -> None:
        """Audit ``write`` as event ``fault``: the reason, whether a fault was latched already and, for a latch held by
        this process, the error that kept it off the disk."""
        error = None if write.durable else f"fault.json not written ({write.error_text}); latch held by this process"
        self.audit.emit(AuditEvent.now("fault", self.backend, run=write.record.run_id, error=error, data={
            "reason": write.record.reason, "already_latched": write.already_latched,
            "wgfmu_unconfirmed": write.record.wgfmu_unconfirmed, "upgraded": write.upgraded}))

    def set(self, reason: str, run_id: str | None, *, wgfmu_unconfirmed: bool = True) -> None:
        """Latch a fault and audit it (``write``, then ``announce``); a new reason for a latched fault is still audited.

        Raises:
            Exception: What kept ``fault.json`` from being written (the latch is then held by this process).
        """
        write = self.write(reason, run_id, wgfmu_unconfirmed=wgfmu_unconfirmed)
        self.announce(write)
        if write.error is not None:
            raise write.error

    def flush(self) -> None:
        """Write the latch this process holds to ``fault.json`` if that works now (no-op without one; a failure leaves
        it held), or the ``wgfmu_unconfirmed`` upgrade it holds. Never raises an ``Exception``."""
        held = self._held
        if held is None:
            if self._upgrade_held:
                self._flush_upgrade()
            return
        try:
            atomic_write_json(self.path, held.model_dump(mode="json"), exclusive=True)
        except FileExistsError:
            pass  # a latch is on disk already: that file is the latch now
        except Exception:  # noqa: BLE001 - still not writable: the latch stays held
            return
        self._held = None

    def _flush_upgrade(self) -> None:
        """Retry the held ``wgfmu_unconfirmed`` upgrade; dropped once no latch is on disk (``clear`` drops it too)."""
        try:
            record = FaultRecord.model_validate_json(read_text(self.path))
        except FileNotFoundError:
            self._upgrade_held, self._upgrade_set_at = False, None
            return
        except Exception:  # noqa: BLE001 - still unreadable (get reports a corrupt file as unconfirmed): kept
            return
        target = self._with_held_upgrade(record)
        if record.wgfmu_unconfirmed or target is record:
            self._upgrade_held, self._upgrade_set_at = False, None  # true already, or another latch now
            return
        self._rewrite(record)

    def adopt(self, other: FaultLatch) -> None:
        """Take over the latch (or the ``wgfmu_unconfirmed`` upgrade) ``other`` holds for the same ``fault.json`` (a
        session rebuilt in this process)."""
        if other.path != self.path:
            return
        if other.held is not None and self._held is None:
            self._held, self._held_error = other.held, other._held_error
        if other._upgrade_held and not self._upgrade_held:
            self._upgrade_held, self._upgrade_set_at = True, other._upgrade_set_at

    def clear(self, *, by: str, shutdown: CleanupReport, expected: FaultRecord | None = None,
              actor: str = "human", why: str | None = None) -> None:
        """Clear the latch (file and held latch) with the report of the safe shutdown just run, inside its hold of the
        instrument lock. ``expected``: the latch read before the shutdown; a latch replaced meanwhile (another
        ``set_at``) is not cleared. No-op without a latch; sends no instrument command. The ``fault_cleared`` event
        names ``actor`` (``human`` or ``agent``), ``by`` and ``why`` (the clear's reason, at most
        ``CLEAR_WHY_MAX`` characters) beside the cleared record's own reason.

        Raises:
            FaultClearRefused: Unless the shutdown is verified, all outputs are off at 0 V and ``ERRX?`` was read
                and empty, or when the latch is not ``expected`` any more.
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
        remove_file(self.path)
        self._held = None
        self._upgrade_held, self._upgrade_set_at = False, None
        self.audit.emit(AuditEvent.now("fault_cleared", self.backend, run=record.run_id, data={
            "actor": actor, "by": by, "why": (why or "")[:CLEAR_WHY_MAX] or None, "reason": record.reason,
            "set_at": record.set_at.isoformat(), "verified": shutdown.verified,
        }))
