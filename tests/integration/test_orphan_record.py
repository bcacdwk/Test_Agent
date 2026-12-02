"""The run start record ``run.json`` and the consent record of runs whose process died (review-v3 T16: R5-4, R12-5;
``models/run.py`` ``RunStart``, ``catalog/{executor,finishing,running}.py``).

Every run writes ``run.json`` before its transaction (the plan as the admission checked it: tier, summary, rules,
plan id, label; the echoed consent and how it came; the client; the DUT instance and geometry; the configuration
files) and completes it with the snapshot (identity, inventory, persistent settings) and the pre-execute report before
the kind sources anything. The manifest is built from it, also when the run's process died: a validation of the same
request after the kill rewrites the stored plan's tier and summary (they are outside its hash), and the archive must
still say what the human approved (r6: before, the manifest said tier ``blocked`` with a summary nobody saw). A
running run of another process is shown from it too.

The killed run runs in a ``spawn`` child (as on Windows) that dies with ``os._exit``: no cleanup, no finalize.
"""

from __future__ import annotations

import dataclasses
import multiprocessing
import os
import pickle
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.archive.store import RunFolder, RunStore
from b1500_test_agent.catalog.planner import PlanStore
from b1500_test_agent.models.run import RunStart
from b1500_test_agent.service.common import ENV_SESSION_TAG
from tests.integration.async_helpers import (
    hold_at,
    idvd_long,
    in_thread,
    manifest_of,
    progress_of,
    run_dir,
    timed_world,
    wait_for,
)
from tests.integration.helpers import IDVG, World

SPAWN = multiprocessing.get_context("spawn")
KILLED = 9
CONFIRMED = idvd_long(vg_stop=3.5)
"""An asynchronous ``mosfet.idvd`` whose gate exceeds the DUT profile: ``needs_confirmation`` (``dut_envelope``)."""


def _confirm_then_die(pickled: str, report: str) -> None:
    """Child (spawn): the human's consent to ``CONFIRMED`` through the MCP tools of a tagged harness session, a run
    with a DUT instance, then death mid-run (two checkpoints done, outputs on)."""
    os.environ[ENV_SESSION_TAG] = "s-r6"
    world = pickle.loads(Path(pickled).read_bytes())
    service = world.service(adapter="mcp")
    plan = service.validate_plan(**CONFIRMED, label="wafer 7")
    started = service.run_confirmed_plan(plan.plan_id or "", summary=plan.summary or "", dut_instance="W7-D3")
    Path(report).write_text("\n".join([started.run_id or "", plan.tier or "", plan.summary or "",
                                       started.outcome]), encoding="utf-8")

    def passed() -> bool:
        progress = progress_of(world, started.run_id or "")
        return progress is not None and progress.done >= 2

    wait_for(passed, timeout_s=120)
    time.sleep(1.2)  # a checkpoint saved the simulator state with the outputs on
    os._exit(KILLED)


def test_r6_a_killed_confirmed_run_keeps_the_consent_given_at_its_start(world: World) -> None:
    timed_world(world, timing="scaled(0.05)")
    pickled, report = world.root / "r6-world.pkl", world.root / "r6-run.txt"
    pickled.write_bytes(pickle.dumps(dataclasses.replace(world, executors=[], services=[])))
    child = SPAWN.Process(target=_confirm_then_die, args=(str(pickled), str(report)))
    child.start()
    child.join(180)
    assert child.exitcode == KILLED, child.exitcode
    run_id, tier, approved, outcome = report.read_text(encoding="utf-8").split("\n")
    assert (tier, outcome) == ("needs_confirmation", "running") and "dut_envelope" in approved

    service = world.service(adapter="mcp")
    again = service.validate_plan(**CONFIRMED, label="wafer 7")  # the same request: same plan id, file rewritten
    assert again.tier == "blocked" and again.summary != approved, again.message  # R-FAULT-01: the stale marker
    stored = PlanStore(world.state_dir).load(again.plan_id or "")
    assert stored.tier == "blocked" and stored.summary != approved
    listed = service.list_runs()
    assert listed.total == 0  # still inside its transaction: the recovery archives it
    assert service.safe_shutdown("next turn").ok

    manifest = manifest_of(world, run_id)
    assert manifest is not None and manifest.outcome == "aborted" and manifest.plan.plan_id == again.plan_id
    assert manifest.tier == "needs_confirmation" and manifest.plan.tier == "needs_confirmation"
    assert manifest.confirmed_summary == approved == manifest.plan.summary
    assert manifest.confirmed_via == "run_confirmed_plan"
    assert manifest.dut_instance == "W7-D3" and manifest.plan.request.label == "wafer 7"
    assert manifest.client.adapter == "mcp" and manifest.client.session_tag == "s-r6"
    assert manifest.identity is not None and manifest.identity.model == "B1500A"
    assert manifest.inventory is not None and manifest.persistent_settings
    assert {f.key for f in manifest.config_files} >= {"settings", "station", "policy", "pinmaps/mosfet-4t"}
    assert [r.phase for r in manifest.rules] == ["plan", "pre_execute"]
    assert manifest.dut_geometry is not None or "duts/nmos-generic" in {f.key for f in manifest.config_files}
    assert any(a.startswith("SIMULATED") for a in manifest.assumptions)
    assert "inside its transaction" in manifest.message
    [entry] = [r for r in service.list_runs().runs if r.run_id == run_id]
    assert (entry.tier, entry.dut_instance, entry.label) == ("needs_confirmation", "W7-D3", "wafer 7")
    detail = service.get_run(run_id)
    assert detail.run is not None and detail.run.plan_summary == approved
    assert detail.run.confirmed_via == "run_confirmed_plan"


def test_the_start_record_holds_what_the_run_started_with(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_SESSION_TAG, "s-start")
    service = world.service(adapter="mcp")
    plan = service.validate_plan(**IDVG, params={"vg_stop": 2.5}, label="die batch 4")
    result = service.run_confirmed_plan(plan.plan_id or "", summary=plan.summary or "", dut_instance="W4-D1") \
        if plan.tier == "needs_confirmation" else service.run_plan(plan.plan_id or "", dut_instance="W4-D1")
    assert result.ok, result.message
    folder = run_dir(world, result.run_id or "")
    start = RunStart.model_validate_json((folder / "run.json").read_text(encoding="utf-8"))
    manifest = manifest_of(world, result.run_id or "")
    assert manifest is not None
    assert (start.run_id, start.plan.plan_id, start.plan.tier, start.plan.summary) == (
        manifest.run_id, plan.plan_id, plan.tier, plan.summary)
    assert start.plan.request.label == "die batch 4" and start.dut_instance == "W4-D1"
    assert start.client.adapter == "mcp" and start.client.session_tag == "s-start"
    assert (start.confirmed_summary, start.confirmed_via) == (manifest.confirmed_summary, manifest.confirmed_via)
    assert start.identity == manifest.identity and start.identity is not None
    assert start.inventory == manifest.inventory and start.persistent_settings == manifest.persistent_settings
    assert start.config_files == manifest.config_files and start.config_files
    assert start.plan.hashes == manifest.hashes and set(start.plan.hashes) >= {"station", "policy", "pin_map"}
    assert start.pre_execute is not None and start.rules == manifest.rules
    assert start.software_version == manifest.software_version
    assert manifest.files["run.json"]  # the archived record is the file as finalized


def test_a_running_run_is_shown_as_approved_whatever_the_plan_store_says(world: World,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """R5-4's "same root": ``get_run`` and ``list_runs`` of a running run read its start record, not the plan store,
    whose tier and summary a later validation of the same request rewrites (here: rewritten by hand)."""
    timed_world(world)
    release = threading.Event()
    reached = hold_at(monkeypatch, 3, release.is_set)
    runner = world.service(adapter="mcp")
    plan = runner.validate_plan(**CONFIRMED)
    assert plan.tier == "needs_confirmation" and plan.summary
    thread, box = in_thread(lambda: runner.executor.run(plan.plan_id or "", confirmed_summary=plan.summary,
                                                        dut_instance="W9-D9", client=runner._client()))
    try:
        assert reached.wait(60)
        store = PlanStore(world.state_dir)
        stored = store.load(plan.plan_id or "")
        store.save(stored.model_copy(update={"summary": "a summary nobody approved"}))
        assert store.load(plan.plan_id or "").summary == "a summary nobody approved"
        other = world.service()  # another process's view: the marker, the held lock, the run folder
        active = other.executor.active_run(other.config.get())
        assert active is not None and active.plan is not None and active.plan.summary == plan.summary
        assert active.dut_instance == "W9-D9" and active.confirmed_via == "run_confirmed_plan"
        detail = runner.get_run(active.run_id)
        assert detail.run is not None and detail.run.plan_summary == plan.summary and detail.run.tier == plan.tier
        assert [r.tier for r in other.list_runs(status="running").runs] == [plan.tier]
    finally:
        release.set()
        thread.join(60)
    started = box["run"]
    assert started.outcome == "running", started.message
    final = runner.follow_run(started.run_id or "")
    assert final is not None and final.ok and final.summary == plan.summary, final.message


# -- the start record is written before anything is sent ---------------------------------------------------------------


def test_a_start_record_that_cannot_be_written_stops_the_run_before_the_instrument(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def full_disk(self: RunFolder, start: Any) -> Path:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(RunFolder, "write_start", full_disk)
    service = world.service()
    plan = service.validate_plan(**IDVG)
    before = world.io_marker()
    result = service.run_plan(plan.plan_id or "")
    assert not result.ok and result.outcome == "failed" and "No space left" in result.message, result.message
    assert world.io_marker()[:3] == before[:3]  # nothing sent, no transport event, no run folder


def test_a_start_record_that_cannot_be_completed_stops_the_run_before_any_source(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    original = RunFolder.write_start
    calls: list[int] = []

    def second_fails(self: RunFolder, start: RunStart) -> Path:
        calls.append(1)
        if len(calls) == 2:
            raise OSError(28, "No space left on device")
        return original(self, start)

    monkeypatch.setattr(RunFolder, "write_start", second_fails)
    service = world.service()
    result = service.run_plan(service.validate_plan(**IDVG).plan_id or "")
    assert result.outcome == "failed" and result.cleanup_verified == "sim_state", result.message
    assert not [r for r in world.sim_log() if r.source]  # the snapshot ran; the kind never started
    manifest = manifest_of(world, result.run_id or "")
    assert manifest is not None and manifest.identity is not None  # step 6 still has the snapshot
    stored = RunStore(world.runs_dir).open(result.run_id or "").start()
    assert stored is not None and stored.identity is None and stored.pre_execute is None  # the first record stays
