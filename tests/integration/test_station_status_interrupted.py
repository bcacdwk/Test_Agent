"""What the agent is told when the station may still be sourcing, and the admission checks behind it
(``service/status.py``, ``rules/builtin/core.py`` ``fault_next_steps``, ``service/shutdown.py``,
``session/transaction.py``; review-v3 T11, T44, T67, T68).

What must hold:

- **An interrupted transaction is never ``ok``.** This resource's own in-flight marker with nothing holding the lock
  (a process died inside its transaction: its cleanup never ran), or outputs on in a fresh snapshot while no run holds
  the instrument (a crash, or another program): ``station_status`` answers ``fault`` / ``interrupted_run`` and its
  first next step is ``safe_shutdown`` (runbook ``async-run-interrupted``), not "list_recipes". After the shutdown the
  station is ``ok`` again.
- **A plan or run blocked by R-FAULT-01 (fault latched, unrecovered marker) leads to ``safe_shutdown``**, then skill
  ``b1500-debug``, never to "offer an in-envelope alternative"; other blocks keep that advice.
- **The shutdown names a run by how it ended**: ``cancelled_run`` and "cancelled run" only for a cancelled one.
- **``safe_shutdown`` is never gated by its own arguments:** the MCP call without a reason returns the shutdown's
  result envelope and is audited.
- **A fault latched between a run's plan-phase checks and its lock refuses the run** (the latch is re-checked under the
  instrument lock): ``fault_latched``, nothing sent; the run is archived ``refused`` with only its lock events.

Repro r3b of the review (report R5): after a killed asynchronous run the next process's ``station_status`` said
``ok`` with "list_recipes, then validate_plan" while its own marker was stale and outputs 3 and 4 were on.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import b1500_test_agent.service.shutdown as shutdown_module
from b1500_test_agent.models.audit import BUS_EVENTS, TRANSPORT_EVENTS, AuditEvent
from b1500_test_agent.models.run import LockHolder
from b1500_test_agent.rules.builtin.core import FAULT_NEXT_STEP
from b1500_test_agent.service.shutdown import _stopped_text
from b1500_test_agent.service.status import INTERRUPTED_STEP
from b1500_test_agent.session import FaultLatch, InflightMarker, InstrumentLock
from b1500_test_agent.session.inflight import marker_files, marker_path, write_inflight
from b1500_test_agent.transport.audit import NullAuditSink
from b1500_test_agent.transport.sim.state import load_state_file, save_state_file, sim_state_file
from tests.adapters.helpers import call_tools, mcp_server
from tests.integration.async_helpers import (
    crash_inside_an_async_run,
    manifest_of,
    sim_state_safe,
    timed_world,
)
from tests.integration.helpers import IDVG, World, make_world


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    w = make_world(tmp_path)
    yield w
    for service in w.services:
        service.close()
    for executor in w.executors:
        executor.close()


def stale_marker(world: World, run: str | None = None) -> None:
    """This resource's marker of a transaction whose process died (nothing holds the lock)."""
    resource = "SIM::nmos_basic"
    write_inflight(marker_path(world.state_dir, resource),
                   InflightMarker(tx="T20261202T000000Z-dead", run=run, intent="crashed transaction",
                                  resource=resource, backend="sim", pid=999_999, host="lab-pc", adapter="mcp",
                                  since=datetime.now(UTC)))


# -- r3b: station_status after a crash ---------------------------------------------------------------------------------


def test_station_status_after_a_crashed_run_is_interrupted_run_until_safe_shutdown(world: World) -> None:
    timed_world(world, timing="scaled(0.05)")
    run_id = crash_inside_an_async_run(world)
    service = world.service(adapter="mcp")  # the next session's server
    status = service.station_status()
    assert (status.ok, status.status, status.error_code) == (False, "fault", "interrupted_run"), status.message
    assert status.inflight_marker and status.active_run is None and status.lock_holder is None
    assert f"INTERRUPTED: run {run_id}" in status.message and "outputs may be on" in status.message
    assert status.outputs_on and set(status.outputs_on) <= {3, 4}, status.outputs_on
    assert status.next_steps[0] == INTERRUPTED_STEP
    assert "safe_shutdown" in INTERRUPTED_STEP and "async-run-interrupted" in INTERRUPTED_STEP
    assert not any(s.startswith("list_recipes") for s in status.next_steps)
    result = service.safe_shutdown("interrupted run")
    assert result.ok and result.cleanup is not None and result.cleanup.verified == "sim_state"
    assert not marker_files(world.state_dir) and sim_state_safe(world) == []
    manifest = manifest_of(world, run_id)
    assert manifest is not None and manifest.outcome == "aborted"
    again = service.station_status()
    assert (again.ok, again.status, again.error_code) == (True, "ok", None), again.message
    assert again.outputs_on == [] and not again.inflight_marker


def test_outputs_left_on_without_a_run_are_interrupted_run(world: World) -> None:
    service = world.service(adapter="mcp")
    assert service.station_status().status == "ok"  # creates the persisted simulator state
    path = sim_state_file(world.state_dir, "nmos_basic")
    state = load_state_file(path)
    assert state is not None
    for ch in (3, 4):  # what a run killed without a marker, or another program, leaves behind
        state.channels[ch].output_on, state.channels[ch].voltage = True, 1.0
    save_state_file(path, state)
    status = service.station_status()
    assert (status.ok, status.status, status.error_code) == (False, "fault", "interrupted_run"), status.message
    assert status.outputs_on == [3, 4] and not status.inflight_marker
    assert "OUTPUTS ON while no run holds the instrument: channels [3, 4]" in status.message
    assert "safe_shutdown" in status.next_steps[0]
    cached = service.station_status(refresh=False)  # a cached snapshot can predate the last cleanup: no alarm
    assert cached.live == "cached" and cached.status == "ok" and cached.outputs_on == [3, 4]
    assert service.safe_shutdown("outputs on").ok
    assert service.station_status().status == "ok"


def test_a_stale_marker_without_a_run_is_interrupted_too(world: World) -> None:
    stale_marker(world)
    status = world.service().station_status(refresh=False)
    assert (status.status, status.error_code) == ("fault", "interrupted_run")
    assert "INTERRUPTED: transaction T20261202T000000Z-dead" in status.message
    assert status.next_steps == [INTERRUPTED_STEP]


def test_a_held_lock_is_no_interrupted_run(world: World) -> None:
    """A marker whose lock is held belongs to a transaction that is still running (another process): not stale."""
    stale_marker(world)
    lock = InstrumentLock(world.state_dir, "SIM::nmos_basic")
    with lock.acquire(LockHolder(pid=4242, host="lab-pc", adapter="cli", since=datetime.now(UTC))):
        status = world.service(lock_timeout_s=0.2).station_status(refresh=False)
    assert status.error_code != "interrupted_run" and status.inflight_marker


# -- R-FAULT-01 blocks lead to safe_shutdown --------------------------------------------------------------------------


@pytest.mark.parametrize("cause", ["marker", "latch"])
def test_a_plan_blocked_by_r_fault_01_leads_to_safe_shutdown(world: World, cause: str) -> None:
    service = world.service(adapter="mcp")
    earlier = service.validate_plan(**IDVG)
    assert earlier.tier == "ok"
    if cause == "marker":
        stale_marker(world)
    else:
        FaultLatch(world.state_dir, audit=NullAuditSink(), backend="sim").write("cleanup unverified (test)", None)
    validated = service.validate_plan(**IDVG)
    assert validated.status == "blocked" and any(f.rule_id == "R-FAULT-01" for f in validated.findings)
    assert validated.next_steps[0] == FAULT_NEXT_STEP
    run = service.run_plan(earlier.plan_id or "")
    assert (run.status, run.error_code) == ("blocked", "blocked_by_rules") and run.next_steps[0] == FAULT_NEXT_STEP
    assert "safe_shutdown" in FAULT_NEXT_STEP and "b1500-debug" in FAULT_NEXT_STEP
    assert world.sim_log() == []


def test_other_blocks_keep_the_alternative_advice(world: World) -> None:
    blocked = world.service().validate_plan(**IDVG, params={"vg_stop": 41.0})  # beyond the DUT and hard limits
    assert blocked.status == "blocked" and not any(f.rule_id == "R-FAULT-01" for f in blocked.findings)
    assert blocked.next_steps[0].startswith("explain the blocking findings")


# -- the shutdown result by outcome, the MCP call without a reason -------------------------------------------------


def test_the_shutdown_names_a_run_cancelled_only_when_it_was() -> None:
    assert _stopped_text("run S1 (2/5)", ("cancelled", "sim_state")) == (
        "cancelled run S1 (2/5) (cancelled, cleanup sim_state)")
    for outcome in ("completed", "completed_with_flags", "failed", "aborted"):
        text = _stopped_text("run S1 (5/5)", (outcome, "lop"))
        assert text == f"run S1 (5/5) ended before the stop request took effect ({outcome}, cleanup lop)"
        assert "cancelled" not in text
    unknown = _stopped_text("run S1 (starting)", None)
    assert unknown == "asked run S1 (starting) to stop (its outcome is not archived yet)"


def test_another_processs_stopped_run_is_named_once_its_archive_appears(monkeypatch: pytest.MonkeyPatch) -> None:
    """Another process's run archives after it released the instrument: the shutdown waits (bounded) for its manifest
    before it words the result, and says "asked to stop" when none appears in time."""
    found: list[tuple[str, str] | None] = [None, None, ("cancelled", "sim_state")]
    monkeypatch.setattr(shutdown_module, "_archived_outcome", lambda bundle, run_id: found.pop(0))
    assert shutdown_module._await_archived(None, "S1", wait_s=5.0) == ("cancelled", "sim_state")  # type: ignore[arg-type]
    monkeypatch.setattr(shutdown_module, "_archived_outcome", lambda bundle, run_id: None)
    t0 = time.monotonic()
    assert shutdown_module._await_archived(None, "S1", wait_s=0.3) is None  # type: ignore[arg-type]
    assert 0.3 <= time.monotonic() - t0 < 2.0


def test_safe_shutdown_without_a_reason_over_mcp_returns_its_envelope_and_is_audited(world: World) -> None:
    (result,) = call_tools(mcp_server(world), [("safe_shutdown", {})])
    assert (result["ok"], result["status"], result["backend"]) == (True, "ok", "sim"), result
    assert result["cleanup"]["verified"] == "sim_state" and result["next_steps"] == []
    calls = [e for e in world.audit_events() if e.ev == "tool_call" and e.data and e.data["tool"] == "safe_shutdown"]
    assert len(calls) == 1 and calls[0].data is not None and calls[0].data["status"] == "ok"
    requested = [e for e in world.audit_events() if e.ev in ("abort_requested",)]
    assert requested == []
    lock_events = [e for e in world.audit_events() if e.ev == "lock_acquired"]
    assert lock_events and (lock_events[-1].intent or "").startswith("safe_shutdown: no reason given")


# -- the fault latch re-checked under the lock -------------------------------------------------------------------------


def test_a_fault_latched_between_the_plan_checks_and_the_lock_refuses_the_run(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another process latches the fault after this run passed its plan-phase rules (no fault then) and while it waits
    for the instrument lock: the transaction reads the latch again under the lock and refuses, nothing is sent."""
    service = world.service(adapter="mcp")
    plan = service.validate_plan(**IDVG)
    assert plan.tier == "ok"
    original = InstrumentLock.acquire
    latched: list[bool] = []

    def acquire(self: InstrumentLock, holder: Any, *, timeout_s: float = 5.0) -> Any:
        if not latched:  # the other process's unverified cleanup latches meanwhile
            latched.append(True)
            FaultLatch(world.state_dir, audit=NullAuditSink(), backend="sim").write("latched by another process",
                                                                                    None)
        return original(self, holder, timeout_s=timeout_s)

    monkeypatch.setattr(InstrumentLock, "acquire", acquire)
    run = service.run_plan(plan.plan_id or "")
    assert latched and (run.ok, run.error_code, run.outcome) == (False, "fault_latched", "refused"), run.message
    assert world.sim_log() == []  # nothing reached the instrument
    events: list[AuditEvent] = world.audit_events()
    assert not any(e.ev in TRANSPORT_EVENTS | BUS_EVENTS for e in events), sorted({e.ev for e in events})
    manifest = manifest_of(world, run.run_id or "")
    assert manifest is not None and (manifest.outcome, manifest.error_code) == ("refused", "fault_latched")
