"""Fail-closed transaction exit: the fault latch, the in-flight marker and interrupts inside the exit (blueprint 2.4,
8.1; ``session/transaction.py``, ``session/fault.py``, ``session/inflight.py``).

What must hold whatever goes wrong while a transaction ends:

- **Latch that cannot be written** (``fault.json`` held open by a sync client or virus scanner past the write retry,
  or a permission error; here every rename, replace or link onto that name fails): the report says so
  (``latched_fault`` false, ``latch_error``, no "latch is set" text anywhere), this process holds the latch and refuses
  sourcing, and the in-flight marker stays, so every other process recovers first and refuses while the recovery
  cannot verify; no source command reaches the instrument. On the recovery path the crashed transaction's own marker
  goes back (its run and auto-calibration state survive), and the held latch reaches the disk once it works again.
- **State files that are not UTF-8** (or cannot be read at all): ``fault.json`` counts as latched, a marker as a
  crashed transaction (the recovery runs), an abort file as one cancel request at most; ``safe_shutdown``,
  ``fault clear`` and ``lock status`` still work.
- **A second interrupt inside the exit** (a Ctrl-C while an audit line is written): the cleanup, the latch and the
  release still run to their end, the marker goes only after a verified cleanup or a latch on disk, and the
  interrupt is raised afterwards (as a note on the body's own exception when the body failed).
- An unverified recovery names the crashed run in the latch.
"""

from __future__ import annotations

import multiprocessing
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from b1500_test_agent import fsio
from b1500_test_agent.models.audit import AuditEvent
from b1500_test_agent.models.run import CleanupReport, CleanupStep, FaultRecord
from b1500_test_agent.models.sim import IgnoreDz
from b1500_test_agent.service import B1500Admin
from b1500_test_agent.session import (
    AbortFile,
    AbortWatch,
    CleanupUnverified,
    FaultLatch,
    FaultLatched,
    read_inflight,
)
from b1500_test_agent.session.abort import CORRUPT_ID
from b1500_test_agent.session.inflight import marker_files, marker_path
from b1500_test_agent.transport.audit import MemoryAuditSink
from b1500_test_agent.transport.base import TransportError, state_hooks
from b1500_test_agent.transport.sim.state import load_state_file, sim_state_file
from tests.support.clock import FakeClock
from tests.support.safety_harness import (
    DRAIN,
    GATE,
    RUN_ID,
    HookTransport,
    acquire,
    assert_cleanup_order,
    assert_global_invariant,
    block_publishing,
    make_harness,
)
from tests.support.world import IDVG, make_world

SPAWN = multiprocessing.get_context("spawn")
SCENARIO = "nmos_basic"
NOT_UTF8_FAULT = b'{"reason": "x\xff\xfe", "set_at": "2026-11-27T00:00:00Z"}'
NOT_UTF8_MARKER = b'{"tx": "T\xff"}'
VERIFIED = CleanupReport(steps=[CleanupStep(step=name, ok=True) for name in ("zero", "disconnect", "drain_errors",
                                                                             "verify")],
                         verified="sim_state", outputs_after={1: "off", 3: "off"}, latched_fault=False)


def own_marker(state_dir: Path, scenario: str = "nmos_basic") -> Path:
    """The in-flight marker of the simulator resource ``SIM::<scenario>`` in ``state_dir``."""
    return marker_path(state_dir, f"SIM::{scenario}")


@pytest.fixture
def fault_json_unwritable(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[bool], None]]:
    """``fault.json`` cannot be published (``block_publishing``: every ``os.replace``/``os.rename``/``os.link`` onto
    that name raises ``PermissionError``). Call the returned function with ``False`` to make the disk work again."""
    yield block_publishing(monkeypatch)


@pytest.fixture
def retry_clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    """Virtual time for ``fsio``'s Windows retry. Opening a folder for reading raises ``PermissionError`` on Windows,
    which ``fsio`` retries for ``RETRY_BUDGET_S`` (2 s of real waiting per read, 6-8 s per test on CI 47113832539);
    with this clock every attempt still opens the folder, but the pauses between them take no time. POSIX raises
    ``IsADirectoryError`` at once and never waits."""
    clock = FakeClock()
    monkeypatch.setattr(fsio, "time", clock)
    return clock


def sources(state_dir: Path) -> int:
    """Source commands (``DV``, ``WV`` ...) the simulated instrument has received so far (its persisted log)."""
    state = load_state_file(sim_state_file(state_dir, SCENARIO))
    return 0 if state is None else sum(1 for r in state.command_log if r.source and r.outcome != "dropped")


def auto_calibration(state_dir: Path) -> bool:
    state = load_state_file(sim_state_file(state_dir, SCENARIO))
    assert state is not None
    return state.auto_calibration


def crash_inside_an_async_run(state_dir: str, ready: Any) -> None:
    """Child target: a run's transaction (run ``RUN_ID``) that suspended auto-calibration (on before, ``CM 0``),
    switched the gate to 1.2 V, saved the simulator state and died without any cleanup."""
    h = make_harness(Path(state_dir))
    tx = h.transaction(intent="crashing async run")
    tx.__enter__()
    tx.driver.set_auto_calibration(True)
    tx.suspend_auto_calibration(tx.driver.auto_calibration())
    tx.driver.enable([GATE, DRAIN])
    tx.driver.force_v(DRAIN, 0.1, icomp=1e-3)
    tx.driver.force_v(GATE, 1.2, icomp=1e-5)
    hooks = state_hooks(h.session.transport)
    assert hooks is not None
    hooks.save_state()
    ready.set()
    os._exit(4)


def crash(state_dir: Path) -> None:
    ready = SPAWN.Event()
    child = SPAWN.Process(target=crash_inside_an_async_run, args=(str(state_dir), ready))
    child.start()
    child.join(60)
    assert ready.is_set() and child.exitcode == 4


def labels(events: list[AuditEvent]) -> list[str]:
    return [str(e.data["label"]) for e in events if e.ev == "checkpoint" and e.data]


# -- r2: the latch of a transaction's own cleanup cannot be written ---------------------------------------------------


def test_r2_an_unwritable_latch_keeps_the_marker_and_nothing_sources_again(
        tmp_path: Path, fault_json_unwritable: Callable[[bool], None]) -> None:
    h = make_harness(tmp_path)
    h.sim.inject(IgnoreDz(channels=[GATE]))  # the gate output sticks: the cleanup cannot verify
    with pytest.raises(CleanupUnverified) as caught, h.transaction() as tx:
        acquire(tx, h.hook)
    report = caught.value.report
    assert report.verified == "unverified" and not report.latched_fault and tx.cleanup == report
    assert report.latch_error is not None and "PermissionError" in report.latch_error
    assert "could NOT be written" in str(caught.value) and "latch is set" not in str(caught.value)
    assert not (tmp_path / "fault.json").exists()
    marker = read_inflight(own_marker(tmp_path))
    assert marker is not None and marker.tx == tx.tx_id and marker.run == RUN_ID  # kept: every process recovers first
    assert h.session.lock.holder() is None and not h.session.lock.is_held()
    held = h.session.fault_latch.get()
    assert held is not None and held.run_id == RUN_ID and "held by this process" in held.reason
    unverified = next(e for e in h.events() if e.ev == "cleanup_unverified")
    assert unverified.data is not None and unverified.data["fault_latched"] is False
    assert {"fault_latch_write_failed", "inflight_marker_kept"} <= set(labels(h.events()))
    fault = next(e for e in h.daily.events if e.ev == "fault")
    assert fault.error is not None and "held by this process" in fault.error
    sourced = sources(tmp_path)

    before = len(h.log)
    with pytest.raises(FaultLatched), h.transaction():  # this process holds the latch: zero I/O
        pytest.fail("a sourcing transaction must not start")  # pragma: no cover
    assert len(h.log) == before

    other = make_harness(tmp_path)  # another process: no latch on disk, but the marker
    other.sim.inject(IgnoreDz(channels=[GATE]))
    tx2 = other.transaction(intent="another process")
    with pytest.raises(CleanupUnverified), tx2:
        pytest.fail("the body must not run")  # pragma: no cover
    assert tx2.recovery is not None and tx2.recovery.verified == "unverified"
    kept = read_inflight(own_marker(tmp_path))
    assert kept is not None and kept.tx == tx.tx_id  # still the first transaction's marker
    assert sources(tmp_path) == sourced

    fault_json_unwritable(False)  # the disk works again: the next attempt writes the latch this process held
    with pytest.raises(FaultLatched), h.transaction():
        pytest.fail("a sourcing transaction must not start")  # pragma: no cover
    assert h.session.fault_latch.held is None
    record = FaultRecord.model_validate_json((tmp_path / "fault.json").read_text(encoding="utf-8"))
    assert record.run_id == RUN_ID and "cleanup unverified after" in record.reason  # the first cause
    assert sources(tmp_path) == sourced

    h.sim.clear_faults()  # the relay is repaired: the safe shutdown recovers the marker, a human clears
    shutdown = h.session.safe_shutdown(reason="operator")
    assert shutdown.verified == "sim_state" and not marker_files(tmp_path)
    h.session.fault_latch.clear(by="owner", shutdown=shutdown)
    assert h.session.fault_latch.get() is None
    with h.transaction(run=False, intent="after the clear") as tx3:
        assert tx3.recovery is None
        acquire(tx3, h.hook)


def test_r2_a_failing_body_keeps_its_exception_and_says_the_latch_was_not_written(
        tmp_path: Path, fault_json_unwritable: Callable[[bool], None]) -> None:
    h = make_harness(tmp_path)
    h.sim.inject(IgnoreDz(channels=[GATE]))
    with pytest.raises(RuntimeError, match="body failed") as caught, h.transaction() as tx:
        acquire(tx, h.hook)
        raise RuntimeError("body failed")
    assert any("could NOT be written" in note for note in getattr(caught.value, "__notes__", []))
    assert tx.cleanup is not None and tx.cleanup.latch_error is not None and not tx.cleanup.latched_fault
    assert own_marker(tmp_path).exists() and h.session.fault_latch.held is not None


def test_safe_shutdown_without_a_link_and_an_unwritable_latch_holds_it(
        tmp_path: Path, fault_json_unwritable: Callable[[bool], None]) -> None:
    class Unreachable(HookTransport):
        def open(self) -> None:
            raise TransportError("VISA library not found")

    h = make_harness(tmp_path, hook_type=Unreachable)
    report = h.session.safe_shutdown(reason="test")
    assert report.verified == "unverified" and not report.latched_fault
    assert report.latch_error is not None and "PermissionError" in report.latch_error
    assert h.session.fault_latch.held is not None and not (tmp_path / "fault.json").exists()
    unverified, fault = h.daily.events[-2:]
    assert (unverified.ev, fault.ev) == ("cleanup_unverified", "fault")
    assert unverified.data is not None and unverified.data["fault_latched"] is False and fault.error is not None


# -- r2b: an unverified recovery whose latch cannot be written --------------------------------------------------------


@pytest.mark.full
def test_r2b_the_crashed_marker_goes_back_and_its_run_and_auto_calibration_survive(
        tmp_path: Path, fault_json_unwritable: Callable[[bool], None]) -> None:
    crash(tmp_path)
    crashed = read_inflight(own_marker(tmp_path))
    assert crashed is not None and crashed.run == RUN_ID and crashed.auto_calibration_before == "on"
    h = make_harness(tmp_path)
    h.sim.inject(IgnoreDz(channels=[GATE]))  # the crashed run's 1.2 V gate cannot be zeroed
    with pytest.raises(CleanupUnverified) as caught, h.transaction(run=False, intent="next"):
        pytest.fail("the body must not run")  # pragma: no cover
    report = caught.value.report
    assert not report.latched_fault and report.latch_error is not None
    assert "inflight recovery" in str(caught.value) and "could NOT be written" in str(caught.value)
    assert not (tmp_path / "fault.json").exists()
    assert read_inflight(own_marker(tmp_path)) == crashed  # the crashed transaction's own marker is back
    held = h.session.fault_latch.get()
    assert held is not None and held.run_id == RUN_ID and f"run {RUN_ID}" in held.reason
    sourced = sources(tmp_path)

    with pytest.raises(FaultLatched), h.transaction():
        pytest.fail("a sourcing transaction must not start")  # pragma: no cover

    stuck = make_harness(tmp_path)  # another process, the gate still stuck: recovers first, refuses again
    stuck.sim.inject(IgnoreDz(channels=[GATE]))
    with pytest.raises(CleanupUnverified), stuck.transaction():
        pytest.fail("the body must not run")  # pragma: no cover
    assert read_inflight(own_marker(tmp_path)) == crashed
    assert sources(tmp_path) == sourced and auto_calibration(tmp_path) is False

    repaired = make_harness(tmp_path)  # the gate is repaired: the next recovery restores the crashed run's state
    with repaired.transaction(run=False, intent="after the repair") as tx:
        assert tx.recovery is not None and tx.recovery.verified == "sim_state"
        restore = [s for s in tx.recovery.steps if s.step == "restore"]
        assert len(restore) == 1 and restore[0].ok and "restored to on" in restore[0].detail
    assert auto_calibration(tmp_path) is True
    assert not marker_files(tmp_path) and sources(tmp_path) == sourced


@pytest.mark.full
def test_a_held_latch_leaves_the_auto_calibration_state_to_the_kept_marker(
        tmp_path: Path, fault_json_unwritable: Callable[[bool], None]) -> None:
    """The marker that stays carries the state (its recovery restores it), so the held latch, once it reaches the
    disk, carries none: after a fault clear nothing restores it a second time."""
    crash(tmp_path)
    h = make_harness(tmp_path)
    h.sim.inject(IgnoreDz(channels=[GATE]))
    with pytest.raises(CleanupUnverified), h.transaction(run=False, intent="next"):
        pytest.fail("the body must not run")  # pragma: no cover
    held = h.session.fault_latch.get()
    assert held is not None and held.auto_calibration is None
    kept = read_inflight(own_marker(tmp_path))
    assert kept is not None and kept.auto_calibration_before == "on"
    fault_json_unwritable(False)
    with pytest.raises(FaultLatched), h.transaction():  # the held latch reaches the disk first
        pytest.fail("a sourcing transaction must not start")  # pragma: no cover
    on_disk = FaultRecord.model_validate_json((tmp_path / "fault.json").read_text(encoding="utf-8"))
    assert on_disk.run_id == RUN_ID and on_disk.auto_calibration is None


@pytest.mark.full
def test_an_unverified_recovery_names_the_crashed_run_in_the_latch(tmp_path: Path) -> None:
    crash(tmp_path)
    h = make_harness(tmp_path)
    h.sim.inject(IgnoreDz(channels=[GATE]))
    with pytest.raises(CleanupUnverified) as caught, h.transaction(run=False):
        pytest.fail("the body must not run")  # pragma: no cover
    assert caught.value.report.latched_fault and caught.value.report.latch_error is None
    record = h.session.fault_latch.get()
    assert record is not None and record.run_id == RUN_ID and f"run {RUN_ID}" in record.reason
    assert not marker_files(tmp_path)  # the latch on disk holds the station


# -- r2c: the same at the service level -------------------------------------------------------------------------------


@pytest.mark.full
def test_r2c_the_service_reports_the_unwritten_latch_and_blocks_the_next_run(
        tmp_path: Path, fault_json_unwritable: Callable[[bool], None]) -> None:
    world = make_world(tmp_path)
    world.use_faults("stuck_gate", [{"kind": "ignore_dz", "channels": [GATE]}])
    svc = world.service()

    def sourced() -> int:
        return sum(1 for r in world.sim_log("nmos_stuck_gate") if r.source and r.outcome != "dropped")

    try:
        plan = svc.validate_plan(**IDVG)
        assert plan.tier == "ok" and plan.plan_id is not None
        first = svc.run_plan(plan.plan_id)
        assert first.status == "fault" and first.error_code == "cleanup_unverified"
        told = " ".join([first.message or "", *first.next_steps])
        assert "could NOT be written" in told and "latch is set" not in told
        assert not (world.state_dir / "fault.json").exists()
        assert own_marker(world.state_dir, "nmos_stuck_gate").exists()
        after_first = sourced()
        assert after_first > 0

        status = svc.station_status(refresh=False)
        assert status.inflight_marker and status.fault is not None and "held by this process" in status.fault.reason
        again = svc.validate_plan(**IDVG)
        assert again.tier == "blocked" and "R-FAULT-01" in {f.rule_id for f in again.findings}
        assert again.plan_id is not None
        second = svc.run_plan(again.plan_id)
        assert not second.ok and sourced() == after_first

        session = svc.executor._session
        settings = yaml.safe_load((world.cfg / "settings.yaml").read_text(encoding="utf-8"))
        settings["visa"]["timeout_ms"] = 20000  # a config edit rebuilds the session: the held latch goes along
        world.write_config("settings.yaml", settings)
        rebuilt = svc.station_status(refresh=False)
        assert svc.executor._session is not session
        assert rebuilt.fault is not None and "held by this process" in rebuilt.fault.reason

        shutdown = svc.safe_shutdown("operator stop")  # the gate is still stuck
        assert not shutdown.ok and shutdown.cleanup is not None and shutdown.cleanup.latch_error is not None
        assert "could NOT be written" in (shutdown.message or "") and "latch is set" not in (shutdown.message or "")
        assert own_marker(world.state_dir, "nmos_stuck_gate").exists() and sourced() == after_first
    finally:
        svc.close()


# -- r1: state files that are not UTF-8 -------------------------------------------------------------------------------


def test_r1_a_non_utf8_fault_json_counts_as_latched_and_a_verified_shutdown_clears_it(tmp_path: Path) -> None:
    h = make_harness(tmp_path)
    (tmp_path / "fault.json").write_bytes(NOT_UTF8_FAULT)
    record = h.session.fault_latch.get()
    assert record is not None and "not UTF-8" in record.reason
    before = len(h.log)
    with pytest.raises(FaultLatched), h.transaction():
        pytest.fail("a sourcing transaction must not start")  # pragma: no cover
    assert len(h.log) == before
    shutdown = h.session.safe_shutdown(reason="operator")  # never gated
    assert shutdown.verified == "sim_state"
    h.session.fault_latch.clear(by="owner", shutdown=shutdown)
    assert h.session.fault_latch.get() is None and not (tmp_path / "fault.json").exists()
    with h.transaction() as tx:
        acquire(tx, h.hook)
    assert_global_invariant(h)


def test_r1_a_non_utf8_marker_is_recovered_by_safe_shutdown_and_by_the_next_transaction(tmp_path: Path) -> None:
    h = make_harness(tmp_path)
    own_marker(tmp_path).write_bytes(NOT_UTF8_MARKER)
    marker = read_inflight(own_marker(tmp_path))
    assert marker is not None and "not UTF-8" in marker.intent
    for _ in range(2):
        assert h.session.safe_shutdown(reason="operator").verified == "sim_state"
    assert not marker_files(tmp_path)
    assert any(e.ev == "recovery_cleanup" for e in h.daily.events)

    own_marker(tmp_path).write_bytes(NOT_UTF8_MARKER)
    with h.transaction(run=False, intent="after a corrupt marker") as tx:
        assert tx.recovery is not None and tx.recovery.verified == "sim_state"
        acquire(tx, h.hook)
    assert not marker_files(tmp_path)


@pytest.mark.full
def test_r1_status_lock_status_safe_shutdown_and_fault_clear_work_with_non_utf8_files(tmp_path: Path) -> None:
    world = make_world(tmp_path)
    world.state_dir.mkdir(parents=True, exist_ok=True)
    (world.state_dir / "fault.json").write_bytes(NOT_UTF8_FAULT)
    own_marker(world.state_dir).write_bytes(NOT_UTF8_MARKER)
    svc = world.service()
    admin = B1500Admin(svc)
    try:
        lock = admin.lock_status()
        assert lock.ok and lock.inflight_marker and lock.fault is not None and "not UTF-8" in lock.fault.reason
        status = svc.station_status(refresh=False)
        assert status.fault is not None and status.inflight_marker
        assert svc.validate_plan(**IDVG).tier == "blocked"
        shutdown = svc.safe_shutdown("operator")
        assert shutdown.ok and shutdown.cleanup is not None and shutdown.cleanup.verified == "sim_state"
        assert not marker_files(world.state_dir)
        cleared = admin.fault_clear(by="owner")
        assert cleared.ok and cleared.cleared and not (world.state_dir / "fault.json").exists()
        assert svc.validate_plan(**IDVG).tier == "ok"
    finally:
        svc.close()


@pytest.mark.parametrize("content", [b'{"id": "\xff"}', None], ids=["not-utf8", "unreadable"])
def test_an_abort_file_that_cannot_be_read_is_one_request_for_one_run(tmp_path: Path, content: bytes | None,
                                                                      retry_clock: FakeClock) -> None:
    file = AbortFile(tmp_path, "SIM::nmos_basic")
    running = AbortWatch(file, run_id="S20261127T000000Z-0001")  # started before the file was written
    if content is None:
        file.path.mkdir()  # reading a folder fails with an OSError on every platform
    else:
        file.path.write_bytes(content)
    request = file.read()
    assert request is not None and request.id == CORRUPT_ID
    later = AbortWatch(file, run_id="S20261127T000000Z-0002")  # started with the file already there
    assert running.pending() is not None and later.pending() is None  # a later run ignores it


def test_unreadable_fault_json_and_marker_fail_closed(tmp_path: Path, retry_clock: FakeClock) -> None:
    h = make_harness(tmp_path)
    (tmp_path / "fault.json").mkdir()
    record = h.session.fault_latch.get()
    assert record is not None and "unreadable" in record.reason
    with pytest.raises(FaultLatched), h.transaction():
        pytest.fail("a sourcing transaction must not start")  # pragma: no cover
    folder = own_marker(tmp_path / "elsewhere")
    folder.mkdir(parents=True)
    marker = read_inflight(folder)
    assert marker is not None and "unreadable" in marker.intent  # still counts: recovery runs


# -- the latch held by a process --------------------------------------------------------------------------------------


def test_a_held_latch_reaches_the_disk_as_the_first_cause_and_yields_to_a_file(
        tmp_path: Path, fault_json_unwritable: Callable[[bool], None]) -> None:
    latch = FaultLatch(tmp_path, audit=MemoryAuditSink(), backend="sim")
    with pytest.raises(PermissionError):
        latch.set("first", RUN_ID)
    held = latch.get()
    assert latch.held is not None and held is not None and held.run_id == RUN_ID and "first" in held.reason
    write = latch.write("second", None)
    assert not write.durable and write.already_latched and write.error_text is not None
    latch.flush()
    assert latch.held is not None  # still not writable
    fault_json_unwritable(False)
    latch.flush()
    assert latch.held is None
    record = latch.get()
    assert record is not None and record.reason == "first" and record.run_id == RUN_ID
    FaultLatch(tmp_path, audit=MemoryAuditSink(), backend="sim").clear(by="owner", shutdown=VERIFIED)
    assert latch.get() is None  # cleared by another process: nothing held comes back

    fault_json_unwritable(True)
    with pytest.raises(PermissionError):
        latch.set("third", None)
    rebuilt = FaultLatch(tmp_path, audit=MemoryAuditSink(), backend="sim")
    rebuilt.adopt(latch)  # a session rebuilt in this process keeps the latch
    elsewhere = FaultLatch(tmp_path / "other", audit=MemoryAuditSink(), backend="sim")
    elsewhere.adopt(latch)  # not for another state folder
    assert rebuilt.held == latch.held and elsewhere.held is None
    latch.clear(by="owner", shutdown=VERIFIED)  # a clear in this process drops the held latch
    assert latch.held is None and latch.get() is None


# -- r4: a second interrupt inside the exit ---------------------------------------------------------------------------


def _event(ev: str, label: str | None = None) -> Callable[[AuditEvent], bool]:
    return lambda e: e.ev == ev and (label is None or bool(e.data) and e.data.get("label") == label)  # type: ignore[union-attr]


SECOND_CTRL_C = [
    pytest.param(_event("checkpoint", "exception"), True, id="noting-the-exception"),
    pytest.param(_event("cleanup_step"), True, id="first-cleanup-step"),
    pytest.param(_event("cleanup_verified"), True, id="cleanup-verified"),
    pytest.param(_event("lock_released"), True, id="lock-released"),
    pytest.param(_event("cleanup_step"), False, id="first-cleanup-step-body-ok"),
    pytest.param(_event("cleanup_verified"), False, id="cleanup-verified-body-ok"),
]


class InterruptingSink(MemoryAuditSink):
    """A run sink that raises ``KeyboardInterrupt`` once, right after recording the first event ``when`` matches (a
    Ctrl-C that lands while the audit line is written)."""

    def __init__(self, when: Callable[[AuditEvent], bool]) -> None:
        super().__init__()
        self.when = when
        self.armed = True

    def _record(self, event: AuditEvent) -> None:
        super()._record(event)
        if self.armed and self.when(event):
            self.armed = False
            raise KeyboardInterrupt(f"second Ctrl-C at {event.ev}")


@pytest.mark.parametrize(("when", "first_ctrl_c"), SECOND_CTRL_C)
def test_r4_a_second_interrupt_inside_the_exit_still_cleans_up(
        tmp_path: Path, when: Callable[[AuditEvent], bool], first_ctrl_c: bool) -> None:
    h = make_harness(tmp_path)
    h.run.audit = InterruptingSink(when)

    def first() -> None:
        raise KeyboardInterrupt("first Ctrl-C during the read")

    if first_ctrl_c:
        h.at("during_read", first)
    with pytest.raises(KeyboardInterrupt) as caught, h.transaction() as tx:
        acquire(tx, h.hook)
    if first_ctrl_c:
        assert "first Ctrl-C" in str(caught.value)
        assert any("second Ctrl-C" in note for note in getattr(caught.value, "__notes__", []))
    else:
        assert "second Ctrl-C" in str(caught.value)
    assert tx.cleanup is not None and tx.cleanup.verified == "sim_state"
    assert_cleanup_order(h.events())
    h.sim.instrument.assert_safe()
    assert not marker_files(tmp_path) and h.session.fault_latch.get() is None
    assert h.session.lock.holder() is None and not h.session.lock.is_held()
    h.run.audit = MemoryAuditSink()
    with h.transaction(run=False, intent="next") as nxt:
        assert nxt.recovery is None


def test_r4_an_interrupt_while_the_latch_is_written_keeps_the_marker(tmp_path: Path,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    h = make_harness(tmp_path)
    h.sim.inject(IgnoreDz(channels=[GATE]))

    def interrupted(self: FaultLatch, reason: str, run_id: str | None, **kwargs: Any) -> Any:
        raise KeyboardInterrupt("Ctrl-C while fault.json is written")

    monkeypatch.setattr(FaultLatch, "write", interrupted)
    with pytest.raises(KeyboardInterrupt), h.transaction() as tx:
        acquire(tx, h.hook)
    assert tx.cleanup is not None and tx.cleanup.verified == "unverified"  # the cleanup ran to its end
    assert own_marker(tmp_path).exists()  # neither verified nor a latch on disk: it stays
    assert h.session.lock.holder() is None
    monkeypatch.undo()
    other = make_harness(tmp_path)
    other.sim.inject(IgnoreDz(channels=[GATE]))
    with pytest.raises(CleanupUnverified), other.transaction():
        pytest.fail("the body must not run")  # pragma: no cover
    assert other.session.fault_latch.get() is not None and (tmp_path / "fault.json").exists()


@pytest.mark.full
@pytest.mark.parametrize("stuck", [False, True], ids=["verified", "unverified"])
def test_an_interrupt_during_a_recovery_is_raised_after_the_recovery_completed(tmp_path: Path, stuck: bool) -> None:
    crash(tmp_path)
    h = make_harness(tmp_path)
    if stuck:
        h.sim.inject(IgnoreDz(channels=[GATE]))
    record = h.daily._record
    armed = [True]

    def interrupting(event: AuditEvent) -> None:
        record(event)
        if armed[0] and event.ev == "recovery_cleanup":
            armed[0] = False
            raise KeyboardInterrupt("Ctrl-C while the recovery is audited")

    h.daily._record = interrupting  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt) as caught, h.transaction(run=False):
        pytest.fail("the body must not run")  # pragma: no cover
    if stuck:  # latched with the crashed run named, and the refusal noted on the interrupt
        assert any("inflight recovery could not verify" in n for n in getattr(caught.value, "__notes__", []))
        latched = h.session.fault_latch.get()
        assert latched is not None and latched.run_id == RUN_ID and (tmp_path / "fault.json").exists()
        assert auto_calibration(tmp_path) is False
    else:  # recovered: auto-calibration restored, marker gone
        assert auto_calibration(tmp_path) is True and h.session.fault_latch.get() is None
        assert not marker_files(tmp_path)
        h.sim.instrument.assert_safe()
