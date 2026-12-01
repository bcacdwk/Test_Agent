"""The MCP server's shutdown hook (``adapters/mcp_server.py``; blueprint v2 2.6).

What must hold when the server stops (stdin closed by the harness, SIGTERM, interpreter exit):

- **The hook stops a synchronous run too** (plan-v3 finding A:R-1, repro r1b): a ``run_plan`` call still running in
  the server's thread pool is asked to stop through its own abort file and cancelled at its next checkpoint, and
  ``service.close()`` (what SIGTERM does next) no longer waits for the whole run.
- **The hook never waits for a stop under way** (A:R-4, repro r5): a second call - SIGTERM arriving on the main thread
  while ``main()``'s stdin-closed stop waits for the run - does not block on the first call's guard; it waits for the
  run that the first call asked to stop. The SIGTERM handler only hands the stop to a waiting thread, so the server
  exits within the hook's wait (plus a second) instead of deadlocking (POSIX only: SIGTERM cannot be caught on
  Windows).
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.adapters.mcp_server import create_server, shutdown_hook
from b1500_test_agent.models.run import RunManifest
from b1500_test_agent.session import RunJob
from tests.integration.async_helpers import (
    IDVD_LONG,
    SCENARIO,
    assert_async_invariant,
    hold_at,
    idvd_long,
    in_thread,
    partial_rows,
    timed_world,
)
from tests.integration.helpers import REPO_ROOT, World, abort_file, abort_files

POINTS = 40  # drain points per IDVD_LONG curve
HOOK_WAIT_S = 10.0
SIGTERM_EXIT = 128 + int(signal.SIGTERM)
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM cannot be caught on Windows")


# -- R-1: the hook stops a synchronous run -----------------------------------------------------------------------------


def test_the_hook_cancels_a_synchronous_run_and_close_no_longer_waits_for_it(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    timed_world(world)
    service = world.service(adapter="mcp")
    create_server(service, require_user_interaction=True)
    plan = service.validate_plan(**idvd_long(vg_points=5))
    assert plan.resolved is not None and plan.resolved.mode == "sync"
    abort = abort_file(world.state_dir, SCENARIO).path
    reached = hold_at(monkeypatch, 2, until=abort.exists)
    stop = shutdown_hook(service, wait_s=HOOK_WAIT_S)
    thread, box = in_thread(lambda: service.run_plan(plan.plan_id or ""))
    assert reached.wait(30)
    assert stop("SIGTERM") is True  # the run ended within the hook's wait
    t0 = time.monotonic()
    service.close()  # what SIGTERM does next: the run's call has returned the service by now
    assert time.monotonic() - t0 < 2.0
    thread.join(30)
    run = box["run"]
    assert (run.outcome, run.error_code, run.cleanup_verified) == ("cancelled", "run_cancelled", "sim_state")
    assert partial_rows(world, run.run_id or "") == 2 * POINTS
    manifest = assert_async_invariant(world, run.run_id or "")
    assert "MCP server stopping (SIGTERM)" in manifest.message


def test_the_hook_does_nothing_without_a_run(world: World) -> None:
    timed_world(world)
    service = world.service(adapter="mcp")
    stop = shutdown_hook(service, wait_s=HOOK_WAIT_S)
    assert stop("stdin closed") is True and stop("exit") is True
    assert not abort_files(world.state_dir)
    assert not [e for e in world.audit_events() if e.ev == "abort_requested"]


# -- R-4: a stop under way is never waited for -------------------------------------------------------------------------


def test_a_second_stop_on_the_same_thread_waits_for_the_run_not_for_the_first(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """SIGTERM handled on the main thread while ``main()``'s stdin-closed stop waits for the run re-enters the hook on
    that thread: it must return once the run has ended, never wait for the guard the first call holds."""
    timed_world(world)
    service = world.service(adapter="mcp")
    abort = abort_file(world.state_dir, SCENARIO).path
    hold_at(monkeypatch, 2, until=abort.exists)
    stop = shutdown_hook(service, wait_s=HOOK_WAIT_S)
    original = RunJob.wait
    entered: list[bool] = []
    inner: list[bool] = []

    def wait(self: RunJob, timeout_s: float | None) -> bool:
        if threading.current_thread().name == "main-thread" and not entered:
            entered.append(True)
            inner.append(stop("SIGTERM"))  # what a signal handler on this thread runs inside the first stop's wait
        return original(self, timeout_s)

    monkeypatch.setattr(RunJob, "wait", wait)
    started = service.run_plan(service.validate_plan(**IDVD_LONG).plan_id or "")
    outer: list[bool] = []
    main = threading.Thread(target=lambda: outer.append(stop("stdin closed")), name="main-thread", daemon=True)
    main.start()
    main.join(HOOK_WAIT_S + 5)
    assert not main.is_alive(), "the second stop waited for the first one's guard (deadlock)"
    assert inner == [True] and outer == [True]
    manifest = assert_async_invariant(world, started.run_id or "")
    assert manifest.outcome == "cancelled" and "MCP server stopping (stdin closed)" in manifest.message
    assert len([e for e in world.audit_events() if e.ev == "abort_requested"]) == 1  # one request per run


# -- R-4: SIGTERM in a real process ------------------------------------------------------------------------------------

CHILD = textwrap.dedent('''
    import os, signal, sys, threading, time
    from pathlib import Path

    sys.path.insert(0, sys.argv[1])
    from b1500_test_agent.adapters.mcp_server import install_shutdown_hooks
    from b1500_test_agent.session import Transaction
    from tests.integration.async_helpers import IDVD_LONG, timed_world
    from tests.integration.helpers import make_world

    original = Transaction.checkpoint

    def checkpoint(self, done, total, phase="", rows=None):
        time.sleep(float(sys.argv[4]))  # each segment takes this long, so the cancel lands a segment later
        original(self, done, total, phase, rows)

    Transaction.checkpoint = checkpoint
    world = timed_world(make_world(Path(sys.argv[2])))
    service = world.service(adapter="mcp")
    started = service.run_plan(service.validate_plan(**IDVD_LONG).plan_id or "")
    print("run", started.run_id, flush=True)
    stop = install_shutdown_hooks(service, wait_s=float(sys.argv[3]))
    if sys.argv[5] == "after-stdin-eof":
        threading.Timer(0.5, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
        print("t0", time.time(), flush=True)
        stop("stdin closed")  # main()'s finally after stdin EOF; the harness sends SIGTERM meanwhile
        service.close()
    else:  # SIGTERM (twice) while the server serves; the main thread is busy elsewhere
        print("t0", time.time(), flush=True)
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(0.2)
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(60)
    print("main returned", flush=True)
''')


def run_child(tmp_path: Path, how: str, *, wait_s: float, segment_s: float) -> tuple[int, float, str, str]:
    """Run ``CHILD`` in a fresh interpreter; returns its exit code, the seconds from its ``t0`` line to its exit, the
    run id and its output."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("B1500_")}
    env["PYTHONUTF8"] = "1"
    proc = subprocess.Popen(  # this interpreter, a fixed script
        [sys.executable, "-c", CHILD, str(REPO_ROOT), str(tmp_path / "world"), str(wait_s), str(segment_s), how],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", env=env, cwd=REPO_ROOT)
    try:
        out, _ = proc.communicate(timeout=wait_s + 60)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
        pytest.fail(f"the server process did not exit (deadlock?):\n{out}")
    ended = time.time()
    lines = out.splitlines()
    t0 = next(float(line.split()[1]) for line in lines if line.startswith("t0 "))
    run_id = next(line.split()[1] for line in lines if line.startswith("run "))
    return proc.returncode, ended - t0, run_id, out


def manifest_of_child(tmp_path: Path, run_id: str) -> RunManifest:
    path = (tmp_path / "world" / "data" / "runs" / run_id[1:5] / run_id[5:7] / run_id[7:9] / run_id
            / "manifest.json")
    return RunManifest.model_validate_json(path.read_text(encoding="utf-8"))


@posix_only
def test_sigterm_after_stdin_eof_exits_within_the_hooks_wait(tmp_path: Path) -> None:
    """Repro r5: the stdin-closed stop waits for the run; SIGTERM 0.5 s later. Before the fix the handler re-entered
    the hook on the main thread and deadlocked on its guard; now the process exits within the wait plus a second,
    with the run cancelled and cleaned up."""
    code, elapsed, run_id, out = run_child(tmp_path, "after-stdin-eof", wait_s=HOOK_WAIT_S, segment_s=2.0)
    assert code in (0, SIGTERM_EXIT), out  # the main thread may finish its own stop first and exit normally
    assert elapsed <= HOOK_WAIT_S + 1.0, (elapsed, out)
    manifest = manifest_of_child(tmp_path, run_id)
    assert manifest.outcome == "cancelled" and manifest.cleanup is not None
    assert manifest.cleanup.verified == "sim_state"
    assert "MCP server stopping" in manifest.message


@posix_only
def test_sigterm_while_serving_cancels_the_run_and_exits_once(tmp_path: Path) -> None:
    """The ordinary end of a Claude Code session: SIGTERM while the server serves (twice: the second changes
    nothing). The handed-off stop cancels the run, closes the link and exits with 128 + SIGTERM."""
    code, elapsed, run_id, out = run_child(tmp_path, "while-serving", wait_s=HOOK_WAIT_S, segment_s=1.0)
    assert code == SIGTERM_EXIT, out
    assert elapsed <= HOOK_WAIT_S + 1.0, (elapsed, out)
    assert "main returned" not in out
    manifest = manifest_of_child(tmp_path, run_id)
    assert manifest.outcome == "cancelled" and manifest.cleanup is not None
    assert manifest.cleanup.verified == "sim_state" and "MCP server stopping (SIGTERM)" in manifest.message
    audit = [line for path in (tmp_path / "world" / "data").rglob("*.jsonl") if path.parent.name == "audit"
             for line in path.read_text(encoding="utf-8").splitlines() if '"abort_requested"' in line]
    assert len(audit) == 1, audit


def test_the_hook_waits_for_the_run_of_a_stop_under_way_on_another_thread(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two threads stop at once (the exit hook and SIGTERM's thread): the second neither writes a second request nor
    waits for the first call's guard; both return True once the run has ended."""
    timed_world(world)
    service = world.service(adapter="mcp")
    release = threading.Event()
    hold_at(monkeypatch, 2, until=release.is_set)
    stop = shutdown_hook(service, wait_s=HOOK_WAIT_S)
    started = service.run_plan(service.validate_plan(**IDVD_LONG).plan_id or "")
    results: dict[str, Any] = {}
    first = threading.Thread(target=lambda: results.setdefault("first", stop("stdin closed")))
    first.start()
    abort = abort_file(world.state_dir, SCENARIO).path
    deadline = time.monotonic() + 10
    while not abort.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    second = threading.Thread(target=lambda: results.setdefault("second", stop("SIGTERM")))
    second.start()
    release.set()
    first.join(HOOK_WAIT_S + 5)
    second.join(HOOK_WAIT_S + 5)
    assert results == {"first": True, "second": True}
    manifest = assert_async_invariant(world, started.run_id or "")
    assert manifest.outcome == "cancelled" and "MCP server stopping (stdin closed)" in manifest.message
    assert len([e for e in world.audit_events() if e.ev == "abort_requested"]) == 1
