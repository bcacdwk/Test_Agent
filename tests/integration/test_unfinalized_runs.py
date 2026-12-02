"""Unfinalized runs (review-v3 T17, T73, T86; ``catalog/{executor,finishing,running}.py``, ``session/inflight.py``).

A run's archive (table, analyses, manifest, index line) is written after its transaction released the instrument. So a
transaction with a run writes the run's finalize record (``data/state/finalizing-<run id>.json``, with its cleanup
report) before its in-flight marker goes, and the record goes only once the manifest and the index line exist. What
must hold:

- **A hard kill after the cleanup is never a dead end.** A process killed while it writes the table (``os._exit`` in
  ``write_table``, synchronous and asynchronous) leaves the record and no marker: nothing blocks (``validate_plan``
  ``ok``, ``station_status`` ``ok``), ``get_run`` says what will archive it, and the next ``safe_shutdown``,
  ``list_runs`` or run archives it ``aborted`` with its own cleanup report and the rows it kept (``partial.csv`` of an
  asynchronous run, the raw blocks of a synchronous one).
- **The other dead ends of R12-2 are swept too**: a recovery whose archive of the crashed run fails, a crashed run whose
  plan file is gone, a run whose own step 6 could not archive it at all, and an orphan whose index append failed after
  its manifest was published.
- **The correction store is written under the instrument lock** (R8-5: it was written after the release).
- **A failed ``partial.csv`` append leaves no gap**: the rows stay buffered and are written again (R12-7), also when
  the failed append had written part of them, and the run's result names the failures.
- **``get_run`` never promises what nothing keeps**: a folder that no marker, record or live process holds is said to
  be left as it is.

Kills run in ``spawn`` children (as on Windows) that die with ``os._exit``: no cleanup, no finalize.
"""

from __future__ import annotations

import dataclasses
import multiprocessing
import os
import pickle
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

import b1500_test_agent.archive.store as store_module
import b1500_test_agent.catalog.finishing as finishing_module
from b1500_test_agent.analysis.dataset import INDEX_FILE
from b1500_test_agent.analysis.errors import RunFormatError
from b1500_test_agent.archive.runfiles import append_partial, read_partial
from b1500_test_agent.archive.store import RunFolder, RunStore
from b1500_test_agent.models.run import RunManifest
from b1500_test_agent.session import RunControl, RunLock
from b1500_test_agent.session.inflight import (
    FinalizeRecord,
    InflightMarker,
    finalizing_path,
    finalizing_records,
    marker_files,
    marker_path,
    read_finalizing,
    write_finalizing,
    write_inflight,
)
from tests.integration.async_helpers import (
    IDVD_LONG,
    crash_inside_an_async_run,
    manifest_of,
    partial_rows,
    progress_of,
    run_dir,
    sim_state_safe,
    start_record,
    timed_world,
)
from tests.integration.helpers import IDVG, World

SPAWN = multiprocessing.get_context("spawn")
KILLED = 9
IDVD_ROWS = 21 * 40
"""Rows of ``IDVD_LONG`` (21 gate steps of 40 drain points)."""


def index_ids(world: World) -> list[str]:
    """The run ids of every index line (duplicates kept)."""
    return [entry["run_id"] for entry in RunStore(world.runs_dir).index()]


def records(world: World) -> list[str]:
    return [r.run for r in finalizing_records(world.state_dir)]


# -- a kill while the table is written (T17: R8-1, R12-2) --------------------------------------------------------------


def _die_in_write_table(pickled: str, request: dict[str, Any], report: str) -> None:
    """Child (spawn): run ``request`` through an MCP-adapter service and die without any cleanup or finalize as soon as
    step 6 starts writing the run table (a Task Manager kill, a closed console, a power cut)."""
    world = pickle.loads(Path(pickled).read_bytes())

    def die(self: RunFolder, table: Any) -> Any:
        Path(report).write_text(self.run_id, encoding="utf-8")
        os._exit(KILLED)

    RunFolder.write_table = die  # type: ignore[method-assign]
    service = world.service(adapter="mcp")
    started = service.run_plan(service.validate_plan(**request).plan_id or "", dut_instance="W3-D12")
    if started.outcome == "running":
        service.follow_run(started.run_id or "")  # the worker dies in step 6
    Path(report).write_text(f"survived: {started.outcome} {started.message}", encoding="utf-8")
    os._exit(3)


def killed_while_writing_the_table(world: World, request: dict[str, Any]) -> str:
    """Run ``request`` in a child that dies in ``write_table``; returns the run id."""
    pickled, report = world.root / "kill-world.pkl", world.root / "kill-run.txt"
    pickled.write_bytes(pickle.dumps(dataclasses.replace(world, executors=[], services=[])))
    report.unlink(missing_ok=True)
    child = SPAWN.Process(target=_die_in_write_table, args=(str(pickled), request, str(report)))
    child.start()
    child.join(180)
    found = report.read_text(encoding="utf-8") if report.is_file() else None
    assert child.exitcode == KILLED and found is not None and found.startswith("S"), (child.exitcode, found)
    return found


@pytest.mark.parametrize("sweeper", ["safe_shutdown", "list_runs", "next_run"])
@pytest.mark.parametrize("mode", ["sync", "async"])
def test_a_kill_while_the_table_is_written_is_archived_by_the_next_sweeper(world: World, mode: str,
                                                                          sweeper: str) -> None:
    timed_world(world)
    request = IDVG if mode == "sync" else IDVD_LONG
    run_id = killed_while_writing_the_table(world, request)
    assert manifest_of(world, run_id) is None and not marker_files(world.state_dir)  # cleanup verified, marker gone
    assert records(world) == [run_id] and not RunLock(world.state_dir, run_id).is_held()
    assert sim_state_safe(world) == []
    service = world.service(adapter="mcp")
    detail = service.get_run(run_id)
    assert "stopped before writing its archive" in detail.message and "list_runs" in detail.message, detail.message
    assert detail.run is None
    status = service.station_status()  # a finalize record never blocks: its cleanup has ended
    assert status.ok and status.status == "ok" and status.error_code is None, status.message
    assert not status.inflight_marker
    plan = service.validate_plan(**IDVG)
    assert plan.tier == "ok", plan.message

    if sweeper == "safe_shutdown":
        result = service.safe_shutdown("next turn")
        assert result.ok and f"archived {run_id} as aborted" in result.message, result.message
    elif sweeper == "list_runs":
        listed = service.list_runs()
        assert f"archived {run_id}" in listed.message, listed.message
    else:
        after = service.run_plan(plan.plan_id or "")
        assert after.outcome == "completed", after.message

    manifest = manifest_of(world, run_id)
    assert manifest is not None and manifest.outcome == "aborted" and manifest.error_code == "internal"
    assert manifest.cleanup is not None and manifest.cleanup.verified == "sim_state"
    assert any(s.step == "verify" and s.ok for s in manifest.cleanup.steps)  # the run's own verified cleanup
    assert "after the run's own cleanup (sim_state)" in manifest.message, manifest.message
    assert "(pid " in manifest.message and ", mcp)" in manifest.message
    assert manifest.dut_instance == "W3-D12" and manifest.identity is not None and manifest.client.adapter == "mcp"
    assert [r.phase for r in manifest.rules] == ["plan", "pre_execute"]
    assert index_ids(world).count(run_id) == 1 and records(world) == []
    listed = service.list_runs()
    assert (run_id, "aborted") in [(r.run_id, r.outcome) for r in listed.runs]
    folder = run_dir(world, run_id)
    assert not (folder / "data.csv").exists()
    if mode == "async":  # the rows were flushed to partial.csv before the table was written
        assert partial_rows(world, run_id) == IDVD_ROWS
        assert f"the {IDVD_ROWS} row(s) acquired before it ended are in partial.csv" in manifest.message
        progress = progress_of(world, run_id)
        assert progress is not None and progress.state == "failed" and progress.done == progress.total == 21
        shown = service.get_run(run_id, include=["summary", "data"])
        assert shown.data is not None and shown.data.rows_total == IDVD_ROWS and "PARTIAL" in shown.data.note
    else:  # a synchronous run keeps its rows in memory: the raw blocks are what it kept
        assert any(name.startswith("raw/block-") for name in manifest.files)
        assert "raw responses are in raw/" in manifest.message and "synchronous run keeps" in manifest.message
    assert service.run_plan(service.validate_plan(**IDVG).plan_id or "").outcome == "completed"


# -- the other dead ends of R12-2 --------------------------------------------------------------------------------------


def test_a_failed_orphan_finalize_leaves_the_run_to_the_sweep(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    timed_world(world, timing="scaled(0.05)")
    run_id = crash_inside_an_async_run(world)
    original = RunFolder.finalize
    failed: list[str] = []

    def full_disk(self: RunFolder, manifest: RunManifest) -> RunManifest:
        if len(failed) < 2:  # the recovery's archive and the shutdown's own sweep both meet a full disk
            failed.append(self.run_id)
            raise OSError(28, "No space left on device")
        return original(self, manifest)

    monkeypatch.setattr(RunFolder, "finalize", full_disk)
    service = world.service()
    shutdown = service.safe_shutdown("after a crash")
    assert shutdown.ok and shutdown.cleanup is not None and shutdown.cleanup.verified == "sim_state"
    assert failed == [run_id, run_id] and not marker_files(world.state_dir)  # recovered; the archive failed
    assert any(e.ev == "checkpoint" and e.data and e.data.get("label") == "orphan_finalize_failed"
               for e in world.audit_events())
    assert manifest_of(world, run_id) is None and records(world) == [run_id]
    record = read_finalizing(finalizing_path(world.state_dir, run_id))
    assert record is not None and record.recovered and record.cleanup is not None
    detail = service.get_run(run_id)
    assert "list_runs or safe_shutdown archives it" in detail.message, detail.message
    listed = service.list_runs()  # the disk has room again
    assert [(r.run_id, r.outcome) for r in listed.runs] == [(run_id, "aborted")], listed.message
    manifest = manifest_of(world, run_id)
    assert manifest is not None and "inside its transaction" in manifest.message
    assert manifest.cleanup == record.cleanup and records(world) == []


def test_a_crashed_run_whose_plan_file_is_gone_is_archived_from_its_start_record(world: World) -> None:
    timed_world(world, timing="scaled(0.05)")
    run_id = crash_inside_an_async_run(world)
    plans = sorted((world.state_dir / "plans").glob("P-*.json"))
    assert plans
    for path in plans:  # the plan store keeps plans for their TTL only; a 24 h run outlives it
        path.unlink()
    service = world.service()
    assert service.safe_shutdown("after a crash").ok
    manifest = manifest_of(world, run_id)
    assert manifest is not None and manifest.outcome == "aborted"
    assert manifest.plan.plan_id == plans[0].stem and manifest.recipe_id == "mosfet.idvd"
    assert manifest.identity is not None and manifest.inventory is not None
    assert [r.run_id for r in service.list_runs().runs] == [run_id] and records(world) == []


def test_a_run_whose_own_step_6_could_not_archive_it_is_archived_by_the_sweep(world: World,
                                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    """``_failed_summary``'s "archive impossible": step 6 and every retry of the fallback archive fail to publish the
    manifest; the run's finalize record stays (before, the folder was a dead end), and the next sweep archives it."""

    def full_disk(self: RunFolder, manifest: RunManifest) -> RunManifest:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(RunFolder, "finalize", full_disk)
    service = world.service()
    result = service.run_plan(service.validate_plan(**IDVG).plan_id or "")
    run_id = result.run_id or ""
    assert result.outcome == "failed" and "could NOT be archived now" in result.message, result.message
    assert "list_runs, safe_shutdown or the next run archives it" in result.message
    assert manifest_of(world, run_id) is None and records(world) == [run_id]
    assert not RunLock(world.state_dir, run_id).is_held()  # the run's own process let go of it
    monkeypatch.undo()
    listed = service.list_runs()
    assert [(r.run_id, r.outcome) for r in listed.runs] == [(run_id, "aborted")], listed.message
    manifest = manifest_of(world, run_id)
    assert manifest is not None and manifest.cleanup is not None and manifest.cleanup.verified == "sim_state"
    assert (run_dir(world, run_id) / "data.csv").is_file() and "data.csv" in manifest.files
    assert records(world) == []


def test_an_orphan_whose_index_append_failed_gets_its_index_line_from_the_sweep(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    timed_world(world, timing="scaled(0.05)")
    run_id = crash_inside_an_async_run(world)
    original = store_module.append_line

    def index_locked(path: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(path).name == INDEX_FILE:
            raise PermissionError(13, "The process cannot access the file because it is being used by another "
                                      "process")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(store_module, "append_line", index_locked)
    service = world.service()
    assert service.safe_shutdown("after a crash").ok
    assert manifest_of(world, run_id) is not None and run_id not in index_ids(world)  # published, not indexed
    assert records(world) == [run_id]
    monkeypatch.undo()
    listed = service.list_runs()
    assert [r.run_id for r in listed.runs] == [run_id]
    assert index_ids(world) == [run_id] and records(world) == []
    assert service.list_runs().total == 1 and index_ids(world) == [run_id]  # exactly one line


def test_a_sweep_leaves_a_run_whose_own_process_still_archives_it(world: World) -> None:
    """A finalize record whose run's lock is held (its process is writing the archive) is not touched: no second
    archiver; once the lock is free the sweep archives it."""
    service = world.service()
    plan = service.validate_plan(**IDVG)
    folder = RunStore(world.runs_dir).create("sim")
    folder.write_start(start_record(world, plan.plan_id or "", folder.run_id))
    write_finalizing(world.state_dir, FinalizeRecord(run=folder.run_id, plan_id=plan.plan_id, pid=os.getpid(),
                                                     adapter="cli"))
    owner = RunLock(world.state_dir, folder.run_id)
    assert owner.try_acquire()
    try:
        assert service.list_runs().total == 0 and records(world) == [folder.run_id]
        assert "its process is writing its archive now" in service.get_run(folder.run_id).message
    finally:
        owner.release()
    assert not owner.lock_file.exists()
    listed = service.list_runs()
    assert [(r.run_id, r.outcome) for r in listed.runs] == [(folder.run_id, "aborted")]
    manifest = manifest_of(world, folder.run_id)
    assert manifest is not None and manifest.cleanup is None and "no cleanup report" in manifest.message


def test_a_run_whose_start_record_is_unreadable_is_still_archived(world: World) -> None:
    """``run.json`` is written atomically, but a torn or foreign file must not leave the run unarchivable while
    ``get_run`` promises its archive: the stored plan describes it, and the consent text is not claimed."""
    service = world.service()
    plan = service.validate_plan(**IDVG)
    folder = RunStore(world.runs_dir).create("sim")
    (folder.path / "run.json").write_bytes(b"\xff\xfe torn")
    write_finalizing(world.state_dir, FinalizeRecord(run=folder.run_id, plan_id=plan.plan_id, pid=4242,
                                                     adapter="mcp"))
    listed = service.list_runs()
    assert [(r.run_id, r.outcome) for r in listed.runs] == [(folder.run_id, "aborted")], listed.message
    manifest = manifest_of(world, folder.run_id)
    assert manifest is not None and manifest.confirmed_summary is None and manifest.plan.plan_id == plan.plan_id
    assert "run start record is unreadable" in manifest.message and "consent text is not recorded" in manifest.message
    assert records(world) == []


def test_a_marker_whose_run_is_no_run_id_is_recovered_and_removed(world: World) -> None:
    """A marker edited by hand to a run that is no run id names no run folder: the recovery runs, audits it, and the
    marker goes (it must not stay forever and block every plan)."""
    resource = "SIM::nmos_basic"
    write_inflight(marker_path(world.state_dir, resource),
                   InflightMarker(tx="T20261202T000000Z-dead", run="not-a-run", intent="crashed transaction",
                                  resource=resource, backend="sim", pid=999_999, host="lab-pc", adapter="mcp"))
    service = world.service()
    assert service.validate_plan(**IDVG).tier == "blocked"  # R-FAULT-01 until the recovery
    shutdown = service.safe_shutdown("after a hand edit")
    assert shutdown.ok and shutdown.cleanup is not None and shutdown.cleanup.verified == "sim_state"
    assert not marker_files(world.state_dir) and records(world) == []
    assert any(e.data and e.data.get("label") == "finalize_record_skipped" for e in world.audit_events())
    assert service.run_plan(service.validate_plan(**IDVG).plan_id or "").outcome == "completed"


def test_an_unreadable_finalize_record_still_names_its_run(world: World) -> None:
    service = world.service()
    plan = service.validate_plan(**IDVG)
    folder = RunStore(world.runs_dir).create("sim")
    folder.write_start(start_record(world, plan.plan_id or "", folder.run_id))
    finalizing_path(world.state_dir, folder.run_id).write_bytes(b"\xff\xfe torn")
    (world.state_dir / "finalizing-not-a-run.json").write_text("{}", encoding="utf-8")
    [record] = finalizing_records(world.state_dir)
    assert record.run == folder.run_id and record.cleanup is None and "unreadable" in record.note
    assert service.safe_shutdown("sweep").ok
    manifest = manifest_of(world, folder.run_id)
    assert manifest is not None and manifest.outcome == "aborted" and "unreadable finalize record" in manifest.message


# -- the correction store under the instrument lock (T73: R8-5) --------------------------------------------------------


def test_the_correction_store_is_written_under_the_instrument_lock(world: World,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    world.use_scenario("capacitor_100p")
    service = world.service()
    session = service.executor.session(service.config.get())
    held: list[bool] = []
    original = finishing_module.record_run

    def probe(*args: Any, **kwargs: Any) -> Any:
        held.append(session.lock.is_held())
        return original(*args, **kwargs)

    monkeypatch.setattr(finishing_module, "record_run", probe)
    plan = service.validate_plan(recipe_id="cmu.phase_compensation", pin_map="capacitor-cmu")
    assert plan.tier == "needs_confirmation" and plan.summary is not None, plan.message
    result = service.run_confirmed_plan(plan.plan_id or "", summary=plan.summary)
    assert result.ok and result.outcome == "completed", result.message
    assert held == [True]
    assert "corrections" in result.artifacts  # the record went to the store
    events = [e for e in world.audit_events() if e.run == result.run_id]
    names = [(e.ev, (e.data or {}).get("label")) for e in events]
    assert names.index(("checkpoint", "corrections_after_run")) < names.index(("lock_released", None))


# -- partial.csv append failures leave no gap (T86: R12-7) -------------------------------------------------------------


def every_checkpoint_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Runs record their progress and rows at every checkpoint (no write throttle), as a real run whose segments take
    seconds does; an instant simulated run would otherwise write its rows in one append."""
    original = RunControl.__init__

    def init(self: RunControl, *args: Any, **kwargs: Any) -> None:
        kwargs["progress_interval_s"] = 0.0
        original(self, *args, **kwargs)

    monkeypatch.setattr(RunControl, "__init__", init)


def _steps(world: World, run_id: str) -> list[int]:
    table = read_partial(run_dir(world, run_id))
    assert table is not None
    return [int(s) for s in table["step"]]


@pytest.mark.parametrize("torn", [False, True])
def test_a_failed_partial_append_is_written_again_without_a_gap(world: World, monkeypatch: pytest.MonkeyPatch,
                                                                torn: bool) -> None:
    """The second append of an asynchronous run fails (``torn``: after it wrote its first half): its rows stay and the
    next flush writes them, so ``partial.csv`` holds every row once and in order; the result names the failure."""
    timed_world(world)
    every_checkpoint_writes(monkeypatch)
    original = RunFolder.append_partial
    calls: list[int] = []

    def flaky(self: RunFolder, rows: pd.DataFrame, policy: Any = None, *, resume: bool = False) -> int:
        calls.append(len(rows))
        if len(calls) == 2:
            if torn:
                original(self, rows.iloc[: len(rows) // 2], policy)
            raise PermissionError(13, "The process cannot access the file because it is being used by another "
                                      "process")
        return original(self, rows, policy, resume=resume)

    monkeypatch.setattr(RunFolder, "append_partial", flaky)
    service = world.service(adapter="mcp")
    started = service.run_plan(service.validate_plan(**IDVD_LONG).plan_id or "")
    final = service.follow_run(started.run_id or "")
    run_id = started.run_id or ""
    assert final is not None and len(calls) >= 3
    steps = _steps(world, run_id)
    assert steps == sorted(set(steps)) and len(steps) == IDVD_ROWS  # no gap, no duplicate
    assert final.outcome == "completed_with_flags", final.message
    assert "1 progress.json/partial.csv write failure(s)" in final.message
    assert "the rows of 1 failed partial.csv append(s) were kept and written again" in final.message


def test_rows_no_attempt_could_write_are_named_in_the_result(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    timed_world(world)

    def locked(self: RunFolder, rows: pd.DataFrame, policy: Any = None, *, resume: bool = False) -> int:
        raise PermissionError(13, "partial.csv is open in Excel")

    monkeypatch.setattr(RunFolder, "append_partial", locked)
    monkeypatch.setattr("b1500_test_agent.session.runner.FLUSH_PAUSE_S", 0.0)
    service = world.service(adapter="mcp")
    started = service.run_plan(service.validate_plan(**IDVD_LONG).plan_id or "")
    final = service.follow_run(started.run_id or "")
    assert final is not None and final.outcome == "completed_with_flags", final.message
    assert f"{IDVD_ROWS} row(s) are not in partial.csv" in final.message
    assert (run_dir(world, started.run_id or "") / "data.csv").is_file()  # the run table is complete


def test_a_resumed_append_skips_only_the_rows_the_file_holds(tmp_path: Path) -> None:
    rows = pd.DataFrame({"step": range(6), "t_s": [0.1 * i for i in range(6)], "phase": "read",
                         "drain_I": [1e-6 * i for i in range(6)], "drain_I_status": "N"})
    assert append_partial(tmp_path, rows.iloc[:2]) == 2
    with (tmp_path / "partial.csv").open("a", encoding="utf-8", newline="") as handle:
        handle.write("2,0.2,read,2e-06,N,ok\n3,0.3,re")  # an append that failed after one row and a half
    assert append_partial(tmp_path, rows.iloc[2:], resume=True) == 3
    table = read_partial(tmp_path)
    assert table is not None and table["step"].tolist() == [0, 1, 2, 3, 4, 5]
    with pytest.raises(RunFormatError, match="continue after 5"):  # without resume a repeated step is an error
        append_partial(tmp_path, rows.iloc[5:])


# -- get_run never promises what nothing keeps -------------------------------------------------------------------------


def test_get_run_of_a_folder_nothing_holds_promises_no_archive(world: World) -> None:
    """A folder with its start record and no marker, record or live process (its process died while it waited for the
    instrument lock): nothing will archive it, and ``get_run`` says so instead of promising a recovery."""
    service = world.service()
    plan = service.validate_plan(**IDVG)
    folder = RunStore(world.runs_dir).create("sim")
    folder.write_start(start_record(world, plan.plan_id or "", folder.run_id))
    detail = service.get_run(folder.run_id)
    assert detail.ok and detail.run is None
    assert "nothing will archive it" in detail.message and "recorded no measurement" in detail.message
    assert "recovery" not in detail.message and not any("safe_shutdown" in s for s in detail.next_steps)
    owner = RunLock(world.state_dir, folder.run_id)
    assert owner.try_acquire()
    try:
        assert "is starting" in service.get_run(folder.run_id).message
    finally:
        owner.release()


def test_get_run_of_an_interrupted_transaction_names_the_recovery(world: World) -> None:
    timed_world(world, timing="scaled(0.05)")
    run_id = crash_inside_an_async_run(world)
    service = world.service()
    detail = service.get_run(run_id)
    assert "interrupted inside its transaction" in detail.message and "outputs may still be on" in detail.message
    assert detail.next_steps[0].startswith("call safe_shutdown")
    assert service.safe_shutdown("after a crash").ok
    assert service.get_run(run_id).run is not None


def test_a_busy_refusal_leaves_no_folder_and_no_start_record(world: World) -> None:
    service = world.service()
    plan = service.validate_plan(**IDVG)
    session = service.executor.session(service.config.get())
    other = world.service()
    with session.lock.acquire(session._holder(plan.plan_id), timeout_s=1.0):  # another process holds the instrument
        other.executor.lock_timeout_s = 0.2
        refused = other.run_plan(plan.plan_id or "")
    assert refused.outcome == "refused" and refused.status == "busy" and refused.run_id is None
    assert not list(world.runs_dir.glob("*/*/*/*")) and records(world) == []
    run_locks = world.state_dir / "locks" / "runs"
    assert not run_locks.exists() or not any(run_locks.iterdir())
