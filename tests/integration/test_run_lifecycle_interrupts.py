"""Run lifecycle under interrupts and failures (blueprint v2 2.6, 8.1; ``catalog/executor.py``,
``catalog/finishing.py``, ``catalog/running.py``, ``adapters/cli/core.py``).

What must hold however a run is interrupted:

- **Every started run is archived.** An exception or interrupt anywhere in step 6 (table, default analyses, final
  progress, audit, manifest publish, index append; a second Ctrl-C included) still leaves a manifest and exactly one
  index line, and ``progress.json`` of an asynchronous run never stays ``running``. A synchronous run re-raises the
  interrupt only after its folder is finalized. The MFCMU correction store is written at the end of the transaction,
  under the instrument lock: an exception there is a note of the run (its table still follows), an interrupt there
  aborts it as one during the cleanup does (the raw blocks kept), and the run is archived either way.
- **Ctrl-C while ``b1500 run`` waits for an asynchronous run to start** (lock, recovery, snapshot, ``*LRN? 31``, rules:
  seconds on hardware) asks the run to stop at once: it ends ``cancelled`` before anything is sourced, and the CLI
  follows it to that end instead of leaving the non-daemon worker to run the whole plan unattended.
- **A malformed index line fails no later run**, and a failure before the transaction leaves no empty run folder.
- **Ctrl-C again in the CLI**: when the first Ctrl-C could not write its abort request (or a second Ctrl-C lands
  inside that write), the next one writes it instead of only saying "please wait"; a request no run took is
  withdrawn when the run ends.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import b1500_test_agent.archive.store as store_module
import b1500_test_agent.catalog.executor as executor_module
import b1500_test_agent.catalog.finishing as finishing_module
from b1500_test_agent.adapters.cli import app
from b1500_test_agent.adapters.cli import core as cli
from b1500_test_agent.analysis.dataset import INDEX_FILE
from b1500_test_agent.archive.audit import RunAuditSink
from b1500_test_agent.archive.store import RunFolder
from b1500_test_agent.catalog.executor import Executor
from b1500_test_agent.models.audit import AuditEvent
from b1500_test_agent.models.run import RunSummary
from b1500_test_agent.session import AbortFile, RunControl, RunJob
from tests.integration.async_helpers import (
    IDVD_LONG,
    SCENARIO,
    assert_async_invariant,
    idvd_long,
    manifest_of,
    progress_of,
    run_dir,
    run_events,
    timed_world,
    wait_for,
)
from tests.integration.helpers import IDVG, World, abort_files

runner = CliRunner()


# -- helpers -----------------------------------------------------------------------------------------------------------


def fail_once(monkeypatch: pytest.MonkeyPatch, owner: Any, name: str, exc: BaseException,
              when: Callable[..., bool] = lambda *a, **k: True) -> list[bool]:
    """Make ``owner.name`` raise ``exc`` the first time it is called with arguments ``when`` accepts; returns the list
    of calls (True for the one that raised)."""
    original = getattr(owner, name)
    calls: list[bool] = []

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        hit = when(*args, **kwargs) and not any(calls)
        calls.append(hit)
        if hit:
            raise exc
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, wrapper)
    return calls


def index_lines(world: World) -> list[dict[str, Any]]:
    """The well-formed lines of ``index.jsonl`` (a test may plant malformed ones)."""
    path = world.runs_dir / INDEX_FILE
    found = []
    for line in path.read_text(encoding="utf-8").splitlines() if path.is_file() else []:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            found.append(entry)
    return found


def run_folders(world: World) -> list[Path]:
    return sorted(p for p in world.runs_dir.glob("*/*/*/*") if p.is_dir()) if world.runs_dir.exists() else []


def assert_archived(world: World, run_id: str) -> None:
    """The run has a manifest, exactly one index line, no in-flight marker or abort request and a safe instrument."""
    assert manifest_of(world, run_id) is not None, "the run was not finalized"
    assert [line["run_id"] for line in index_lines(world)].count(run_id) == 1, index_lines(world)
    assert_async_invariant(world, run_id, SCENARIO)


# -- step 6: every started run is archived (r4, r7) --------------------------------------------------------------------


def _index_append(path: Any, *args: Any, **kwargs: Any) -> bool:
    return Path(path).name == INDEX_FILE


def _run_status(self: Any, event: AuditEvent) -> bool:
    return event.ev == "run_status"


STEP6: dict[str, tuple[Any, str, Callable[..., bool]]] = {
    "analysis": (finishing_module, "run_method", lambda *a, **k: True),
    "progress": (RunControl, "finish", lambda *a, **k: True),
    "audit": (RunAuditSink, "emit", _run_status),
    "manifest": (RunFolder, "finalize", lambda *a, **k: True),
    "index": (store_module, "append_line", _index_append),
}
"""Where step 6 fails: the default analysis, the final progress record, the ``run_status`` audit line, the manifest
publish and the index append (after the manifest is published). The MFCMU correction store (``record_run``) left step 6
for the end of the transaction: ``test_a_failing_correction_store_at_the_end_of_the_transaction``."""
FAILURES = {"interrupt": KeyboardInterrupt("Ctrl-C while the run is finalized"),
            "oserror": PermissionError(13, "The process cannot access the file because it is being used by another "
                                           "process")}


@pytest.mark.parametrize("failure", list(FAILURES))
@pytest.mark.parametrize("point", list(STEP6))
def test_r4_a_synchronous_run_interrupted_or_failing_in_step_6_is_still_archived(
        world: World, monkeypatch: pytest.MonkeyPatch, point: str, failure: str) -> None:
    timed_world(world)
    service = world.service()
    plan = service.validate_plan(**IDVG)
    assert plan.resolved is not None and plan.resolved.mode == "sync"
    owner, name, when = STEP6[point]
    calls = fail_once(monkeypatch, owner, name, FAILURES[failure], when)
    result: RunSummary | None = None
    if failure == "interrupt":
        with pytest.raises(KeyboardInterrupt):  # re-raised, but only after the folder is finalized
            service.run_plan(plan.plan_id or "")
    else:
        result = service.run_plan(plan.plan_id or "")
    assert any(calls), f"the failure at {point} was never injected"
    monkeypatch.undo()
    folders = run_folders(world)
    assert len(folders) == 1
    run_id = folders[0].name
    assert_archived(world, run_id)
    manifest = manifest_of(world, run_id)
    assert manifest is not None and manifest.cleanup is not None and manifest.cleanup.verified == "sim_state"
    if failure == "interrupt" and point != "index":  # the manifest was not published yet: the run is aborted
        assert manifest.outcome == "aborted" and "KeyboardInterrupt" in manifest.message, manifest.message
    folder = run_dir(world, run_id)
    assert (folder / "data.csv").is_file() or (folder / "partial.csv").is_file()  # the rows acquired are kept
    if result is not None:
        assert result.run_id == run_id and result.outcome == manifest.outcome
    listed = service.list_runs()
    assert [(r.run_id, r.outcome) for r in listed.runs] == [(run_id, manifest.outcome)]
    detail = service.get_run(run_id)
    assert detail.ok and detail.run is not None and detail.run.outcome == manifest.outcome
    after = service.run_plan(service.validate_plan(**IDVG).plan_id or "")
    assert after.outcome == "completed", after.message


@pytest.mark.parametrize("failure", list(FAILURES))
@pytest.mark.parametrize("point", list(STEP6))
def test_r7_an_asynchronous_run_failing_in_step_6_is_archived_and_its_progress_ends(
        world: World, monkeypatch: pytest.MonkeyPatch, point: str, failure: str) -> None:
    timed_world(world)
    service = world.service(adapter="mcp")
    owner, name, when = STEP6[point]
    calls = fail_once(monkeypatch, owner, name, FAILURES[failure], when)
    started = service.run_plan(service.validate_plan(**IDVD_LONG).plan_id or "")
    assert started.outcome == "running", started.message
    final = service.follow_run(started.run_id or "")
    assert any(calls), f"the failure at {point} was never injected"
    monkeypatch.undo()
    run_id = started.run_id or ""
    assert final is not None and final.run_id == run_id
    assert_archived(world, run_id)  # includes: progress.json is no longer "running"
    manifest = manifest_of(world, run_id)
    assert manifest is not None and final.outcome == manifest.outcome
    progress = progress_of(world, run_id)
    assert progress is not None and progress.state == ("completed" if final.ok else "failed")
    assert service.list_runs().total == 1
    assert service.station_status().status == "ok"


def test_r7_the_reproduction_the_correction_store_step_raises_in_an_async_run(world: World,
                                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    """The repro as found: step 6 of an asynchronous run raised (``record_run`` met a Windows sharing violation), the
    worker died with it, ``progress.json`` stayed ``running 0/21`` and no later transaction finalized the run. The store
    is now written at the end of the transaction, and its failure is a note of the run: the measured table, the final
    progress and the archive follow as for any completed run (before, the run was archived ``failed``)."""
    timed_world(world)
    service = world.service(adapter="mcp")

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise PermissionError(13, "The process cannot access the file because it is being used by another process")

    monkeypatch.setattr(finishing_module, "record_run", boom)
    started = service.run_plan(service.validate_plan(**IDVD_LONG).plan_id or "")
    final = service.follow_run(started.run_id or "")
    run_id = started.run_id or ""
    assert final is not None and final.outcome == "completed_with_flags", final.message
    assert "correction store not updated: PermissionError" in final.message and final.cleanup_verified == "sim_state"
    assert (run_dir(world, run_id) / "data.csv").is_file()
    progress = progress_of(world, run_id)
    assert progress is not None and (progress.state, progress.done, progress.total) == ("completed", 21, 21)
    assert_archived(world, run_id)
    assert service.safe_shutdown("later transaction").ok
    assert service.list_runs().total == 1
    detail = service.get_run(run_id, include=["summary", "progress"])
    assert detail.run is not None and detail.run.outcome == "completed_with_flags"
    assert detail.progress is not None and detail.progress.state == "completed"


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("failure", list(FAILURES))
def test_a_failing_correction_store_at_the_end_of_the_transaction(world: World, monkeypatch: pytest.MonkeyPatch,
                                                                  failure: str, mode: str) -> None:
    """The MFCMU correction store is written at the end of the transaction (under the instrument lock, after the
    cleanup). An exception there is a note: the run completes with its table. An interrupt there ends the run as an
    interrupt during the cleanup does: archived ``aborted`` with the raw blocks it read (a synchronous run re-raises
    it then)."""
    timed_world(world)
    service = world.service()
    plan = service.validate_plan(**(IDVG if mode == "sync" else IDVD_LONG))
    calls = fail_once(monkeypatch, finishing_module, "record_run", FAILURES[failure])
    result: RunSummary | None = None
    if mode == "async":
        started = service.run_plan(plan.plan_id or "")
        assert started.outcome == "running", started.message
        result = service.follow_run(started.run_id or "")
    elif failure == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            service.run_plan(plan.plan_id or "")
    else:
        result = service.run_plan(plan.plan_id or "")
    assert calls == [True]
    monkeypatch.undo()
    (folder,) = run_folders(world)
    assert_archived(world, folder.name)
    manifest = manifest_of(world, folder.name)
    assert manifest is not None and manifest.cleanup is not None and manifest.cleanup.verified == "sim_state"
    if result is not None:
        assert result.outcome == manifest.outcome
    if failure == "oserror":
        assert manifest.outcome == "completed_with_flags", manifest.message
        assert "correction store not updated: PermissionError" in manifest.message
        assert (folder / "data.csv").is_file()
    else:
        assert manifest.outcome == "aborted" and "KeyboardInterrupt" in manifest.message
        assert any(name.startswith("raw/") for name in manifest.files)
    after = service.run_plan(service.validate_plan(**IDVG).plan_id or "")
    assert after.outcome == "completed", after.message


def test_r7_an_oserror_of_the_correction_store_is_a_note_of_the_completed_run(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """``record_run`` turns a store ``OSError`` (here the device clear of the cleanup must clear an MFCMU's correction
    records and the store file is locked) into a note, as it does for a store ``B1500Error``: the run is already
    measured and cleaned up."""
    import b1500_test_agent.catalog.corrections as corrections_module

    timed_world(world)
    service = world.service(adapter="mcp")

    def locked(*args: Any, **kwargs: Any) -> Any:
        raise PermissionError(13, "The process cannot access the file because it is being used by another process")

    monkeypatch.setattr(executor_module.CorrectionStore, "clear", locked)
    monkeypatch.setattr(corrections_module, "station_mfcmus", lambda station: ["CMU1"])
    original = finishing_module.record_run

    def after_a_device_clear(*args: Any, **kwargs: Any) -> Any:
        cleanup = kwargs["cleanup"]
        cleared = cleanup.steps[-1].model_copy(update={"step": "device_clear"})
        kwargs["cleanup"] = cleanup.model_copy(update={"steps": [*cleanup.steps, cleared]})
        return original(*args, **kwargs)

    monkeypatch.setattr(finishing_module, "record_run", after_a_device_clear)
    started = service.run_plan(service.validate_plan(**IDVD_LONG).plan_id or "")
    final = service.follow_run(started.run_id or "")
    assert final is not None and final.outcome == "completed_with_flags", final.message
    assert "correction store not updated" in final.message and "PermissionError" in final.message
    progress = progress_of(world, started.run_id or "")
    assert progress is not None and (progress.state, progress.done, progress.total) == ("completed", 21, 21)
    assert_archived(world, started.run_id or "")


def test_a_second_interrupt_while_the_failed_run_is_archived_still_archives_it(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    timed_world(world)
    service = world.service()
    plan = service.validate_plan(**IDVG)
    fail_once(monkeypatch, finishing_module, "run_method", KeyboardInterrupt("first Ctrl-C"))
    publish = fail_once(monkeypatch, RunFolder, "finalize", KeyboardInterrupt("second Ctrl-C"))
    with pytest.raises(KeyboardInterrupt) as caught:
        service.run_plan(plan.plan_id or "")
    assert str(caught.value) == "first Ctrl-C"  # the first interrupt, raised once the run is archived
    assert publish[0] is True and len(publish) >= 2  # interrupted publish, then published
    monkeypatch.undo()
    (folder,) = run_folders(world)
    assert_archived(world, folder.name)
    manifest = manifest_of(world, folder.name)
    assert manifest is not None and manifest.outcome == "aborted"


def test_r4_the_reproduction_ctrl_c_during_the_default_analysis(world: World,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    """The repro as found: Ctrl-C while the default analyses ran left a run folder with no manifest, no index line and
    no marker, which no later transaction finalized (``list_runs`` total 0)."""
    service = world.service()
    plan = service.validate_plan(**IDVG)

    def interrupted(*args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(finishing_module, "run_method", interrupted)
    with pytest.raises(KeyboardInterrupt):
        service.run_plan(plan.plan_id or "")
    monkeypatch.undo()
    (folder,) = run_folders(world)
    assert (folder / "manifest.json").is_file() and (world.runs_dir / INDEX_FILE).is_file()
    assert service.safe_shutdown("next transaction").ok
    assert service.list_runs().total == 1
    detail = service.get_run(folder.name)
    assert detail.run is not None and detail.run.outcome == "aborted" and detail.run.cleanup_verified == "sim_state"
    assert "KeyboardInterrupt" in detail.run.message


# -- R-2: Ctrl-C while an asynchronous run starts ----------------------------------------------------------------------


@pytest.fixture
def slow_start(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """The asynchronous run's start (on hardware: lock, recovery, snapshot, ``*LRN? 31``, ``CORRST?``, rules) is held at
    its ``*LRN? 31`` until an abort request exists (at most 10 s); the event is set once the worker is there."""
    inside = threading.Event()
    original = Executor._read_auto_calibration

    def slow(self: Executor, folder: Any, tx: Any) -> bool | None:
        inside.set()
        abort = tx._session.abort_file.path
        deadline = time.monotonic() + 10.0
        while not abort.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        return original(self, folder, tx)

    monkeypatch.setattr(Executor, "_read_auto_calibration", slow)
    return inside


def ctrl_c_while_starting(monkeypatch: pytest.MonkeyPatch, inside: threading.Event) -> None:
    """The operator's Ctrl-C reaches ``run_plan`` while it waits for the run to start (``RunJob.wait_started``)."""

    def interrupted(self: RunJob, timeout_s: float | None) -> bool:
        assert inside.wait(30)
        raise KeyboardInterrupt

    monkeypatch.setattr(RunJob, "wait_started", interrupted)


def test_r2_ctrl_c_while_an_async_run_starts_cancels_it_before_anything_is_sourced(
        world: World, monkeypatch: pytest.MonkeyPatch, slow_start: threading.Event) -> None:
    timed_world(world)
    service = world.service()
    plan = service.validate_plan(**IDVD_LONG)
    assert plan.resolved is not None and plan.resolved.mode == "async"
    ctrl_c_while_starting(monkeypatch, slow_start)
    with pytest.raises(KeyboardInterrupt):
        service.run_plan(plan.plan_id or "")
    job = service.executor.runner.last()
    assert job is not None and job.stop_request is not None  # asked to stop before the interrupt went on
    assert job.wait(30), "the worker must stop, not run the plan unattended"
    run_id = job.run_id
    manifest = assert_async_invariant(world, run_id)
    assert (manifest.outcome, manifest.error_code) == ("cancelled", "run_cancelled")
    assert "before the measurement started" in manifest.message and "interrupted" in manifest.message
    log = world.sim_log(SCENARIO)
    assert not [r for r in log if r.source], "nothing may be sourced"
    assert not [r for r in log if r.mnemonic in ("CN", "CM")]  # no channel switched on, auto-calibration untouched
    progress = progress_of(world, run_id)
    assert progress is not None and progress.state == "cancelled"
    assert [e.ev for e in run_events(world, run_id)].count("run_cancelled") == 1
    assert [e.data["target"] for e in world.audit_events() if e.ev == "abort_requested" and e.data] == [run_id]
    assert service.list_runs().runs[0].outcome == "cancelled"


def test_r2_the_cli_follows_a_run_interrupted_while_starting_to_its_cancelled_end(
        world: World, monkeypatch: pytest.MonkeyPatch, slow_start: threading.Event) -> None:
    timed_world(world)
    service = world.service()
    monkeypatch.setattr(cli, "make_service", lambda: service)
    ctrl_c_while_starting(monkeypatch, slow_start)
    plan_id = service.validate_plan(**IDVD_LONG).plan_id or ""
    result = runner.invoke(app, ["run", plan_id])
    assert result.exit_code == 1, result.output
    assert "Ctrl-C while the run was starting" in result.stderr
    assert "outcome: cancelled" in result.stdout and "cleanup: sim_state" in result.stdout
    job = service.executor.runner.last()
    assert job is not None and job.done
    assert_async_invariant(world, job.run_id)


def test_r2_an_interrupt_before_the_worker_exists_leaves_nothing(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    timed_world(world)
    service = world.service()
    plan = service.validate_plan(**IDVD_LONG)

    def interrupted(self: Any, job: RunJob, body: Any) -> RunJob:
        raise KeyboardInterrupt

    monkeypatch.setattr(executor_module.Runner, "start", interrupted)
    with pytest.raises(KeyboardInterrupt):
        service.run_plan(plan.plan_id or "")
    assert run_folders(world) == [] and not abort_files(world.state_dir)
    assert world.sim_log(SCENARIO) == []


# -- K-8: malformed index lines, failures before the transaction -------------------------------------------------------


SELF_CAL = {"recipe_id": "system.self_cal", "outcome": "completed", "backend": "sim", "path": "2026/11/01/x"}
MALFORMED = {
    "finished_at not a time": json.dumps({"run_id": "S20261101T000000Z-0001", **SELF_CAL, "finished_at": "zz"}),
    "finished_at without zone": json.dumps({"run_id": "S20261101T000000Z-0001", **SELF_CAL,
                                            "finished_at": "2026-11-30T00:00:00"}),
    "run_id malformed": json.dumps({"run_id": "self-cal", **SELF_CAL, "finished_at": "2026-11-30T00:00:00+00:00"}),
    "torn line": '{"run_id": "S20261101T000000Z-0001", "recipe_id": "system.se',
    "not an object": '["S20261101T000000Z-0001"]',
    "run_id not text": json.dumps({"run_id": 7, **SELF_CAL, "finished_at": "2026-11-30T00:00:00+00:00"}),
}
VALID_SELF_CAL = json.dumps({"run_id": "S20261101T000000Z-0002", **SELF_CAL,
                             "finished_at": "2026-11-01T00:00:00+00:00"})


@pytest.mark.parametrize("line", list(MALFORMED))
def test_k8_a_malformed_index_line_fails_no_later_run(world: World, line: str) -> None:
    timed_world(world)
    world.runs_dir.mkdir(parents=True)
    (world.runs_dir / INDEX_FILE).write_text(f"{VALID_SELF_CAL}\n{MALFORMED[line]}\n", encoding="utf-8")
    service = world.service()
    sync = service.run_plan(service.validate_plan(**idvd_long(vg_points=3)).plan_id or "")
    assert sync.outcome == "completed", sync.message
    started = service.run_plan(service.validate_plan(**IDVD_LONG).plan_id or "")
    final = service.follow_run(started.run_id or "")
    assert final is not None and final.outcome == "completed", final.message
    for run_id in (sync.run_id or "", started.run_id or ""):
        assert_archived(world, run_id)
        manifest = manifest_of(world, run_id)
        assert manifest is not None
        pre = [f for report in manifest.rules for f in report.findings
               if f.rule_id == "R-CAL-01" and "self-calibration" in f.message]
        assert pre and "S20261101T000000Z-0002" in pre[0].message  # the newest well-formed entry
    listed = {r.run_id for r in service.list_runs(limit=50).runs}
    assert {sync.run_id, started.run_id} <= listed


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_k8_a_failure_before_the_transaction_leaves_no_run_folder(world: World, monkeypatch: pytest.MonkeyPatch,
                                                                 mode: str) -> None:
    timed_world(world)
    service = world.service()

    def broken(self: Executor, bundle: Any) -> Any:
        raise RuntimeError("the run index could not be read")

    monkeypatch.setattr(Executor, "_calibration", broken)
    request = idvd_long(vg_points=3) if mode == "sync" else IDVD_LONG
    plan = service.validate_plan(**request)
    assert plan.resolved is not None and plan.resolved.mode == mode
    result = service.run_plan(plan.plan_id or "")
    assert (result.ok, result.outcome, result.error_code) == (False, "failed", "internal")
    assert "RuntimeError" in result.message and "the run index could not be read" in result.message
    assert result.run_id is None  # no run was started: nothing to look up
    assert run_folders(world) == [], "an empty run folder was left behind"
    assert world.sim_log(SCENARIO) == []  # nothing was sent
    monkeypatch.undo()
    after = service.run_plan(service.validate_plan(**idvd_long(vg_points=3)).plan_id or "")
    assert after.outcome == "completed" and service.list_runs().total == 1


# -- K-11: Ctrl-C again in the CLI -------------------------------------------------------------------------------------


def presses(world: World, service: Any, monkeypatch: pytest.MonkeyPatch, count: int) -> list[str]:
    """``count`` Ctrl-C presses while the CLI follows the run (the first once the run has a checkpoint); returns the
    run ids followed."""
    calls: list[str] = []
    original = service.follow_run

    def follow(run_id: str, **kwargs: Any) -> RunSummary | None:
        calls.append(run_id)
        if len(calls) == 1:
            wait_for(lambda: (p := progress_of(world, run_id)) is not None and p.done >= 1, timeout_s=30)
        if len(calls) <= count:
            raise KeyboardInterrupt
        return original(run_id, **kwargs)

    monkeypatch.setattr(service, "follow_run", follow)
    return calls


@pytest.mark.parametrize("first", ["oserror", "interrupt"])
def test_k11_the_next_ctrl_c_retries_an_abort_request_the_first_could_not_write(
        world: World, monkeypatch: pytest.MonkeyPatch, first: str) -> None:
    timed_world(world, timing="scaled(0.01)")
    service = world.service()
    monkeypatch.setattr(cli, "make_service", lambda: service)
    calls = presses(world, service, monkeypatch, 2)
    failure = PermissionError(13, "abort.json is held open") if first == "oserror" else KeyboardInterrupt()
    writes = fail_once(monkeypatch, AbortFile, "request", failure)
    plan_id = service.validate_plan(**IDVD_LONG).plan_id or ""
    result = runner.invoke(app, ["run", plan_id])
    assert result.exit_code == 1, result.output
    assert writes[:2] == [True, False]  # the first press failed to write, the second wrote the request
    assert "could not be written" in result.stderr and "Ctrl-C: cancelling the run" in result.stderr
    assert "outcome: cancelled" in result.stdout
    manifest = assert_async_invariant(world, calls[0])
    assert manifest.outcome == "cancelled" and "operator Ctrl-C (cli)" in manifest.message


def test_k11_more_presses_wait_without_writing_again(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    timed_world(world, timing="scaled(0.01)")
    service = world.service()
    monkeypatch.setattr(cli, "make_service", lambda: service)
    calls = presses(world, service, monkeypatch, 3)
    writes = fail_once(monkeypatch, AbortFile, "request", RuntimeError("never"), lambda *a, **k: False)
    plan_id = service.validate_plan(**IDVD_LONG).plan_id or ""
    result = runner.invoke(app, ["run", plan_id])
    assert result.exit_code == 1, result.output
    assert len(writes) == 1  # one request for three presses
    assert result.stderr.count("please wait") == 2
    assert_async_invariant(world, calls[0])


def test_k11_a_request_the_run_never_took_is_withdrawn_when_it_ends(world: World,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """A Ctrl-C after the run's last checkpoint: the run completes, and the request addressed to it does not stay."""
    timed_world(world)
    service = world.service()
    original = RunControl.finish

    def late(self: RunControl, state: Any, **kwargs: Any) -> Any:
        if self.mode == "async" and state == "completed":
            service.stop_runs("operator Ctrl-C (cli)", wait_s=0)  # the press lands in step 6
            assert abort_files(world.state_dir)  # the request addressed to the run
        return original(self, state, **kwargs)

    monkeypatch.setattr(RunControl, "finish", late)
    started = service.run_plan(service.validate_plan(**IDVD_LONG).plan_id or "")
    final = service.follow_run(started.run_id or "")
    assert final is not None and final.outcome == "completed"
    assert_async_invariant(world, started.run_id or "")  # includes: no abort request left behind
