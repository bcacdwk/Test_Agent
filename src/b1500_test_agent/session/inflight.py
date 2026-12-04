"""In-flight markers (``InflightMarker``, one per instrument resource) and transaction ids (``new_tx_id``).

``<state_dir>/inflight-<resource slug>.json`` uses the slug of the resource's instrument lock. A transaction writes it
under the lock and removes it only after a verified cleanup or a latch on disk; a marker still there means its
transaction never finished safely, so the next transaction on that resource recovers first. Reading needs no lock.
"""

from __future__ import annotations

import secrets
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, ValidationError

from b1500_test_agent.fsio import atomic_write_json, read_text
from b1500_test_agent.models.common import Backend, StrictModel
from b1500_test_agent.models.run import Adapter
from b1500_test_agent.session.lock import InstrumentLock, resource_slug

MARKER_PREFIX = "inflight-"
UNKNOWN = "unknown"
"""``resource`` and ``tx`` of a marker that could not be read."""


class InflightMarker(StrictModel):
    """One resource's in-flight marker (``unknown`` fields: the file could not be read)."""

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
    """The auto-calibration state before ``CM 0`` (R-CAL-02), restored by a recovery cleanup; ``None`` = untouched."""


def read_inflight(path: Path) -> InflightMarker | None:
    """The marker at ``path``, ``None`` when absent; an unreadable or corrupt marker still counts (recovery runs)."""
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
    """Write ``marker`` atomically (a reader sees the old marker or the new one)."""
    atomic_write_json(path, marker.model_dump(mode="json"))


def marker_path(state_dir: Path, resource: str) -> Path:
    """``<state_dir>/inflight-<resource slug>.json``."""
    return Path(state_dir) / f"{MARKER_PREFIX}{resource_slug(resource)}.json"


def names_resource(marker: InflightMarker, resource: str) -> bool:
    """Whether ``marker`` names ``resource`` (same lock slug); a marker that could not be read names none."""
    if marker.resource == UNKNOWN:
        return False
    try:
        return resource_slug(marker.resource) == resource_slug(resource)
    except ValueError:
        return False


@dataclass(frozen=True)
class MarkerFile:
    """One in-flight marker file of a state folder (``marker_files``); ``slug`` comes from the file name."""

    path: Path
    marker: InflightMarker
    slug: str

    def running(self, state_dir: Path) -> bool:
        """True while the instrument lock of its resource is held (its transaction may still be running)."""
        try:  # a slug is its own slug: the lock of the slug is the resource's lock
            return InstrumentLock(Path(state_dir), self.slug).is_held()
        except ValueError:  # a stray file name with no usable characters (``inflight-.json``)
            return False

    def describe(self, state_dir: Path) -> str:
        """``inflight-sim-nmos_basic.json (SIM::nmos_basic, run S..., pid 123): stale`` for messages and doctor."""
        marker = self.marker
        who = marker.resource if marker.resource != UNKNOWN else f"resource {self.slug}"
        details = [who, *([f"run {marker.run}"] if marker.run else []), *([f"pid {marker.pid}"] if marker.pid else [])]
        if marker.tx == UNKNOWN and marker.intent:
            details.append(marker.intent[:120])
        state = "running" if self.running(state_dir) else "stale"
        return f"{self.path.name} ({', '.join(details)}): {state}"


def marker_files(state_dir: Path) -> list[MarkerFile]:
    """Every in-flight marker file in ``state_dir``, by name (file reads only, no lock)."""
    folder = Path(state_dir)
    found: list[MarkerFile] = []
    for path in sorted(folder.glob(f"{MARKER_PREFIX}*.json")) if folder.is_dir() else []:
        marker = read_inflight(path)
        if marker is not None:
            found.append(MarkerFile(path=path, marker=marker, slug=path.name[len(MARKER_PREFIX):-len(".json")]))
    return found


_TX_IDS_LOCK = threading.Lock()
_TX_IDS_ISSUED: dict[str, set[str]] = {}
"""Suffixes this process issued per second stamp, in insertion order (only the last few stamps are kept)."""
_TX_IDS_KEEP = 4


def new_tx_id(now: datetime | None = None) -> str:
    """Transaction id ``T`` + UTC ``YYYYMMDDThhmmssZ`` + ``-`` + 4 hex digits (the run-id shape). A suffix is redrawn
    until it is new for its second in this process, so two transactions never share an id in the audit."""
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
