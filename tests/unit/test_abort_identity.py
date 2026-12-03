"""A stop request is honoured by identity, never by wall-clock time, and each resource has its own abort file
(``session/abort.py``; review-v3 T12, T99).

What must hold:

- A run ignores exactly the request that was already in its resource's abort file when it started (a writer that died
  before withdrawing it) and honours every later request addressed to it or to any run, whatever its time stamp says:
  a clock stepped back (time synchronisation on an offline lab PC, a human setting the clock) or forward changes
  nothing. Requests for another run are ignored, never deleted by a reader.
- An unreadable abort file is a request (fail safe), except the very file the run found at its start while it is
  unchanged (same modification stamp); a rewrite of it is a new request.
- One abort file per instrument resource (``abort-<resource slug>.json``, the slug of the lock and the marker): a
  request for one resource never stops a run of another resource on the same data folder, and two spellings of one
  GPIB instrument share the file.
- End to end: with the clock 10 minutes behind, ``safe_shutdown`` in the run's own server still cancels a synchronous
  and an asynchronous run at their next checkpoint (repro of review report R8: the run completed 5/5).
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import b1500_test_agent.session.abort as abort_module
from b1500_test_agent.session import AbortFile, AbortWatch, RunCancelled, abort_path
from b1500_test_agent.session.abort import CORRUPT_ID
from tests.support.async_runs import (
    IDVD_LONG,
    SCENARIO,
    assert_async_invariant,
    hold_at,
    idvd_long,
    in_thread,
    timed_world,
)
from tests.support.world import World, abort_files, make_world

RUN = "S20261202T010203Z-abcd"
SIM = "SIM::nmos_basic"


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    w = make_world(tmp_path)
    yield w
    for service in w.services:
        service.close()
    for executor in w.executors:
        executor.close()


# -- identity ----------------------------------------------------------------------------------------------------------


def test_the_request_found_at_the_start_is_ignored_every_later_one_honoured(tmp_path: Path) -> None:
    file = AbortFile(tmp_path, SIM)
    stale = file.request("left by a dead writer", adapter="cli")
    watch = AbortWatch(file, run_id=RUN)
    assert watch.stale == stale and watch.pending() is None
    watch.check()  # nothing applies
    assert file.read() == stale  # never deleted by a reader
    behind = file.request("clock 10 min behind", adapter="mcp", now=datetime.now(UTC) - timedelta(minutes=10))
    assert behind.requested_at < stale.requested_at
    with pytest.raises(RunCancelled) as caught:
        watch.check()
    assert caught.value.request == behind
    assert watch.consume() and file.read() is None


@pytest.mark.parametrize("offset", [timedelta(minutes=-10), timedelta(0), timedelta(minutes=10), timedelta(days=-365)])
def test_a_later_request_is_honoured_whatever_its_stamp(tmp_path: Path, offset: timedelta) -> None:
    file = AbortFile(tmp_path, SIM)
    watch = AbortWatch(file, run_id=RUN)
    assert watch.stale is None and watch.pending() is None
    request = file.request("stop", adapter="cli", now=datetime.now(UTC) + offset)
    assert watch.pending() == request


def test_requests_for_another_run_are_ignored_and_kept(tmp_path: Path) -> None:
    file = AbortFile(tmp_path, SIM)
    watch = AbortWatch(file, run_id=RUN)
    other = file.request("for another run", adapter="cli", run_id="S20261202T000000Z-0000")
    assert watch.pending() is None and file.read() == other
    mine = file.request("mine", adapter="cli", run_id=RUN)
    assert watch.pending() == mine


def test_an_unreadable_file_found_at_the_start_is_ignored_until_it_is_rewritten(tmp_path: Path) -> None:
    file = AbortFile(tmp_path, SIM)
    file.path.write_text("{not json", encoding="utf-8")
    os.utime(file.path, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    watch = AbortWatch(file, run_id=RUN)
    assert watch.stale is not None and watch.stale.id == CORRUPT_ID and watch.pending() is None
    os.utime(file.path, ns=(1_700_000_001_000_000_000, 1_700_000_001_000_000_000))  # written again: a new request
    request = watch.pending()
    assert request is not None and request.id == CORRUPT_ID and "corrupt" in request.reason


def test_an_unreadable_file_after_the_start_is_a_request(tmp_path: Path) -> None:
    file = AbortFile(tmp_path, SIM)
    watch = AbortWatch(file, run_id=RUN)
    file.path.write_bytes(b'{"id": "\xff"}')
    request = watch.pending()
    assert request is not None and request.id == CORRUPT_ID and "not UTF-8" in request.reason


# -- one file per resource -------------------------------------------------------------------------------------------


def test_each_resource_has_its_own_abort_file(tmp_path: Path) -> None:
    sim, visa = AbortFile(tmp_path, SIM), AbortFile(tmp_path, "GPIB0::17::INSTR")
    assert (sim.path.name, visa.path.name) == ("abort-sim-nmos_basic.json", "abort-gpib0-17-instr.json")
    watch_sim, watch_visa = AbortWatch(sim, run_id=RUN), AbortWatch(visa, run_id="H20261202T010203Z-abcd")
    request = visa.request("stop the hardware run", adapter="cli")  # run_id None: whichever run of that resource
    assert watch_sim.pending() is None and watch_visa.pending() == request
    assert sim.read() is None


def test_two_spellings_of_one_gpib_instrument_share_the_abort_file(tmp_path: Path) -> None:
    long_form, short_form = AbortFile(tmp_path, "GPIB0::17::INSTR"), AbortFile(tmp_path, "GPIB0::17")
    assert long_form.path == short_form.path == abort_path(tmp_path, "gpib::17")
    watch = AbortWatch(long_form, run_id=RUN)
    request = short_form.request("stop", adapter="mcp")
    assert watch.pending() == request


# -- end to end: the clock behind --------------------------------------------------------------------------------------


class _ClockBehind(datetime):
    """``datetime`` whose ``now`` runs 10 minutes behind: the stamp of a request written after a clock step back."""

    @classmethod
    def now(cls, tz: Any = None) -> Any:  # type: ignore[override]
        return datetime.now(tz) - timedelta(minutes=10)


@pytest.mark.full
@pytest.mark.parametrize("mode", ["sync", "async"])
def test_safe_shutdown_with_the_clock_behind_still_cancels_the_run(
        world: World, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    timed_world(world)
    service = world.service(adapter="mcp")
    plan = service.validate_plan(**(IDVD_LONG if mode == "async" else idvd_long(vg_points=5)))
    assert plan.resolved is not None and plan.resolved.mode == mode
    reached = hold_at(monkeypatch, 2, until=lambda: bool(abort_files(world.state_dir)))
    if mode == "sync":
        thread, box = in_thread(lambda: service.run_plan(plan.plan_id or ""))
    else:
        started = service.run_plan(plan.plan_id or "")
        assert started.outcome == "running"
    assert reached.wait(30)
    monkeypatch.setattr(abort_module, "datetime", _ClockBehind)  # the clock stepped back while the run ran
    result = service.safe_shutdown("stop it now")
    if mode == "sync":
        thread.join(30)
        run = box["run"]
    else:
        job = service.executor.runner.last()
        assert job is not None and job.wait(30) and job.result is not None
        run = job.result
    assert (run.outcome, run.error_code, run.cleanup_verified) == ("cancelled", "run_cancelled", "sim_state")
    assert result.ok and result.cancelled_run == run.run_id
    manifest = assert_async_invariant(world, run.run_id or "", SCENARIO)
    assert "stop it now" in manifest.message
