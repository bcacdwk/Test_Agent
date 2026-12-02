"""The emergency stop does not depend on a valid configuration (``config.ShutdownConfig``, ``service/shutdown.py``
``shutdown_invalid``, ``service/status.py`` ``status_invalid``; review-v3 T01).

What must hold, from a fresh process (a CLI call, or an MCP server that a harness restarted after a hard kill):

- **An unrelated broken file never leaves outputs on.** The policy or the station profile that does not load:
  ``safe_shutdown`` still runs on the files that do (settings; the station profile when it loads; on the simulator its
  scenario), runs the in-flight recovery of a crashed run (outputs off and verified, the marker gone, the run archived
  ``aborted``) and says which files it used. Every other tool stays refused (``invalid_config``). A draft pin map with
  a typo or a broken DUT profile no longer invalidates the configuration at all (it disables that name only, WP30.30):
  the shutdown and the recovery run on the full configuration and measurements stay possible.
- **``station_status`` on an invalid configuration still tells the truth about the state folder:** the fault latch,
  this resource's in-flight marker of an interrupted run ("outputs may be on", ``safe_shutdown`` first), the lock
  holder; file reads only, nothing reaches the instrument.
- **Only settings that do not load leave nothing to talk to:** the refusal says outputs may still be on and the human
  must fix the settings; nothing is sent. The same holds on the simulator for a scenario that does not load.
- On **backend visa** (visa-loop) the same shutdown runs on the local settings; a station profile that is not a
  ``config/local/`` file is not used (the instrument-wide steps run).

Repro r3 of the review (report R5): a killed asynchronous run plus a broken ``pinmaps/draft.yaml`` made the next
process's ``safe_shutdown`` a no-op (0 commands, marker kept) and ``station_status`` report ``inflight_marker: false``.
The same crash beside a broken policy keeps the invalid-configuration path covered.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.models.run import LockHolder
from b1500_test_agent.session import FaultLatch, InflightMarker, InstrumentLock
from b1500_test_agent.session.inflight import marker_files, marker_path, write_inflight
from b1500_test_agent.transport.audit import NullAuditSink
from tests.integration.async_helpers import (
    SCENARIO,
    crash_inside_an_async_run,
    manifest_of,
    sim_state_safe,
    timed_world,
)
from tests.integration.helpers import IDVG, World, make_world
from tests.visa_loop.helpers import VisaWorld, make_visa_world
from tests.visa_loop.loop import DEFAULT_RESOURCE

BROKEN_YAML = "terminals: {gate: [oops}\n"
"""A YAML syntax error, as a half-edited draft pin map has it."""
BROKEN_POLICY = "soft_limits: {voltage_v: [oops}\n"
"""A half-edited policy: the configuration is invalid."""


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    w = make_world(tmp_path)
    yield w
    for service in w.services:
        service.close()
    for executor in w.executors:
        executor.close()


@pytest.fixture
def visa(tmp_path: Path) -> Iterator[VisaWorld]:
    w = make_visa_world(tmp_path / "visa")
    yield w
    w.close()


def draft_pin_map(folder: Path) -> Path:
    path = folder / "pinmaps" / "draft.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(BROKEN_YAML, encoding="utf-8")
    return path


def broken_policy(folder: Path) -> Path:
    path = folder / "policy.yaml"
    if path.exists():
        path.with_name("policy.yaml.orig").write_bytes(path.read_bytes())
    path.write_text(BROKEN_POLICY, encoding="utf-8")
    return path


def mnemonics(log: list[Any]) -> list[str]:
    return [r.mnemonic for r in log if r.outcome == "ok"]


def stale_marker(state_dir: Path, resource: str, run: str | None = None) -> Path:
    """A marker of a transaction whose process died (pid 0: no process, no lock held)."""
    path = marker_path(state_dir, resource)
    write_inflight(path, InflightMarker(tx="T20261202T000000Z-dead", run=run, intent="crashed transaction",
                                        resource=resource, backend="visa" if "GPIB" in resource else "sim",
                                        pid=999_999, host="lab-pc", adapter="mcp", since=datetime.now(UTC)))
    return path


# -- r3: a crashed run and an unrelated broken file ------------------------------------------------------------------


def test_a_fresh_process_recovers_a_crashed_run_beside_a_broken_pin_map(world: World) -> None:
    """Repro r3 as reported: the broken draft pin map is disabled by name, so the fresh process sees a valid
    configuration, reports the interrupted run and recovers it on the full configuration."""
    timed_world(world, timing="scaled(0.05)")
    run_id = crash_inside_an_async_run(world)
    assert sim_state_safe(world)  # the dead run left its outputs on
    draft_pin_map(world.cfg)
    service = world.service(adapter="mcp")
    status = service.station_status()
    assert (status.ok, status.error_code) == (False, "interrupted_run"), status.message
    assert status.inflight_marker and "safe_shutdown" in status.next_steps[0]
    assert status.config is not None and status.config.ok
    assert any("pin map 'draft' is disabled" in w for w in status.config.warnings)
    result = service.safe_shutdown("turn start")
    assert result.ok and result.cleanup is not None and result.cleanup.verified == "sim_state", result.message
    assert "configuration is invalid" not in result.message
    assert not marker_files(world.state_dir) and sim_state_safe(world) == []
    manifest = manifest_of(world, run_id)
    assert manifest is not None and manifest.outcome == "aborted" and "in-flight recovery" in manifest.message
    assert service.validate_plan(**IDVG).ok  # measurements stay possible


def test_a_fresh_process_recovers_a_crashed_run_beside_a_broken_policy(world: World) -> None:
    timed_world(world, timing="scaled(0.05)")
    run_id = crash_inside_an_async_run(world)
    assert [m.marker.run for m in marker_files(world.state_dir)] == [run_id]
    assert sim_state_safe(world)  # the dead run left its outputs on
    broken_policy(world.cfg)
    service = world.service(adapter="mcp")  # a fresh process: it never loaded a valid configuration
    sent = len(world.sim_log(SCENARIO))

    status = service.station_status()
    assert (status.ok, status.status, status.error_code) == (False, "error", "invalid_config")
    assert status.inflight_marker and status.resource == f"SIM::{SCENARIO}", status.message
    assert f"run {run_id}" in status.message and "outputs may be on" in status.message
    assert "safe_shutdown" in status.next_steps[0] and "never edit" in status.next_steps[-1]
    assert status.config is not None and any("policy.yaml" in (p.file or "") for p in status.config.problems)
    assert len(world.sim_log(SCENARIO)) == sent  # file reads only

    result = service.safe_shutdown("turn start")
    assert result.ok and result.cleanup is not None and result.cleanup.verified == "sim_state", result.message
    assert "policy.yaml does not load" in result.message
    assert "used: settings, station profile, sim scenario nmos_timed" in result.message
    sent_now = mnemonics(world.sim_log(SCENARIO)[sent:])
    assert {"AB", "DZ", "CL"} <= set(sent_now), sent_now
    assert not marker_files(world.state_dir) and sim_state_safe(world) == []
    manifest = manifest_of(world, run_id)
    assert manifest is not None and manifest.outcome == "aborted" and "in-flight recovery" in manifest.message
    assert manifest.cleanup is not None and manifest.cleanup.verified == "sim_state"
    calls = [e.data for e in world.audit_events() if e.ev == "tool_call" and e.data]
    assert any(c["tool"] == "safe_shutdown" and c["status"] == "ok" for c in calls)

    after = service.station_status()
    assert after.error_code == "invalid_config" and not after.inflight_marker
    assert "outputs may be on" not in after.message and not any("safe_shutdown" in s for s in after.next_steps)
    assert service.validate_plan(**IDVG).error_code == "invalid_config"  # still no measurement


@pytest.mark.parametrize("broken", ["pin map", "DUT profile", "policy"])
def test_a_fresh_process_shuts_down_with_an_unrelated_file_broken(world: World, broken: str) -> None:
    """Repro r2: no crash, one broken file; the shutdown reaches the instrument and verifies the safe state. A broken
    pin map or DUT profile only disables its name (the configuration stays valid; a plan naming the broken
    ``nmos-generic`` is blocked by R-DUT-01); a broken policy invalidates the configuration."""
    if broken == "pin map":
        draft_pin_map(world.cfg)
    elif broken == "DUT profile":
        world.write_config("duts/nmos-generic.yaml", {"device_type": "nmos", "terminals": "not a mapping"})
    else:
        world.write_config("policy.yaml", {"soft_limits": {"voltage_v": 50.0}})  # soft above hard: invalid
    service = world.service(adapter="mcp")
    plan = service.validate_plan(**IDVG)
    expected = {"pin map": ("ok", None), "DUT profile": ("blocked", "blocked_by_rules"),
                "policy": ("error", "invalid_config")}
    assert (plan.status, plan.error_code) == expected[broken], plan.message
    result = service.safe_shutdown("")
    assert result.ok and result.cleanup is not None and result.cleanup.verified == "sim_state", result.message
    if broken == "policy":
        assert "does not load" in result.message and "used: settings, station profile" in result.message
    else:
        assert "configuration is invalid" not in result.message
    assert {"DZ", "CL"} <= set(mnemonics(world.sim_log()))


def test_without_a_station_profile_the_instrument_wide_steps_run(world: World) -> None:
    world.write_config("station.yaml", {"name": "half-edited", "modules": "not a list"})
    result = world.service(adapter="mcp").safe_shutdown("station broken")
    assert result.ok and result.cleanup is not None and result.cleanup.verified == "sim_state", result.message
    assert "used: settings, policy, sim scenario nmos_basic" in result.message
    assert "without a station profile only the instrument-wide steps ran" in result.message
    sent = mnemonics(world.sim_log())
    assert {"AB", "DZ", "CL"} <= set(sent) and "ERSSP" not in sent  # no declared switch to return to rest


@pytest.mark.parametrize("broken", ["settings", "scenario"])
def test_settings_that_do_not_load_leave_nothing_to_talk_to(world: World, broken: str) -> None:
    """Without settings (or, on the simulator, without its scenario) there is no instrument to reach: the refusal says
    outputs may still be on, nothing is sent, and ``station_status`` still lists the markers of the data folder."""
    if broken == "settings":
        (world.cfg / "settings.yaml").write_text("backend: [sim\n", encoding="utf-8")
    else:
        world.write_config("sim/scenarios/nmos_basic.yaml", {"name": "nmos_basic", "slots": "broken"})
    stale_marker(world.state_dir, "SIM::nmos_basic", run="S20261202T000000Z-dead")
    service = world.service(adapter="mcp")
    result = service.safe_shutdown("stop")
    assert (result.ok, result.status, result.error_code) == (False, "error", "invalid_config")
    assert "could NOT reach the instrument" in result.message and "outputs may still be on" in result.message
    assert "tell the human now" in result.next_steps[0]
    assert world.sim_log() == [] and marker_files(world.state_dir)
    status = service.station_status()
    assert status.error_code == "invalid_config" and status.inflight_marker
    assert "inflight-sim-nmos_basic.json" in status.message and "outputs may be on" in status.message
    assert "tell the human now" in status.next_steps[0]


def test_station_status_on_an_invalid_config_names_the_latch_and_the_lock_holder(world: World) -> None:
    broken_policy(world.cfg)
    FaultLatch(world.state_dir, audit=NullAuditSink(), backend="sim").write("cleanup unverified (test)", None)
    lock = InstrumentLock(world.state_dir, "SIM::nmos_basic")
    holder = LockHolder(pid=4242, host="lab-pc", adapter="cli", since=datetime.now(UTC))
    service = world.service(adapter="mcp")
    with lock.acquire(holder):
        status = service.station_status()
    assert status.error_code == "invalid_config" and status.fault is not None
    assert status.lock_holder is not None and status.lock_holder.pid == 4242
    assert "FAULT LATCHED: cleanup unverified (test)" in status.message
    assert "safe_shutdown" in status.next_steps[0] and "fault clear" in status.next_steps[0]
    assert world.sim_log() == []


# -- backend visa (visa-loop) ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("broken", ["pin map", "policy"])
def test_on_visa_a_broken_file_does_not_stop_the_shutdown_or_the_recovery(visa: VisaWorld, broken: str) -> None:
    """A broken local pin map disables that name only (the configuration stays valid, the interrupted run is reported
    as such); a broken local policy invalidates it, and the shutdown runs on the local settings and station."""
    bus = visa.bus("nmos_basic")
    if broken == "pin map":
        draft_pin_map(visa.local)
    else:
        broken_policy(visa.local)
    marker = stale_marker(visa.state_dir, DEFAULT_RESOURCE)
    service = visa.service(bus, adapter="mcp")
    status = service.station_status()
    expected = "interrupted_run" if broken == "pin map" else "invalid_config"
    assert status.error_code == expected and status.inflight_marker and status.backend == "visa", status.message
    assert "safe_shutdown" in status.next_steps[0]
    if broken == "policy":
        assert "interrupted: transaction" in status.message
        assert bus.instrument.command_log == []
    result = service.safe_shutdown("turn start")
    assert result.ok and result.cleanup is not None and result.cleanup.verified == "lop", result.message
    used = "used: settings, station profile" + (", policy" if broken == "pin map" else "")
    assert result.backend == "visa" and (used in result.message) == (broken == "policy"), result.message
    assert not marker.exists()
    assert any(e.ev == "recovery_cleanup" for e in visa.audit_events())
    bus.instrument.assert_safe()


def test_on_visa_a_station_profile_outside_config_local_is_not_used(visa: VisaWorld) -> None:
    (visa.local / "station.yaml").unlink()  # the example station would be used on sim; visa never reads examples
    bus = visa.bus("nmos_basic")
    result = visa.service(bus, adapter="mcp").safe_shutdown("no local station")
    assert result.ok and result.cleanup is not None and result.cleanup.verified == "lop", result.message
    assert "used: settings, policy" in result.message and "without a station profile" in result.message
    bus.instrument.assert_safe()
