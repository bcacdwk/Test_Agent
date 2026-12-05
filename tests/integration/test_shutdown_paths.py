"""Shutdown paths at the service level: ``safe_shutdown`` in the run's own process stops it (synchronous runs
included) through a request in the run's own state folder and names it by how it ended; ``b1500 fault clear`` wipes
only the latch it read. A held checkpoint ``k`` makes "cancels within one checkpoint" deterministic."""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

import b1500_test_agent.service.shutdown as shutdown_module
from b1500_test_agent.catalog.executor import Executor
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.fsio import remove_file
from b1500_test_agent.models.audit import AuditEvent
from b1500_test_agent.models.run import LockHolder, RunManifest
from b1500_test_agent.paths import ENV_CONFIG_DIR, Paths
from b1500_test_agent.service import B1500Admin, B1500Service
from b1500_test_agent.session import FaultLatch, InstrumentBusy, InstrumentLock, RunJob, Runner, Transaction
from b1500_test_agent.transport.audit import MemoryAuditSink
from tests.support.async_runs import (
    HOLD_S,
    IDVD_LONG,
    SCENARIO,
    assert_async_invariant,
    hold_at,
    idvd_long,
    in_thread,
    partial_rows,
    run_events,
    timed_world,
)
from tests.support.world import REPO_ROOT, World, abort_file, abort_files

POINTS = 40  # drain points per IDVD_LONG curve


def manifest_in(runs_dir: Path, run_id: str) -> RunManifest | None:
    path = runs_dir / run_id[1:5] / run_id[5:7] / run_id[7:9] / run_id / "manifest.json"
    return RunManifest.model_validate_json(path.read_text(encoding="utf-8")) if path.is_file() else None


def requested(world: World) -> list[AuditEvent]:
    return [e for e in world.audit_events() if e.ev == "abort_requested"]


# -- safe_shutdown of the run's own process ----------------------------------------------------------------------------


def test_same_process_safe_shutdown_cancels_a_synchronous_run_within_one_checkpoint(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    timed_world(world)
    service = world.service(adapter="mcp")
    plan = service.validate_plan(**idvd_long(vg_points=5))
    assert plan.resolved is not None and plan.resolved.mode == "sync"
    abort = abort_file(world.state_dir, SCENARIO).path
    reached = hold_at(monkeypatch, 2, until=abort.exists)
    thread, box = in_thread(lambda: service.run_plan(plan.plan_id or ""))
    assert reached.wait(30)
    result = service.safe_shutdown("stop it now")  # the same service: the run's call holds it
    thread.join(30)
    run = box["run"]
    run_id = run.run_id or ""
    assert (run.outcome, run.error_code, run.cleanup_verified) == ("cancelled", "run_cancelled", "sim_state")
    assert partial_rows(world, run_id) == 2 * POINTS  # stopped at the checkpoint after the request
    assert result.ok and result.cancelled_run == run_id and result.cleanup is not None
    assert result.cleanup.verified == "sim_state"
    assert f"cancelled run {run_id} (2/5) (cancelled, cleanup sim_state)" in result.message
    manifest = assert_async_invariant(world, run_id)
    assert "stop it now" in manifest.message
    events = requested(world)
    assert len(events) == 1 and events[0].data is not None
    assert events[0].data["target"] == run_id and events[0].data["by"] == "mcp"
    cancelled = [e for e in run_events(world, run_id) if e.ev == "run_cancelled"]
    assert cancelled and cancelled[0].data is not None and cancelled[0].data["request"] == events[0].data["request"]
    intents = [e.intent or "" for e in world.audit_events() if e.ev == "lock_acquired"]
    assert intents[-1].startswith("safe_shutdown: stop it now")  # the full shutdown ran after the run


def test_a_request_the_synchronous_run_never_honoured_is_withdrawn(world: World,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """The request arrives after the run's last checkpoint: the run completes, its end withdraws the request (no
    request outlives its run), and the shutdown still runs and names the run with its true outcome: never as a
    cancelled run (``cancelled_run`` stays empty)."""
    timed_world(world)
    service = world.service(adapter="mcp")
    plan = service.validate_plan(**idvd_long(vg_points=3))
    abort = abort_file(world.state_dir, SCENARIO).path
    original = Transaction.checkpoint
    reached = threading.Event()

    def checkpoint(self: Transaction, done: int, total: int, phase: str = "", rows: Any = None) -> None:
        original(self, done, total, phase, rows)
        if done == total:  # after the last abort check of the run
            reached.set()
            deadline = time.monotonic() + HOLD_S
            while not abort.exists() and time.monotonic() < deadline:
                time.sleep(0.02)

    monkeypatch.setattr(Transaction, "checkpoint", checkpoint)
    thread, box = in_thread(lambda: service.run_plan(plan.plan_id or ""))
    assert reached.wait(30)
    result = service.safe_shutdown("late stop")
    thread.join(30)
    run = box["run"]
    assert run.outcome == "completed"
    assert result.ok and result.cancelled_run is None
    assert f"run {run.run_id} (3/3) ended before the stop request took effect (completed, cleanup sim_state)" in (
        result.message)
    assert "cancelled run" not in result.message and "partial data" not in " ".join(result.next_steps)
    assert not abort.exists()
    assert_async_invariant(world, run.run_id or "")


# -- the run's own state folder after a data-root change ---------------------------------------------------------------


def settings_paths_service(world: World) -> B1500Service:
    """A service whose data folder comes from ``settings.paths.data_root`` (no ``$B1500_DATA_DIR``), as on the lab
    PC; closed by the world fixture."""
    paths = Paths.from_env({ENV_CONFIG_DIR: str(world.cfg)}, repo_root=world.root)
    service = B1500Service(paths=paths, adapter="mcp", registry=RecipeRegistry.load(world.recipes,
                                                                                     repo_root=REPO_ROOT))
    world.services.append(service)
    return service


def move_data_root(world: World, name: str) -> None:
    """The human edits ``settings.paths.data_root`` while a run is running."""
    settings = yaml.safe_load((world.cfg / "settings.yaml").read_text(encoding="utf-8"))
    settings.setdefault("paths", {})["data_root"] = name
    world.write_config("settings.yaml", settings)


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_the_request_lands_in_the_runs_own_state_folder_after_a_data_root_change(
        world: World, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    timed_world(world)
    service = settings_paths_service(world)
    old, new = world.root / "data", world.root / "data2"
    first: list[str] = []

    def landed() -> bool:
        for name, folder in (("old", old), ("new", new)):
            if abort_files(folder / "state") and not first:
                first.append(name)
        return bool(first)

    reached = hold_at(monkeypatch, 2, until=landed)
    plan = service.validate_plan(**(IDVD_LONG if mode == "async" else idvd_long(vg_points=5)))
    assert plan.resolved is not None and plan.resolved.mode == mode
    if mode == "async":
        started = service.run_plan(plan.plan_id or "")
        assert started.outcome == "running"
        run_id = started.run_id or ""
    else:
        thread, box = in_thread(lambda: service.run_plan(plan.plan_id or ""))
    assert reached.wait(30)
    move_data_root(world, "data2")
    result = service.safe_shutdown("stop the run")
    if mode == "sync":
        thread.join(30)
        run_id = box["run"].run_id or ""
    assert first == ["old"], first  # the run's own abort file, never the new folder's
    manifest = manifest_in(old / "runs", run_id)
    assert manifest is not None and manifest.outcome == "cancelled" and "stop the run" in manifest.message
    assert manifest.cleanup is not None and manifest.cleanup.verified == "sim_state"
    assert result.ok and result.cancelled_run == run_id
    assert f"cancelled run {run_id} (2/" in result.message and "(cancelled, cleanup sim_state)" in result.message
    assert not abort_files(old / "state") and not abort_files(new / "state")


def test_the_shutdown_never_runs_beside_this_processs_run_that_has_not_stopped(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """After a data-root change the run holds the OLD folder's instrument lock; a shutdown on the new folder's lock
    would run beside it. While this process's run has not stopped, ``safe_shutdown`` answers ``busy`` (its request
    stays for the run) and sends nothing."""
    timed_world(world)
    service = settings_paths_service(world)
    service.lock_timeout_s = 0.3
    monkeypatch.setattr(shutdown_module, "CANCEL_MARGIN_S", 0.2)
    old, new = world.root / "data", world.root / "data2"
    release = threading.Event()
    reached = hold_at(monkeypatch, 2, until=release.is_set)
    started = service.run_plan(service.validate_plan(**IDVD_LONG).plan_id or "")
    run_id = started.run_id or ""
    assert reached.wait(30)
    move_data_root(world, "data2")
    policy = yaml.safe_load((REPO_ROOT / "config/policy.example.yaml").read_text(encoding="utf-8"))
    policy["run_limits"]["segment_max_s"] = 0.3  # a short cancel wait for this test
    world.write_config("policy.yaml", policy)
    busy = service.safe_shutdown("stop the stuck run")
    assert (busy.ok, busy.status, busy.error_code) == (False, "busy", "instrument_busy"), busy.message
    assert f"run {run_id}" in busy.message and "has not stopped yet" in busy.message
    assert abort_files(old / "state")  # the request stays for the run
    assert not (new / "state" / "locks").exists()  # no shutdown transaction ran on the new folder's lock
    release.set()
    job = service.executor.runner.last()
    assert job is not None and job.wait(30)
    manifest = manifest_in(old / "runs", run_id)
    assert manifest is not None and manifest.outcome == "cancelled"
    again = service.safe_shutdown("stop the stuck run")
    assert again.ok and again.cleanup is not None and again.cleanup.verified == "sim_state"
    assert not abort_files(old / "state")


# -- a run of this process that ends while the shutdown looks at it ----------------------------------------------------


RUN_LOOKS: tuple[tuple[type, str], ...] = (
    (Runner, "local"), (Runner, "active"), (Runner, "last"), (Executor, "active_run"))
"""Every way to look at the running runs: this process's run (``Runner``), any process's run (``active_run``)."""


def end_the_run_at_the_shutdowns_first_look(monkeypatch: pytest.MonkeyPatch, job: RunJob,
                                            go: threading.Event) -> list[str]:
    """Once the shutdown body runs (after ``stop_own_run`` wrote the stop request, under the service lock), the first
    look that the shutdown module itself takes at the running runs (``RUN_LOOKS``; the executor's own reads, such as
    its session rebuild for a new data folder, do not count) while ``job`` still runs returns what it read then, but
    only once ``job`` has ended: ``go`` lets the run leave its held checkpoint, where it honours the request, and the
    look waits for the worker to finish (cleanup and archive included). The run thus ends between that look and
    whatever the shutdown reads or does next, every time. Returns the look that did it (one name once it happened)."""
    armed = threading.Event()
    fired: list[str] = []
    body = shutdown_module.safe_shutdown

    def shutdown_body(*args: Any, **kwargs: Any) -> Any:
        armed.set()
        return body(*args, **kwargs)

    def hooked(name: str, read: Callable[..., Any]) -> Callable[..., Any]:
        def look(self: Any, *args: Any, **kwargs: Any) -> Any:
            value = read(self, *args, **kwargs)
            caller = sys._getframe(1).f_globals.get("__name__")
            if armed.is_set() and not fired and not job.done and caller == shutdown_module.__name__:
                fired.append(name)
                go.set()
                job.wait(30)
            return value
        return look

    monkeypatch.setattr(shutdown_module, "safe_shutdown", shutdown_body)
    for owner, attr in RUN_LOOKS:
        monkeypatch.setattr(owner, attr, hooked(f"{owner.__name__}.{attr}", getattr(owner, attr)))
    return fired


def stop_requests(*folders: Path) -> list[AuditEvent]:
    """The ``abort_requested`` events written anywhere under ``folders`` (daily audit files and run folders)."""
    events: list[AuditEvent] = []
    for folder in folders:
        for path in sorted(folder.rglob("*.jsonl")):
            if path.name not in ("index.jsonl", "notes.jsonl"):
                events += [AuditEvent.from_json_line(line)
                           for line in path.read_text(encoding="utf-8").splitlines() if line]
    return [e for e in events if e.ev == "abort_requested"]


@pytest.mark.parametrize("data_root", ["kept", "moved"])
def test_a_run_of_this_process_that_ends_while_the_shutdown_looks_is_named_by_its_own_result(
        world: World, monkeypatch: pytest.MonkeyPatch, data_root: str) -> None:
    """This process's asynchronous run still runs when the shutdown body first looks at the running runs and has ended
    right after that look (cancelled by the request ``stop_own_run`` wrote into its own abort file, archived in its
    own folder). It is still this process's run: named cancelled from its own result, with its own request as the
    only one (no second request and ``abort_requested`` line as for another process's run); after a data-root change
    the shutdown neither waits for its archive in the new folder, where it never appears, nor calls it "not archived
    yet"."""
    timed_world(world)
    service = settings_paths_service(world)
    old, new = world.root / "data", world.root / "data2"
    go = threading.Event()
    reached = hold_at(monkeypatch, 2, until=go.is_set)
    started = service.run_plan(service.validate_plan(**IDVD_LONG).plan_id or "")
    assert started.outcome == "running"
    run_id = started.run_id or ""
    job = service.executor.runner.last()
    assert job is not None and job.run_id == run_id
    assert reached.wait(30)
    fired = end_the_run_at_the_shutdowns_first_look(monkeypatch, job, go)
    if data_root == "moved":
        move_data_root(world, "data2")
    result = service.safe_shutdown("stop the run")
    assert len(fired) == 1  # the run was running at the shutdown's first look and had ended right after it
    manifest = manifest_in(old / "runs", run_id)
    assert manifest is not None and manifest.outcome == "cancelled" and "stop the run" in manifest.message
    assert result.ok and result.cancelled_run == run_id, result.message
    assert f"cancelled run {run_id} (2/" in result.message and "(cancelled, cleanup sim_state)" in result.message
    assert "not archived yet" not in result.message
    assert result.cleanup is not None and result.cleanup.verified == "sim_state"
    events = stop_requests(old, new)
    assert len(events) == 1 and events[0].data is not None, [e.data for e in events]
    assert job.stop_request is not None and events[0].data["request"] == job.stop_request.id
    assert events[0].data["target"] == run_id
    assert not abort_files(old / "state") and not abort_files(new / "state")


# -- the fault clear wipes only the latch it read ----------------------------------------------------------------------


def latched(world: World, reason: str) -> FaultLatch:
    latch = FaultLatch(world.state_dir, audit=MemoryAuditSink(), backend="sim")
    latch.set(reason, None)
    return latch


def test_a_latch_set_between_the_shutdown_and_the_clear_survives(world: World,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    """Between the clear's verified shutdown and its clear the latch is replaced (another clear removed it and a
    new unverified cleanup latched again): the clear refuses and the new latch stays."""
    timed_world(world)
    service = world.service()
    assert service.station_status().ok
    latch = latched(world, "first fault")
    first = latch.get()
    assert first is not None
    original = FaultLatch.clear

    def clear(self: FaultLatch, *args: Any, **kwargs: Any) -> None:
        remove_file(self.path)  # another human's clear meanwhile ...
        latched(world, "second fault")  # ... and a new unverified cleanup
        original(self, *args, **kwargs)

    monkeypatch.setattr(FaultLatch, "clear", clear)
    result = B1500Admin(service).fault_clear(by="tester", actor="human")
    assert (result.ok, result.error_code, result.cleared) == (False, "cleanup_unverified", False)
    assert "changed during the clear" in result.message and "second fault" in result.message
    now = latch.get()
    assert now is not None and now.reason == "second fault" and now.set_at != first.set_at
    assert not [e for e in world.audit_events() if e.ev == "fault_cleared"]


def test_the_clear_runs_inside_the_hold_of_its_shutdowns_instrument_lock(world: World,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """No transaction of the resource (a run, a recovery, another process's unverified shutdown) can run between the
    clear's verified shutdown and the clear: the lock is still held when the latch is removed."""
    timed_world(world)
    service = world.service()
    assert service.station_status().ok
    latched(world, "a fault")
    resource = f"SIM::{SCENARIO}"
    original = FaultLatch.clear
    seen: list[str] = []

    def clear(self: FaultLatch, *args: Any, **kwargs: Any) -> None:
        holder = LockHolder(pid=1, host="other", adapter="cli", since=datetime.now(UTC))
        try:
            with InstrumentLock(world.state_dir, resource).acquire(holder, timeout_s=0.2):
                seen.append("free")
        except InstrumentBusy:
            seen.append("held")
        original(self, *args, **kwargs)

    monkeypatch.setattr(FaultLatch, "clear", clear)
    result = B1500Admin(service).fault_clear(by="tester", actor="human")
    assert result.ok and result.cleared and seen == ["held"]
    assert FaultLatch(world.state_dir, audit=MemoryAuditSink(), backend="sim").get() is None
    cleared = [e for e in world.audit_events() if e.ev == "fault_cleared"]
    assert len(cleared) == 1 and cleared[0].data is not None and cleared[0].data["by"] == "tester"


@pytest.mark.parametrize("content", [b"\xff\xfe not utf-8", b"{not json", b'{"reason": ""}'])
def test_a_corrupt_latch_is_still_cleared(world: World, content: bytes) -> None:
    """A ``fault.json`` with no readable record counts as latched with the file's modification time, which stays the
    same between the read and the clear, so the human can clear it after a verified shutdown."""
    timed_world(world)
    service = world.service()
    assert service.station_status().ok
    path = world.state_dir / "fault.json"
    path.write_bytes(content)
    latch = FaultLatch(world.state_dir, audit=MemoryAuditSink(), backend="sim")
    first, second = latch.get(), latch.get()
    assert first is not None and second is not None and first.set_at == second.set_at
    result = B1500Admin(service).fault_clear(by="tester", actor="human")
    assert result.ok and result.cleared and not path.exists()


def test_a_clear_whose_shutdown_ran_no_cleanup_is_refused(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The transport cannot be opened: the shutdown runs no cleanup (an unverified report), the clear callback never
    runs and the latch stays."""
    from b1500_test_agent.transport.base import TransportError
    from b1500_test_agent.transport.sim.instrument import SimTransport

    timed_world(world)
    service = world.service()
    assert service.station_status().ok
    latched(world, "a fault")

    def fail_open(self: Any) -> None:
        raise TransportError("link down (test)")

    monkeypatch.setattr(SimTransport, "open", fail_open)
    result = B1500Admin(service).fault_clear(by="tester", actor="human")
    assert (result.ok, result.error_code, result.cleared) == (False, "cleanup_unverified", False)
    assert result.reasons and "could not verify" in result.reasons[0]
    now = FaultLatch(world.state_dir, audit=MemoryAuditSink(), backend="sim").get()
    assert now is not None and now.reason == "a fault"


def test_an_agent_clear_needs_by_and_reason_in_the_core(world: World) -> None:
    """``B1500Admin.fault_clear`` itself refuses an agent without ``by`` and ``reason`` before any shutdown (the CLI
    is not the only guard); with both it clears and the ``fault_cleared`` event names the agent."""
    timed_world(world)
    service = world.service()
    assert service.station_status().ok
    latched(world, "a fault")
    before = world.io_marker()
    refused = B1500Admin(service).fault_clear(by="tester", actor="agent")
    assert (refused.ok, refused.status, refused.error_code, refused.actor) == (False, "refused", "invalid_input",
                                                                               "agent")
    assert "--reason TEXT" in refused.message and world.io_marker() == before
    assert FaultLatch(world.state_dir, audit=MemoryAuditSink(), backend="sim").get() is not None
    cleared = B1500Admin(service).fault_clear(by="tester", reason="stuck relay repaired", actor="agent")
    assert cleared.ok and cleared.cleared and cleared.actor == "agent"
    event = next(e for e in world.audit_events() if e.ev == "fault_cleared")
    assert event.data is not None and (event.data["actor"], event.data["why"]) == ("agent", "stuck relay repaired")
    calls = [e for e in world.audit_events() if e.ev == "tool_call" and (e.data or {}).get("tool") == "fault_clear"]
    assert [(e.data or {}).get("status") for e in calls] == ["refused", "ok"]
