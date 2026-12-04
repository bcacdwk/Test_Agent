"""Helpers of the asynchronous-run tests: worlds with a timed simulator scenario, the test-only long stepped
recipe and the plans built from it (pin map ``mosfet-4t``, DUT ``nmos-generic``, scenario ``nmos_basic`` wiring),
crash children, an abort at a chosen checkpoint and small waiting/inspection helpers."""

from __future__ import annotations

import dataclasses
import multiprocessing
import os
import pickle
import shutil
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from b1500_test_agent.analysis.dataset import MANIFEST_FILE
from b1500_test_agent.archive.runfiles import read_progress
from b1500_test_agent.models.audit import AuditEvent
from b1500_test_agent.models.plan import RunProgress
from b1500_test_agent.models.run import ClientInfo, RunManifest, RunStart, RunSummary
from b1500_test_agent.session import AbortFile, Transaction
from b1500_test_agent.session.inflight import marker_files
from b1500_test_agent.transport.base import state_hooks
from b1500_test_agent.transport.sim.state import load_state_file, sim_state_file
from tests.support.safety_harness import DRAIN, GATE, make_harness
from tests.support.world import REPO_ROOT, World, abort_files

FIXTURE_RECIPE = REPO_ROOT / "tests" / "fixtures" / "recipes" / "generic" / "stepped_long.yaml"
SCENARIO = "nmos_timed"
BASE = {"pin_map": "mosfet-4t", "dut_profile": "nmos-generic"}
IDVD_LONG: dict[str, Any] = {
    "recipe_id": "mosfet.idvd", **BASE,
    "params": {"vd_points": 40, "vg_start": 0.5, "vg_stop": 1.5, "vg_points": 21, "integration": "long"},
}  # fmt: skip


def idvd_long(**params: Any) -> dict[str, Any]:
    """``IDVD_LONG`` with some parameters changed (e.g. ``vg_points=5`` for a synchronous run of the same shape)."""
    return {**IDVD_LONG, "params": {**IDVD_LONG["params"], **params}}


def stepped_long(steps: int, *, vd_points: int = 10, delay: float = 2.0, integration: str = "long",
                 **params: Any) -> dict[str, Any]:
    """A ``generic.stepped_long`` request with ``steps`` distinct gate levels between 0.5 and 1.5 V; with the
    defaults a sweep (one segment) takes ~27 s, so 46 steps are a ~20 min plan; above 600 s a plan needs ``long_run``
    confirmation."""
    levels = [round(0.5 + i / max(steps - 1, 1), 6) for i in range(steps)] if steps > 1 else [0.5]
    return {"recipe_id": "generic.stepped_long", **BASE,
            "params": {"vd_points": vd_points, "delay": delay, "integration": integration, "vg_values": levels,
                       **params}}


def timed_world(world: World, *, timing: str = "instant", auto_calibration: bool = False,
                faults: list[dict[str, Any]] | None = None, fixture_recipe: bool = True) -> World:
    """``world`` on scenario ``nmos_timed`` (a copy of ``nmos_basic`` with ``timing``, the initial ``CM`` state and an
    optional fault profile) and, with ``fixture_recipe``, a temporary copy of ``recipes/`` plus the test-only
    ``generic.stepped_long`` (also copied into the CLI root, so CLI processes see the same recipes)."""
    scenario = yaml.safe_load((REPO_ROOT / "config/sim/scenarios/nmos_basic.yaml").read_text(encoding="utf-8"))
    scenario.update({"timing": timing, "auto_calibration": auto_calibration, "faults": None})
    if faults:
        world.write_config("sim/faults/timed_faults.yaml", {"description": "test", "faults": faults})
        scenario["faults"] = "timed_faults"
    world.write_config(f"sim/scenarios/{SCENARIO}.yaml", scenario)
    settings = yaml.safe_load((REPO_ROOT / "config/settings.example.yaml").read_text(encoding="utf-8"))
    settings["sim"]["scenario"] = SCENARIO
    world.write_config("settings.yaml", settings)
    if fixture_recipe:
        recipes = world.root / "recipes"
        if not recipes.exists():
            shutil.copytree(REPO_ROOT / "recipes", recipes)
        shutil.copy(FIXTURE_RECIPE, recipes / "generic" / FIXTURE_RECIPE.name)
        world.recipes = recipes
    return world


def wait_for(predicate: Callable[[], Any], timeout_s: float = 30.0, interval_s: float = 0.05) -> Any:
    """Poll ``predicate`` until it returns a truthy value (returned) or ``timeout_s`` passes (``AssertionError``)."""
    deadline = time.monotonic() + timeout_s
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"condition not met within {timeout_s} s")
        time.sleep(interval_s)


HOLD_S = 10.0
"""How long ``hold_at`` keeps a run at its checkpoint for the test's condition before it lets the run go on."""


def hold_at(monkeypatch: pytest.MonkeyPatch, k: int, until: Callable[[], bool]) -> threading.Event:
    """Hold every run at its checkpoint ``k`` until ``until()`` is true (at most ``HOLD_S``), then let the checkpoint
    read the abort file as usual, so a stop requested meanwhile cancels the run exactly at ``k``; the returned event
    is set when a run reaches ``k``."""
    original = Transaction.checkpoint
    reached = threading.Event()

    def checkpoint(self: Transaction, done: int, total: int, phase: str = "", rows: Any = None) -> None:
        if done == k and not reached.is_set():
            reached.set()
            deadline = time.monotonic() + HOLD_S
            while not until() and time.monotonic() < deadline:
                time.sleep(0.02)
        original(self, done, total, phase, rows)

    monkeypatch.setattr(Transaction, "checkpoint", checkpoint)
    return reached


def in_thread(call: Callable[[], RunSummary]) -> tuple[threading.Thread, dict[str, RunSummary]]:
    """``call`` on a thread of this process, as the MCP server's thread pool runs a tool call; its result lands in
    the returned box under ``run``."""
    box: dict[str, RunSummary] = {}
    thread = threading.Thread(target=lambda: box.setdefault("run", call()), name="tool-call")
    thread.start()
    return thread, box


def start_record(world: World, plan_id: str, run_id: str, *, confirmed: bool = False, adapter: str = "mcp",
                 dut_instance: str | None = None) -> RunStart:
    """The start record (``run.json``) a run of ``plan_id`` writes before its transaction, as the executor builds it:
    the stored plan, the consent (``confirmed``: the plan summary echoed through ``adapter``), the client and the
    configuration files of ``world``."""
    service = world.service()
    plan = world.stored_plan(plan_id)
    bundle = service.config.get()
    status = service.executor.registry(bundle).get(plan.recipe_id).status
    via = ("run_confirmed_plan" if adapter == "mcp" else "cli --confirm") if confirmed else None
    return RunStart(run_id=run_id, plan=plan, recipe_status=status, backend="sim",
                    confirmed_summary=plan.summary if confirmed else None, confirmed_via=via,
                    client=ClientInfo(adapter=adapter), dut_instance=dut_instance,  # type: ignore[arg-type]
                    config_files=list(bundle.files.values()), software_version="test",
                    assumptions=["SIMULATED: test"], started_at=datetime.now(UTC))


def run_dir(world: World, run_id: str) -> Path:
    """The folder of ``run_id`` (finished or not)."""
    return world.runs_dir / run_id[1:5] / run_id[5:7] / run_id[7:9] / run_id


def progress_of(world: World, run_id: str) -> RunProgress | None:
    return read_progress(run_dir(world, run_id))


def manifest_of(world: World, run_id: str) -> RunManifest | None:
    path = run_dir(world, run_id) / MANIFEST_FILE
    return RunManifest.model_validate_json(path.read_text(encoding="utf-8")) if path.is_file() else None


def run_events(world: World, run_id: str) -> list[AuditEvent]:
    """The run's own audit events (``<run>/audit.jsonl``)."""
    path = run_dir(world, run_id) / "audit.jsonl"
    return [AuditEvent.from_json_line(line) for line in path.read_text(encoding="utf-8").splitlines()]


def sim_state_safe(world: World, scenario: str = SCENARIO) -> list[str]:
    """Why the persisted simulator state is not safe (empty when every output is off at 0 V)."""
    state = load_state_file(sim_state_file(world.state_dir, scenario))
    assert state is not None
    return [f"channel {ch}: {st.output_on} {st.voltage}" for ch, st in sorted(state.channels.items())
            if st.output_on or st.voltage != 0.0]


def assert_async_invariant(world: World, run_id: str, scenario: str = SCENARIO) -> RunManifest:
    """The global invariant after an asynchronous run ended: finalized with a cleanup that is verified (and the
    simulator safe) or the fault latch set with ``cleanup_unverified`` audited; DZ and CL after the last source
    command; no lock, no in-flight marker, no abort request left; a final progress record."""
    manifest = manifest_of(world, run_id)
    assert manifest is not None, "the run was not finalized"
    fault = world.state_dir / "fault.json"
    cleanup = manifest.cleanup
    assert cleanup is not None
    if cleanup.verified == "unverified":
        assert fault.is_file() and cleanup.latched_fault
        assert any(e.ev == "cleanup_unverified" for e in run_events(world, run_id))
    else:
        assert sim_state_safe(world, scenario) == []
        log = world.sim_log(scenario)
        sources = [r for r in log if r.source and r.outcome != "dropped"]
        if sources:
            after = {r.mnemonic for r in log if r.seq > sources[-1].seq and r.outcome == "ok"}
            assert {"DZ", "CL"} <= after, sorted(after)
    assert not marker_files(world.state_dir), "inflight marker left behind"
    assert not abort_files(world.state_dir), "abort request left behind"
    holder = world.state_dir / "locks"
    if holder.is_dir():
        assert not any(p.suffix == ".json" for p in holder.iterdir()), "lock sidecar left behind"
    progress = read_progress(run_dir(world, run_id))
    if manifest.plan.mode == "async":
        assert progress is not None and progress.state != "running", progress
    return manifest


def partial_rows(world: World, run_id: str) -> int:
    """Data rows in the run's ``partial.csv`` (0 without one)."""
    path = run_dir(world, run_id) / "partial.csv"
    if not path.is_file():
        return 0
    return max(0, len(path.read_text(encoding="utf-8").splitlines()) - 1)


SPAWN = multiprocessing.get_context("spawn")
CRASH_EXIT = 9


def crash_in_a_run_transaction(state_dir: str, ready: Any, before: bool = True) -> None:
    """Child (spawn): a harness run's transaction that suspended auto-calibration (``before`` as read, then
    ``CM 0``), drove the drain to 0.1 V and the gate to 1.2 V, saved the simulator state and died without any cleanup
    (exit 4)."""
    h = make_harness(Path(state_dir))
    tx = h.transaction(intent="crashing run")
    tx.__enter__()
    tx.driver.set_auto_calibration(before)
    tx.suspend_auto_calibration(tx.driver.auto_calibration())
    tx.driver.enable([GATE, DRAIN])
    tx.driver.force_v(DRAIN, 0.1, icomp=1e-3)
    tx.driver.force_v(GATE, 1.2, icomp=1e-5)
    hooks = state_hooks(h.session.transport)
    assert hooks is not None
    hooks.save_state()
    ready.set()
    os._exit(4)


def spawn_child(target: Callable[..., None], state_dir: Path, *args: Any, code: int = 4) -> None:
    """Run ``target(str(state_dir), ready, *args)`` in a ``spawn`` child (as on Windows); it must set ``ready`` and exit
    with ``code``."""
    ready = SPAWN.Event()
    child = SPAWN.Process(target=target, args=(str(state_dir), ready, *args))
    child.start()
    child.join(60)
    assert ready.is_set() and child.exitcode == code


def spawn_and_wait(world: World, target: Callable[..., None], *args: Any, timeout_s: float = 180.0) -> str:
    """Run ``target(pickled world, report, *args)`` in a ``spawn`` child (as on Windows) over a copy of ``world``
    without its open executors and services; the child must write to ``report`` and die with ``os._exit(CRASH_EXIT)``,
    i.e. without any cleanup. Returns what it wrote."""
    pickled, report = world.root / "child-world.pkl", world.root / "child-run.txt"
    pickled.write_bytes(pickle.dumps(dataclasses.replace(world, executors=[], services=[])))
    report.unlink(missing_ok=True)
    child = SPAWN.Process(target=target, args=(str(pickled), str(report), *args))
    child.start()
    child.join(timeout_s)
    found = report.read_text(encoding="utf-8") if report.is_file() else None
    assert child.exitcode == CRASH_EXIT and found is not None, (child.exitcode, found)
    return found


def sim_auto_calibration(state_dir: Path, scenario: str) -> bool:
    """The auto-calibration switch of the persisted simulator state of ``scenario``."""
    state = load_state_file(sim_state_file(state_dir, scenario))
    assert state is not None
    return state.auto_calibration


def _crash_child(pickled: str, report: str, request: dict[str, Any], checkpoints: int) -> None:
    """Child target (spawn): start ``request`` asynchronously through an MCP-adapter service of the pickled world, wait
    until the run has passed ``checkpoints`` checkpoints (outputs on, simulator state saved), write its run id to
    ``report`` and die without any cleanup."""
    world = pickle.loads(Path(pickled).read_bytes())
    service = world.service(adapter="mcp")
    started = service.run_plan(service.validate_plan(**request).plan_id or "")
    run_id = started.run_id or ""
    if started.outcome != "running":
        Path(report).write_text(f"not started: {started.outcome} {started.message}", encoding="utf-8")
        os._exit(3)

    def passed() -> bool:
        progress = progress_of(world, run_id)
        return progress is not None and progress.done >= checkpoints

    wait_for(passed, timeout_s=120)
    time.sleep(1.2)  # a checkpoint saved the simulator state with the outputs on (at most one save per second)
    Path(report).write_text(run_id, encoding="utf-8")
    os._exit(CRASH_EXIT)  # no cleanup, no finalize: codex-cli ending its MCP server at a turn end, Task Manager


def crash_inside_an_async_run(world: World, request: dict[str, Any] | None = None, *, checkpoints: int = 2) -> str:
    """Run ``request`` (default ``IDVD_LONG``; an asynchronous plan of tier ok) in a ``spawn`` child process over
    ``world`` (a ``timed_world`` with a scaled timing) that dies with ``os._exit`` once the run passed ``checkpoints``
    checkpoints; returns the run id. Left behind, as after a hard kill: the run's in-flight marker, the outputs on in
    the persisted simulator state, no manifest."""
    run_id = spawn_and_wait(world, _crash_child, request or IDVD_LONG, checkpoints)
    assert run_id.startswith("S"), run_id
    return run_id


# -- aborting a run at a checkpoint ----------------------------------------------------------------------------------


def abort_at(monkeypatch: pytest.MonkeyPatch, world: World, k: int, *, run_id: Callable[[], str | None] = lambda: None,
             reason: str = "test abort") -> list[datetime]:
    """Write an abort request (as another process would) when the run reaches checkpoint ``k``."""
    original = Transaction.checkpoint
    written: list[datetime] = []

    def checkpoint(self: Transaction, done: int, total: int, phase: str = "", rows: Any = None) -> None:
        if done == k and not written:
            abort = AbortFile(world.state_dir, self._session.transport.resource)  # as another process writes it
            written.append(abort.request(reason, adapter="cli", run_id=run_id()).requested_at)
        original(self, done, total, phase, rows)

    monkeypatch.setattr(Transaction, "checkpoint", checkpoint)
    return written
