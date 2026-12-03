"""Readers of the files that another thread or process publishes, replaces or removes atomically retry a Windows
sharing violation (``fsio``'s readers; the platform branch is injected). On Windows an open of such a file fails with
``PermissionError`` while a writer is replacing it: a poll of ``progress.json`` once died that way while the run
published its next record. Every reader of such a file is covered: the run files (start record, progress, program,
manifest, quality, run tables, raw WGFMU blocks), the state files (in-flight marker, finalize record, fault latch,
auto-calibration restore, abort request, lock holder, plan store, MFCMU correction store, simulator state and
mainframe), the configuration files, the bring-up ledger and the evidence of a finished run.

While the violation lasts part of ``fsio.RETRY_BUDGET_S`` the reader returns the file. Past the budget, and at once on
POSIX, it treats the file as any file it cannot read: a run-file reader raises ``RunFormatError``, an unreadable
in-flight marker, fault latch or abort request still counts (fail safe), the configuration is invalid."""

from __future__ import annotations

import contextlib
import errno
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from b1500_test_agent import fsio
from b1500_test_agent.analysis.dataset import DATA_FILE, MANIFEST_FILE, load_manifest, read_table, write_npz_table
from b1500_test_agent.analysis.errors import RunFormatError
from b1500_test_agent.archive.corrections import CorrectionStore, CorrectionStoreError
from b1500_test_agent.archive.runfiles import (
    PROGRAM_FILE,
    PROGRESS_FILE,
    START_FILE,
    read_program,
    read_progress,
    read_wgfmu_raw,
)
from b1500_test_agent.archive.store import QUALITY_FILE, RunFolder, RunStore
from b1500_test_agent.bringup.ledger import append_entry, read_ledger
from b1500_test_agent.catalog.planner import PlanStore, UnknownPlanError, plan_hash_of, plan_id_for
from b1500_test_agent.config import ConfigLoader
from b1500_test_agent.models.analysis import QualityReport
from b1500_test_agent.models.plan import RunProgress
from b1500_test_agent.models.run import (
    AutoCalibrationRestore,
    ClientInfo,
    LockHolder,
    ProgramEntry,
    RunProgram,
    RunStart,
)
from b1500_test_agent.paths import Paths
from b1500_test_agent.service.evidence import run_facts
from b1500_test_agent.service.runs import read_quality
from b1500_test_agent.session.abort import CORRUPT_ID, AbortFile
from b1500_test_agent.session.fault import FaultLatch, read_restore, restore_path
from b1500_test_agent.session.inflight import (
    FinalizeRecord,
    InflightMarker,
    marker_path,
    read_finalizing,
    read_inflight,
    write_finalizing,
    write_inflight,
)
from b1500_test_agent.session.lock import InstrumentLock
from b1500_test_agent.transport.audit import MemoryAuditSink
from b1500_test_agent.transport.sim.state import (
    SimMainframe,
    SimPersistentState,
    load_mainframe_file,
    load_state_file,
    save_mainframe_file,
    save_state_file,
    sim_mainframe_file,
    sim_state_file,
)
from tests.support.analysis_data import RUN_ID, T0, idvg_table, plan_record, write_run
from tests.support.clock import FakeClock
from tests.support.cmu_correction import corr
from tests.support.ledger import sample_entry

RESOURCE = "SIM::nmos_basic"
FAILURES = 3
"""Opens refused before the file opens, in the retry test (pauses 10 + 20 + 40 ms)."""
SHORT_BUDGET_S = 0.05
"""The retry budget of the give-up test (the real one is ``fsio.RETRY_BUDGET_S``)."""
QUALITY = QualityReport(counts={"N": 3}, fractions={"ok": 1.0}, verdict="ok")


@dataclass(frozen=True)
class Case:
    """A reader of one file that a concurrent writer publishes, replaces or removes atomically."""

    target: Path
    """The file whose opens are refused."""
    read: Callable[[], Any]
    readable: Callable[[Any], bool]
    """True for what the reader returns when it read the file."""
    unreadable: Callable[[Callable[[], Any]], None]
    """Asserts what the reader does with a file it cannot open (past the retry budget; on POSIX at once)."""


def raising(error: type[BaseException], match: str | None = None) -> Callable[[Callable[[], Any]], None]:
    def check(read: Callable[[], Any]) -> None:
        with pytest.raises(error, match=match):
            read()

    return check


def returning(predicate: Callable[[Any], bool]) -> Callable[[Callable[[], Any]], None]:
    def check(read: Callable[[], Any]) -> None:
        result = read()
        assert predicate(result), result

    return check


def refuse_opens(monkeypatch: pytest.MonkeyPatch, target: Path, failures: int | None) -> list[str]:
    """Refuse opening ``target`` with ``PermissionError`` as Windows does while another thread or process replaces,
    publishes or removes the file: the first ``failures`` opens (every open with ``None``); other files open as
    usual. Returns the list the target's opens are recorded in."""
    real = Path.open
    calls: list[str] = []

    def open_(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == target:
            calls.append(self.name)
            if failures is None or len(calls) <= failures:
                raise PermissionError(errno.EACCES, "The process cannot access the file (sharing violation)", str(self))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_)
    return calls


# -- the readers -----------------------------------------------------------------------------------------------------


def new_folder(tmp: Path) -> RunFolder:
    return RunStore(tmp / "runs").create("sim")


def finished_run(tmp: Path) -> Path:
    """A finished run ``RUN_ID`` under ``<tmp>/runs`` (``data.csv`` and its manifest)."""
    return write_run(tmp, idvg_table([0.0, 1.0, 2.0], [1e-9, 1e-6, 2e-6]))


def run_start(tmp: Path, request: pytest.FixtureRequest) -> Case:
    folder = new_folder(tmp)
    start = RunStart(run_id=folder.run_id, plan=plan_record(), recipe_status="sim_validated", backend="sim",
                     client=ClientInfo(adapter="mcp"), config_files=[], software_version="test", started_at=T0)
    folder.write_start(start)
    return Case(folder.path / START_FILE, folder.start, lambda got: got == start,
                raising(RunFormatError, "unreadable"))


def progress(tmp: Path, request: pytest.FixtureRequest) -> Case:
    folder = new_folder(tmp)
    record = RunProgress(state="running", done=3, total=10, phase="stress", elapsed_s=4.5, eta_s=10.5, updated_at=T0)
    folder.write_progress(record)
    return Case(folder.path / PROGRESS_FILE, lambda: read_progress(folder.path), lambda got: got == record,
                raising(RunFormatError, "unreadable"))


def program(tmp: Path, request: pytest.FixtureRequest) -> Case:
    folder = new_folder(tmp)
    record = RunProgram(kind="pulse_read", programs={"program": ProgramEntry(
        source="spgu", channels=[101], spec={"base_v": 0.0, "peak_v": 4.0, "width_s": 1e-6})})
    folder.write_program(record)
    return Case(folder.path / PROGRAM_FILE, lambda: read_program(folder.path), lambda got: got == record,
                raising(RunFormatError, "unreadable"))


def manifest_loaded(tmp: Path, request: pytest.FixtureRequest) -> Case:
    run_dir = finished_run(tmp)
    return Case(run_dir / MANIFEST_FILE, lambda: load_manifest(run_dir), lambda got: got.run_id == RUN_ID,
                raising(RunFormatError, "Cannot read"))


def manifest_published(tmp: Path, request: pytest.FixtureRequest) -> Case:
    """``RunFolder.published`` (the in-flight recovery and a finalize that lost a race): only a missing manifest is
    ``None``; any other ``OSError`` reaches the caller."""
    run_dir = finished_run(tmp)
    folder = RunStore(tmp / "runs").open(RUN_ID)
    return Case(run_dir / MANIFEST_FILE, folder.published, lambda got: got is not None and got.run_id == RUN_ID,
                raising(PermissionError))


def quality(tmp: Path, request: pytest.FixtureRequest) -> Case:
    folder = new_folder(tmp)
    folder.write_quality(QUALITY)
    return Case(folder.path / QUALITY_FILE, lambda: read_quality(folder.path), lambda got: got == QUALITY,
                raising(RunFormatError, "unreadable"))


def csv_table(tmp: Path, request: pytest.FixtureRequest) -> Case:
    path = finished_run(tmp) / DATA_FILE
    return Case(path, lambda: read_table(path), lambda got: len(got) == 3, raising(RunFormatError, "Cannot read"))


def npz_table(tmp: Path, request: pytest.FixtureRequest) -> Case:
    path = write_npz_table(idvg_table([0.0, 1.0, 2.0], [1e-9, 1e-6, 2e-6]), tmp / "data.npz")
    return Case(path, lambda: read_table(path), lambda got: len(got) == 3, raising(RunFormatError, "Cannot read"))


def wgfmu_raw(tmp: Path, request: pytest.FixtureRequest) -> Case:
    folder = new_folder(tmp)
    path = folder.path / folder.save_wgfmu_raw(201, np.array([0.0, 1e-6]), np.array([0.1, 0.2]), quantity="V")
    return Case(path, lambda: read_wgfmu_raw(path), lambda got: got.channel == 201 and len(got) == 2,
                raising(RunFormatError, "Cannot read"))


def inflight_marker(tmp: Path, request: pytest.FixtureRequest) -> Case:
    path = marker_path(tmp / "state", RESOURCE)
    marker = InflightMarker(tx="tx-1", run=RUN_ID, intent="run", resource=RESOURCE, pid=4242)
    write_inflight(path, marker)
    return Case(path, lambda: read_inflight(path), lambda got: got == marker,
                returning(lambda got: got.intent.startswith("unreadable inflight marker")))


def finalize_record(tmp: Path, request: pytest.FixtureRequest) -> Case:
    record = FinalizeRecord(run=RUN_ID, resource=RESOURCE)
    path = write_finalizing(tmp / "state", record)
    return Case(path, lambda: read_finalizing(path), lambda got: got == record,
                returning(lambda got: got.run == RUN_ID and got.note.startswith("unreadable finalize record")))


def fault_latch(tmp: Path, request: pytest.FixtureRequest) -> Case:
    reason = "cleanup could not verify the safe state"
    FaultLatch(tmp / "state", audit=MemoryAuditSink(), backend="sim").set(reason, None)
    latch = FaultLatch(tmp / "state", audit=MemoryAuditSink(), backend="sim")  # another process: nothing held
    return Case(latch.path, latch.get, lambda got: got is not None and got.reason == reason,
                returning(lambda got: got is not None and got.reason.startswith("fault.json unreadable")))


def autocal_restore(tmp: Path, request: pytest.FixtureRequest) -> Case:
    path = restore_path(tmp / "state", RESOURCE)
    fsio.atomic_write_json(path, AutoCalibrationRestore(resource=RESOURCE, before="on").model_dump(mode="json"))
    return Case(path, lambda: read_restore(path, RESOURCE), lambda got: got is not None and got.before == "on",
                returning(lambda got: got is not None and got.before == "unknown"))


def abort_request(tmp: Path, request: pytest.FixtureRequest) -> Case:
    abort = AbortFile(tmp / "state", RESOURCE)
    sent = abort.request("operator stop", adapter="cli")
    return Case(abort.path, abort.read, lambda got: got is not None and got.id == sent.id,
                returning(lambda got: got is not None and got.id == CORRUPT_ID and "unreadable" in got.reason))


def lock_holder(tmp: Path, request: pytest.FixtureRequest) -> Case:
    lock = InstrumentLock(tmp / "state", RESOURCE)
    holder = LockHolder(pid=os.getpid(), host="lab-pc", adapter="mcp", plan_id="P-ABCDEFGH23", since=T0)
    held = contextlib.ExitStack()
    held.enter_context(lock.acquire(holder))
    request.addfinalizer(held.close)
    return Case(lock.sidecar, lock.holder, lambda got: got == holder, returning(lambda got: got is None))


def plan_store(tmp: Path, request: pytest.FixtureRequest) -> Case:
    plan = plan_record()
    digest = plan_hash_of(plan)
    plan = plan.model_copy(update={"plan_hash": digest, "plan_id": plan_id_for(digest)})
    store = PlanStore(tmp / "state")
    return Case(store.save(plan), lambda: store.load(plan.plan_id), lambda got: got == plan,
                raising(UnknownPlanError, "cannot be read"))


def correction_store(tmp: Path, request: pytest.FixtureRequest) -> Case:
    store = CorrectionStore(tmp / "state")
    record = corr("phase")
    store.add("cmu1", record)
    return Case(store.path("cmu1"), lambda: store.records("cmu1"), lambda got: got == [record],
                raising(CorrectionStoreError, "unreadable"))


def sim_state(tmp: Path, request: pytest.FixtureRequest) -> Case:
    path = sim_state_file(tmp / "state", "nmos_basic")
    save_state_file(path, SimPersistentState(scenario="nmos_basic"))
    return Case(path, lambda: load_state_file(path), lambda got: got is not None and got.scenario == "nmos_basic",
                raising(PermissionError))


def sim_mainframe(tmp: Path, request: pytest.FixtureRequest) -> Case:
    path = sim_mainframe_file(tmp / "state")
    save_mainframe_file(path, SimMainframe())
    return Case(path, lambda: load_mainframe_file(path), lambda got: got is not None, raising(PermissionError))


def configuration(tmp: Path, request: pytest.FixtureRequest) -> Case:
    """A configuration file ``config adopt`` may be publishing while a server loads the configuration."""
    repo = request.getfixturevalue("repo")
    paths = Paths.from_env({}, repo_root=repo)
    return Case(repo / "config" / "settings.example.yaml", lambda: ConfigLoader(paths).check(),
                lambda got: got.ok,
                returning(lambda got: not got.ok and got.error_code == "invalid_config"
                          and "Cannot read config" in got.problems[0].message))


def ledger(tmp: Path, request: pytest.FixtureRequest) -> Case:
    path = tmp / "state" / "bringup" / "ledger-sim.jsonl"
    append_entry(path, sample_entry)
    return Case(path, lambda: read_ledger(path), lambda got: [e.step for e in got.entries] == ["D1"]
                and not got.problems, raising(PermissionError))


def run_evidence(tmp: Path, request: pytest.FixtureRequest) -> Case:
    """``run_facts`` (``b1500 bringup check``) reads the quality report of a finished run that ``analyze_run`` may be
    adding files to; a report it cannot read is left out."""
    run_dir = finished_run(tmp)
    RunStore(tmp / "runs").open(RUN_ID).write_quality(QUALITY)
    bundle = SimpleNamespace(paths=SimpleNamespace(runs_dir=tmp / "runs", display=lambda p: Path(p).as_posix()))
    return Case(run_dir / QUALITY_FILE, lambda: run_facts(bundle, RUN_ID),  # type: ignore[arg-type]
                lambda got: got.quality == QUALITY, returning(lambda got: got.quality is None))


CASES: dict[str, Callable[[Path, pytest.FixtureRequest], Case]] = {
    "run_start": run_start, "progress": progress, "program": program, "manifest_loaded": manifest_loaded,
    "manifest_published": manifest_published, "quality": quality, "csv_table": csv_table, "npz_table": npz_table,
    "wgfmu_raw": wgfmu_raw, "inflight_marker": inflight_marker, "finalize_record": finalize_record,
    "fault_latch": fault_latch, "autocal_restore": autocal_restore, "abort_request": abort_request,
    "lock_holder": lock_holder, "plan_store": plan_store, "correction_store": correction_store,
    "sim_state": sim_state, "sim_mainframe": sim_mainframe, "configuration": configuration, "ledger": ledger,
    "run_evidence": run_evidence,
}


# -- the tests -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(CASES))
def test_windows_reader_retries_a_sharing_violation(name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                    request: pytest.FixtureRequest) -> None:
    """The file refuses ``FAILURES`` opens (a writer is publishing it), then opens: the reader returns its content,
    where it used to raise, or take the file for an unreadable one (a latched fault, a stop request, a crashed run)."""
    case = CASES[name](tmp_path, request)
    monkeypatch.setattr(fsio, "_WINDOWS", True)
    calls = refuse_opens(monkeypatch, case.target, FAILURES)
    result = case.read()
    assert case.readable(result), result
    assert len(calls) == FAILURES + 1


@pytest.mark.parametrize("name", sorted(CASES))
def test_windows_reader_past_the_budget_treats_the_file_as_unreadable(name: str, tmp_path: Path,
                                                                      monkeypatch: pytest.MonkeyPatch,
                                                                      request: pytest.FixtureRequest) -> None:
    case = CASES[name](tmp_path, request)
    monkeypatch.setattr(fsio, "_WINDOWS", True)
    monkeypatch.setattr(fsio, "RETRY_BUDGET_S", SHORT_BUDGET_S)
    clock = FakeClock()  # virtual time: the retry count no longer depends on how fast the machine is (CI 47058218007)
    monkeypatch.setattr(fsio, "time", clock)
    calls = refuse_opens(monkeypatch, case.target, None)
    case.unreadable(case.read)
    assert len(calls) > 2  # retried before it gave up
    assert sum(clock.sleeps) == pytest.approx(SHORT_BUDGET_S)  # ... for exactly the budget


@pytest.mark.parametrize("name", sorted(CASES))
def test_posix_reader_does_not_retry(name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                     request: pytest.FixtureRequest) -> None:
    case = CASES[name](tmp_path, request)
    monkeypatch.setattr(fsio, "_WINDOWS", False)
    calls = refuse_opens(monkeypatch, case.target, None)
    case.unreadable(case.read)
    assert len(calls) == 1
