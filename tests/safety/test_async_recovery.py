"""Auto-calibration (R-CAL-02): the recovery of a crashed asynchronous run restores the state its marker recorded,
after the outputs are verified off; an unverified cleanup (recovery or the run's own) leaves it off, latched."""

from __future__ import annotations

from pathlib import Path

import pytest

from b1500_test_agent.models.sim import IgnoreDz
from b1500_test_agent.session import CleanupUnverified, read_inflight
from b1500_test_agent.session.inflight import marker_files, marker_path
from tests.support.async_runs import crash_in_a_run_transaction, sim_auto_calibration, spawn_child
from tests.support.safety_harness import GATE, acquire, make_harness

SCENARIO = "nmos_basic"


@pytest.mark.parametrize("before", [True, False])
def test_the_next_transaction_recovers_a_crashed_async_run_and_restores_auto_calibration(tmp_path: Path,
                                                                                         before: bool) -> None:
    spawn_child(crash_in_a_run_transaction, tmp_path, before)
    marker = read_inflight(marker_path(tmp_path, f"SIM::{SCENARIO}"))
    assert marker is not None and marker.auto_calibration_before == ("on" if before else "off")
    assert sim_auto_calibration(tmp_path, SCENARIO) is False  # CM 0 was sent before the crash
    h = make_harness(tmp_path)
    with h.transaction(run=False, intent="after the crash") as tx:
        assert tx.recovery is not None and tx.recovery.verified == "sim_state"
        restore = [s for s in tx.recovery.steps if s.step == "restore"]
        assert len(restore) == 1 and restore[0].ok and "recovery of the crashed run" in restore[0].detail
        assert h.sim.instrument.state.auto_calibration is before
        assert read_inflight(marker_path(tmp_path, f"SIM::{SCENARIO}")).auto_calibration_before is None  # type: ignore[union-attr]
        h.sim.instrument.assert_safe()
        acquire(tx, h.hook)
    assert sim_auto_calibration(tmp_path, SCENARIO) is before
    assert [c for c in h.log if c.mnemonic == "CM"][-1].args == (["1"] if before else ["0"])
    steps = [e.data["step"] for e in h.events(run=False) if e.ev == "cleanup_step" and e.data]
    assert steps.index("restore") == steps.index("verify") + 1  # after the verified recovery, before the body


def test_safe_shutdown_is_the_recovery_and_restores_auto_calibration(tmp_path: Path) -> None:
    spawn_child(crash_in_a_run_transaction, tmp_path, True)
    h = make_harness(tmp_path)
    report = h.session.safe_shutdown(reason="after a kill")
    assert report.verified == "sim_state" and report.steps[-1].step == "restore" and report.steps[-1].ok
    assert "restored to on" in report.steps[-1].detail
    assert sim_auto_calibration(tmp_path, SCENARIO) is True
    assert any(e.ev == "recovery_cleanup" for e in h.events(run=False))
    assert not marker_files(tmp_path)


def test_an_unverified_recovery_leaves_auto_calibration_off(tmp_path: Path) -> None:
    spawn_child(crash_in_a_run_transaction, tmp_path, True)
    h = make_harness(tmp_path)
    h.sim.inject(IgnoreDz(channels=[GATE]))
    with pytest.raises(CleanupUnverified), h.transaction(run=False):
        pass
    assert h.session.fault_latch.get() is not None
    restore = [e.data for e in h.events(run=False) if e.ev == "cleanup_step" and e.data and
               e.data["step"] == "restore"]
    assert len(restore) == 1 and restore[0]["ok"] is False and "stays off" in str(restore[0]["detail"])
    assert sim_auto_calibration(tmp_path, SCENARIO) is False


def test_a_crashed_synchronous_transaction_has_nothing_to_restore(tmp_path: Path) -> None:
    from tests.support.safety_harness import crash_inside_transaction

    spawn_child(crash_inside_transaction, tmp_path)
    assert read_inflight(marker_path(tmp_path, f"SIM::{SCENARIO}")).auto_calibration_before is None  # type: ignore[union-attr]
    h = make_harness(tmp_path)
    with h.transaction(run=False) as tx:
        assert tx.recovery is not None and not any(s.step == "restore" for s in tx.recovery.steps)


def test_an_async_runs_own_unverified_cleanup_leaves_auto_calibration_off(tmp_path: Path) -> None:
    h = make_harness(tmp_path)
    h.sim.inject(IgnoreDz(channels=[GATE]))
    with pytest.raises(CleanupUnverified) as caught, h.transaction() as tx:
        tx.driver.set_auto_calibration(True)
        tx.suspend_auto_calibration(tx.driver.auto_calibration())
        acquire(tx, h.hook)
    assert h.session.fault_latch.get() is not None
    restore = [s for s in caught.value.report.steps if s.step == "restore"]
    assert len(restore) == 1 and not restore[0].ok and "stays off" in restore[0].detail
    assert sim_auto_calibration(tmp_path, SCENARIO) is False
