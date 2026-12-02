"""Instrument lock: one OS file lock per instrument resource plus a JSON sidecar naming the holder (blueprint 2.4).

The resource slug is taken from the canonical spelling of the resource (``canonical_resource``: ``GPIB0::17`` and
``GPIB0::17::INSTR`` are one instrument, one lock). ``<state_dir>/locks/<resource-slug>.lock`` is held with
``filelock`` (``fcntl.flock`` on POSIX, ``msvcrt.locking`` on Windows; no POSIX-only code here), so the operating
system releases it when the holding process dies: there are no stale locks to break (decision 18).
``<state_dir>/locks/<resource-slug>.json`` records who holds it (``LockHolder``: pid, host, adapter, plan id,
since); it is written right after the lock is acquired and removed before it is released. A sidecar left behind by
a dead process is ignored because ``holder()`` reports a holder only while the OS lock is actually held.

The lock is not re-entrant: a second ``acquire`` in the same process (another thread or a nested call) waits like a
foreign process and times out with ``InstrumentBusy``. The sidecar is written and removed with the file
primitives of ``fsio``.

``RunLock`` (``<state_dir>/locks/runs/<run id>.lock``) is the same kind of OS file lock, one per run: the process
that runs a run holds it from before the run's transaction until the run's archive (manifest and index line) is
written, and whoever archives a run after that process died holds it while it does. A free run lock therefore means
that no live process is running or archiving the run (``catalog/running.py`` sweeps such runs).
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import ClassVar

import filelock
from pydantic import ValidationError

from b1500_test_agent.errors import B1500Error
from b1500_test_agent.fsio import atomic_write_json, remove_file
from b1500_test_agent.models.common import ErrorCode
from b1500_test_agent.models.run import LockHolder


class InstrumentBusy(B1500Error):
    """The instrument lock is held by someone else (result code ``instrument_busy``); ``holder`` says who, when
    known."""

    code: ClassVar[ErrorCode] = "instrument_busy"

    def __init__(self, holder: LockHolder | None, message: str | None = None) -> None:
        self.holder = holder
        if message is None:
            if holder is None:
                message = "instrument busy: the lock is held by another process (holder unknown)"
            else:
                plan = f", plan {holder.plan_id}" if holder.plan_id else ""
                message = (f"instrument busy: held by pid {holder.pid} on {holder.host} ({holder.adapter}{plan}) "
                           f"since {holder.since.isoformat()}")
        super().__init__(message)


_GPIB_RESOURCE = re.compile(r"^\s*gpib(\d*)::(\d+)(?:::(\d+))?(?:::instr)?\s*$", re.IGNORECASE)
"""A VISA GPIB instrument resource name: ``GPIB[board]::primary address[::secondary address][::INSTR]``."""


def canonical_resource(resource: str) -> str:
    """The one spelling of a GPIB instrument resource: ``GPIB<board>::<address>[::<secondary>]::INSTR`` (board 0 when
    omitted, the ``INSTR`` resource class added, upper case, no leading zeros), so ``GPIB0::17``, ``gpib::17`` and
    ``GPIB0::17::INSTR`` name one instrument, as VISA resolves them (VISA resource names, VPP-4.3). Any other resource
    (the simulator's ``SIM::<scenario>``, a VISA alias) is returned without surrounding blanks: an alias resolves
    only through the VISA library, which the lab PC records at bring-up."""
    found = _GPIB_RESOURCE.match(resource)
    if found is None:
        return resource.strip()
    board, primary, secondary = found.groups()
    extra = f"::{int(secondary)}" if secondary is not None else ""
    return f"GPIB{int(board or 0)}::{int(primary)}{extra}::INSTR"


def resource_slug(resource: str) -> str:
    """File-name-safe slug of a resource name (its ``canonical_resource`` spelling): ``GPIB0::17::INSTR`` and
    ``GPIB0::17`` -> ``gpib0-17-instr``, ``SIM::nmos_basic`` -> ``sim-nmos_basic`` (no ``:`` in file names,
    case-insensitive file systems). The instrument lock, the in-flight marker and the abort file of a resource are
    named by it, so two spellings of one GPIB instrument share them. A slug is its own slug."""
    slug = re.sub(r"[^a-z0-9_.]+", "-", canonical_resource(resource).lower()).strip("-.")
    if not slug:
        raise ValueError(f"Resource {resource!r} has no usable characters for a lock file name.")
    return slug


class InstrumentLock:
    """Inter-process lock of one instrument resource (blueprint 2.4)."""

    def __init__(self, state_dir: Path, resource: str) -> None:
        self.resource = resource
        slug = resource_slug(resource)
        self.lock_file = Path(state_dir) / "locks" / f"{slug}.lock"
        self.sidecar = Path(state_dir) / "locks" / f"{slug}.json"

    def _file_lock(self) -> filelock.BaseFileLock:
        # A fresh, non-singleton lock object per attempt: its own file descriptor, so a second attempt in the same
        # process contends like a foreign process. No silent fallback to a soft (existence-based) lock, which
        # would survive a crash.
        return filelock.FileLock(self.lock_file, fallback_to_soft=False)

    @contextmanager
    def acquire(self, holder: LockHolder, *, timeout_s: float = 5.0) -> Iterator[None]:
        """Hold the lock for the ``with`` block and publish ``holder`` in the sidecar.

        Raises:
            InstrumentBusy: If the lock is not free within ``timeout_s`` (carries the current holder).
        """
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        lock = self._file_lock()
        try:
            lock.acquire(timeout=max(0.0, timeout_s))
        except filelock.Timeout:
            raise InstrumentBusy(self._read_sidecar()) from None
        try:
            atomic_write_json(self.sidecar, holder.model_dump(mode="json"))
            yield
        finally:
            try:
                remove_file(self.sidecar)
            finally:
                lock.release()

    def _read_sidecar(self) -> LockHolder | None:
        try:
            return LockHolder.model_validate_json(self.sidecar.read_text(encoding="utf-8"))
        except (OSError, ValueError, ValidationError):
            return None

    def is_held(self) -> bool:
        """True while some process (this one included) holds the lock."""
        if not self.lock_file.exists():
            return False
        probe = self._file_lock()
        try:
            probe.acquire(timeout=0)
        except filelock.Timeout:
            return True
        probe.release()
        return False

    def holder(self) -> LockHolder | None:
        """The current holder, or ``None`` when the lock is free (a stale sidecar of a dead process is ignored)."""
        if not self.is_held():
            return None
        return self._read_sidecar()


class RunLock:
    """The OS file lock of one run (module docstring): held by the run's own process until its archive is written, or
    by the process that archives the run after its own process died. Never waits: ``try_acquire`` answers at once.
    Not re-entrant (a second attempt in the same process contends like a foreign process)."""

    def __init__(self, state_dir: Path, run_id: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", run_id):
            raise ValueError(f"{run_id!r} is not a run id")
        self.run_id = run_id
        self.lock_file = Path(state_dir) / "locks" / "runs" / f"{run_id}.lock"
        self._held: filelock.BaseFileLock | None = None

    def _file_lock(self) -> filelock.BaseFileLock:
        return filelock.FileLock(self.lock_file, fallback_to_soft=False)

    @property
    def held(self) -> bool:
        """True while this object holds the lock."""
        return self._held is not None

    def try_acquire(self) -> bool:
        """Take the lock if it is free (True), else False at once; an ``OSError`` when the lock file cannot be made."""
        if self._held is not None:
            return True
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        lock = self._file_lock()
        try:
            lock.acquire(timeout=0)
        except filelock.Timeout:
            return False
        self._held = lock
        return True

    def release(self) -> None:
        """Release the lock and remove its file (on POSIX while still held, so a later run of the same id or an
        archiver never shares a lock file that is being unlinked; on Windows ``filelock`` removes it on release)."""
        lock, self._held = self._held, None
        if lock is None:
            return
        try:
            if os.name != "nt":
                try:
                    remove_file(self.lock_file)
                except OSError:
                    pass  # an empty lock file stays; the next holder uses it
        finally:
            lock.release()

    def is_held(self) -> bool:
        """True while some process (this one included) holds the lock."""
        if self._held is not None:
            return True
        if not self.lock_file.exists():
            return False
        probe = self._file_lock()
        try:
            probe.acquire(timeout=0)
        except filelock.Timeout:
            return True
        except OSError:
            return False  # the file went away meanwhile
        probe.release()
        return False
