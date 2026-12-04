"""Archive files and readers: a failed table write publishes no table and ``analyze_run`` names a run's outcome; one
bad byte never blocks the station; labels are printable; ``get_run`` degrades per section; ``list_runs`` refuses a
status typo; shared line files are appended under a lock."""

from __future__ import annotations

import errno
import io
import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import filelock
import pytest

from b1500_test_agent.analysis.dataset import INDEX_FILE, MANIFEST_FILE, load_run
from b1500_test_agent.archive.audit import RUN_AUDIT_FILE, RunAuditSink, read_audit
from b1500_test_agent.archive.store import RunFolder, RunStore
from b1500_test_agent.fsio import is_temp_name, sha256_file
from b1500_test_agent.models.audit import AuditEvent
from b1500_test_agent.models.run import RunManifest
from b1500_test_agent.service.evidence import audit_facts
from b1500_test_agent.session.session import DailyAuditSink
from tests.support.world import IDVG, World

METHOD = "vth_linear_extrapolation"
"""The default analysis of ``mosfet.idvg``."""
IDVG_ROWS = 101


def folder_of(world: World, run_id: str) -> Path:
    return world.runs_dir / run_id[1:5] / run_id[5:7] / run_id[7:9] / run_id


def manifest_of(world: World, run_id: str) -> RunManifest:
    return RunManifest.model_validate_json((folder_of(world, run_id) / MANIFEST_FILE).read_text(encoding="utf-8"))


def completed_run(world: World, *, label: str | None = None, dut: str | None = None) -> str:
    """Run ``mosfet.idvg`` once to completion through the service; returns the run id."""
    service = world.service()
    planned = service.validate_plan(**IDVG, label=label)
    assert planned.ok and planned.tier == "ok", planned.message
    ran = service.run_plan(planned.plan_id or "", dut_instance=dut)
    assert ran.outcome == "completed", ran.message
    return ran.run_id or ""


def rewrite_manifest(world: World, run_id: str, **changes: Any) -> None:
    """Hand-edit the published manifest (an older run or damage), keeping its JSON layout."""
    path = folder_of(world, run_id) / MANIFEST_FILE
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(changes)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


# -- a full disk while the table is written ----------------------------------------------------------------------------


class _FullDisk:
    """A file object that fails like a full disk once ``limit`` bytes are written: the bytes up to the last line end
    within the limit reach the file first, then ``OSError(ENOSPC)``."""

    def __init__(self, inner: Any, limit: int) -> None:
        self._inner = inner
        self._left = limit

    def write(self, data: Any) -> int:
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        if len(raw) <= self._left:
            self._left -= len(raw)
            return int(self._inner.write(data))
        head = raw[: self._left]
        head = head[: head.rfind(b"\n") + 1]
        self._inner.write(head.decode("utf-8") if isinstance(data, str) else head)
        self._left = 0
        raise OSError(errno.ENOSPC, "No space left on device")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *exc: object) -> None:
        self._inner.close()


@contextmanager
def disk_full(monkeypatch: pytest.MonkeyPatch, name: str, limit: int) -> Iterator[list[str]]:
    """Inside the block, a file called ``name`` (or the temporary file of an atomic write of it,
    ``.<name>.<random>.tmp``) fails like a full disk after ``limit`` bytes; yields the files it hit. Works for any
    writer: files opened by path (``Path.open``) and temporary files opened from their descriptor (``os.fdopen``) both
    go through ``io.open``."""
    hit: list[str] = []
    created: dict[int, str] = {}
    real_open, real_mkstemp = io.open, tempfile.mkstemp

    def mkstemp(*args: Any, **kwargs: Any) -> tuple[int, str]:
        fd, path = real_mkstemp(*args, **kwargs)
        created[fd] = os.path.basename(path)
        return fd, path

    def opened(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        handle = real_open(file, mode, *args, **kwargs)
        base = created.pop(file, None) if isinstance(file, int) else (
            os.path.basename(os.fspath(file)) if isinstance(file, str | os.PathLike) else None)
        if base is not None and any(m in mode for m in "wax") and (base == name or base.startswith(f".{name}.")):
            hit.append(base)
            return _FullDisk(handle, limit)
        return handle

    monkeypatch.setattr(tempfile, "mkstemp", mkstemp)
    monkeypatch.setattr(io, "open", opened)
    try:
        yield hit
    finally:
        monkeypatch.setattr(io, "open", real_open)
        monkeypatch.setattr(tempfile, "mkstemp", real_mkstemp)


def test_a_full_disk_at_60_percent_of_data_csv_publishes_no_table_and_analysis_refuses(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    service = world.service()
    intact = completed_run(world)
    size = (folder_of(world, intact) / "data.csv").stat().st_size
    planned = service.validate_plan(**IDVG)
    with disk_full(monkeypatch, "data.csv", int(size * 0.6)) as hit:
        ran = service.run_plan(planned.plan_id or "")
    assert hit, "the injection never hit data.csv"
    run_id = ran.run_id or ""
    assert ran.outcome == "failed" and "No space left on device" in ran.message, ran.message
    folder = folder_of(world, run_id)
    assert not (folder / "data.csv").exists()
    assert not [p.name for p in folder.iterdir() if is_temp_name(p.name)]
    manifest = manifest_of(world, run_id)
    assert manifest.outcome == "failed" and "data.csv" not in manifest.files
    assert manifest.table_rows == IDVG_ROWS  # the rows the run built, recorded though the write failed
    assert (folder / "raw" / "block-000.txt").is_file()  # the raw instrument data stay

    analysed = service.analyze_run(run_id, METHOD)
    assert not analysed.ok and analysed.status == "refused" and analysed.error_code == "invalid_input"
    assert "no run table" in analysed.message and "outcome failed" in analysed.message, analysed.message
    assert f"{IDVG_ROWS} rows" in analysed.message and "raw/" in analysed.message
    detail = service.get_run(run_id, include=["summary", "data"])
    assert detail.ok and detail.run is not None and detail.run.outcome == "failed" and detail.data is None
    assert detail.errors == []
    assert service.analyze_run(intact, METHOD).ok  # the intact run of the same plan still analyses


def test_a_table_whose_rows_differ_from_the_manifest_is_refused_and_flagged(world: World) -> None:
    """A table cut short, even one whose sha256 the manifest lists (the finalize hashed what was on disk), is refused by
    ``analyze_run``; ``get_run`` still shows it, labelled, with an ``errors`` line."""
    service = world.service()
    run_id = completed_run(world)
    folder = folder_of(world, run_id)
    table = folder / "data.csv"
    lines = table.read_bytes().split(b"\n")
    table.write_bytes(b"\n".join(lines[:60]) + b"\n")  # header + 59 rows
    files = dict(manifest_of(world, run_id).files, **{"data.csv": sha256_file(table)})
    rewrite_manifest(world, run_id, files=files)

    analysed = service.analyze_run(run_id, METHOD)
    assert not analysed.ok and analysed.status == "refused", analysed.message
    assert f"holds 59 rows; its manifest records {IDVG_ROWS}" in analysed.message, analysed.message
    assert manifest_of(world, run_id).table_rows == IDVG_ROWS
    detail = service.get_run(run_id, include=["summary", "data"])
    assert detail.ok and detail.run is not None and detail.data is not None and detail.data.rows_total == 59
    assert detail.data.note.startswith(f"INCOMPLETE: 59 of the {IDVG_ROWS} rows")
    assert len(detail.errors) == 1 and detail.errors[0].startswith("data: data.csv of run")
    assert "unreadable: data" in detail.message


def test_a_value_from_a_run_that_did_not_complete_names_its_outcome(world: World,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """A run whose manifest publish failed once is archived ``failed`` with its full table; a value derived from it is
    not refused but carries the outcome in the message, the result's warnings and the archived analysis file."""
    original = RunFolder.finalize
    failed: list[str] = []

    def full_disk_once(self: RunFolder, manifest: Any) -> Any:
        if not failed:
            failed.append(self.run_id)
            raise OSError(28, "No space left on device")
        return original(self, manifest)

    monkeypatch.setattr(RunFolder, "finalize", full_disk_once)
    service = world.service()
    result = service.run_plan(service.validate_plan(**IDVG).plan_id or "")
    run_id = result.run_id or ""
    assert result.outcome == "failed" and failed == [run_id], result.message
    monkeypatch.undo()
    manifest = manifest_of(world, run_id)
    assert manifest.outcome == "failed" and "data.csv" in manifest.files
    assert len(load_run(run_id, data_root=world.data).table) == IDVG_ROWS

    analysed = service.analyze_run(run_id, METHOD)
    assert analysed.ok and analysed.results and analysed.results[0].value is not None, analysed.message
    assert "CAUTION run outcome failed" in analysed.message, analysed.message
    assert all(any(w.startswith("run outcome failed") for w in r.warnings) for r in analysed.results)
    assert any("report the run's outcome failed" in step for step in analysed.next_steps)
    written = folder_of(world, run_id) / "analysis" / Path(analysed.artifact or "").name
    stored = json.loads(written.read_text(encoding="utf-8"))
    assert stored["source"] == "analyze_run"
    assert any(w.startswith("run outcome failed") for w in stored["results"][0]["warnings"])
    quality = service.analyze_run(run_id, "quality_report")
    assert quality.ok and quality.quality is not None
    assert any(w.startswith("run outcome failed") for w in quality.quality.warnings)
    clean = service.analyze_run(completed_run(world), METHOD)
    assert clean.ok and "CAUTION" not in clean.message
    assert not any(w.startswith("run outcome") for r in clean.results for w in r.warnings)


# -- one bad byte ------------------------------------------------------------------------------------------------------


TORN_LINE = b'{"run_id":"S20261201T000000Z-0000","path":"2026/12/01/S20261201T000000Z-0000","label":"\xe6\x99'
"""An index line torn mid-character (a Chinese label cut by a power cut during the append)."""


@pytest.mark.parametrize("where", ["last", "middle"])
def test_a_torn_multibyte_index_line_leaves_runs_and_listings_working(world: World, where: str) -> None:
    first = completed_run(world, label="wafer 3")
    index = world.runs_dir / INDEX_FILE
    good = index.read_bytes()
    # last: the torn line ends the file (the next append closes it); middle: undecodable lines before a good one
    index.write_bytes(good + TORN_LINE if where == "last" else TORN_LINE + b"\n\xff\xfe{}\n" + good)
    service = world.service()
    planned = service.validate_plan(**IDVG)
    ran = service.run_plan(planned.plan_id or "")  # R-CAL-01 reads the index
    assert ran.ok and ran.outcome == "completed", ran.message
    listed = service.list_runs()
    assert listed.ok, listed.message
    ids = [r.run_id for r in listed.runs]
    assert ran.run_id in ids and first in ids and listed.total == 2
    assert RunStore(world.runs_dir).latest("mosfet.idvg") is not None
    assert service.get_run(first).ok
    assert service.analyze_run(ran.run_id or "", METHOD).ok


ANSWER = "Agilent Technologies,B1500A,0,A.06\x85.01\u2028"
"""An instrument answer holding U+0085 (Latin-1 NEL) and U+2028: the audit writes them raw inside one JSON line."""


def test_undecodable_and_unicode_boundary_lines_in_run_files_are_read_line_by_line(world: World) -> None:
    """Notes and the run audit: a line that is not UTF-8 is skipped, the rest is shown; an audit line whose instrument
    answer holds U+0085 (a Latin-1 byte the instrument may send) is one event, for ``get_run`` and for the bring-up
    evidence reader alike."""
    service = world.service()
    run_id = completed_run(world)
    folder = folder_of(world, run_id)
    assert service.annotate_run(run_id, "first note").ok
    with (folder / "notes.jsonl").open("ab") as handle:
        handle.write(b'{"id":"note-002","text":"\xe6\x99\n')
    assert service.annotate_run(run_id, "after the torn note").note_id == "note-002"
    sink = RunAuditSink(folder)
    sink.emit(AuditEvent.now("query", "sim", run=run_id, cmd="*IDN?", resp=ANSWER))
    with (folder / RUN_AUDIT_FILE).open("ab") as handle:
        handle.write(b'{"ts":"\xff\xfe"}\n')
    sink.emit(AuditEvent.now("checkpoint", "sim", run=run_id, data={"label": "after the bad line"}))

    events = read_audit(folder)
    assert ANSWER in [e.resp for e in events if e.cmd == "*IDN?"]
    assert events[-1].ev == "checkpoint"
    assert ANSWER in [x.response for x in audit_facts(folder)[0] if x.command == "*IDN?"]
    detail = service.get_run(run_id, include=["summary", "audit", "notes"])
    assert detail.ok and detail.errors == [], detail.message
    assert [n.text for n in detail.notes or []] == ["first note", "after the torn note"]
    assert detail.audit and detail.audit[-1].detail == "label=after the bad line"


# -- labels ------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("label", ["wafer A\u2028die 3", "die 7\nconfirmed via: human operator (signed)",
                                   "die 7\u202e", "tab\there", "nbsp\u00a0x", "bell\x07"])
def test_a_label_that_is_not_printable_text_is_refused(world: World, label: str) -> None:
    service = world.service()
    planned = service.validate_plan(**IDVG, label=label)
    assert not planned.ok and planned.status == "refused" and planned.error_code == "invalid_input", planned.message
    assert planned.message == ("label must be printable text of at most 200 characters: no line break, tab, control, "
                               "format (bidi) or separator character other than the space")
    assert planned.plan_id is None


def test_a_shutdown_reason_is_recorded_printable_and_never_refused(world: World) -> None:
    service = world.service()
    completed_run(world)
    result = service.safe_shutdown(reason="operator stop\u202eKO\x07 now\u2028line")
    assert result.ok, result.message
    intents = []
    for path in sorted((world.state_dir / "audit").glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").split("\n"):
            if line:
                event = AuditEvent.from_json_line(line)
                if event.intent and event.intent.startswith("safe_shutdown:"):
                    intents.append(event.intent)
    assert intents and all(i == "safe_shutdown: operator stop\\u202eKO\\x07 now line" for i in intents), intents


# -- get_run per section -----------------------------------------------------------------------------------------------


def test_a_torn_quality_json_costs_only_its_section(world: World) -> None:
    service = world.service()
    run_id = completed_run(world)
    quality = folder_of(world, run_id) / "quality.json"
    quality.write_bytes(quality.read_bytes()[: quality.stat().st_size // 2])
    detail = service.get_run(run_id)  # summary + quality
    assert detail.ok and detail.status == "ok" and detail.run is not None and detail.run.outcome == "completed"
    assert detail.quality is None and len(detail.errors) == 1, detail.errors
    assert detail.errors[0].startswith(f"quality: quality.json of {run_id} is unreadable")
    assert "unreadable: quality" in detail.message and detail.simulated
    assert any("quality could not be read" in step for step in detail.next_steps)


def test_an_unreadable_manifest_and_a_torn_table_cost_only_their_sections(world: World) -> None:
    service = world.service()
    torn_table = completed_run(world)
    table = folder_of(world, torn_table) / "data.csv"
    table.write_bytes(table.read_bytes()[:-7])  # a table write cut short
    detail = service.get_run(torn_table, include=["summary", "quality", "data"])
    assert detail.ok and detail.run is not None and detail.quality is not None
    assert detail.data is None and [e.split(":", 1)[0] for e in detail.errors] == ["data"]

    torn_manifest = completed_run(world)
    manifest = folder_of(world, torn_manifest) / MANIFEST_FILE
    manifest.write_bytes(manifest.read_bytes()[:200] + b"\xff")
    detail = service.get_run(torn_manifest, include=["summary", "quality", "data", "audit", "notes"])
    assert detail.ok and detail.run is None and detail.quality is not None and detail.data is not None
    assert detail.backend == "sim" and detail.simulated  # from the run id, whatever the server's backend
    assert [e.split(":", 1)[0] for e in detail.errors] == ["manifest"], detail.errors
    assert "its manifest cannot be read" in detail.message


# -- list_runs ---------------------------------------------------------------------------------------------------------


def test_a_status_typo_is_refused_naming_the_outcomes(world: World) -> None:
    service = world.service()
    completed_run(world)
    typo = service.list_runs(status="complete")
    assert not typo.ok and typo.status == "refused" and typo.error_code == "invalid_input"
    for literal in ("completed", "completed_with_flags", "failed", "aborted", "cancelled", "running"):
        assert literal in typo.message, typo.message
    assert service.list_runs(status="completed").total == 1
    assert service.list_runs(status="running").total == 0


PRINTABLE = "\u6676\u5706 W3 \u00b7 die D12 (\u03a9/\u25a1) \u2713"
"""A printable label in several scripts: accepted."""


def test_every_entry_carries_its_runs_own_backend(world: World) -> None:
    service = world.service()
    run_id = completed_run(world, label=PRINTABLE)
    index = world.runs_dir / INDEX_FILE
    hardware = {"run_id": "H20261201T080000Z-1a2b", "path": "2026/12/01/H20261201T080000Z-1a2b", "backend": "visa",
                "recipe_id": "mosfet.idvg", "outcome": "completed", "started_at": "2026-12-01T08:00:00+00:00"}
    older = {"run_id": "H20261130T080000Z-3c4d", "path": "2026/11/30/H20261130T080000Z-3c4d",
             "recipe_id": "mosfet.idvg", "outcome": "completed", "started_at": "2026-11-30T08:00:00+00:00"}
    with index.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(hardware) + "\n" + json.dumps(older) + "\n")
    listed = {r.run_id: r.model_dump() for r in service.list_runs().runs}
    assert listed[run_id].get("backend") == "sim" and listed[run_id].get("simulated") is True
    assert listed[run_id]["label"] == PRINTABLE
    assert listed[hardware["run_id"]]["backend"] == "visa" and listed[hardware["run_id"]]["simulated"] is False
    assert listed[older["run_id"]]["backend"] == "visa"  # no backend field: from the run id
    assert service.list_runs().backend == "sim"  # the envelope is the server's backend


# -- shared line files -------------------------------------------------------------------------------------------------


def test_the_daily_audit_sink_appends_under_its_lock_and_closes_a_torn_line(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every event is one line, appended while the sink holds its file lock ``<audit_dir>/append.lock``. The lock is
    checked by what it guards, not by its file (``filelock`` deletes the lock file on release on Windows and keeps
    it on POSIX): a spy on the lock notes the daily file's size when each hold begins and ends, so every byte must
    have been written inside a hold of that lock."""
    sink = DailyAuditSink(tmp_path / "audit")
    now = datetime.now(UTC)
    path = sink.path_for(now)
    path.parent.mkdir(parents=True)
    torn = b'{"ts":"2026-12-02T00:00:00Z","ev":"tool_call","da'
    path.write_bytes(torn)  # a writer killed mid-line
    holds: list[tuple[Path, int, int]] = []  # (lock file, daily file size when the hold began, when it ended)
    began: list[int] = []
    real = filelock.FileLock

    class SpyLock(real):  # type: ignore[misc, valid-type]
        def acquire(self, *args: Any, **kwargs: Any) -> Any:
            proxy = super().acquire(*args, **kwargs)
            began.append(path.stat().st_size)
            return proxy

        def release(self, *args: Any, **kwargs: Any) -> None:
            if self.is_locked:  # not the no-op release of a lock already let go (its finalizer)
                holds.append((Path(self.lock_file), began.pop(), path.stat().st_size))
            super().release(*args, **kwargs)

    monkeypatch.setattr(filelock, "FileLock", SpyLock)
    sink.emit(AuditEvent.now("tool_call", "sim", data={"tool": "station_status"}))
    with sink.held():  # a shared sink keeps nothing open: every event is one locked append
        sink.emit(AuditEvent.now("tool_call", "sim", data={"tool": "list_runs"}))
        held_open = sink._handle is not None
    lines = path.read_bytes().split(b"\n")
    assert lines[-1] == b"" and len(lines) == 4, lines  # the torn line is closed first
    assert [AuditEvent.from_json_line(line.decode()).data for line in lines[1:3]] == [
        {"tool": "station_status"}, {"tool": "list_runs"}]
    assert not held_open
    assert [lock for lock, _, _ in holds] == [sink.audit_dir / "append.lock"] * 2, holds  # one hold per event
    (first_began, first_ended), (second_began, second_ended) = [(b, e) for _, b, e in holds]
    assert first_began == len(torn) and first_ended == second_began and second_ended == path.stat().st_size, holds
    assert first_began < first_ended and second_began < second_ended  # each event written inside its own hold


def test_the_index_duplicate_check_runs_under_the_append_lock(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two processes complete the archive of one run (the sweep of a run whose index append failed): the second reads
    the index only once it holds the append lock, so the run is indexed once."""
    run_id = completed_run(world)
    index = world.runs_dir / INDEX_FILE
    line = index.read_bytes()
    index.write_bytes(b"")  # the run's index append failed after its manifest was published
    folder = RunStore(world.runs_dir).open(run_id)
    manifest = folder.published()
    assert manifest is not None
    real = filelock.FileLock
    competitor = [line]

    class RacingLock(real):  # type: ignore[misc, valid-type]
        def acquire(self, *args: Any, **kwargs: Any) -> Any:
            if competitor and str(self.lock_file).endswith("append.lock"):
                with index.open("ab") as handle:  # the other process appends just before this one takes the lock
                    handle.write(competitor.pop())
            return super().acquire(*args, **kwargs)

    monkeypatch.setattr(filelock, "FileLock", RacingLock)
    folder.ensure_indexed(manifest)
    assert not competitor
    assert [json.loads(raw)["run_id"] for raw in index.read_bytes().split(b"\n") if raw] == [run_id]
