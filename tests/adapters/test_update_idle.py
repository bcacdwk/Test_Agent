"""``b1500 update`` waits for an idle instrument (review-v3 T77, R9-7/R8-11; step 1b of ``devtools/update.py``).

Before, ``update`` pulled, ran ``uv sync`` and re-executed itself while a run held the instrument lock, an in-flight
marker said a run was going on or interrupted, or the fault latch was set: a running server or ``b1500 run`` could
load modules of the new version during its cleanup or recovery. Now it reads the state folder (file reads only, as
``b1500 lock status``) right after the guard and stops before anything changes; ``--check`` reports the same
finding as an action and goes on; ``--continue`` (the second half, after the pull) does not repeat it.

The station is the fake one of ``test_update.py`` (``stations.py``): its state folder is ``<tmp>/state``.
"""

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

from b1500_test_agent.devtools import update
from b1500_test_agent.models.run import LockHolder
from b1500_test_agent.paths import ENV_CONFIG_DIR, ENV_DATA_DIR, ENV_HOME
from b1500_test_agent.session.fault import FaultLatch
from b1500_test_agent.session.inflight import InflightMarker, marker_path, write_inflight
from b1500_test_agent.session.lock import InstrumentLock
from b1500_test_agent.transport.audit import NullAuditSink
from tests.adapters.stations import Station, make_station
from tests.integration.helpers import REPO_ROOT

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
    assert not report.ready and not report.refused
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
    latch(state_dir(station))
    report = station.run()
    stopped_before_anything_changed(station, report, "fault latched: cleanup_unverified (test)")
    assert "fault clear" in "\n".join(report.actions)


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
    latch(state_dir(station))
    report = station.run(continued=True)
    assert "idle" not in [s.step for s in report.steps]


def test_the_guard_comes_first(station: Station) -> None:
    """Inside an agent session the update is refused before the state folder is even read."""
    latch(state_dir(station))
    report = station.run(environ={**station.environ, "CLAUDECODE": "1"})
    assert report.refused and [s.step for s in report.steps] == ["guard"]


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
