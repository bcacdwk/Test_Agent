"""``b1500 update`` waits for an idle instrument: a held lock, an in-flight marker or a latched fault stops it before
anything changes; ``--with-fault`` lets a latched fault pass (it stays latched; a lock or a marker still stops it) and
the update ends Not ready while the latch is set; ``--check`` reports it as an action and goes on; ``--continue``
does not repeat the idle step but reads the latch again at the end."""

from __future__ import annotations

import os
import shutil
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from b1500_test_agent.deploy import update
from b1500_test_agent.models.run import LockHolder
from b1500_test_agent.paths import ENV_CONFIG_DIR, ENV_DATA_DIR, ENV_HOME
from b1500_test_agent.session.fault import FaultLatch
from b1500_test_agent.session.inflight import InflightMarker, marker_path, write_inflight
from b1500_test_agent.session.lock import InstrumentLock
from b1500_test_agent.transport.audit import NullAuditSink
from tests.adapters.stations import Station, make_station
from tests.support.world import REPO_ROOT

RESOURCE = "GPIB0::17::INSTR"


@pytest.fixture
def station(tmp_path: Path) -> Station:
    return make_station(tmp_path)


def state_dir(station: Station) -> Path:
    return station.tmp / "state"


@contextmanager
def held_lock(folder: Path) -> Iterator[None]:
    """The instrument lock held by another thread for the ``with`` block (a lock object of its own, like another
    process: ``InstrumentLock`` is not re-entrant)."""
    taken, release = threading.Event(), threading.Event()

    def hold() -> None:
        holder = LockHolder(pid=4242, host="lab-pc", adapter="mcp", since=datetime.now(UTC))
        with InstrumentLock(folder, RESOURCE).acquire(holder):
            taken.set()
            release.wait(30)

    worker = threading.Thread(target=hold, daemon=True)
    worker.start()
    assert taken.wait(10)
    try:
        yield
    finally:
        release.set()
        worker.join(10)


def latch(folder: Path) -> None:
    FaultLatch(folder, audit=NullAuditSink(), backend="visa").set("cleanup_unverified (test)", None)


def marker(folder: Path) -> None:
    write_inflight(marker_path(folder, RESOURCE), InflightMarker(tx="T-1", run="H20261202T080000Z-0001",
                                                                 resource=RESOURCE, backend="visa", pid=4242))


def stopped_before_anything_changed(station: Station, report: update.UpdateReport, *found: str) -> None:
    assert not report.ready
    assert [s.step for s in report.steps] == ["guard", "idle"]
    assert report.steps[-1].status == "action"
    text = "\n".join(report.actions)
    assert all(part in text for part in found), text
    assert "nothing was changed" in text and "uv run b1500 shutdown" in text
    assert not station.ran("git", "pull") and not station.ran("uv", "sync") and not station.ran("npm")


def test_a_held_lock_stops_the_update(station: Station) -> None:
    with held_lock(state_dir(station)):
        report = station.run(lab=True)
    stopped_before_anything_changed(station, report, "instrument lock gpib0-17-instr held by pid 4242 on lab-pc (mcp)")


def test_an_inflight_marker_stops_the_update(station: Station) -> None:
    marker(state_dir(station))
    report = station.run(lab=True)
    stopped_before_anything_changed(station, report, "in-flight marker inflight-gpib0-17-instr.json",
                                    "run H20261202T080000Z-0001", "stale")


def test_a_latched_fault_stops_the_update(station: Station) -> None:
    """Without ``--with-fault`` a latch stops the update; the advice names both ways out."""
    latch(state_dir(station))
    report = station.run()
    stopped_before_anything_changed(station, report, "fault latched: cleanup_unverified (test)")
    text = "\n".join(report.actions)
    assert "fault clear --by NAME --reason TEXT" in text and "uv run b1500 update --with-fault" in text


def test_an_unreadable_latch_counts_as_latched(station: Station) -> None:
    folder = state_dir(station)
    folder.mkdir(parents=True)
    (folder / "fault.json").write_bytes(b"\xff\xfe not json")
    stopped_before_anything_changed(station, station.run(), "fault latched: fault.json is corrupt")


def test_all_three_are_listed(station: Station) -> None:
    folder = state_dir(station)
    marker(folder)
    latch(folder)
    with held_lock(folder):
        report = station.run(lab=True)
    stopped_before_anything_changed(station, report, "instrument lock", "in-flight marker", "fault latched")
    assert "3 finding(s)" in report.steps[-1].detail


def test_an_idle_instrument_lets_the_update_go_on(station: Station) -> None:
    folder = state_dir(station)
    with held_lock(folder):
        pass  # a lock file left behind by a finished run is no finding: the OS lock is free
    assert (folder / "locks").is_dir()
    report = station.run()
    assert report.ready, report.actions
    idle = next(s for s in report.steps if s.step == "idle")
    assert idle.status == "ok" and "no instrument lock held" in idle.detail
    assert station.ran("git", "pull", "--ff-only")


def test_check_reports_a_busy_instrument_and_goes_on(station: Station) -> None:
    marker(state_dir(station))
    report = station.run(check=True, interactive=False)
    assert not report.ready and [s.step for s in report.steps] == list(update.STEPS)
    assert next(s for s in report.steps if s.step == "idle").status == "action"
    assert any("in-flight marker" in a for a in report.actions)
    assert not station.ran("git", "pull")


def test_continue_does_not_repeat_the_check(station: Station) -> None:
    """``--continue`` skips the idle step, and its end reads the latch again: still set, it is Not ready."""
    latch(state_dir(station))
    report = station.run(continued=True)
    assert "idle" not in [s.step for s in report.steps]
    assert not report.ready and report.actions == [update.FAULT_ACTION]


def test_the_guard_comes_first(station: Station) -> None:
    """Inside an agent session the guard notes the actor (it refuses nothing); the idle step still stops on a latch
    before anything changes."""
    latch(state_dir(station))
    report = station.run(environ={**station.environ, "CLAUDECODE": "1"})
    assert report.actor == "agent" and report.steps[0].step == "guard" and report.steps[0].status == "ok"
    assert "actor agent (agent session marker CLAUDECODE" in report.steps[0].detail
    stopped_before_anything_changed(station, report, "fault latched: cleanup_unverified (test)")


def with_fault(station: Station, **kwargs: object) -> update.UpdateReport:
    return update.run_update(station.ctx(**kwargs), with_fault=True)  # type: ignore[arg-type]


@pytest.mark.parametrize("agent", [False, True], ids=["human", "agent"])
def test_with_fault_passes_a_latch_and_ends_not_ready(station: Station, agent: bool) -> None:
    folder = state_dir(station)
    latch(folder)
    environ = {**station.environ, "CLAUDECODE": "1"} if agent else station.environ
    report = with_fault(station, environ=environ)
    assert [s.step for s in report.steps] == list(update.STEPS)
    idle = next(s for s in report.steps if s.step == "idle")
    assert idle.status == "ok" and "fault latched (--with-fault: kept)" in idle.detail
    assert station.ran("git", "pull", "--ff-only") and station.ran("uv", "sync", "--frozen")
    assert not report.ready and report.actions == [update.FAULT_ACTION]
    assert "uv run b1500 fault clear --by NAME --reason TEXT" in update.format_verdict(report)
    assert any("--with-fault lets the update go on and the latch stays" in n for n in report.notes)
    assert FaultLatch(folder, audit=NullAuditSink(), backend="visa").get() is not None  # the latch stays


def test_with_fault_an_unreadable_latch_counts_as_latched(station: Station) -> None:
    folder = state_dir(station)
    folder.mkdir(parents=True)
    (folder / "fault.json").write_bytes(b"\xff\xfe not json")
    report = with_fault(station)
    assert not report.ready and report.actions == [update.FAULT_ACTION] and station.ran("git", "pull")
    assert "fault latched (fault.json is corrupt" in next(s for s in report.steps if s.step == "checks").detail


def test_with_fault_a_held_lock_still_stops_the_update(station: Station) -> None:
    folder = state_dir(station)
    latch(folder)
    with held_lock(folder):
        report = with_fault(station, lab=True)
    stopped_before_anything_changed(station, report, "instrument lock gpib0-17-instr held", "fault latched")


def test_with_fault_an_inflight_marker_still_stops_the_update(station: Station) -> None:
    folder = state_dir(station)
    latch(folder)
    marker(folder)
    stopped_before_anything_changed(station, with_fault(station), "in-flight marker inflight-gpib0-17-instr.json")


def test_with_fault_and_no_latch_is_an_ordinary_update(station: Station) -> None:
    report = with_fault(station)
    assert report.ready, report.actions
    assert "no fault latched" in next(s for s in report.steps if s.step == "checks").detail


def test_a_latch_set_during_the_update_ends_it_not_ready(station: Station) -> None:
    """The end reads the latch again: one set after the idle step (another process's unverified cleanup) is an
    action too."""
    station.doctor_checks = []
    folder = state_dir(station)
    ctx = station.ctx()
    original = ctx.doctor_report

    def doctor_and_latch() -> object:
        latch(folder)
        return original() if original is not None else None

    ctx.doctor_report = doctor_and_latch  # type: ignore[assignment]
    report = update.run_update(ctx)
    assert next(s for s in report.steps if s.step == "idle").status == "ok"
    assert not report.ready and report.actions == [update.FAULT_ACTION]


def test_station_facts_read_the_state_folder_of_an_invalid_configuration(tmp_path: Path,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    """While one pin map is broken, ``update`` still reads the state folder the settings name (the one
    ``safe_shutdown`` uses), not a default one."""
    root = tmp_path / "clone"
    shutil.copytree(REPO_ROOT / "config", root / "config", ignore=shutil.ignore_patterns("local"))
    (root / "pyproject.toml").write_text("[project]\nname = 'copy'\n", encoding="utf-8")
    local = root / "config" / "local"
    (local / "pinmaps").mkdir(parents=True)
    settings = yaml.safe_load((REPO_ROOT / "config" / "settings.example.yaml").read_text(encoding="utf-8"))
    settings["paths"] = {**settings.get("paths", {}), "data_root": "elsewhere"}
    (local / "settings.yaml").write_text(yaml.safe_dump(settings), encoding="utf-8")
    (local / "pinmaps" / "draft.yaml").write_text("name: [unclosed\n", encoding="utf-8")
    for name in (ENV_HOME, ENV_CONFIG_DIR, ENV_DATA_DIR):
        monkeypatch.delenv(name, raising=False)
    environ = {k: v for k, v in os.environ.items() if not k.startswith("B1500_")}
    ctx = update.UpdateContext(repo=root, environ={**environ, ENV_HOME: str(root)}, windows=False,
                               home=tmp_path / "home", interactive=True, ask=lambda q: False, say=lambda t: None)
    lab, folder, backend = update.station_facts(ctx)
    assert (lab, backend) == (False, "sim")
    assert folder == root / "elsewhere" / "state"
