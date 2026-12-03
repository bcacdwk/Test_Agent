"""Cross-process abort of a running run: ``<state_dir>/abort-<resource slug>.json`` (blueprint v2 2.6, decision 10).

Any process may ask the run that holds the instrument to stop: ``safe_shutdown`` (MCP tool or ``b1500 shutdown``),
the MCP server's shutdown hook (stdin EOF, SIGTERM, exit) and the CLI's Ctrl-C write an ``AbortRequest``
(``models/run.py``) with ``AbortFile.request``. The run polls it with an ``AbortWatch`` at every checkpoint
(``Transaction.checkpoint``, between segments of at most ``policy.run_limits.segment_max_s``) and in readback loops
(``Transaction.check_abort``, at least once a second), raises ``RunCancelled``, lets the transaction run its verified
cleanup and then removes the file (``consume``). A writer removes its own request when no run took it
(``withdraw``), so no request outlives the shutdown that wrote it.

One abort file per instrument resource, named by the slug of the resource's instrument lock and in-flight marker
(``session/lock.py``): a request for a run on one resource never stops a run on another resource that shares the data
folder, and two shutdowns of different resources do not overwrite each other's request.

A run honours every request addressed to it (``run_id``) or to whichever run is running (``run_id`` ``None``) except
the one request that was already in the file when the run started (a writer that died before withdrawing it): that
one is recognised by its identity (its id; for an unreadable file, its modification stamp), never by comparing wall
clock times, so a clock stepped back or forward (time synchronisation, a human setting the clock) never makes a run
ignore a stop request. A reader never deletes a request it does not honour. A file that exists but cannot be read
counts as a request (fail safe: somebody wanted the run to stop), unless it is that same unreadable file the run found
at its start. On Windows an open that meets another process publishing or removing the file (a sharing violation) is
retried first (``fsio.read_text``), so that moment is not read as a request.

Writes are atomic (temporary file + ``os.replace``); the file is tiny JSON, so polling it costs one ``stat`` and, when
it exists, one read.
"""

from __future__ import annotations

import os
import secrets
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

from pydantic import ValidationError

from b1500_test_agent.errors import B1500Error
from b1500_test_agent.fsio import atomic_write_json, host_name, read_text, remove_file
from b1500_test_agent.models.common import ErrorCode
from b1500_test_agent.models.run import AbortRequest, Adapter
from b1500_test_agent.session.lock import resource_slug

ABORT_PREFIX = "abort-"
"""Abort files are ``<state_dir>/abort-<resource slug>.json``."""
REASON_MAX = 300
CORRUPT_ID = "0" * 16
"""``AbortRequest.id`` given to an abort file that cannot be read (``consume``/``withdraw`` of this id remove it)."""


def abort_path(state_dir: Path, resource: str) -> Path:
    """``<state_dir>/abort-<resource slug>.json``: the abort file of ``resource``."""
    return Path(state_dir) / f"{ABORT_PREFIX}{resource_slug(resource)}.json"


class RunCancelled(B1500Error):
    """The run stopped at a checkpoint because an abort was requested (result code ``run_cancelled``). The transaction
    runs its full verified cleanup on the way out; ``request`` says who asked and why."""

    code: ClassVar[ErrorCode] = "run_cancelled"

    def __init__(self, request: AbortRequest, message: str | None = None) -> None:
        self.request = request
        who = f"{request.adapter or 'unknown'} pid {request.pid}"
        super().__init__(message or f"cancelled by an abort request ({request.reason}; {who})")


class AbortFile:
    """The abort file of one instrument resource in ``state_dir`` (``abort_path``)."""

    def __init__(self, state_dir: Path, resource: str) -> None:
        self.resource = resource
        self.path = abort_path(state_dir, resource)

    def request(self, reason: str, *, adapter: Adapter | None, run_id: str | None = None,
                now: datetime | None = None) -> AbortRequest:
        """Write a new request (replacing any older one) and return it."""
        text = " ".join(str(reason or "").split())[:REASON_MAX] or "abort requested"
        request = AbortRequest(id=secrets.token_hex(8), requested_at=now or datetime.now(UTC), reason=text,
                               adapter=adapter, pid=os.getpid(), host=host_name(), run_id=run_id)
        atomic_write_json(self.path, request.model_dump(mode="json"))
        return request

    def read(self) -> AbortRequest | None:
        """The pending request, ``None`` without one; an unreadable or corrupt file is a request (``CORRUPT_ID``)
        stamped with the file's modification time. Checked at every checkpoint, so the usual case (no file) is one
        ``os.path.exists``: an attribute lookup on Windows (Python 3.12), where a failed open costs ~0.1 ms."""
        if not os.path.exists(self.path):
            return None
        try:
            text = read_text(self.path)
        except FileNotFoundError:
            return None
        except OSError as exc:
            return self._corrupt(f"{self.path.name} unreadable: {exc}")
        except ValueError as exc:  # UnicodeDecodeError: the bytes are not UTF-8
            return self._corrupt(f"{self.path.name} corrupt: not UTF-8 ({exc})")
        try:
            return AbortRequest.model_validate_json(text)
        except (ValueError, ValidationError) as exc:
            return self._corrupt(f"{self.path.name} corrupt: {str(exc).splitlines()[0]}")

    def _corrupt(self, reason: str) -> AbortRequest | None:
        try:
            stamp = datetime.fromtimestamp(self.path.stat().st_mtime_ns / 1e9, UTC)
        except OSError:
            return None  # vanished meanwhile: consumed or withdrawn
        return AbortRequest(id=CORRUPT_ID, requested_at=stamp, reason=reason[:REASON_MAX])

    def remove(self, request_id: str) -> bool:
        """Delete the file if it still holds request ``request_id``; True when it did."""
        current = self.read()
        if current is None or current.id != request_id:
            return False
        remove_file(self.path)
        return True

    consume = remove
    """The run that honoured ``request_id`` removes it after its verified cleanup."""

    withdraw = remove
    """The writer removes its own request when no run took it."""


def same_request(first: AbortRequest, second: AbortRequest | None) -> bool:
    """Whether ``first`` and ``second`` are one request: the same id and stamp (an unreadable file: the same
    modification stamp, i.e. the file was not written since)."""
    return second is not None and first.id == second.id and first.requested_at == second.requested_at


class AbortWatch:
    """What one run checks: the requests to it (or to any run), except the request already in ``file`` when the watch
    was made (``stale``; module docstring). Make the watch when the run starts.

    ``min_interval_s`` rate-limits the file reads (0 = read at every check); the clock (``time.monotonic``, used only
    for that interval) is injectable for tests.
    """

    def __init__(self, file: AbortFile, *, run_id: str | None, min_interval_s: float = 0.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.file = file
        self.run_id = run_id
        self.min_interval_s = min_interval_s
        self._clock = clock
        self._checked_at: float | None = None
        self._seen: AbortRequest | None = None
        self.stale: AbortRequest | None = file.read()
        """The request found in the file when the run started: never honoured (its writer did not withdraw it)."""

    def applies(self, request: AbortRequest) -> bool:
        """True when ``request`` targets this run (or any run) and is not the request found at the run's start."""
        return request.run_id in (None, self.run_id) and not same_request(request, self.stale)

    def pending(self) -> AbortRequest | None:
        """The request this run must honour, if any (sticky once seen)."""
        if self._seen is not None:
            return self._seen
        now = self._clock()
        if self._checked_at is not None and now - self._checked_at < self.min_interval_s:
            return None
        self._checked_at = now
        request = self.file.read()
        if request is not None and self.applies(request):
            self._seen = request
        return self._seen

    def check(self) -> None:
        """Raise ``RunCancelled`` when a request applies."""
        request = self.pending()
        if request is not None:
            raise RunCancelled(request)

    def consume(self) -> bool:
        """Remove the honoured request (after the cleanup); True when this removed the file."""
        return self._seen is not None and self.file.consume(self._seen.id)
