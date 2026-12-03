"""The in-flight markers of a state folder (``InflightMarker``, ``read_inflight``, ``marker_path``,
``marker_files``), the finalize records of runs whose transaction has ended (``FinalizeRecord``) and the transaction
ids (``new_tx_id``) that a marker and every audit event of a transaction carry.

One marker per instrument resource, ``<state_dir>/inflight-<resource slug>.json``, the slug of the resource's
instrument lock (``session/lock.py``): marker and lock have the same scope, so a transaction or ``safe_shutdown`` on
another resource that shares the data folder never reads, recovers or removes a live run's marker. A transaction
writes its resource's marker under the instrument lock when it starts and removes it when it ends, but only after a
verified cleanup or a fault latch written to disk (``session/transaction.py``); a marker that is still there means
its transaction never finished safely, so the next transaction on that resource runs a recovery cleanup first. Any
process can read the markers without touching the instrument (``Session.running_marker``, ``station_status``,
``b1500 doctor``). The fault latch stays one per state folder (``fault.json``): it holds every resource.

A recovering transaction's own marker lists the crashed transactions it recovers (``recovering``) until their
recovery is verified and their runs are handed to ``Session.on_recovery``, so a process killed during a recovery
loses neither the crashed run nor its auto-calibration state.

``inflight.json`` (``LEGACY_MARKER``) is the single marker of earlier releases: it is recovered only by a transaction
on the resource it names (``names_resource``) and otherwise left in place and reported (``station_status``,
``b1500 doctor``); one that cannot be read names no resource.

A run outlives its transaction: the archive (table, analyses, manifest, index line) is written after the lock is
released. So a transaction that has a run hands it over before its marker may go: ``<state_dir>/finalizing-<run
id>.json`` (``FinalizeRecord``: the run, its transaction and process, the cleanup report) is written under the lock
first, and the marker is removed only once that record is on disk; a recovery writes one for every crashed run it
recovered (with the recovery's cleanup report) before it hands the run to ``Session.on_recovery``. The record goes only
when the run's manifest and index line exist. It never blocks anything (the cleanup it carries has ended; the marker,
not the record, says whether outputs may be on): the run's own process removes it after its archive, and when that
process died (its run lock is free, ``session/lock.py``) the next run, ``safe_shutdown`` or ``list_runs`` archives
the run from its start record and removes it (``catalog/running.py``). One record per run, so the next transaction
on the resource, which owns the marker file as soon as the lock is free, never overwrites it.
"""

from __future__ import annotations

import re
import secrets
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, Field, ValidationError

from b1500_test_agent.fsio import atomic_write_json, read_text, remove_file
from b1500_test_agent.models.analysis import RunId
from b1500_test_agent.models.common import Backend, StrictModel
from b1500_test_agent.models.run import Adapter, CleanupReport
from b1500_test_agent.session.lock import InstrumentLock, resource_slug

LEGACY_MARKER = "inflight.json"
"""The one marker per state folder of earlier releases (read and recovered, never written)."""
MARKER_PREFIX = "inflight-"
UNKNOWN = "unknown"
"""``resource`` and ``tx`` of a marker that could not be read."""


class InflightMarker(StrictModel):
    """``<state_dir>/inflight-<resource slug>.json``: written under the lock when a transaction starts, removed when
    it ends with a verified cleanup or a fault latch on disk. A marker found by the next transaction on the resource
    means the previous one never finished safely (process crash, or a latch that could not be written), so it
    recovers first."""

    tx: str = UNKNOWN
    run: str | None = None
    intent: str = ""
    plan_id: str | None = None
    resource: str = UNKNOWN
    backend: Backend | None = None
    pid: int = 0
    host: str = UNKNOWN
    adapter: Adapter | None = None
    since: AwareDatetime | None = None
    auto_calibration_before: Literal["on", "off", "unknown"] | None = None
    """Written by ``Transaction.suspend_auto_calibration`` before it sends ``CM 0`` (R-CAL-02): the auto-calibration
    state the recovery cleanup restores when this transaction never finishes; ``None`` = auto-calibration untouched.
    A recovering transaction carries the crashed transaction's state here until it has restored it."""
    recovering: list[InflightMarker] = Field(default_factory=list)
    """The markers of the crashed transactions this transaction found at its start and is recovering (each without a
    list of its own), until their recovery is verified and their runs handed to ``Session.on_recovery``: a process
    killed meanwhile leaves them to the next transaction, which recovers and finalizes them as well."""


def crashed_markers(marker: InflightMarker) -> list[InflightMarker]:
    """The crashed transactions a found ``marker`` stands for: itself (without its list) and those it was
    recovering, each transaction once, the found one first."""
    found: list[InflightMarker] = []
    for item in (marker.model_copy(update={"recovering": []}), *marker.recovering):
        if all(item.tx != seen.tx or item.tx == UNKNOWN for seen in found):
            found.append(item)
    return found


def merge_markers(own: InflightMarker | None, legacy: InflightMarker | None) -> InflightMarker | None:
    """The marker a transaction recovers when its resource has its own marker and a legacy one names it too: its
    own, with the legacy marker's transactions added to ``recovering`` (and the legacy auto-calibration state when
    its own has none); either one alone, ``None`` without both."""
    if own is None or legacy is None:
        return own or legacy
    earlier = [m for m in crashed_markers(legacy) if all(m.tx != seen.tx for seen in crashed_markers(own))]
    if not earlier:
        return own
    before = own.auto_calibration_before or next((m.auto_calibration_before for m in earlier
                                                  if m.auto_calibration_before is not None), None)
    return own.model_copy(update={"recovering": [*own.recovering, *earlier], "auto_calibration_before": before})


def read_inflight(path: Path) -> InflightMarker | None:
    """The marker at ``path``, ``None`` when absent; an unreadable or corrupt marker (an I/O error, bytes that are not
    UTF-8, JSON that is not a marker) still counts (recovery runs). On Windows an open that meets a writer replacing or
    removing the marker (a sharing violation) is retried first (``fsio.read_text``)."""
    try:
        text = read_text(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return InflightMarker(intent=f"unreadable inflight marker: {exc}")
    except ValueError as exc:  # UnicodeDecodeError: the bytes are not UTF-8
        return InflightMarker(intent=f"corrupt inflight marker: not UTF-8 ({exc})")
    try:
        return InflightMarker.model_validate_json(text)
    except (ValueError, ValidationError) as exc:
        return InflightMarker(intent=f"corrupt inflight marker: {str(exc).splitlines()[0]}")


def write_inflight(path: Path, marker: InflightMarker) -> None:
    """Write ``marker`` to ``path`` atomically (a reader sees the old marker or the new one, never a partial one)."""
    atomic_write_json(path, marker.model_dump(mode="json"))


def marker_path(state_dir: Path, resource: str) -> Path:
    """``<state_dir>/inflight-<resource slug>.json``: the in-flight marker of ``resource`` (the slug of its instrument
    lock, so one marker per lock)."""
    return Path(state_dir) / f"{MARKER_PREFIX}{resource_slug(resource)}.json"


def names_resource(marker: InflightMarker, resource: str) -> bool:
    """Whether ``marker`` names ``resource`` (same lock slug, so case and separators do not matter); a marker that
    could not be read names none."""
    if marker.resource == UNKNOWN:
        return False
    try:
        return resource_slug(marker.resource) == resource_slug(resource)
    except ValueError:
        return False


@dataclass(frozen=True)
class MarkerFile:
    """One in-flight marker file of a state folder (``marker_files``)."""

    path: Path
    marker: InflightMarker
    slug: str | None
    """The resource slug of the file name; ``None`` for the legacy ``inflight.json``."""

    @property
    def legacy(self) -> bool:
        return self.slug is None

    @property
    def owner(self) -> str | None:
        """The slug of the resource whose transactions recover this marker: the file name's, or the one a legacy
        marker names; ``None`` when a legacy marker names none (it then stays until a human removes it)."""
        if self.slug is not None:
            return self.slug
        if self.marker.resource == UNKNOWN:
            return None
        try:
            return resource_slug(self.marker.resource)
        except ValueError:
            return None

    def running(self, state_dir: Path) -> bool:
        """True while the instrument lock of its resource is held (its transaction may still be running); a legacy
        marker that names no resource is never running."""
        owner = self.owner
        if owner is None:
            return False
        try:  # a slug is its own slug (``resource_slug`` is idempotent): the lock of the slug is the resource's lock
            return InstrumentLock(Path(state_dir), owner).is_held()
        except ValueError:  # a stray file name with no usable characters (``inflight-.json``)
            return False

    def describe(self, state_dir: Path) -> str:
        """``inflight-sim-nmos_basic.json (SIM::nmos_basic, run S..., pid 123): stale`` for messages and doctor."""
        marker = self.marker
        if self.legacy and self.owner is None:
            who = "names no resource"
        else:
            who = marker.resource if marker.resource != UNKNOWN else f"resource {self.slug}"
        details = [who, *([f"run {marker.run}"] if marker.run else []), *([f"pid {marker.pid}"] if marker.pid else [])]
        if marker.tx == UNKNOWN and marker.intent:
            details.append(marker.intent[:120])
        state = "running" if self.running(state_dir) else "stale"
        return f"{self.path.name} ({', '.join(details)}): {state}"


def marker_files(state_dir: Path) -> list[MarkerFile]:
    """Every in-flight marker file in ``state_dir`` (file reads only, no lock): one per resource
    (``inflight-<slug>.json``, by name) and the legacy ``inflight.json`` last. Temporary files of an atomic write
    (``.inflight-….tmp``) are not markers."""
    folder = Path(state_dir)
    found: list[MarkerFile] = []
    paths = sorted(folder.glob(f"{MARKER_PREFIX}*.json")) if folder.is_dir() else []
    for path in [*paths, folder / LEGACY_MARKER]:
        marker = read_inflight(path)
        if marker is None:
            continue
        slug = None if path.name == LEGACY_MARKER else path.name[len(MARKER_PREFIX):-len(".json")]
        found.append(MarkerFile(path=path, marker=marker, slug=slug))
    return found


FINALIZING_PREFIX = "finalizing-"
_RUN_ID = re.compile(r"^[SH]\d{8}T\d{6}Z-[0-9a-f]{4}$")


class FinalizeRecord(StrictModel):
    """``<state_dir>/finalizing-<run id>.json`` (module docstring): a run whose transaction has ended and whose archive
    may not be written yet. ``cleanup`` is the cleanup report of the run's own transaction or, with ``recovered``, of
    the recovery that ran it after the run's process died inside its transaction; ``note`` says why a record that
    could not be read has neither."""

    run: RunId
    tx: str = UNKNOWN
    plan_id: str | None = None
    resource: str = UNKNOWN
    backend: Backend | None = None
    pid: int = 0
    host: str = UNKNOWN
    adapter: Adapter | None = None
    since: AwareDatetime | None = None
    ended_at: AwareDatetime | None = None
    cleanup: CleanupReport | None = None
    recovered: bool = False
    note: str = ""

    @classmethod
    def of(cls, marker: InflightMarker, run_id: str, cleanup: CleanupReport | None, *,
           recovered: bool) -> FinalizeRecord:
        """The record of ``marker``'s run (``run_id``) with ``cleanup``."""
        return cls(run=run_id, tx=marker.tx, plan_id=marker.plan_id, resource=marker.resource, backend=marker.backend,
                   pid=marker.pid, host=marker.host, adapter=marker.adapter, since=marker.since,
                   ended_at=datetime.now(UTC), cleanup=cleanup, recovered=recovered)


def finalizing_path(state_dir: Path, run_id: str) -> Path:
    """``<state_dir>/finalizing-<run id>.json``."""
    if not _RUN_ID.match(run_id):
        raise ValueError(f"{run_id!r} is not a run id")
    return Path(state_dir) / f"{FINALIZING_PREFIX}{run_id}.json"


def write_finalizing(state_dir: Path, record: FinalizeRecord) -> Path:
    """Write ``record`` atomically (replacing an earlier record of the same run); returns its path."""
    path = finalizing_path(state_dir, record.run)
    atomic_write_json(path, record.model_dump(mode="json"))
    return path


def remove_finalizing(state_dir: Path, run_id: str) -> None:
    """Remove the finalize record of ``run_id`` if there is one."""
    remove_file(finalizing_path(state_dir, run_id))


def read_finalizing(path: Path) -> FinalizeRecord | None:
    """The record at ``path`` (``None`` when absent or when its name is no run id); one that cannot be read still names
    its run (from the file name), with ``note`` saying why and no cleanup report."""
    name = Path(path).name
    run_id = name[len(FINALIZING_PREFIX):-len(".json")] if name.startswith(FINALIZING_PREFIX) else ""
    if not _RUN_ID.match(run_id):
        return None
    try:
        text = read_text(path)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:  # ValueError: bytes that are not UTF-8
        return FinalizeRecord(run=run_id, note=f"unreadable finalize record: {exc}")
    try:
        record = FinalizeRecord.model_validate_json(text)
    except (ValueError, ValidationError) as exc:
        return FinalizeRecord(run=run_id, note=f"corrupt finalize record: {str(exc).splitlines()[0]}")
    if record.run != run_id:
        return FinalizeRecord(run=run_id, note=f"finalize record names run {record.run}, not its file's")
    return record


def finalizing_records(state_dir: Path) -> list[FinalizeRecord]:
    """Every finalize record of ``state_dir``, oldest run first (file reads only, no lock; temporary files of an
    atomic write are not records)."""
    folder = Path(state_dir)
    if not folder.is_dir():
        return []
    found = [read_finalizing(path) for path in sorted(folder.glob(f"{FINALIZING_PREFIX}*.json"))]
    return sorted((r for r in found if r is not None), key=lambda r: r.run[1:])


_TX_IDS_LOCK = threading.Lock()
_TX_IDS_ISSUED: dict[str, set[str]] = {}
"""Suffixes this process issued per second stamp, in insertion order (only the last few stamps are kept)."""
_TX_IDS_KEEP = 4


def new_tx_id(now: datetime | None = None) -> str:
    """Transaction id ``T`` + UTC ``YYYYMMDDThhmmssZ`` + ``-`` + 4 hex digits (the run-id shape, blueprint 0 #9).

    Unique within the process: 20 snapshots in one second drew a duplicate suffix in about 1 of 350 test runs
    (birthday bound over 65,536 suffixes), which merged two transactions in the audit (WP6.5); a suffix is redrawn
    until it is new for its second. Two processes would need a transaction in the same second with the same suffix
    (1 in 65,536)."""
    stamp = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    with _TX_IDS_LOCK:
        issued = _TX_IDS_ISSUED.setdefault(stamp, set())
        suffix = secrets.token_hex(2)
        while suffix in issued and len(issued) < 0x10000:
            suffix = secrets.token_hex(2)
        issued.add(suffix)
        for old in list(_TX_IDS_ISSUED)[:-_TX_IDS_KEEP]:  # oldest stamps first (insertion order)
            if old != stamp:
                del _TX_IDS_ISSUED[old]
    return f"T{stamp}-{suffix}"
