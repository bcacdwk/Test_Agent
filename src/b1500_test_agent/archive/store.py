"""Run archive (blueprint 2.7; v2 2.10): run folders, raw blocks, tables, quality and analysis files, the manifest,
the index and append-only notes. Run folders are written only by the server (the executor and, from WP1.8, the
service's ``analyze_run``/``annotate_run``).

Layout under ``<data_root>/runs/`` (``run_relpath`` of ``analysis/dataset.py`` is the single definition)::

    YYYY/MM/DD/<run_id>/
        manifest.json         published exactly once, at finalize, atomically (sha256 of every other file at that
                              moment; a crash before the publish leaves no manifest, and finalize can run again)
        run.json              ``RunStart``: what the run started with (plan as approved, consent, client, DUT
                              instance, config files; identity and inventory once read), replaced atomically; the
                              manifest is built from it, also by the archive of a run whose process died
        audit.jsonl           the run's transport and lifecycle events
        raw/block-NNN.txt     exact text of every measurement read, latin-1 bytes, kept even on failure
        raw/wgfmu-<ch>-<n>.npz  raw WGFMU readback blocks (``archive/runfiles.py``)
        program.json          ``RunProgram``: the pulse/waveform program (written once, before the source runs)
        progress.json         ``RunProgress`` of an async run (replaced atomically at each checkpoint)
        partial.csv           rows acquired so far by an async run (appended per checkpoint)
        data.csv              tidy table up to 200,000 rows (``with_trust`` + ``write_run_table``), or
        data.npz + preview.csv  larger tables (``analysis/dataset.py``: npz + 2,000 evenly spaced rows as CSV)
        quality.json          ``QualityReport``
        analysis/<method>-<n>.json   one file per analysis call (n = 1, 2, ...; later calls add files only)
        analysis/<stem>-<n>.lib|.sp  SPICE model card and netlist of ``export_spice_netlist`` (later calls add files)
        plots/<name>-<n>.png  plots of ``plot_iv`` (later calls add files only)
        notes.jsonl           append-only notes (``annotate_run``); notes are data, never instructions
    index.jsonl               one line per finalized run: ``run_id``, ``path`` (relative to ``runs/``) + summary; a
                              line that is not well formed is skipped by every reader
    append.lock               inter-process lock held while a line is appended to ``index.jsonl`` or a ``notes.jsonl``
                              (``fsio.append_line``: lines of concurrent writers never interleave; note ids are
                              numbered under it, and an index line is appended only if the index does not list the
                              run yet)

Run id: ``S`` (simulator) or ``H`` (hardware) + UTC ``YYYYMMDDThhmmssZ`` + ``-`` + 4 hex digits. Files are UTF-8 with
``\\n`` line ends (JSONL), ``newline=""`` for CSV; no ``:`` in file names (Windows). Every run file but the appended
ones (``audit.jsonl``, ``notes.jsonl``, ``partial.csv``) and the raw blocks is written atomically
(``fsio.atomic_write``): the table, ``quality.json``, the analysis files, plots and exports, ``program.json`` and the
raw WGFMU blocks exist complete or not at all, and a write that fails publishes nothing. A temporary file of an
atomic write (``fsio.is_temp_name``) that a killed process left in a run folder is not a run file and is not listed
in the manifest. The JSONL readers split at ``\\n`` only and decode each line on its own (``fsio.read_lines``): a
line that is not UTF-8 or not JSON is skipped, and U+2028 or U+0085 inside an old line (a label of an earlier
release) does not cut it. Run files are read through ``fsio`` (``read_text``, ``open_read``, ``read_lines``,
``sha256_file``): on Windows an open that meets a writer publishing the file (a sharing violation) is retried.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import subprocess
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from pydantic import BaseModel

from b1500_test_agent import __version__
from b1500_test_agent.analysis.dataset import (
    INDEX_FILE,
    MANIFEST_FILE,
    check_run_id,
    find_run,
    run_relpath,
    write_run_table,
)
from b1500_test_agent.analysis.plots import PlotSet
from b1500_test_agent.analysis.spice import SpiceExport
from b1500_test_agent.archive.audit import RunAuditSink
from b1500_test_agent.archive.runfiles import (
    RAW_DIR,
    START_FILE,
    WgfmuQuantity,
    append_partial,
    read_run_start,
    write_program,
    write_progress,
    write_run_start,
    write_wgfmu_raw,
)
from b1500_test_agent.errors import InvalidInputError
from b1500_test_agent.fsio import (
    append_line,
    atomic_write,
    atomic_write_json,
    is_temp_name,
    read_lines,
    read_text,
    remove_file,
    sha256_file,
)
from b1500_test_agent.models.analysis import ExtractionResult, QualityReport, TrustPolicy
from b1500_test_agent.models.common import Backend
from b1500_test_agent.models.plan import RunProgress
from b1500_test_agent.models.run import RunManifest, RunProgram, RunStart

QUALITY_FILE = "quality.json"
ANALYSIS_DIR = "analysis"
PLOTS_DIR = "plots"
NOTES_FILE = "notes.jsonl"
APPEND_LOCK = "append.lock"
_NOTE_ID = re.compile(r"note-(\d+)")
_ID_ATTEMPTS = 20
_GIT_TIMEOUT_S = 5.0


def new_run_id(backend: Backend, now: datetime | None = None) -> str:
    """``S|H`` + UTC ``YYYYMMDDThhmmssZ`` + ``-`` + 4 random hex digits."""
    stamp = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{'S' if backend == 'sim' else 'H'}{stamp}-{secrets.token_hex(2)}"


def run_backend(run_id: str) -> Backend:
    """The backend a run id names: ``sim`` for ``S…``, ``visa`` for ``H…`` (``InvalidInputError`` for no run id)."""
    return "sim" if check_run_id(run_id).startswith("S") else "visa"


def software_version() -> str:
    """Package version plus ``git describe --always --dirty --tags`` of the checkout the code runs from; robust when
    git is missing or the package is not inside a checkout (then the reason is stated instead)."""
    try:
        result = subprocess.run(
            ["git", "describe", "--always", "--dirty", "--tags"],
            cwd=Path(__file__).resolve().parent, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=_GIT_TIMEOUT_S, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return f"{__version__} (git unavailable)"
    described = result.stdout.strip()
    if result.returncode != 0 or not described:
        return f"{__version__} (not a git checkout)"
    return f"{__version__}+{described}"


_PROCESS_VERSION: list[str] = []


def process_software_version() -> str:
    """``software_version()`` of the code this process runs, read once per process (the run manifests): the modules a
    process imported do not change when the checkout does, and starting ``git`` once per run cost every run a process
    start (tens of milliseconds on Windows) on its wall time."""
    if not _PROCESS_VERSION:
        _PROCESS_VERSION.append(software_version())
    return _PROCESS_VERSION[0]


def _json_text(data: Any) -> str:
    if isinstance(data, BaseModel):
        data = data.model_dump(mode="json")
    return json.dumps(data, ensure_ascii=False, indent=1) + "\n"


def _write_new(path: Path, text: str) -> None:
    """Create ``path`` (UTF-8, ``\\n``) atomically; refuses to overwrite (``FileExistsError``: run files are never
    rewritten)."""
    atomic_write(path, text.encode("utf-8"), exclusive=True)


def _json_line(record: Mapping[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False, separators=(",", ":"))


def _next_note_id(path: Path) -> str:
    """``note-NNN`` after the highest note id in ``path`` (``note-001`` for none); unreadable lines are skipped.
    Called under the append lock, so two writers never take the same id."""
    highest = 0
    try:
        lines = read_lines(path)
    except FileNotFoundError:
        lines = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        match = _NOTE_ID.fullmatch(str(record.get("id"))) if isinstance(record, dict) else None
        if match is not None:
            highest = max(highest, int(match[1]))
    return f"note-{highest + 1:03d}"


class RunFolder:
    """One run folder; implements the session's ``RunHandle`` (``run_id``, ``audit``, ``save_raw``)."""

    def __init__(self, runs_dir: Path, run_id: str) -> None:
        self.run_id = check_run_id(run_id)
        self.runs_dir = Path(runs_dir)
        self.relpath = run_relpath(run_id)
        self.path = self.runs_dir.joinpath(*self.relpath.parts)
        self.audit = RunAuditSink(self.path)
        self.raw_files: list[str] = []
        self._raw_dir: str | None = None
        """``raw/`` as a string once made (one ``mkdir`` per run; blocks are joined as strings, not ``Path``s)."""
        self._raw_digests: dict[str, tuple[int, str]] = {}
        """Run-relative path → (size, sha256) of each raw block as written (``files`` reuses it, see there)."""

    # -- RunHandle --------------------------------------------------------------------------------------------------

    def save_raw(self, raw: str) -> str:
        """Store one raw measurement response as ``raw/block-NNN.txt`` (exact text; latin-1 bytes, other
        characters backslash-escaped) and return that run-relative path."""
        name = f"block-{len(self.raw_files):03d}.txt"
        rel = f"{RAW_DIR}/{name}"
        if self._raw_dir is None:  # made once per run, not once per block
            directory = self.path / RAW_DIR
            directory.mkdir(parents=True, exist_ok=True)
            self._raw_dir = os.fspath(directory)
        target = os.path.join(self._raw_dir, name)
        data = raw.encode("latin-1", errors="backslashreplace")
        # created exclusively (never overwrites), written with one unbuffered call: a long stepped plan writes a
        # block per segment, and the buffered file object cost more than the write on Windows (WP6.5)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o666)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
        finally:
            os.close(fd)
        self._raw_digests[rel] = (len(data), hashlib.sha256(data).hexdigest())
        self.raw_files.append(rel)
        return rel

    def save_wgfmu_raw(self, channel: int, time_s: np.ndarray, value: np.ndarray, *, offset: int = 0,
                       quantity: WgfmuQuantity | None = None) -> str:
        """Store one raw WGFMU readback block as the next ``raw/wgfmu-<ch>-<n>.npz`` (``archive/runfiles.py``) and
        return that run-relative path."""
        rel = write_wgfmu_raw(self.path, channel, time_s, value, offset=offset, quantity=quantity)
        self.raw_files.append(rel)
        return rel

    # -- files ------------------------------------------------------------------------------------------------------

    def write_table(self, table: pd.DataFrame) -> Path:
        """The run table (validated against the contract of ``analysis/dataset.py``): ``data.csv`` up to 200,000
        rows, else ``data.npz`` + ``preview.csv``; returns the data file's path. Never overwrites."""
        return write_run_table(table, self.path)

    def write_program(self, program: RunProgram) -> Path:
        """``program.json`` (written once)."""
        return write_program(self.path, program)

    def write_progress(self, progress: RunProgress) -> Path:
        """Replace ``progress.json`` atomically (async runs, at every checkpoint and once more before finalize)."""
        return write_progress(self.path, progress)

    def append_partial(self, rows: pd.DataFrame, policy: TrustPolicy | None = None, *, resume: bool = False) -> int:
        """Append rows to ``partial.csv`` (``trust`` computed under ``policy`` when missing); returns the number of
        rows appended. ``resume``: a retry of an append that failed (rows the file already holds are skipped)."""
        return append_partial(self.path, rows, policy, resume=resume)

    def write_start(self, start: RunStart) -> Path:
        """Replace ``run.json`` atomically with the run's start record."""
        return write_run_start(self.path, start)

    def start(self) -> RunStart | None:
        """The run's start record, ``None`` without one (``RunFormatError`` when it is unreadable)."""
        return read_run_start(self.path)

    def write_json(self, rel: str, data: Any) -> Path:
        """A new JSON file at run-relative ``rel`` (never overwrites)."""
        target = self.path.joinpath(*rel.split("/"))
        _write_new(target, _json_text(data))
        return target

    def write_quality(self, report: QualityReport) -> Path:
        return self.write_json(QUALITY_FILE, report)

    def add_analysis(self, method: str, payload: Mapping[str, Any]) -> str:
        """Write ``analysis/<method>-<n>.json`` with the next free ``n`` (1, 2, ...); returns the run-relative path."""
        directory = self.path / ANALYSIS_DIR
        directory.mkdir(parents=True, exist_ok=True)
        n = len(list(directory.glob(f"{method}-*.json"))) + 1
        for _ in range(_ID_ATTEMPTS):
            rel = f"{ANALYSIS_DIR}/{method}-{n}.json"
            try:
                _write_new(self.path / ANALYSIS_DIR / f"{method}-{n}.json", _json_text(dict(payload)))
                return rel
            except FileExistsError:
                n += 1
        raise FileExistsError(f"no free analysis file name for {method} in {directory.as_posix()}")

    def add_plot(self, name: str, png: bytes) -> str:
        """Write ``plots/<name>-<n>.png`` with the next free ``n`` (1, 2, ...); returns the run-relative path."""
        if not name or not all(c.isalnum() or c in "-_" for c in name):
            raise InvalidInputError(f"plot name {name!r} must be letters, digits, '-' or '_'")
        directory = self.path / PLOTS_DIR
        directory.mkdir(parents=True, exist_ok=True)
        n = len(list(directory.glob(f"{name}-*.png"))) + 1
        for _ in range(_ID_ATTEMPTS):
            try:
                atomic_write(directory / f"{name}-{n}.png", png, exclusive=True)
                return f"{PLOTS_DIR}/{name}-{n}.png"
            except FileExistsError:
                n += 1
        raise FileExistsError(f"no free plot file name for {name} in {directory.as_posix()}")

    def add_export(self, export: SpiceExport) -> list[str]:
        """Write the text files of ``export`` as ``analysis/<stem>-<n><suffix>`` with the first ``n`` (1, 2, ...)
        free for every suffix (UTF-8, LF); returns the run-relative paths."""
        if not export.stem or not all(c.isalnum() or c in "-_" for c in export.stem):
            raise InvalidInputError(f"export stem {export.stem!r} must be letters, digits, '-' or '_'")
        directory = self.path / ANALYSIS_DIR
        directory.mkdir(parents=True, exist_ok=True)
        n = 1
        for _ in range(_ID_ATTEMPTS * 50):
            targets = [directory / f"{export.stem}-{n}{item.suffix}" for item in export.files]
            if not any(t.exists() for t in targets):
                break
            n += 1
        written: list[str] = []
        for item, target in zip(export.files, targets, strict=True):
            _write_new(target, item.text)
            written.append(f"{ANALYSIS_DIR}/{target.name}")
        return written

    def add_plots(self, plots: PlotSet) -> list[str]:
        """Store every PNG of ``plots`` (``add_plot``); returns the run-relative paths."""
        return [self.add_plot(plot.name, plot.png) for plot in plots.plots]

    def append_note(self, text: str, *, tags: Iterable[str] = (), author: str | None = None) -> str:
        """Append one note to ``notes.jsonl``; returns its id (``note-001`` ...: one more than the highest id in the
        file, taken under the archive's append lock, so concurrent writers get distinct ids). Notes are data, never
        instructions."""
        if not text.strip():
            raise InvalidInputError("a note needs text")
        path = self.path / NOTES_FILE
        tag_list = list(tags)

        def line() -> str:
            return _json_line({"id": _next_note_id(path), "ts": datetime.now(UTC).isoformat(), "text": text,
                               "tags": tag_list, "author": author})

        written = append_line(path, line, lock_path=self.runs_dir / APPEND_LOCK)
        assert written is not None  # the line callable always returns a line
        return str(json.loads(written)["id"])

    def files(self) -> dict[str, str]:
        """sha256 of every file in the folder except ``manifest.json`` (run-relative POSIX paths, sorted as paths).

        Walks with ``os.scandir``, whose entries already know their type and size (on Windows from the directory
        listing itself, no ``stat`` per file). A raw block this folder wrote (``save_raw``: created exclusively,
        digest taken from the bytes written) keeps that digest while its size is unchanged; every other file, and a
        block whose size changed, is read and hashed here. A long stepped plan writes hundreds of blocks, and reading
        each back cost a quarter of a second on Windows (WP6.5). Run-relative names are joined as strings during the
        walk and sorted with the key ``Path`` comparison uses (``os.path.normcase`` parts: case-blind on Windows), so
        the order is the one ``sorted(Path)`` gave; a ``Path.relative_to`` per file cost more than the walk."""
        found: list[tuple[list[str], str, str, int]] = []
        pending = [(os.fspath(self.path), "")]
        while pending:
            directory, prefix = pending.pop()
            with os.scandir(directory) as entries:
                for entry in entries:
                    rel = prefix + entry.name
                    if entry.is_dir(follow_symlinks=False):
                        pending.append((entry.path, rel + "/"))
                    elif entry.is_file() and entry.name != MANIFEST_FILE and not is_temp_name(entry.name):
                        key = os.path.normcase(rel).split(os.sep)
                        found.append((key, rel, entry.path, entry.stat().st_size))
        out: dict[str, str] = {}
        for _, rel, path, size in sorted(found, key=lambda item: item[0]):
            known = self._raw_digests.get(rel)
            out[rel] = known[1] if known is not None and known[0] == size else sha256_file(Path(path))
        return out

    def is_empty(self) -> bool:
        """True when nothing but the run's start record was written into the folder (no audit line, no raw data)."""
        if not self.path.exists():
            return True
        return all(entry.name == START_FILE or is_temp_name(entry.name) for entry in self.path.iterdir())

    def discard(self) -> None:
        """Remove the folder if nothing but its start record was written into it (a request refused before any
        instrument I/O, or a failure before the transaction)."""
        if self.path.is_dir() and self.is_empty():
            for entry in self.path.iterdir():
                remove_file(entry)
            self.path.rmdir()

    # -- finalize ---------------------------------------------------------------------------------------------------

    def published(self) -> RunManifest | None:
        """The manifest this run has published, ``None`` before its finalize (``ValidationError`` for one that does
        not validate)."""
        try:
            text = read_text(self.path / MANIFEST_FILE)
        except FileNotFoundError:
            return None
        return RunManifest.model_validate_json(text)

    def ensure_indexed(self, manifest: RunManifest) -> None:
        """Append the index line of the published ``manifest`` unless ``index.jsonl`` lists this run already: completes
        a finalize that failed or was interrupted between the manifest publish and the index append. The index is read
        under the append lock, so two processes completing the same run write one line."""
        store = RunStore(self.runs_dir)

        def line() -> str | None:
            if any(entry.get("run_id") == self.run_id for entry in store.index()):
                return None
            return _json_line(index_entry(manifest, self.relpath.as_posix()))

        append_line(self.runs_dir / INDEX_FILE, line, lock_path=self.runs_dir / APPEND_LOCK)

    def finalize(self, manifest: RunManifest) -> RunManifest:
        """Publish ``manifest.json`` once (with the sha256 of every file now in the folder; atomically and only if
        there is none yet) and append the index line. Raises ``FileExistsError`` when the run was already
        finalized; a failure before the publish leaves no manifest, so finalize can be called again, and one after it
        leaves the manifest without its index line (``ensure_indexed`` adds it)."""
        if manifest.run_id != self.run_id:
            raise ValueError(f"manifest of run {manifest.run_id} cannot finalize run {self.run_id}")
        final = manifest.model_copy(update={"files": self.files()})
        final = RunManifest.model_validate(final.model_dump())
        atomic_write_json(self.path / MANIFEST_FILE, final.model_dump(mode="json"), exclusive=True)
        append_line(self.runs_dir / INDEX_FILE, _json_line(index_entry(final, self.relpath.as_posix())),
                    lock_path=self.runs_dir / APPEND_LOCK)
        return final


def index_entry(manifest: RunManifest, path: str) -> dict[str, Any]:
    """The ``index.jsonl`` line of a finalized run (``run_id`` and ``path`` first, as ``load_run`` expects)."""
    return {
        "run_id": manifest.run_id,
        "path": path,
        "recipe_id": manifest.recipe_id,
        "recipe_version": manifest.recipe_version,
        "plan_id": manifest.plan.plan_id,
        "backend": manifest.backend,
        "outcome": manifest.outcome,
        "tier": manifest.tier,
        "quality_verdict": manifest.quality_verdict,
        "dut_instance": manifest.dut_instance,
        "label": manifest.plan.request.label,
        "started_at": manifest.started_at.isoformat(),
        "finished_at": manifest.finished_at.isoformat() if manifest.finished_at else None,
    }


class RunStore:
    """The run archive under ``runs_dir`` (``Paths.runs_dir``)."""

    def __init__(self, runs_dir: Path) -> None:
        self.runs_dir = Path(runs_dir)

    @property
    def data_root(self) -> Path:
        return self.runs_dir.parent

    def create(self, backend: Backend, *, now: datetime | None = None) -> RunFolder:
        """Allocate a new run id and create its (empty) folder; retries on the rare id collision."""
        for _ in range(_ID_ATTEMPTS):
            folder = RunFolder(self.runs_dir, new_run_id(backend, now))
            try:
                folder.path.mkdir(parents=True, exist_ok=False)
            except FileExistsError:
                continue
            return folder
        raise FileExistsError(f"could not allocate a unique run id under {self.runs_dir.as_posix()}")

    def open(self, run_id: str, *, unfinished: bool = False) -> RunFolder:
        """An existing run folder (``RunNotFoundError`` when there is none). Only finalized runs (with a manifest)
        are found unless ``unfinished``: then the folder of a run that is still running (or whose process died
        before finalizing it) is returned too."""
        if unfinished:
            folder = RunFolder(self.runs_dir, run_id)
            if folder.path.is_dir() and not (folder.path / MANIFEST_FILE).is_file():
                return folder
        path = find_run(run_id, data_root=self.data_root)
        folder = RunFolder(self.runs_dir, run_id)
        if path != folder.path:
            folder.path = path
            folder.audit = RunAuditSink(path)
        return folder

    def index(self) -> list[dict[str, Any]]:
        """Every parsable ``index.jsonl`` line, oldest first (split at ``\\n`` only; a line that is not UTF-8 or not a
        JSON object with a ``run_id`` is skipped)."""
        path = self.runs_dir / INDEX_FILE
        try:
            lines = read_lines(path)
        except FileNotFoundError:
            return []
        entries = []
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict) and isinstance(entry.get("run_id"), str):
                entries.append(entry)
        return entries

    def folder_ids(self) -> list[str]:
        """The run id of every run folder (``YYYY/MM/DD/<run_id>``): finalized, running, or left by a process that
        died before finalizing it; a folder whose name is no run id is skipped."""
        ids = []
        for path in self.runs_dir.glob("*/*/*/*") if self.runs_dir.is_dir() else []:
            try:
                if path.is_dir():
                    ids.append(check_run_id(path.name))
            except InvalidInputError:
                continue
        return sorted(ids)

    def latest(self, recipe_id: str, *, outcome: str = "completed", backend: Backend | None = None) \
            -> dict[str, Any] | None:
        """The newest index entry (by ``finished_at``) of ``recipe_id`` with ``outcome`` (and ``backend``). An entry
        whose ``run_id`` is not a run id or whose ``finished_at`` is not an ISO time with a zone is skipped: a
        malformed line never decides, nor fails, what a later run reads."""
        newest: tuple[datetime, dict[str, Any]] | None = None
        for entry in self.index():
            if entry.get("recipe_id") != recipe_id or entry.get("outcome") != outcome or (
                    backend is not None and entry.get("backend") != backend):
                continue
            finished = _aware(entry.get("finished_at"))
            try:
                check_run_id(entry["run_id"])
            except InvalidInputError:
                continue
            if finished is not None and (newest is None or finished > newest[0]):
                newest = (finished, entry)
        return None if newest is None else newest[1]


def _aware(value: object) -> datetime | None:
    """``value`` as a timezone-aware datetime, ``None`` when it is not an ISO time with a zone."""
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return parsed if parsed is not None and parsed.utcoffset() is not None else None


def analysis_payload(method: str, options: Mapping[str, Any],
                     result: list[ExtractionResult] | QualityReport | PlotSet | SpiceExport | None, *, source: str,
                     error: str | None = None, error_code: str | None = None,
                     plots: list[str] | None = None, files: list[str] | None = None) -> dict[str, Any]:
    """The JSON content of one ``analysis/<method>-<n>.json`` file (``plots``: the stored PNGs of a ``PlotSet``;
    ``files``: the stored files of a ``SpiceExport``)."""
    payload: dict[str, Any] = {"method": method, "options": dict(options), "source": source,
                               "created_at": datetime.now(UTC).isoformat()}
    if isinstance(result, QualityReport):
        payload["outcome"] = "ok"
        payload["report"] = result.model_dump(mode="json")
    elif isinstance(result, PlotSet):
        payload["outcome"] = "ok"
        payload["plots"] = list(plots or [])
        payload["x"], payload["y"], payload["scale"] = result.x, list(result.y), result.scale
        payload["warnings"] = list(result.warnings)
    elif isinstance(result, SpiceExport):
        outcomes = {r.outcome for r in result.results}
        payload["outcome"] = "ok" if outcomes <= {"ok"} else ("refused" if "refused" in outcomes else "failed")
        payload["results"] = [r.model_dump(mode="json") for r in result.results]
        payload["files"] = list(files or [])
    elif result is not None:
        outcomes = {r.outcome for r in result}
        payload["outcome"] = "ok" if outcomes <= {"ok"} else ("refused" if "refused" in outcomes else "failed")
        payload["results"] = [r.model_dump(mode="json") for r in result]
    else:
        payload["outcome"] = "error"
        payload["error"] = error or "unknown error"
        payload["error_code"] = error_code
    return payload
