"""One in-flight marker per instrument resource (``session/inflight.py``; blueprint 2.4, 2.7, 8.1).

The instrument lock is per resource (``locks/<slug>.lock``); the in-flight marker is too
(``inflight-<slug>.json``). Two resources that share a data folder (a changed ``visa.resource`` or ``sim.scenario``
mid-run, a simulator session beside the lab server) therefore never see each other's marker: a transaction or
``safe_shutdown`` on one neither recovers, finalizes nor deletes the live run of the other (before, the marker was one
``inflight.json`` per folder: the second resource "recovered" the live run on its own instrument, archived it as
``aborted`` while it still ran and deleted its marker). The fault latch stays one per folder.

- **r3** (both hunts) at the session level and through the service with a running asynchronous run.
- **Legacy ``inflight.json``** (earlier releases): recovered only by the resource it names, else reported
  (``station_status``, ``lock status``, ``b1500 doctor``) and left in place; one that names no resource is recovered
  by none.
- **A crash during a recovery** keeps the crashed transaction's marker in the recovering transaction's own marker
  (``recovering``), so the next recovery still hands the crashed run to ``Session.on_recovery``.
- ``station_status`` of a one-resource station keeps its keys and says nothing about other markers.

Child processes use ``spawn`` (as on Windows) and die with ``os._exit``: no cleanup, no finalize.
"""

from __future__ import annotations

import multiprocessing
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent import fsio
from b1500_test_agent.archive.store import RunStore
from b1500_test_agent.devtools.doctor import check_state
from b1500_test_agent.models.plan import RunProgress
from b1500_test_agent.models.run import CleanupReport, LockHolder
from b1500_test_agent.models.sim import IgnoreDz
from b1500_test_agent.service import B1500Admin
from b1500_test_agent.session import (
    CleanupUnverified,
    InstrumentLock,
    Transaction,
    read_inflight,
    resource_slug,
)
from b1500_test_agent.session.inflight import (
    LEGACY_MARKER,
    InflightMarker,
    crashed_markers,
    marker_files,
    marker_path,
    merge_markers,
    names_resource,
    write_inflight,
)
from b1500_test_agent.transport.base import state_hooks
from b1500_test_agent.transport.sim.state import load_state_file, save_state_file, sim_state_file
from tests.integration.async_helpers import (
    IDVD_LONG,
    SCENARIO,
    assert_async_invariant,
    manifest_of,
    progress_of,
    timed_world,
)
from tests.integration.helpers import IDVG, World, make_world
from tests.safety.helpers import DRAIN, GATE, PLAN_ID, RUN_ID, acquire, make_harness
from tests.sim.helpers import load_scenario, noiseless

SPAWN = multiprocessing.get_context("spawn")
NMOS = "SIM::nmos_basic"
RESISTOR = "SIM::resistor_100k"
STATION_STATUS_KEYS = frozenset({
    "active_run", "backend", "config", "corrections", "dut_profiles", "error_code", "fault", "identity",
    "inflight_marker", "instrument_errors", "interlock", "interlock_open", "limits", "live", "live_error",
    "lock_holder", "message", "modules", "next_steps", "ok", "outputs_on", "pin_maps", "resource", "sim_scenario",
    "simulated", "status", "switches",
})
"""The ``station_status`` keys before markers became per resource: a one-resource station keeps exactly these."""


@pytest.fixture
def world(tmp_path: Path) -> Any:
    w = make_world(tmp_path)
    yield w
    for service in w.services:
        service.close()
    for executor in w.executors:
        executor.close()


def resistor_harness(state_dir: Path) -> Any:
    """A second resource (``SIM::resistor_100k``) on the same state folder as ``make_harness``'s ``nmos_basic``."""
    return make_harness(state_dir, noiseless(load_scenario("resistor_100k")))


# -- child-process targets (spawn) ------------------------------------------------------------------------------------


def crash_inside_a_run(state_dir: str, ready: Any) -> None:
    """Child: a run's transaction (``RUN_ID``, ``PLAN_ID``) with auto-calibration suspended (it was on), outputs on,
    the simulator state saved; then death without any cleanup."""
    h = make_harness(Path(state_dir))
    tx = h.transaction(intent="crashing run")
    tx.__enter__()
    tx.driver.set_auto_calibration(True)
    tx.suspend_auto_calibration(True)
    tx.driver.enable([GATE, DRAIN])
    tx.driver.force_v(GATE, 1.2, icomp=1e-5)
    hooks = state_hooks(h.session.transport)
    assert hooks is not None
    hooks.save_state()
    ready.set()
    os._exit(4)


def crash_inside_the_recovery(state_dir: str, ready: Any) -> None:
    """Child: the next transaction recovers the crashed run (outputs zeroed and verified) and dies before it restores
    the crashed run's auto-calibration state and hands the run over (``Session.on_recovery``)."""
    def die(self: Transaction, previous: Any, report: Any) -> Any:
        hooks = state_hooks(self._session.transport)
        assert hooks is not None
        hooks.save_state()
        ready.set()
        os._exit(5)

    Transaction._restore_previous_auto_calibration = die  # type: ignore[method-assign]
    h = make_harness(Path(state_dir))
    with h.transaction(run=False, intent="recovering"):
        pass  # pragma: no cover - the child dies in the recovery


def _child(target: Any, state_dir: Path, code: int) -> None:
    ready = SPAWN.Event()
    child = SPAWN.Process(target=target, args=(str(state_dir), ready))
    child.start()
    child.join(60)
    assert ready.is_set() and child.exitcode == code


# -- r3, session level (hunt_safety) ----------------------------------------------------------------------------------


def test_r3_another_resource_never_recovers_finalizes_or_removes_a_live_marker(tmp_path: Path) -> None:
    a, b = make_harness(tmp_path), resistor_harness(tmp_path)
    notified: list[str | None] = []
    b.session.on_recovery = lambda marker, report: notified.append(marker.run)
    assert (a.session.transport.resource, b.session.transport.resource) == (NMOS, RESISTOR)
    assert a.session.inflight_path != b.session.inflight_path
    with a.transaction() as tx_a:
        tx_a.driver.enable([GATE, DRAIN])
        tx_a.driver.force_v(GATE, 1.0, icomp=1e-5)  # A is sourcing
        live = a.session.inflight()
        assert live is not None and live.tx == tx_a.tx_id and live.run == RUN_ID
        with b.transaction(envelope=None, run=False, intent="B, another instrument") as tx_b:
            assert tx_b.previous_marker is None and tx_b.recovery is None
        report = b.session.safe_shutdown(reason="B follows next_steps")
        assert report.verified == "sim_state"
        assert notified == []  # nothing of A's handed to B's orphan finalization
        assert not any(e.ev == "recovery_cleanup" for e in b.daily.events)
        assert a.session.inflight() == live and a.session.running_marker() == live
        assert b.session.inflight() is None and b.session.running_marker() is None
        [seen] = b.session.other_markers()
        assert seen.path == a.session.inflight_path and seen.describe(tmp_path).endswith(": running")
        acquire(tx_a, a.hook)
    assert not marker_files(tmp_path)  # A's own cleanup removed A's marker; B's are gone too
    a.sim.instrument.assert_safe()


def test_r3_a_crashed_marker_is_recovered_by_its_own_resource_only(tmp_path: Path) -> None:
    _child(crash_inside_a_run, tmp_path, code=4)  # nmos_basic: outputs on, marker left behind
    crashed = read_inflight(marker_path(tmp_path, NMOS))
    assert crashed is not None and crashed.run == RUN_ID and crashed.resource == NMOS
    other = resistor_harness(tmp_path)
    assert other.session.inflight() is None
    with other.transaction(envelope=None, run=False, intent="another instrument") as tx:
        assert tx.recovery is None
    assert other.session.safe_shutdown(reason="other").verified == "sim_state"
    assert read_inflight(marker_path(tmp_path, NMOS)) == crashed  # still there for its own resource
    own = make_harness(tmp_path)
    notified: list[str | None] = []
    own.session.on_recovery = lambda marker, report: notified.append(marker.run)
    with own.transaction(run=False, intent="after the crash") as tx:
        assert tx.recovery is not None and tx.recovery.verified == "sim_state"
        own.sim.instrument.assert_safe()
    assert notified == [RUN_ID] and not marker_files(tmp_path)


# -- r3, service level with a running asynchronous run (hunt_async) ---------------------------------------------------


def test_r3_a_service_on_another_resource_leaves_the_running_run_alone(world: World, tmp_path: Path,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    a = timed_world(world)  # SIM::nmos_timed
    cfg_b = tmp_path / "cfg-b"
    cfg_b.mkdir()
    b = World(root=a.root, cfg=cfg_b, data=a.data, recipes=a.recipes, clock=a.clock)
    b.use_scenario("nmos_basic")  # SIM::nmos_basic, the same data folder
    held, release = threading.Event(), threading.Event()
    original = Transaction.checkpoint

    def checkpoint(self: Transaction, done: int, total: int, phase: str = "", rows: Any = None) -> None:
        original(self, done, total, phase, rows)
        if done == 2 and not release.is_set():
            held.set()
            release.wait(60)

    monkeypatch.setattr(Transaction, "checkpoint", checkpoint)
    svc_a, svc_b = a.service(adapter="mcp"), b.service(adapter="cli")
    started = svc_a.run_plan(svc_a.validate_plan(**IDVD_LONG).plan_id or "")
    run_id = started.run_id or ""
    assert started.outcome == "running", started.message
    try:
        assert held.wait(60)
        marker = read_inflight(marker_path(a.state_dir, f"SIM::{SCENARIO}"))
        assert marker is not None and marker.run == run_id
        check = svc_b.validate_plan(**IDVG)
        assert "R-FAULT-01" not in {f.rule_id for f in check.findings} and check.tier == "ok", check.message
        status = svc_b.station_status(refresh=False)
        assert not status.inflight_marker and status.active_run is None and status.ok
        assert f"inflight-sim-{SCENARIO}.json" in status.message and f"run {run_id}" in status.message
        stopped = svc_b.safe_shutdown("B follows next_steps")
        assert stopped.ok and stopped.cleanup is not None and stopped.cleanup.verified == "sim_state"
        assert stopped.cancelled_run is None
        assert manifest_of(a, run_id) is None  # not archived while it runs
        assert read_inflight(marker_path(a.state_dir, f"SIM::{SCENARIO}")) == marker
        progress = progress_of(a, run_id)
        assert progress is not None and progress.state == "running"
        assert not any(e.ev == "recovery_cleanup" for e in a.audit_events())
    finally:
        release.set()
    final = svc_a.follow_run(run_id)
    assert final is not None and final.outcome == "completed", final.message if final else None
    manifest = assert_async_invariant(a, run_id)
    assert manifest.outcome == "completed"
    index = [line for line in (a.runs_dir / "index.jsonl").read_text(encoding="utf-8").splitlines() if line]
    assert len(index) == 1 and '"completed"' in index[0]


def test_orphan_finalization_only_for_the_sessions_own_resource(world: World) -> None:
    svc = world.service()
    plan = svc.validate_plan(**IDVG)
    bundle = svc.config.get()
    session = svc.executor.session(bundle)
    folder = RunStore(world.runs_dir).create("sim")
    folder.write_progress(RunProgress(state="running", done=1, total=5, phase="sweep", elapsed_s=1.0, eta_s=1.0,
                                      updated_at=datetime.now(UTC)))
    report = CleanupReport(steps=[], verified="sim_state", outputs_after={}, latched_fault=False)
    foreign = InflightMarker(tx="T20261201T000000Z-0001", run=folder.run_id, plan_id=plan.plan_id,
                             resource="GPIB0::17::INSTR", backend="sim", pid=1, adapter="mcp",
                             since=datetime.now(UTC))
    svc.executor._finalize_orphan(bundle, session, foreign, report)
    assert manifest_of(world, folder.run_id) is None  # another resource's run may still be running there
    own = foreign.model_copy(update={"resource": session.transport.resource.lower()})  # same lock slug
    svc.executor._finalize_orphan(bundle, session, own, report)
    manifest = manifest_of(world, folder.run_id)
    assert manifest is not None and manifest.outcome == "aborted"


# -- a crash during a recovery keeps the crashed run -----------------------------------------------------------------


def test_a_crash_during_the_recovery_keeps_the_crashed_run_for_the_next_recovery(tmp_path: Path) -> None:
    _child(crash_inside_a_run, tmp_path, code=4)
    _child(crash_inside_the_recovery, tmp_path, code=5)
    marker = read_inflight(marker_path(tmp_path, NMOS))
    assert marker is not None and marker.intent == "recovering" and marker.run is None
    assert [m.run for m in marker.recovering] == [RUN_ID] and marker.recovering[0].plan_id == PLAN_ID
    assert marker.auto_calibration_before == "on"  # the crashed run's state, still to restore
    h = make_harness(tmp_path)
    notified: list[tuple[str | None, str]] = []
    h.session.on_recovery = lambda m, report: notified.append((m.run, report.verified))
    with h.transaction(run=False, intent="second recovery") as tx:
        assert tx.recovery is not None and tx.recovery.verified == "sim_state"
        assert tx.recovery.steps[-1].step == "restore" and tx.recovery.steps[-1].ok
        mine = read_inflight(h.session.inflight_path)
        assert mine is not None and mine.tx == tx.tx_id and mine.recovering == []  # handed over: dropped
        assert mine.auto_calibration_before is None
    assert notified == [(RUN_ID, "sim_state")]
    recovery = next(e for e in h.events(run=False) if e.ev == "recovery_cleanup")
    assert recovery.data is not None and recovery.data["previous_tx"] == marker.tx
    assert f"(run {RUN_ID})" in str(recovery.data["also_recovered"])
    assert not marker_files(tmp_path)


def test_an_unverified_recovery_puts_the_whole_chain_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The recovery cannot verify and ``fault.json`` cannot be written: the found marker goes back whole (with the
    transactions it was recovering), so the next recovery still has the crashed run."""
    crashed = InflightMarker(tx="T20261201T000000Z-0001", run=RUN_ID, plan_id=PLAN_ID, resource=NMOS, pid=1)
    found = InflightMarker(tx="T20261201T000001Z-0002", intent="recovering", resource=NMOS, pid=2,
                           recovering=[crashed])
    write_inflight(marker_path(tmp_path, NMOS), found)
    replace = os.replace

    def unwritable(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(dst).name == "fault.json":
            raise PermissionError(13, "fault.json is held open by another program", str(dst))
        return replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", unwritable)
    monkeypatch.setattr(os, "link", lambda src, dst, *a, **k: unwritable(src, dst))
    monkeypatch.setattr(fsio, "RETRY_BUDGET_S", 0.05)
    h = make_harness(tmp_path)
    gate = h.sim.instrument.state.channels[GATE]  # the crashed run left the gate on, and it sticks
    gate.output_on, gate.voltage = True, 1.2
    hooks = state_hooks(h.session.transport)
    assert hooks is not None
    hooks.save_state()
    h.sim.inject(IgnoreDz(channels=[GATE]))  # the recovery cannot verify
    notified: list[str | None] = []
    h.session.on_recovery = lambda m, report: notified.append(m.run)
    with pytest.raises(CleanupUnverified, match="inflight recovery"), h.transaction(run=False):
        pytest.fail("the body must not run")  # pragma: no cover
    assert not (tmp_path / "fault.json").exists() and h.session.fault_latch.held is not None
    assert notified == [RUN_ID]  # handed over as unverified, and still kept for the next recovery
    assert read_inflight(marker_path(tmp_path, NMOS)) == found


# -- legacy inflight.json ---------------------------------------------------------------------------------------------


def _orphan(world: World, resource: str) -> tuple[str, InflightMarker]:
    """A run folder and a legacy ``inflight.json`` naming ``resource`` as a process of an earlier release leaves
    them when it dies mid-run (outputs on in the ``nmos_basic`` simulator state)."""
    svc = world.service()
    plan = svc.validate_plan(**IDVG)
    folder = RunStore(world.runs_dir).create("sim")
    folder.write_progress(RunProgress(state="running", done=2, total=11, phase="sweep", elapsed_s=1.0, eta_s=5.0,
                                      updated_at=datetime.now(UTC)))
    marker = InflightMarker(tx="T20261118T000000Z-dead", run=folder.run_id, intent="run mosfet.idvg",
                            plan_id=plan.plan_id, resource=resource, backend="sim", pid=999_999, host="lab",
                            adapter="mcp", since=datetime.now(UTC))
    svc.station_status()  # creates the simulator state file
    write_inflight(world.state_dir / LEGACY_MARKER, marker)
    path = sim_state_file(world.state_dir, "nmos_basic")
    state = load_state_file(path)
    assert state is not None
    state.channels[GATE].output_on, state.channels[GATE].voltage = True, 1.0
    save_state_file(path, state)
    return folder.run_id, marker


def test_a_legacy_marker_naming_this_resource_is_recovered_and_its_run_finalized(world: World) -> None:
    run_id, _ = _orphan(world, NMOS)
    svc = world.service()
    assert svc.station_status(refresh=False).inflight_marker
    assert svc.validate_plan(**IDVG).tier == "blocked"  # R-FAULT-01: an unrecovered marker of this resource
    stopped = svc.safe_shutdown("after an update")
    assert stopped.ok and stopped.cleanup is not None and stopped.cleanup.verified == "sim_state"
    recovered = [e for e in world.audit_events() if e.ev == "recovery_cleanup"]
    assert recovered and recovered[0].data and recovered[0].data["previous_run"] == run_id
    manifest = manifest_of(world, run_id)
    assert manifest is not None and manifest.outcome == "aborted"
    assert not marker_files(world.state_dir) and not (world.state_dir / LEGACY_MARKER).exists()
    assert svc.validate_plan(**IDVG).tier == "ok"


def test_a_legacy_marker_of_another_resource_is_reported_and_left_for_it(world: World) -> None:
    run_id, legacy = _orphan(world, RESISTOR)
    svc = world.service()
    status = svc.station_status(refresh=False)
    assert not status.inflight_marker and status.ok and status.fault is None
    assert f"{LEGACY_MARKER} ({RESISTOR}, run {run_id}, pid 999999): stale" in status.message
    assert any("tell the human" in step and "b1500 doctor" in step for step in status.next_steps)
    lock = B1500Admin(svc).lock_status()
    assert not lock.inflight_marker and f"{LEGACY_MARKER} ({RESISTOR}" in lock.message
    assert svc.validate_plan(**IDVG).tier == "ok"  # another resource's marker never blocks this one
    assert svc.safe_shutdown("this resource").ok
    assert not any(e.ev == "recovery_cleanup" for e in world.audit_events())
    assert read_inflight(world.state_dir / LEGACY_MARKER) == legacy and manifest_of(world, run_id) is None
    doctor = check_state(svc.config.get(), world.paths)
    assert doctor.status == "WARN" and f"{LEGACY_MARKER} ({RESISTOR}" in doctor.detail and "stale" in doctor.detail

    world.use_scenario("resistor_100k")  # the resource it names: recovered and finalized there
    status = svc.station_status(refresh=False)
    assert status.inflight_marker and LEGACY_MARKER not in status.message
    stopped = svc.safe_shutdown("the named resource")
    assert stopped.ok and stopped.cleanup is not None and stopped.cleanup.verified == "sim_state"
    manifest = manifest_of(world, run_id)
    assert manifest is not None and manifest.outcome == "aborted"
    assert not marker_files(world.state_dir)


@pytest.mark.parametrize("content", [b"{}", b'{"tx": "T\xff"}'], ids=["no-resource", "not-utf8"])
def test_a_legacy_marker_naming_no_resource_is_reported_never_recovered(tmp_path: Path, content: bytes) -> None:
    (tmp_path / LEGACY_MARKER).write_bytes(content)
    h = make_harness(tmp_path)
    assert h.session.inflight() is None and h.session.legacy_marker() is None
    with h.transaction(run=False, intent="this resource") as tx:
        assert tx.recovery is None
    assert h.session.safe_shutdown(reason="this resource").verified == "sim_state"
    assert (tmp_path / LEGACY_MARKER).read_bytes() == content
    [other] = h.session.other_markers()
    assert other.legacy and other.owner is None and not other.running(tmp_path)
    assert "names no resource" in other.describe(tmp_path)
    world = make_world(tmp_path / "w")
    world.state_dir.mkdir(parents=True)
    (world.state_dir / LEGACY_MARKER).write_bytes(content)
    svc = world.service()
    try:
        doctor = check_state(svc.config.get(), world.paths)
        assert doctor.status == "WARN" and "names no resource" in doctor.detail
        assert "recovered by none" in doctor.detail
        status = svc.station_status(refresh=False)
        assert status.ok and not status.inflight_marker and "names no resource" in status.message
    finally:
        svc.close()


def test_own_and_legacy_markers_of_one_resource_are_recovered_together(tmp_path: Path) -> None:
    own = InflightMarker(tx="T20261201T000002Z-0002", run="S20261201T000002Z-0002", resource=NMOS, pid=2)
    legacy = InflightMarker(tx="T20261117T000001Z-0001", run=RUN_ID, resource="sim::NMOS_basic", pid=1,
                            auto_calibration_before="on")
    write_inflight(marker_path(tmp_path, NMOS), own)
    write_inflight(tmp_path / LEGACY_MARKER, legacy)
    h = make_harness(tmp_path)
    notified: list[str | None] = []
    h.session.on_recovery = lambda m, report: notified.append(m.run)
    assert h.session.inflight() == own and h.session.legacy_marker() == legacy and h.session.other_markers() == []
    with h.transaction(run=False, intent="after the update") as tx:
        assert tx.previous_marker is not None and tx.previous_marker.tx == own.tx
        assert [m.tx for m in crashed_markers(tx.previous_marker)] == [own.tx, legacy.tx]
        assert not (tmp_path / LEGACY_MARKER).exists()  # its transactions are in this resource's marker now
        assert tx.recovery is not None and any(s.step == "restore" for s in tx.recovery.steps)
    assert notified == [own.run, RUN_ID] and not marker_files(tmp_path)


# -- reports ----------------------------------------------------------------------------------------------------------


def test_station_status_of_one_resource_keeps_its_keys_and_says_nothing_of_other_markers(world: World) -> None:
    svc = world.service()
    clean = svc.station_status(refresh=False)
    assert set(clean.model_dump(mode="json")) == STATION_STATUS_KEYS
    assert not clean.inflight_marker and "in-flight markers" not in clean.message
    session = svc.executor.session(svc.config.get())
    write_inflight(session.inflight_path, InflightMarker(tx="T20261201T000000Z-0001", resource=NMOS, pid=1))
    stale = svc.station_status(refresh=False)
    assert set(stale.model_dump(mode="json")) == STATION_STATUS_KEYS
    assert stale.inflight_marker and "in-flight markers" not in stale.message
    assert stale.next_steps == clean.next_steps
    assert svc.validate_plan(**IDVG).tier == "blocked"  # R-FAULT-01, as before
    assert svc.safe_shutdown("recover").ok and not marker_files(world.state_dir)


def test_doctor_lists_every_marker_with_its_state(world: World) -> None:
    svc = world.service()
    bundle = svc.config.get()
    state = world.state_dir
    state.mkdir(parents=True, exist_ok=True)
    assert check_state(bundle, world.paths).detail == "no fault latched, no inflight marker"
    write_inflight(marker_path(state, NMOS), InflightMarker(tx="T1", run="S1", resource=NMOS, pid=11))
    write_inflight(marker_path(state, RESISTOR), InflightMarker(tx="T2", resource=RESISTOR, pid=12))
    write_inflight(state / LEGACY_MARKER, InflightMarker(tx="T0", resource="GPIB0::17::INSTR", pid=10))
    (state / ".inflight-sim-x.json.abc.tmp").write_text("{}", encoding="utf-8")  # an atomic write's temp file
    names = [m.path.name for m in marker_files(state)]
    assert names == ["inflight-sim-nmos_basic.json", "inflight-sim-resistor_100k.json", LEGACY_MARKER]
    lock = InstrumentLock(state, RESISTOR)
    holder = LockHolder(pid=12, host="h", adapter="cli", since=datetime.now(UTC))
    with lock.acquire(holder, timeout_s=1.0):
        found = check_state(bundle, world.paths)
        assert found.status == "WARN"
        assert "inflight-sim-nmos_basic.json (SIM::nmos_basic, run S1, pid 11): stale" in found.detail
        assert "inflight-sim-resistor_100k.json (SIM::resistor_100k, pid 12): running" in found.detail
        assert "inflight.json (GPIB0::17::INSTR, pid 10): stale" in found.detail
    (state / "inflight-sim-nmos_basic.json").unlink()
    (state / LEGACY_MARKER).unlink()
    with lock.acquire(holder, timeout_s=1.0):
        assert check_state(bundle, world.paths).status == "PASS"
    (state / "fault.json").write_text('{"reason": "test", "set_at": "2026-12-01T00:00:00Z"}', encoding="utf-8")
    latched = check_state(bundle, world.paths)
    assert latched.status == "FAIL" and "inflight-sim-resistor_100k.json" in latched.detail


# -- helpers of session/inflight.py ----------------------------------------------------------------------------------


@pytest.mark.parametrize("resource", ["GPIB0::17::INSTR", "SIM::nmos_basic", "TCPIP0::10.0.0.5::inst0::INSTR",
                                      "USB0::0x0957::0x0001::MY123::0::INSTR"])
def test_marker_path_follows_the_lock_slug(tmp_path: Path, resource: str) -> None:
    slug = resource_slug(resource)
    assert resource_slug(slug) == slug  # MarkerFile.running locks by the file name's slug
    assert marker_path(tmp_path, resource).name == f"inflight-{slug}.json"
    assert InstrumentLock(tmp_path, resource).lock_file.stem == slug
    assert marker_path(tmp_path, resource.lower()) == marker_path(tmp_path, resource)


def test_names_resource_and_the_crashed_chain() -> None:
    assert names_resource(InflightMarker(resource="GPIB0::17::INSTR"), "gpib0::17::instr")
    assert not names_resource(InflightMarker(resource="GPIB0::17::INSTR"), "GPIB0::18::INSTR")
    assert not names_resource(InflightMarker(), "unknown")  # a marker that could not be read names none
    first = InflightMarker(tx="T1", run="S1")
    second = InflightMarker(tx="T2", recovering=[first])
    third = InflightMarker(tx="T3", recovering=crashed_markers(second))
    assert [m.tx for m in crashed_markers(third)] == ["T3", "T2", "T1"]
    assert all(m.recovering == [] for m in crashed_markers(third))
    assert merge_markers(None, None) is None and merge_markers(first, None) == first
    assert merge_markers(None, first) == first
    merged = merge_markers(second, first)  # the legacy one is already in the chain: nothing added
    assert merged == second
    assert InflightMarker.model_validate_json(third.model_dump_json()) == third


def test_a_stray_marker_file_name_is_harmless(tmp_path: Path) -> None:
    (tmp_path / "inflight-.json").write_text("{}", encoding="utf-8")
    [stray] = marker_files(tmp_path)
    assert stray.slug == "" and not stray.running(tmp_path)
    h = make_harness(tmp_path)
    assert [m.path.name for m in h.session.other_markers()] == ["inflight-.json"]
    with h.transaction(run=False) as tx:
        assert tx.recovery is None
    assert (tmp_path / "inflight-.json").exists()
