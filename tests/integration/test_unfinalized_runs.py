"""Runs that do not end normally: a crashed run is archived from its start record by the recovery, a run whose
archive fails says so, the correction store is written under the lock, ``partial.csv`` appends leave no gap and
``get_run`` never promises what nothing keeps."""

from __future__ import annotations

from typing import Any

import pandas as pd
import pytest

import b1500_test_agent.catalog.finishing as finishing_module
from b1500_test_agent.archive.runfiles import read_partial
from b1500_test_agent.archive.store import RunFolder, RunStore
from b1500_test_agent.models.run import RunManifest
from b1500_test_agent.session import RunControl
from b1500_test_agent.session.inflight import InflightMarker, marker_files, marker_path, write_inflight
from tests.support.async_runs import (
    IDVD_LONG,
    crash_inside_an_async_run,
    manifest_of,
    run_dir,
    start_record,
    timed_world,
)
from tests.support.world import IDVG, World

IDVD_ROWS = 21 * 40
"""Rows of ``IDVD_LONG`` (21 gate steps of 40 drain points)."""


# -- a crashed run --------------------------------------------------------------------------------------------------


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
    assert [r.run_id for r in service.list_runs().runs] == [run_id]


def test_a_run_whose_archive_cannot_be_written_says_so(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def full_disk(self: RunFolder, manifest: RunManifest) -> RunManifest:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(RunFolder, "finalize", full_disk)
    service = world.service()
    result = service.run_plan(service.validate_plan(**IDVG).plan_id or "")
    assert result.outcome == "failed" and "could NOT be archived" in result.message, result.message
    assert result.cleanup_verified == "sim_state" and manifest_of(world, result.run_id or "") is None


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
    assert not marker_files(world.state_dir)
    assert any(e.data and e.data.get("label") == "orphan_finalize_failed" for e in world.audit_events())
    assert service.run_plan(service.validate_plan(**IDVG).plan_id or "").outcome == "completed"


# -- the correction store under the instrument lock ------------------------------------------------------------------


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


# -- partial.csv append failures leave no gap ------------------------------------------------------------------------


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

    def flaky(self: RunFolder, rows: pd.DataFrame, policy: Any = None) -> int:
        calls.append(len(rows))
        if len(calls) == 2:
            if torn:
                original(self, rows.iloc[: len(rows) // 2], policy)
            raise PermissionError(13, "The process cannot access the file because it is being used by another "
                                      "process")
        return original(self, rows, policy)

    monkeypatch.setattr(RunFolder, "append_partial", flaky)
    service = world.service(adapter="mcp")
    started = service.run_plan(service.validate_plan(**IDVD_LONG).plan_id or "")
    final = service.follow_run(started.run_id or "")
    run_id = started.run_id or ""
    assert final is not None and len(calls) >= 3
    steps = _steps(world, run_id)
    assert steps == sorted(set(steps)) and len(steps) == IDVD_ROWS  # no gap, no duplicate
    assert final.outcome == "completed_with_flags", final.message
    assert "1 progress.json/partial.csv write failure(s)" in final.message and "not in partial.csv" not in final.message


def test_rows_no_attempt_could_write_are_named_in_the_result(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    timed_world(world)

    def locked(self: RunFolder, rows: pd.DataFrame, policy: Any = None) -> int:
        raise PermissionError(13, "partial.csv is open in Excel")

    monkeypatch.setattr(RunFolder, "append_partial", locked)
    service = world.service(adapter="mcp")
    started = service.run_plan(service.validate_plan(**IDVD_LONG).plan_id or "")
    final = service.follow_run(started.run_id or "")
    assert final is not None and final.outcome == "completed_with_flags", final.message
    assert f"{IDVD_ROWS} row(s) are not in partial.csv" in final.message
    assert (run_dir(world, started.run_id or "") / "data.csv").is_file()  # the run table is complete


# -- get_run never promises what nothing keeps -------------------------------------------------------------------------


def test_get_run_of_a_folder_nothing_holds_promises_no_archive(world: World) -> None:
    """A folder with its start record and no marker: ``get_run`` promises no recovery."""
    service = world.service()
    plan = service.validate_plan(**IDVG)
    folder = RunStore(world.runs_dir).create("sim")
    folder.write_start(start_record(world, plan.plan_id or "", folder.run_id))
    detail = service.get_run(folder.run_id)
    assert detail.ok and detail.run is None
    assert "nothing will archive it" in detail.message and "recorded no measurement" in detail.message
    assert "recovery" not in detail.message and not any("safe_shutdown" in s for s in detail.next_steps)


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
    assert not list(world.runs_dir.glob("*/*/*/*"))
