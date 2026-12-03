"""Recovery of a crashed asynchronous run restores the auto-calibration state (blueprint v2 2.6 R-CAL-02, 7.4 stage
L9 "auto-cal restore" and "kill-and-recover drill"; WP11.1).

An asynchronous run sends ``CM 0`` and its own cleanup restores the state read before the run. When the process dies
mid-run (a harness that kills the MCP server at turn end, WP7.7; Task Manager; a power cut of the host) that cleanup
never runs. The in-flight marker therefore records the state first, and the next transaction's recovery cleanup (or a
``safe_shutdown``) restores it after the outputs are verified off; an unverified recovery leaves auto-calibration off
(the fault latch is set). A crash during the recovery itself keeps the state to restore in the recovering
transaction's marker. The crashing transactions run in ``spawn`` children that die with ``os._exit`` (no cleanup).

After an unverified cleanup (the recovery, a ``safe_shutdown`` that is the recovery, or the run's own) the fault latch
record keeps the state; the human's fault clear only hands it on (a state file, no instrument command), and the first
transaction on the instrument whose cleanup is verified while no fault is latched restores it, exactly once. Nothing
restores it while the latch is set.
"""

from __future__ import annotations

import multiprocessing
import os
from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.driver.b1500 import B1500Driver
from b1500_test_agent.fsio import atomic_write_json
from b1500_test_agent.models.run import AutoCalibrationRestore, FaultRecord
from b1500_test_agent.models.sim import IgnoreDz
from b1500_test_agent.service import B1500Admin
from b1500_test_agent.session import CleanupUnverified, FaultClearRefused, FaultLatched, read_inflight
from b1500_test_agent.session.fault import read_restore, restore_path
from b1500_test_agent.session.inflight import marker_files, marker_path
from b1500_test_agent.session.transaction import Transaction, state_hooks
from b1500_test_agent.transport.sim.state import load_state_file, sim_state_file
from tests.support.async_runs import IDVD_LONG, manifest_of, timed_world
from tests.support.safety_harness import DRAIN, GATE, RUN_ID, acquire, make_harness
from tests.support.world import IDVG, make_world

SPAWN = multiprocessing.get_context("spawn")
SCENARIO = "nmos_basic"


def crash_inside_an_async_run(state_dir: str, ready: Any, before: bool) -> None:
    """Child target: an asynchronous run's transaction with auto-calibration ``before`` (``CM 1``/``CM 0``), suspended
    as the executor does (``CM 0``), outputs on, simulator state saved; then death without any cleanup."""
    h = make_harness(Path(state_dir))
    tx = h.transaction(run=False, intent="crashing async run")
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


def crash_inside_the_recovery(state_dir: str, ready: Any) -> None:
    """Child target: the next transaction recovers (outputs zeroed and verified) but dies before it restores the
    crashed run's auto-calibration state."""
    def die(self: Transaction, previous: Any, report: Any) -> Any:
        hooks = state_hooks(self._session.transport)
        assert hooks is not None
        hooks.save_state()
        ready.set()
        os._exit(5)

    Transaction._restore_previous_auto_calibration = die  # type: ignore[method-assign]
    h = make_harness(Path(state_dir))
    with h.transaction(run=False, intent="recovering"):
        pass


def _run_child(target: Any, *args: Any, code: int) -> None:
    ready = SPAWN.Event()
    child = SPAWN.Process(target=target, args=(*args, ready))
    child.start()
    child.join(60)
    assert ready.is_set() and child.exitcode == code


def _crash(state_dir: Path, before: bool) -> None:
    ready = SPAWN.Event()
    child = SPAWN.Process(target=crash_inside_an_async_run, args=(str(state_dir), ready, before))
    child.start()
    child.join(60)
    assert ready.is_set() and child.exitcode == 4


def _auto_calibration(state_dir: Path) -> bool:
    state = load_state_file(sim_state_file(state_dir, SCENARIO))
    assert state is not None
    return state.auto_calibration


@pytest.mark.parametrize("before", [True, False])
def test_the_next_transaction_recovers_a_crashed_async_run_and_restores_auto_calibration(tmp_path: Path,
                                                                                         before: bool) -> None:
    _crash(tmp_path, before)
    marker = read_inflight(marker_path(tmp_path, f"SIM::{SCENARIO}"))
    assert marker is not None and marker.auto_calibration_before == ("on" if before else "off")
    assert _auto_calibration(tmp_path) is False  # CM 0 was sent before the crash
    h = make_harness(tmp_path)
    with h.transaction(run=False, intent="after the crash") as tx:
        assert tx.recovery is not None and tx.recovery.verified == "sim_state"
        restore = [s for s in tx.recovery.steps if s.step == "restore"]
        assert len(restore) == 1 and restore[0].ok and "recovery of the crashed run" in restore[0].detail
        assert h.sim.instrument.state.auto_calibration is before
        assert read_inflight(marker_path(tmp_path, f"SIM::{SCENARIO}")).auto_calibration_before is None  # type: ignore[union-attr]
        h.sim.instrument.assert_safe()
        acquire(tx, h.hook)
    assert _auto_calibration(tmp_path) is before
    assert [c for c in h.log if c.mnemonic == "CM"][-1].args == (["1"] if before else ["0"])
    steps = [e.data["step"] for e in h.events(run=False) if e.ev == "cleanup_step" and e.data]
    assert steps.index("restore") == steps.index("verify") + 1  # after the verified recovery, before the body


def test_safe_shutdown_is_the_recovery_and_restores_auto_calibration(tmp_path: Path) -> None:
    _crash(tmp_path, True)
    h = make_harness(tmp_path)
    report = h.session.safe_shutdown(reason="after a kill")
    assert report.verified == "sim_state" and report.steps[-1].step == "restore" and report.steps[-1].ok
    assert "restored to on" in report.steps[-1].detail
    assert _auto_calibration(tmp_path) is True
    assert any(e.ev == "recovery_cleanup" for e in h.events(run=False))
    assert not marker_files(tmp_path)


def test_a_crash_during_the_recovery_keeps_the_state_to_restore(tmp_path: Path) -> None:
    _crash(tmp_path, True)
    _run_child(crash_inside_the_recovery, str(tmp_path), code=5)
    marker = read_inflight(marker_path(tmp_path, f"SIM::{SCENARIO}"))
    assert marker is not None and marker.intent == "recovering" and marker.auto_calibration_before == "on"
    h = make_harness(tmp_path)
    with h.transaction(run=False, intent="second recovery") as tx:
        assert tx.recovery is not None and tx.recovery.steps[-1].step == "restore" and tx.recovery.steps[-1].ok
    assert _auto_calibration(tmp_path) is True


def test_an_unverified_recovery_leaves_auto_calibration_off(tmp_path: Path) -> None:
    _crash(tmp_path, True)
    h = make_harness(tmp_path)
    h.sim.inject(IgnoreDz(channels=[GATE]))
    with pytest.raises(CleanupUnverified), h.transaction(run=False):
        pass
    assert h.session.fault_latch.get() is not None
    restore = [e.data for e in h.events(run=False) if e.ev == "cleanup_step" and e.data and
               e.data["step"] == "restore"]
    assert len(restore) == 1 and restore[0]["ok"] is False and "stays off" in str(restore[0]["detail"])
    assert _auto_calibration(tmp_path) is False


def test_a_crashed_synchronous_transaction_has_nothing_to_restore(tmp_path: Path) -> None:
    from tests.support.safety_harness import crash_inside_transaction

    _run_child(crash_inside_transaction, str(tmp_path), code=4)
    assert read_inflight(marker_path(tmp_path, f"SIM::{SCENARIO}")).auto_calibration_before is None  # type: ignore[union-attr]
    h = make_harness(tmp_path)
    with h.transaction(run=False) as tx:
        assert tx.recovery is not None and not any(s.step == "restore" for s in tx.recovery.steps)


# -- the fault latch keeps the auto-calibration state; the next verified transaction after a clear restores it ---------

RESOURCE = f"SIM::{SCENARIO}"


def _waiting(state_dir: Path, resource: str = RESOURCE) -> AutoCalibrationRestore | None:
    """The auto-calibration state a cleared fault latch handed on for ``resource``, if any."""
    return read_restore(restore_path(state_dir, resource), resource)


def _cm_sent(state_dir: Path) -> list[list[str]]:
    """The arguments of every ``CM`` the simulated instrument has received (its persisted log)."""
    state = load_state_file(sim_state_file(state_dir, SCENARIO))
    return [] if state is None else [list(r.args) for r in state.command_log if r.mnemonic == "CM"]


def _latched_by_an_unverified_recovery(state_dir: Path, before: bool) -> None:
    _crash(state_dir, before)
    h = make_harness(state_dir)
    h.sim.inject(IgnoreDz(channels=[GATE]))  # the crashed run's gate cannot be zeroed
    with pytest.raises(CleanupUnverified), h.transaction(run=False):
        pytest.fail("the body must not run")  # pragma: no cover


@pytest.mark.parametrize("path", ["transaction", "safe_shutdown"])
def test_the_latch_of_an_unverified_recovery_keeps_the_auto_calibration_state(tmp_path: Path, path: str) -> None:
    _crash(tmp_path, True)
    h = make_harness(tmp_path)
    h.sim.inject(IgnoreDz(channels=[GATE]))
    if path == "transaction":
        with pytest.raises(CleanupUnverified) as caught, h.transaction(run=False):
            pytest.fail("the body must not run")  # pragma: no cover
        report = caught.value.report
    else:  # the agent's safe_shutdown is the recovery
        report = h.session.safe_shutdown(reason="after a kill")
    assert report.verified == "unverified" and report.latched_fault
    record = h.session.fault_latch.get()
    assert record is not None and record.auto_calibration is not None
    assert (record.auto_calibration.resource, record.auto_calibration.before) == (RESOURCE, "on")
    on_disk = FaultRecord.model_validate_json((tmp_path / "fault.json").read_text(encoding="utf-8"))
    assert on_disk.auto_calibration == record.auto_calibration
    restore = [s for s in report.steps if s.step == "restore"]
    assert len(restore) == 1 and not restore[0].ok and "stays off" in restore[0].detail
    assert "the fault latch keeps the state to restore (on)" in restore[0].detail
    assert _auto_calibration(tmp_path) is False and _waiting(tmp_path) is None
    assert not marker_files(tmp_path)  # the latch on disk holds the station and the state


@pytest.mark.parametrize("before", [True, False])
def test_after_the_fault_clear_the_next_verified_transaction_restores_it_exactly_once(tmp_path: Path,
                                                                                    before: bool) -> None:
    _latched_by_an_unverified_recovery(tmp_path, before)
    sent = _cm_sent(tmp_path)
    repaired = make_harness(tmp_path)  # the stuck gate is repaired, the latch still holds
    with pytest.raises(FaultLatched), repaired.transaction():
        pytest.fail("a sourcing transaction must not start")  # pragma: no cover
    with repaired.transaction(run=False, envelope=None, intent="status while latched") as tx:
        pass
    assert tx.cleanup is not None and tx.cleanup.verified == "sim_state"
    shutdown = repaired.session.safe_shutdown(reason="fault clear by the tester")
    assert shutdown.verified == "sim_state"
    for report in (tx.cleanup, shutdown):  # nothing restores it while the latch is set
        assert not any(s.step == "restore" for s in report.steps)
    assert _cm_sent(tmp_path) == sent and _auto_calibration(tmp_path) is False

    repaired.session.fault_latch.clear(by="tester", shutdown=shutdown)
    assert _cm_sent(tmp_path) == sent  # the clear is state only: no instrument command
    assert repaired.session.fault_latch.get() is None and not (tmp_path / "fault.json").exists()
    waiting = _waiting(tmp_path)
    assert waiting is not None and waiting.before == ("on" if before else "off")  # the clear keeps it
    assert _auto_calibration(tmp_path) is False

    nxt = make_harness(tmp_path)
    with nxt.transaction(run=False, intent="first measurement after the clear") as first:
        acquire(first, nxt.hook)
    assert first.cleanup is not None and first.cleanup.verified == "sim_state"
    restore = [s for s in first.cleanup.steps if s.step == "restore"]
    assert len(restore) == 1 and restore[0].ok and restore[0].detail.startswith("after the fault clear")
    assert ("restored to on" if before else "stays off") in restore[0].detail
    assert _auto_calibration(tmp_path) is before
    assert _cm_sent(tmp_path) == sent + ([["1"]] if before else [])
    assert _waiting(tmp_path) is None
    with nxt.transaction(run=False, intent="second measurement") as second:
        acquire(second, nxt.hook)
    assert second.cleanup is not None and not any(s.step == "restore" for s in second.cleanup.steps)
    assert _cm_sent(tmp_path) == sent + ([["1"]] if before else [])  # exactly once


def test_a_refused_clear_hands_nothing_on(tmp_path: Path) -> None:
    _latched_by_an_unverified_recovery(tmp_path, True)
    stuck = make_harness(tmp_path)
    stuck.sim.inject(IgnoreDz(channels=[GATE]))
    shutdown = stuck.session.safe_shutdown(reason="fault clear attempt")
    with pytest.raises(FaultClearRefused):
        stuck.session.fault_latch.clear(by="tester", shutdown=shutdown)
    record = stuck.session.fault_latch.get()
    assert record is not None and record.auto_calibration is not None and record.auto_calibration.before == "on"
    assert _waiting(tmp_path) is None and _auto_calibration(tmp_path) is False


def test_an_async_runs_own_unverified_cleanup_keeps_its_state_in_the_latch(tmp_path: Path) -> None:
    h = make_harness(tmp_path)
    h.sim.inject(IgnoreDz(channels=[GATE]))
    with pytest.raises(CleanupUnverified) as caught, h.transaction() as tx:
        tx.driver.set_auto_calibration(True)
        tx.suspend_auto_calibration(tx.driver.auto_calibration())
        acquire(tx, h.hook)
    record = h.session.fault_latch.get()
    assert record is not None
    assert record.auto_calibration == AutoCalibrationRestore(resource=RESOURCE, before="on", run_id=RUN_ID)
    restore = [s for s in caught.value.report.steps if s.step == "restore"]
    assert len(restore) == 1 and "the fault latch keeps the state to restore (on)" in restore[0].detail
    repaired = make_harness(tmp_path)
    repaired.session.fault_latch.clear(by="tester", shutdown=repaired.session.safe_shutdown(reason="clear"))
    with repaired.transaction(run=False) as nxt:
        acquire(nxt, repaired.hook)
    assert _auto_calibration(tmp_path) is True and _waiting(tmp_path) is None


def test_a_state_handed_on_for_another_resource_waits_for_that_resource(tmp_path: Path) -> None:
    other = "SIM::another_station"
    atomic_write_json(restore_path(tmp_path, other),
                      AutoCalibrationRestore(resource=other, before="on").model_dump(mode="json"))
    h = make_harness(tmp_path)
    with h.transaction(run=False) as tx:
        acquire(tx, h.hook)
    assert tx.cleanup is not None and not any(s.step == "restore" for s in tx.cleanup.steps)
    assert _waiting(tmp_path, other) is not None and _auto_calibration(tmp_path) is False


def test_a_failed_restore_keeps_the_state_for_the_next_verified_transaction(tmp_path: Path,
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    atomic_write_json(restore_path(tmp_path, RESOURCE),
                      AutoCalibrationRestore(resource=RESOURCE, before="on").model_dump(mode="json"))
    original = B1500Driver.set_auto_calibration
    failures = [RuntimeError("CM 1 not accepted")]

    def flaky(self: B1500Driver, on: bool) -> None:
        if failures:
            raise failures.pop()
        original(self, on)

    monkeypatch.setattr(B1500Driver, "set_auto_calibration", flaky)
    h = make_harness(tmp_path)
    with h.transaction(run=False) as tx:
        acquire(tx, h.hook)
    restore = [s for s in tx.cleanup.steps if s.step == "restore"] if tx.cleanup else []
    assert len(restore) == 1 and not restore[0].ok and "CM 1 not accepted" in restore[0].detail
    assert _waiting(tmp_path) is not None and _auto_calibration(tmp_path) is False
    with h.transaction(run=False) as again:
        pass
    assert again.cleanup is not None and [s.ok for s in again.cleanup.steps if s.step == "restore"] == [True]
    assert _waiting(tmp_path) is None and _auto_calibration(tmp_path) is True


def test_an_unreadable_handed_on_state_leaves_auto_calibration_off(tmp_path: Path) -> None:
    restore_path(tmp_path, RESOURCE).write_bytes(b"\xff\xfe not a record")
    h = make_harness(tmp_path)
    with h.transaction(run=False) as tx:
        pass
    restore = [s for s in tx.cleanup.steps if s.step == "restore"] if tx.cleanup else []
    assert len(restore) == 1 and restore[0].ok and "unknown" in restore[0].detail
    assert _waiting(tmp_path) is None and _auto_calibration(tmp_path) is False


def test_the_fault_clear_command_hands_it_on_and_the_next_run_restores_it(tmp_path: Path) -> None:
    """Through the service: an asynchronous run whose cleanup cannot zero the drain latches the fault with
    auto-calibration on before the run; the human's clear names what the next verified transaction restores."""
    world = make_world(tmp_path)
    timed_world(world, auto_calibration=True, faults=[{"kind": "ignore_dz", "channels": [DRAIN]}])
    service = world.service()
    started = service.run_plan(service.validate_plan(**IDVD_LONG).plan_id or "")
    final = service.follow_run(started.run_id or "")
    assert final is not None and final.status == "fault" and final.cleanup_verified == "unverified"
    status = service.station_status(refresh=False)
    assert status.fault is not None and status.fault.auto_calibration is not None
    assert (status.fault.auto_calibration.before, status.fault.auto_calibration.run_id) == ("on", started.run_id)
    timed_world(world, auto_calibration=True)  # the stuck output is repaired
    cleared = B1500Admin(service).fault_clear("tester")
    assert cleared.ok and cleared.cleared, cleared.message
    assert "auto-calibration (on before the run) is restored by the next transaction" in cleared.message
    state_dir = world.state_dir
    scenario = "nmos_timed"
    persisted = load_state_file(sim_state_file(state_dir, scenario))
    assert persisted is not None and persisted.auto_calibration is False
    after = service.run_plan(service.validate_plan(**IDVG).plan_id or "")
    assert after.ok, after.message
    archived = manifest_of(world, after.run_id or "")
    assert archived is not None and archived.cleanup is not None
    restore = [s for s in archived.cleanup.steps if s.step == "restore"]
    assert len(restore) == 1 and restore[0].ok and restore[0].detail.startswith("after the fault clear (on before")
    persisted = load_state_file(sim_state_file(state_dir, scenario))
    assert persisted is not None and persisted.auto_calibration is True
