"""Bus lifecycle on backend visa through ``B1500Service``: per transaction and per snapshot the VISA session opens,
locks, unlocks and closes (``visa.session: process`` keeps it open, still locking per call); a bus another client holds
makes a status ``busy`` and a run ``refused`` with nothing sent."""

from __future__ import annotations

from collections import defaultdict

from b1500_test_agent.models.sim import BusLockedFault
from b1500_test_agent.service import B1500Admin
from tests.support.visa_world import MEASUREMENT_CASES, VisaWorld, run_case

IDVG = next(c for c in MEASUREMENT_CASES if c["recipe_id"] == "mosfet.idvg")
BUS_EVENTS = ("bus_open", "bus_lock", "bus_unlock", "bus_close")


def snapshot_bus_events(world: VisaWorld) -> dict[str, list[str]]:
    """``tx`` -> bus events of the status snapshots in the daily audit."""
    groups: dict[str, list[str]] = defaultdict(list)
    for event in world.daily_events():
        if event.ev in BUS_EVENTS and event.intent == "snapshot" and event.tx:
            groups[event.tx].append(event.ev)
    return groups


def test_each_status_snapshot_opens_locks_unlocks_and_closes_the_bus(world: VisaWorld) -> None:
    bus = world.bus("nmos_basic")
    service = world.service(bus)
    for _ in range(3):
        status = service.station_status()
        assert status.ok and status.live == "fresh" and status.backend == "visa"
        assert bus.lock_is_free() and all(s.closed for s in bus.sessions)  # nothing held between calls
    groups = snapshot_bus_events(world)
    assert len(groups) == 3 and all(events == list(BUS_EVENTS) for events in groups.values())
    opens = [e for e in world.daily_events() if e.ev == "session_open"]
    assert len(opens) == 1 and opens[0].data is not None and opens[0].data["bus"] == "transaction"
    assert bus.stats.opens == bus.stats.closes == 3


def test_two_processes_alternate_without_ever_waiting_for_each_other(world: VisaWorld) -> None:
    """In-process stand-in for the MCP server and the CLI (two ``LoopBus`` objects = two VISA libraries, one
    instrument): with a lock timeout of 0 any lock still held by the other would fail the call at once."""
    world.set_visa(lock_timeout_ms=0)
    server_bus, cli_bus = world.bus("nmos_basic"), world.bus("nmos_basic")
    server = world.service(server_bus, adapter="mcp")
    cli = world.service(cli_bus, lock_timeout_s=0.0)
    assert run_case(server, IDVG).ok  # the MCP server measures, then sits idle
    status = cli.station_status()
    assert status.ok and status.live == "fresh" and status.outputs_on == []
    assert server.station_status().ok
    assert run_case(cli, IDVG).ok
    assert server.station_status().ok
    assert server_bus.lock_is_free()
    assert server_bus.stats.loads >= 1 and cli_bus.stats.loads >= 1  # each saw the other's saved instrument state
    assert {s.closed for s in server_bus.sessions + cli_bus.sessions} == {True}


def test_a_client_holding_the_bus_makes_status_busy_and_refuses_runs_without_sending(world: VisaWorld) -> None:
    """Another VISA client on this PC (a second program, or a server that keeps its session and lock for its whole
    life) holds the bus. EasyEXPERT runs on the B1500A itself and takes no lock here: the advice says so."""
    bus = world.bus("nmos_basic")
    service = world.service(bus)
    validation = service.validate_plan(recipe_id=IDVG["recipe_id"], **IDVG["request"])
    before = len(bus.instrument.command_log)
    with bus.foreign_lock():
        status = service.station_status()
        assert (status.status, status.error_code, status.live) == ("busy", "instrument_busy", "unavailable")
        assert "500 ms" in (status.live_error or "")
        result = service.run_confirmed_plan(validation.plan_id, summary=validation.summary)
    assert (result.ok, result.status, result.outcome, result.error_code) == (
        False, "busy", "refused", "instrument_busy")
    assert any("another VISA client on this PC holds the bus" in step and "EasyEXPERT running on the B1500A itself "
               "is seen by neither lock" in step for step in result.next_steps), result.next_steps
    assert len(bus.instrument.command_log) == before  # not a single command reached the instrument
    session = service.executor.session(service.config.get())
    assert session.fault_latch.get() is None and session.inflight() is None and session.lock.holder() is None
    assert run_case(service, IDVG).ok  # free again: the next run works


def test_bus_locked_fault_refuses_the_run_keeps_the_audit_trail_and_latches_an_unreachable_shutdown(
        world: VisaWorld) -> None:
    bus = world.bus("nmos_basic")
    service = world.service(bus)
    validation = service.validate_plan(recipe_id=IDVG["recipe_id"], **IDVG["request"])
    bus.inject(BusLockedFault(count=2))
    before = len(bus.instrument.command_log)
    status = service.station_status()
    assert (status.status, status.error_code) == ("busy", "instrument_busy")
    result = service.run_confirmed_plan(validation.plan_id, summary=validation.summary)
    assert (result.status, result.outcome, result.error_code, result.cleanup_verified) == (
        "busy", "refused", "instrument_busy", None)
    assert len(bus.instrument.command_log) == before and bus.stats.lock_refusals == 2
    events = world.run_events(result.run_id)
    assert [e.ev for e in events if e.ev.startswith(("bus_", "lock_"))] == [
        "lock_acquired", "bus_open", "bus_lock", "bus_close", "lock_released"]
    refused = next(e for e in events if e.ev == "bus_lock")
    assert refused.error is not None and refused.error.startswith("BusLocked")
    manifest = (world.run_dir(result.run_id) / "manifest.json").read_text(encoding="utf-8")
    assert '"outcome": "refused"' in manifest and '"error_code": "instrument_busy"' in manifest

    bus.inject(BusLockedFault())  # the other client keeps the bus: the shutdown cannot verify anything
    shutdown = service.safe_shutdown(reason="operator stop")
    assert (shutdown.ok, shutdown.status, shutdown.error_code) == (False, "fault", "cleanup_unverified")
    assert "BusLocked" in shutdown.cleanup.steps[0].detail
    assert len(bus.instrument.command_log) == before
    bus.clear_faults()
    cleared = B1500Admin(service).fault_clear(by="owner", actor="human")  # the human's command, exercised in a test
    assert cleared.ok and cleared.cleared and cleared.cleanup.verified == "lop"
    assert run_case(service, IDVG).ok


def test_process_mode_keeps_the_session_but_still_releases_the_lock_between_calls(world: VisaWorld) -> None:
    world.set_visa(session="process")
    bus = world.bus("nmos_basic")
    service = world.service(bus)
    for _ in range(3):
        assert service.station_status().ok
        assert bus.lock_is_free()  # another client may lock between calls
    assert run_case(service, IDVG).ok
    assert bus.stats.opens == 1 and bus.stats.locks == bus.stats.unlocks == 4 and bus.stats.closes == 0
    session = service.executor.session(service.config.get())
    assert session.bus_mode == "process" and session.bus_open
    opens = [e for e in world.daily_events() if e.ev == "session_open"]
    assert len(opens) == 1 and opens[0].data["bus"] == "process"
    with bus.foreign_lock():
        assert service.station_status().status == "busy"
    assert session.bus_open  # a refused lock does not tear down a healthy process session
    assert service.station_status().ok
    service.close()
    assert bus.stats.closes == 1 and not session.bus_open and all(s.closed for s in bus.sessions)


def test_process_mode_reopens_a_session_that_died_between_calls(world: VisaWorld) -> None:
    world.set_visa(session="process")
    bus = world.bus("nmos_basic")
    service = world.service(bus)
    assert service.station_status().ok
    bus.sessions[-1].close()  # power cycle or cable pulled while idle: the VISA session is invalid
    assert service.station_status().ok
    assert bus.stats.opens == 2 and not bus.sessions[-1].closed
