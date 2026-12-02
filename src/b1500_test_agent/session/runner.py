"""Run control and asynchronous runs (blueprint v2 2.6, decision 10).

``RunControl`` is what a running run consults at its checkpoints. ``Transaction.checkpoint(done, total, phase, rows)``
hands it every segment boundary (each segment lasts at most ``policy.run_limits.segment_max_s``, R-RUN-02):

- an asynchronous run (``mode == "async"``) records its progress there: ``progress.json`` (``RunProgress``: done/total
  checkpoint units, phase, elapsed and estimated remaining wall time, the newest measured values) and the rows
  acquired so far appended to ``partial.csv``. Writes are throttled to one per ``progress_interval_s`` of wall time
  (rows are buffered meanwhile) and always flushed before a cancel and at the end, so a 4 h simulated run on
  ``timing: instant`` costs a handful of writes and a real run, whose segments take seconds, writes at every
  checkpoint. A failed progress write never stops the measurement (it is audited); rows whose ``partial.csv``
  append failed stay buffered and are written again at the next flush (``resume``: the rows an append wrote before
  it failed are not written twice), the end of the run tries ``FLUSH_ATTEMPTS`` times, and the run's result names
  the failures (``write_note``), so ``partial.csv`` never has a silent gap;
- every run, synchronous or not, polls the abort file there (``AbortWatch``; ``session/abort.py``) and raises
  ``RunCancelled``, so ``safe_shutdown`` from any process stops it within one segment, with the transaction's
  verified cleanup;
- a synchronous run keeps its rows in memory and writes them to ``partial.csv`` only when it does not complete
  (cancelled, failed, interrupted), so a completed synchronous run folder is exactly the v1 one.

``Runner`` keeps the one asynchronous run of a process on a non-daemon worker thread (``RunJob``): the caller gets
control back once the run has started (``RunJob.started``: lock taken, pre-execute rules passed) or finished
(refused, busy, failed before starting); the interpreter waits for the worker at exit, so a started run always
completes its cleanup unless the process is killed (then the next transaction's in-flight recovery does it). A
synchronous run is held as a ``RunJob`` too, on its caller's thread, while it runs (``Runner.hold``): ``local`` is
whichever of the two this process runs, so a stop from another thread of the process (the MCP server's shutdown hook,
``safe_shutdown`` of the same server) reaches either through ``RunJob.request_stop``. One active run per instrument
across processes is the instrument lock's job; ``Runner`` refuses a second run of the same process at once
(``busy``) instead of letting it wait for the lock. The stop request this process wrote for a run
(``RunJob.stop_request``) is withdrawn when the run ends without having honoured it, so no request outlives the run
it was addressed to.
"""

from __future__ import annotations

import contextlib
import logging
import math
import numbers
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import numpy as np
import pandas as pd

from b1500_test_agent.models.plan import RunProgress
from b1500_test_agent.models.run import AbortRequest
from b1500_test_agent.session.abort import AbortWatch, RunCancelled

RunMode = Literal["sync", "async"]
ProgressState = Literal["running", "completed", "cancelled", "failed"]
Rows = pd.DataFrame | Sequence[Mapping[str, object]]
"""Rows of the run table (``analysis/dataset.py`` columns) acquired in one segment."""
RowsSource = Rows | Callable[[], Rows | None] | None
"""Rows, or a callable that builds them (called only when the run records progress)."""
Warn = Callable[[str, BaseException], None]

PROGRESS_INTERVAL_S = 0.5
"""Least wall time between two progress writes (rows are buffered in between; flushed at a cancel and the end)."""
FLUSH_ATTEMPTS = 3
"""Attempts to write the kept rows at the end of a run (a file a sync client or Excel holds open for a moment)."""
FLUSH_PAUSE_S = 0.2
"""Pause between two of those attempts."""
LAST_VALUES_MAX = 8
"""Most columns ``RunProgress.last_values`` shows."""
_NOT_VALUES = frozenset({"step", "trust"})

log = logging.getLogger("b1500.runner")


Buffered = pd.DataFrame | list[Mapping[str, object]]
"""Rows kept between two writes: a kind's DataFrame as given, or its row mappings as given (made into a DataFrame
only when written: one ``pandas.DataFrame`` per checkpoint cost a 4 h simulated run a fifth of its wall time, WP6.5)."""


def _rows_frame(parts: Sequence[Buffered]) -> pd.DataFrame:
    """The buffered parts as one table, in order (consecutive row lists become one DataFrame)."""
    frames: list[pd.DataFrame] = []
    pending: list[Mapping[str, object]] = []
    for part in parts:
        if isinstance(part, pd.DataFrame):
            if pending:
                frames.append(pd.DataFrame(pending))
                pending = []
            frames.append(part)
        else:
            pending.extend(part)
    if pending:
        frames.append(pd.DataFrame(pending))
    return pd.concat(frames, ignore_index=True) if len(frames) > 1 else frames[0]


def _row_values(row: Iterable[tuple[object, object]]) -> dict[str, float]:
    values: dict[str, float] = {}
    for column, value in row:
        name = str(column)
        if name in _NOT_VALUES or name.endswith("_status") or isinstance(value, bool | np.bool_):
            continue
        if isinstance(value, numbers.Real) and math.isfinite(float(value)):
            values[name] = float(value)
        if len(values) >= LAST_VALUES_MAX:
            break
    return values


def last_values(rows: pd.DataFrame | Sequence[Mapping[str, object]]) -> dict[str, float]:
    """The newest finite numeric values of ``rows`` (a DataFrame or row mappings) by column (``step``, ``trust`` and
    status columns left out)."""
    if isinstance(rows, pd.DataFrame):
        return {} if rows.empty else _row_values(rows.iloc[-1].items())
    return _row_values(rows[-1].items()) if rows else {}


class RunControl:
    """Checkpoint state of one run (see the module docstring).

    ``progress_sink`` writes a ``RunProgress`` (``RunFolder.write_progress``) and ``partial_sink`` appends rows
    (``RunFolder.append_partial`` with the recipe's trust policy; after a failed append it is called again with the
    same rows first and ``resume=True``); the progress sink is used only when ``mode == "async"``, the rows of a
    synchronous run only when it does not complete. ``estimate_s`` is the plan's duration estimate (the ETA before
    the first checkpoint).
    """

    def __init__(self, *, run_id: str, mode: RunMode, abort: AbortWatch,
                 progress_sink: Callable[[RunProgress], object] | None = None,
                 partial_sink: Callable[..., object] | None = None, estimate_s: float | None = None,
                 progress_interval_s: float = PROGRESS_INTERVAL_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.run_id = run_id
        self.mode: RunMode = mode
        self.abort = abort
        self.estimate_s = estimate_s
        self.progress_interval_s = progress_interval_s
        self._progress_sink = progress_sink
        self._partial_sink = partial_sink
        self._clock = clock
        self._t0 = clock()
        self._written_at: float | None = None
        self._buffer: list[Buffered] = []
        self._values: dict[str, float] = {}
        self.latest: RunProgress | None = None
        """The newest progress (read by other threads: ``station_status``, ``get_run`` of this process)."""
        self.checkpoints = 0
        self.write_failures = 0
        """Failed writes of ``progress.json`` or ``partial.csv`` and segments whose rows could not be built."""
        self.append_failures = 0
        """Failed ``partial.csv`` appends (their rows stay buffered for the next flush)."""
        self.progress_failures = 0
        """Failed ``progress.json`` writes (the next checkpoint writes a newer record)."""
        self.rows_dropped = 0
        """Buffered rows that could not be built into one table (malformed segment rows; never written)."""
        self.segments_unbuilt = 0
        """Segments whose rows could not be built at their checkpoint (never kept)."""
        self._resume = False
        """The rows at the head of the buffer failed to append; the next append resumes them."""
        self.finished = False
        """True once ``finish`` has recorded the final progress (the executor finishes a run that skipped it)."""

    @property
    def records_progress(self) -> bool:
        """True for an asynchronous run with a progress sink (writes ``progress.json``/``partial.csv``)."""
        return self.mode == "async" and self._progress_sink is not None

    @property
    def collects_rows(self) -> bool:
        """True when segment rows are kept for ``partial.csv`` (a partial sink is set)."""
        return self._partial_sink is not None

    @property
    def elapsed_s(self) -> float:
        return max(0.0, self._clock() - self._t0)

    def _eta(self, done: int, total: int) -> float | None:
        if total and done >= total:
            return 0.0
        if done > 0 and total:
            return round(self.elapsed_s / done * (total - done), 3)
        return None if self.estimate_s is None else round(self.estimate_s, 3)

    def _progress(self, state: ProgressState, done: int, total: int, phase: str) -> RunProgress:
        total = max(total, done)
        eta = 0.0 if state != "running" else self._eta(done, total)
        return RunProgress(state=state, done=done, total=total, phase=phase[:80], elapsed_s=round(self.elapsed_s, 3),
                           eta_s=eta, last_values=dict(self._values), updated_at=datetime.now(UTC))

    def begin(self, total: int, phase: str = "start") -> None:
        """Record the start (``0/total``) of the run (written at once for an asynchronous run)."""
        self.latest = self._progress("running", 0, total, phase)
        if self.records_progress:
            self._write(force=True, warn=None)

    def checkpoint(self, done: int, total: int, phase: str = "", rows: RowsSource = None, *,
                   warn: Warn | None = None) -> None:
        """A segment ended: keep its rows, record progress (asynchronous runs), then raise ``RunCancelled`` if an
        abort applies.

        Raises:
            RunCancelled: When an abort request applies (progress and rows are flushed first).
        """
        self.checkpoints += 1
        if self.collects_rows:
            try:
                built = rows() if callable(rows) else rows
                if isinstance(built, pd.DataFrame):
                    if not built.empty:
                        self._buffer.append(built)
                        self._values = last_values(built)
                elif built is not None:
                    records = list(built)
                    if any(records):  # rows without a single cell are no rows
                        self._buffer.append(records)
                        self._values = last_values(records)
            except Exception as exc:  # noqa: BLE001 - rows are a view; the measurement goes on
                self.write_failures += 1
                self.segments_unbuilt += 1
                if warn is not None:
                    warn("partial rows could not be built", exc)
        self.latest = self._progress("running", done, total, phase)
        request = self.abort.pending()  # one read of the abort file per checkpoint
        if self.records_progress:
            self._write(force=request is not None, warn=warn)
        elif request is not None:
            self._flush_rows(warn)
        if request is not None:
            raise RunCancelled(request)

    def check_abort(self) -> None:
        """Raise ``RunCancelled`` when an abort applies (readback loops call this at least once a second)."""
        self.abort.check()

    def finish(self, state: ProgressState, *, warn: Warn | None = None) -> RunProgress | None:
        """End of the run: an asynchronous run flushes its rows and writes the final progress; a synchronous run that
        did not complete writes the rows it kept. Returns the final progress (``None`` before any checkpoint of a
        synchronous run)."""
        last = self.latest
        if last is not None or self.records_progress:
            done, total, phase = (last.done, last.total, last.phase) if last is not None else (0, 0, "")
            self.latest = self._progress(state, done, total, phase)
        if self.records_progress:
            self._write(force=True, warn=warn)
            self._retry_rows(warn)
        elif state != "completed":
            self._retry_rows(warn)
        else:
            self._buffer = []
        self.finished = True
        return self.latest

    def flush(self, warn: Warn | None = None) -> bool:
        """Write the buffered rows and the newest progress now, unthrottled (an asynchronous run right after its
        transaction, so ``partial.csv`` and ``progress.json`` are complete while its archive is written); True when no
        row is left buffered. A synchronous run writes nothing here."""
        if not self.records_progress:
            return not self._buffer
        self._write(force=True, warn=warn)
        return not self._buffer

    @property
    def unwritten_rows(self) -> int:
        """Rows kept in memory that are not in ``partial.csv`` (after the end: rows every attempt failed to write)."""
        return sum(len(part) for part in self._buffer)

    def write_note(self, *, completed: bool) -> str | None:
        """What the run's result says about failed writes (``None`` without any): how many, and the rows that did not
        reach ``partial.csv``. ``None`` for a synchronous run that ``completed`` (it keeps no partial data)."""
        if not self.write_failures or (completed and not self.records_progress):
            return None
        parts = []
        if self.unwritten_rows and self.records_progress:
            parts.append(f"{self.unwritten_rows} row(s) are not in partial.csv")
        elif self.unwritten_rows:
            parts.append(f"{self.unwritten_rows} row(s) of the partial data could not be written to partial.csv")
        elif self.append_failures:
            parts.append(f"the rows of {self.append_failures} failed partial.csv append(s) were kept and written "
                         "again")
        if self.rows_dropped:
            parts.append(f"{self.rows_dropped} row(s) could not be built")
        if self.segments_unbuilt:
            parts.append(f"the rows of {self.segments_unbuilt} segment(s) could not be built")
        if self.progress_failures:
            parts.append(f"{self.progress_failures} progress.json update(s) not written")
        return (f"{self.write_failures} progress.json/partial.csv write failure(s) during the run "
                f"({'; '.join(parts)})")

    def _retry_rows(self, warn: Warn | None) -> None:
        """The end of the run: write the kept rows, ``FLUSH_ATTEMPTS`` times at most (a short pause in between)."""
        for attempt in range(FLUSH_ATTEMPTS):
            if self._flush_rows(warn):
                return
            if attempt + 1 < FLUSH_ATTEMPTS:
                time.sleep(FLUSH_PAUSE_S)

    def _flush_rows(self, warn: Warn | None) -> bool:
        """Append the buffered rows to ``partial.csv``; True when none is left buffered. Rows whose append failed stay
        buffered (one table) and are written again at the next flush, resuming after the rows the failed append may
        have written; rows that cannot be built into a table are dropped (counted)."""
        if not self._buffer or self._partial_sink is None:
            return True
        try:
            chunk = _rows_frame(self._buffer)
        except Exception as exc:  # noqa: BLE001 - malformed rows are a write failure; the measurement goes on
            self.rows_dropped += sum(len(part) for part in self._buffer)
            self._buffer = []
            self._resume = False
            self.write_failures += 1
            if warn is not None:
                warn("partial rows could not be built", exc)
            return True
        try:
            if self._resume:
                self._partial_sink(chunk, resume=True)
            else:
                self._partial_sink(chunk)
        except Exception as exc:  # noqa: BLE001 - audited; the rows stay for the next flush; the measurement goes on
            self._buffer = [chunk]
            self._resume = True
            self.write_failures += 1
            self.append_failures += 1
            if warn is not None:
                warn("partial.csv append failed", exc)
            return False
        self._buffer = []
        self._resume = False
        return True

    def _write(self, *, force: bool, warn: Warn | None) -> None:
        now = self._clock()
        if not force and self._written_at is not None and now - self._written_at < self.progress_interval_s:
            return
        self._written_at = now
        self._flush_rows(warn)
        if self.latest is not None and self._progress_sink is not None:
            try:
                self._progress_sink(self.latest)
            except Exception as exc:  # noqa: BLE001 - audited; the measurement goes on
                self.write_failures += 1
                self.progress_failures += 1
                if warn is not None:
                    warn("progress.json write failed", exc)


# -- asynchronous runs -------------------------------------------------------------------------------------------------


class RunnerBusy(RuntimeError):
    """This process already runs an asynchronous run (``job`` is the active one)."""

    def __init__(self, job: RunJob) -> None:
        self.job = job
        super().__init__(f"run {job.run_id} is still running")


@dataclass(eq=False)
class RunJob:
    """One asynchronous run on its worker thread (see the module docstring)."""

    run_id: str
    plan_id: str
    recipe_id: str
    control: RunControl
    adapter: str
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    mode: RunMode = "async"
    dut_instance: str | None = None
    confirmed_via: str | None = None
    started: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: BaseException | None = None
    thread: threading.Thread | None = None
    stop_request: AbortRequest | None = None
    """The abort request this process wrote for the run (``request_stop``), written once."""
    _stop_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def progress(self) -> RunProgress | None:
        return self.control.latest

    @property
    def done(self) -> bool:
        return self.finished.is_set()

    def wait_started(self, timeout_s: float | None) -> bool:
        """Block until the run has started or finished (``timeout_s`` ``None`` = no limit); True when one did."""
        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        while not (self.started.is_set() or self.finished.is_set()):
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return False
            self.started.wait(0.05 if remaining is None else min(0.05, remaining))
        return True

    def wait(self, timeout_s: float | None) -> bool:
        """Block until the worker has finished (cleanup and archive included); True when it has."""
        return self.finished.wait(timeout_s)

    def request_stop(self, write: Callable[[], AbortRequest]) -> tuple[AbortRequest | None, bool]:
        """This process's stop request for the run: written by ``write`` the first time (a failed write raises and is
        tried again by the next call), then kept (``stop_request``). Returns the request and whether this call wrote
        it; ``(None, False)`` once the run has ended (nothing is written then). The worker's end withdraws an
        unhonoured request under the same lock, so a request written while the run ends never stays behind."""
        with self._stop_lock:
            if self.finished.is_set():
                return None, False
            if self.stop_request is not None:
                return self.stop_request, False
            self.stop_request = write()
            return self.stop_request, True

    def describe(self) -> str:
        """``run <id> (<done>/<total>)``, ``run <id> (starting)`` or ``run <id> (synchronous)``."""
        progress = self.progress
        if progress is None:
            return f"run {self.run_id} ({'starting' if self.mode == 'async' else 'synchronous'})"
        return f"run {self.run_id} ({progress.done}/{progress.total})"


class Runner:
    """The run of one process (at most one at a time): its asynchronous run on a worker thread (``start``) or its
    synchronous run on the caller's thread (``hold``)."""

    def __init__(self) -> None:
        self._job: RunJob | None = None
        self._sync: RunJob | None = None
        self._lock = threading.Lock()

    def active(self) -> RunJob | None:
        """The asynchronous run whose worker has not finished yet, if any."""
        job = self._job
        return job if job is not None and not job.finished.is_set() else None

    def local(self) -> RunJob | None:
        """This process's run that has not ended: the asynchronous one (``active``) or the synchronous one held on its
        caller's thread (``hold``)."""
        job = self.active()
        if job is not None:
            return job
        held = self._sync
        return held if held is not None and not held.finished.is_set() else None

    def last(self) -> RunJob | None:
        """The most recent asynchronous run of this process (finished or not)."""
        return self._job

    def start(self, job: RunJob, body: Callable[[Callable[[], None]], Any]) -> RunJob:
        """Run ``body(started)`` on a new non-daemon worker thread; ``body`` calls ``started()`` once the run is
        under way and returns the run's result (kept in ``job.result``). Raises ``RunnerBusy`` when a run of this
        process (asynchronous or synchronous) is under way.
        """
        with self._lock:
            active = self.local()
            if active is not None:
                raise RunnerBusy(active)

            def target() -> None:
                try:
                    job.result = body(job.started.set)
                except BaseException as exc:  # noqa: BLE001 - kept on the job; the run folder records it
                    job.error = exc
                    log.error("run %s ended with %s: %s", job.run_id, type(exc).__name__, exc)
                finally:
                    _end(job)

            job.thread = threading.Thread(target=target, name=f"b1500-run-{job.run_id}", daemon=False)
            self._job = job
            job.thread.start()
        return job

    @contextlib.contextmanager
    def hold(self, job: RunJob) -> Iterator[RunJob]:
        """Hold the synchronous run ``job`` as this process's run (``local``) while the block runs it on the calling
        thread; the block's end ends the job as a worker's end does (an unhonoured stop request withdrawn, then
        ``finished``). Raises ``RunnerBusy`` (before the block) when a run of this process is under way."""
        held = False
        try:
            with self._lock:
                active = self.local()
                if active is not None:
                    raise RunnerBusy(active)
                self._sync, held = job, True
            yield job
        finally:
            if held:
                _end(job)
                with self._lock:
                    if self._sync is job:
                        self._sync = None


def _end(job: RunJob) -> None:
    """The end of ``job``'s run: its unhonoured stop request withdrawn and ``finished`` set, under the job's stop
    lock (a request being written meanwhile is either withdrawn here or never written)."""
    with job._stop_lock:
        _withdraw(job)
        job.finished.set()


def _withdraw(job: RunJob) -> None:
    """Remove the stop request this process wrote for ``job`` if the run did not honour it (it ended first); a request
    the run consumed is gone already. Never raises an ``Exception``."""
    request = job.stop_request
    if request is None:
        return
    try:
        job.control.abort.file.withdraw(request.id)
    except Exception as exc:  # noqa: BLE001 - a stale request names this run only; later runs ignore it
        log.warning("run %s: the stop request was not withdrawn: %s", job.run_id, exc)
