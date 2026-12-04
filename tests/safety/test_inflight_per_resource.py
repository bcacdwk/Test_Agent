"""One in-flight marker per instrument resource (``session/inflight.py``): a transaction or ``safe_shutdown`` on one
resource never recovers, archives or removes another resource's marker; an unverified recovery keeps a marker."""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.archive.store import RunStore
from b1500_test_agent.deploy.doctor import check_state
from b1500_test_agent.models.plan import RunProgress
from b1500_test_agent.models.run import CleanupReport, LockHolder
from b1500_test_agent.models.sim import IgnoreDz
from b1500_test_agent.service.status import INTERRUPTED_STEP
from b1500_test_agent.session import (
    CleanupUnverified,
    InstrumentLock,
    Transaction,
    read_inflight,
    resource_slug,
)
from b1500_test_agent.session.inflight import InflightMarker, marker_files, marker_path, names_resource, write_inflight
from b1500_test_agent.transport.base import state_hooks
from tests.support.async_runs import (
    IDVD_LONG,
    SCENARIO,
    assert_async_invariant,
    crash_in_a_run_transaction,
    manifest_of,
    progress_of,
    spawn_child,
    start_record,
    timed_world,
)
from tests.support.safety_harness import DRAIN, GATE, PLAN_ID, RUN_ID, acquire, block_publishing, make_harness
from tests.support.scenarios import load_scenario, noiseless
from tests.support.world import IDVG, World, make_world

NMOS = "SIM::nmos_basic"
RESISTOR = "SIM::resistor_100k"
STATION_STATUS_KEYS = frozenset({
    "active_run", "backend", "config", "corrections", "dut_profiles", "error_code", "fault", "identity",
    "inflight_marker", "instrument_errors", "interlock", "interlock_open", "limits", "live", "live_error",
    "lock_holder", "message", "modules", "next_steps", "ok", "outputs_on", "pin_maps", "resource", "sim_scenario",
    "simulated", "status", "switches",
})
"""The exact ``station_status`` keys of a one-resource station."""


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


# -- session level ---------------------------------------------------------------------------------------------------


def test_another_resource_never_recovers_or_removes_a_live_marker(tmp_path: Path) -> None:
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


def test_a_crashed_marker_is_recovered_by_its_own_resource_only(tmp_path: Path) -> None:
    spawn_child(crash_in_a_run_transaction, tmp_path)  # nmos_basic: outputs on, marker left behind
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


# -- service level with a running asynchronous run -------------------------------------------------------------------


def test_a_service_on_another_resource_leaves_the_running_run_alone(world: World, tmp_path: Path,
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
    folder.write_start(start_record(world, plan.plan_id or "", folder.run_id))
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


def test_an_unverified_recovery_with_an_unwritable_latch_keeps_a_marker(tmp_path: Path,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """The recovery cannot verify and ``fault.json`` cannot be written: this process holds the latch and an in-flight
    marker stays, so the next transaction of any process recovers first."""
    crashed = InflightMarker(tx="T20261201T000000Z-0001", run=RUN_ID, plan_id=PLAN_ID, resource=NMOS, pid=1)
    write_inflight(marker_path(tmp_path, NMOS), crashed)
    block_publishing(monkeypatch)  # os.replace, os.rename (Windows) and os.link onto fault.json fail
    h = make_harness(tmp_path)
    gate = h.sim.instrument.state.channels[GATE]  # the crashed run left the gate on, and it sticks
    gate.output_on, gate.voltage = True, 1.2
    hooks = state_hooks(h.session.transport)
    assert hooks is not None
    hooks.save_state()
    h.sim.inject(IgnoreDz(channels=[GATE]))  # the recovery cannot verify
    notified: list[str | None] = []
    h.session.on_recovery = lambda m, report: notified.append(m.run)
    tx = h.transaction(run=False)
    with pytest.raises(CleanupUnverified, match="inflight recovery"), tx:
        pytest.fail("the body must not run")  # pragma: no cover
    assert not (tmp_path / "fault.json").exists() and h.session.fault_latch.held is not None
    assert notified == [RUN_ID]  # handed over as unverified
    kept = read_inflight(marker_path(tmp_path, NMOS))
    assert kept is not None and kept.tx == tx.tx_id and kept.run is None  # the recovering transaction's own marker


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
    # this resource's own stale marker is an interrupted transaction: safe_shutdown first, never "list_recipes"
    assert (stale.status, stale.error_code) == ("fault", "interrupted_run") and clean.status == "ok"
    assert stale.next_steps == [INTERRUPTED_STEP] != clean.next_steps
    assert svc.validate_plan(**IDVG).tier == "blocked"  # R-FAULT-01
    assert svc.safe_shutdown("recover").ok and not marker_files(world.state_dir)


def test_doctor_lists_every_marker_with_its_state(world: World) -> None:
    svc = world.service()
    bundle = svc.config.get()
    state = world.state_dir
    state.mkdir(parents=True, exist_ok=True)
    assert check_state(bundle, world.paths).detail == "no fault latched, no inflight marker"
    write_inflight(marker_path(state, NMOS), InflightMarker(tx="T1", run="S1", resource=NMOS, pid=11))
    write_inflight(marker_path(state, RESISTOR), InflightMarker(tx="T2", resource=RESISTOR, pid=12))
    (state / ".inflight-sim-x.json.abc.tmp").write_text("{}", encoding="utf-8")  # an atomic write's temp file
    names = [m.path.name for m in marker_files(state)]
    assert names == ["inflight-sim-nmos_basic.json", "inflight-sim-resistor_100k.json"]
    lock = InstrumentLock(state, RESISTOR)
    holder = LockHolder(pid=12, host="h", adapter="cli", since=datetime.now(UTC))
    with lock.acquire(holder, timeout_s=1.0):
        found = check_state(bundle, world.paths)
        assert found.status == "WARN"
        assert "inflight-sim-nmos_basic.json (SIM::nmos_basic, run S1, pid 11): stale" in found.detail
        assert "inflight-sim-resistor_100k.json (SIM::resistor_100k, pid 12): running" in found.detail
    (state / "inflight-sim-nmos_basic.json").unlink()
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


def test_names_resource() -> None:
    assert names_resource(InflightMarker(resource="GPIB0::17::INSTR"), "gpib0::17::instr")
    assert not names_resource(InflightMarker(resource="GPIB0::17::INSTR"), "GPIB0::18::INSTR")
    assert not names_resource(InflightMarker(), "unknown")  # a marker that could not be read names none


def test_a_stray_marker_file_name_is_harmless(tmp_path: Path) -> None:
    (tmp_path / "inflight-.json").write_text("{}", encoding="utf-8")
    [stray] = marker_files(tmp_path)
    assert stray.slug == "" and not stray.running(tmp_path)
    h = make_harness(tmp_path)
    assert [m.path.name for m in h.session.other_markers()] == ["inflight-.json"]
    with h.transaction(run=False) as tx:
        assert tx.recovery is None
    assert (tmp_path / "inflight-.json").exists()
