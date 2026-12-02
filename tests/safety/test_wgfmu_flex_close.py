"""``settings.wgfmu.flex_during_phase`` beyond the phase, on backend visa: the real ``VisaTransport`` and the real
``WgfmuDll`` over the fake ABI (visa-loop; ``LoopWgfmuLibrary`` is ``SimWgfmu`` on the loop's instrument).

The instrument here is the one the ATV-14 fallback exists for: its library refuses a session while ANY FLEX VISA
session is open, locked or not (``LoopBus.library_needs_closed_link``). With ``close`` the pre-execute read
(``read_live``), the cleanup's step 3 in ``safe_shutdown``, the in-flight recovery and the cleanup after a failed phase
close the FLEX link for the library and reopen and lock it afterwards, so the WGFMU plan validates and runs and the
safe state verifies on the hardware path (``verified: lop``, which needs step 3 complete); with ``unlock`` (the
control) the same instrument leaves the channels unread, R-WG-01 blocks the plan and the shutdown stays unverified.

The WGFMU safety rows (a run, a failing status poll, a relay that opens on the retry, a stuck relay, Ctrl-C at
``execute``), the ``safe_shutdown`` row and the recovery row (a process dies inside a phase with both channels
connected and the sequencer running; the next transaction recovers) run over both ``flex_during_phase`` values and both
``visa.session`` values (``process``: the ATV-13 fallback, one VISA session for the process): ``close`` on the
refusing instrument, ``unlock`` on the normal one. Every row asserts where the library ran (lock free; with ``close``
every FLEX session closed), that the FLEX link was locked again afterwards, and the outcome: verified on the hardware
path, or the fault latched. The simulator rows of both values are ``test_wgfmu_matrix.py``.
"""

from __future__ import annotations

import multiprocessing
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml

from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.driver.wgfmu import WgfmuSafeStateFailed
from b1500_test_agent.models.sim import SimFault, WgfmuDisconnectFails, WgfmuErrorFault
from b1500_test_agent.paths import ENV_CONFIG_DIR, ENV_DATA_DIR, ENV_HOME, Paths
from b1500_test_agent.service import ENV_SESSION_TAG, B1500Service
from b1500_test_agent.session import Session
from b1500_test_agent.session.inflight import marker_files
from b1500_test_agent.transport.wgfmu import api
from b1500_test_agent.transport.wgfmu.api import WgfmuError
from tests.safety.wgfmu_helpers import BOTTOM, ENVELOPE, TOP, program, wg_scenario
from tests.visa_loop.helpers import REPO_ROOT, VisaWorld, bus_factory, make_visa_world
from tests.visa_loop.loop import LoopBus, LoopWgfmuLibrary
from tests.visa_loop.test_sampling_visa import run_to_end

pytestmark = pytest.mark.wgfmu
SPAWN = multiprocessing.get_context("spawn")

MODES = [pytest.param(how, mode, id=f"{how}-{mode}") for how in ("unlock", "close")
         for mode in ("transaction", "process")]
"""``flex_during_phase`` x ``visa.session``."""


@dataclass
class Station:
    """One visa-loop station of a test: the bus (``refusing``: the library needs every FLEX session closed), the
    service and its session."""

    bus: LoopBus
    service: B1500Service
    session: Session


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[VisaWorld]:
    for name in (ENV_HOME, ENV_CONFIG_DIR, ENV_DATA_DIR, ENV_SESSION_TAG):
        monkeypatch.delenv(name, raising=False)
    w = make_visa_world(tmp_path / "visa")
    yield w
    w.close()


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool, bool]]:
    """``(C function, exclusive VISA lock free, every FLEX session of the bus closed)`` at each library call."""
    calls: list[tuple[str, bool, bool]] = []
    original = LoopWgfmuLibrary.dispatch

    def dispatch(self: LoopWgfmuLibrary, name: str, args: tuple[Any, ...]) -> int:
        calls.append((name, self.bus.lock_is_free(), all(s.closed for s in self.bus.sessions)))
        return original(self, name, args)

    monkeypatch.setattr(LoopWgfmuLibrary, "dispatch", dispatch)
    return calls


def configure(root: Path, how: str, mode: str) -> None:
    """``wgfmu.flex_during_phase`` and ``visa.session`` of the world's ``config/local/settings.yaml``."""
    path = root / "config" / "local" / "settings.yaml"
    settings = yaml.safe_load(path.read_text(encoding="utf-8"))
    settings["wgfmu"]["flex_during_phase"] = how
    settings["visa"]["session"] = mode
    path.write_text(yaml.safe_dump(settings, sort_keys=False), encoding="utf-8")


def make_station(world: VisaWorld, how: str, mode: str = "transaction", *, scenario: Any = None,
                 refusing: bool | None = None) -> Station:
    """A station on ``scenario`` (default ``wg_resistors``); the refusing instrument for ``close`` unless told."""
    configure(world.root, how, mode)
    bus = LoopBus(world.bus_dir, scenario or wg_scenario())
    bus.library_needs_closed_link = how == "close" if refusing is None else refusing
    service = world.service(bus)
    return Station(bus, service, service.executor.session(service.config.get()))


def assert_library_ran_released(seen: list[tuple[str, bool, bool]], how: str) -> None:
    assert seen, "the library was never called"
    assert all(free for _, free, _ in seen), "a library call while a FLEX session held the exclusive lock"
    if how == "close":
        assert all(closed for _, _, closed in seen), "a library call while a FLEX session was open"


def wgfmu_state_safe(bus: LoopBus) -> bool:
    bus.sync_in()
    return all(not s.connected and not s.running for s in bus.instrument.state.wgfmu.values())


# -- the pre-execute read and safe_shutdown on the instrument the fallback is for --------------------------------------


@pytest.mark.parametrize("how", ["close", "unlock"])
def test_the_pre_execute_read_follows_the_setting_through_a_link_that_refuses_an_open_session(
        how: str, world: VisaWorld, seen: list[tuple[str, bool, bool]]) -> None:
    st = make_station(world, how, refusing=True)
    with st.session.transaction(intent="pre-execute read", envelope=None, run=None) as tx:
        live = tx.snapshot(wgfmu=True)
        assert not st.bus.lock_is_free()  # the transaction's FLEX link holds the bus again
    rsu = {k: v for k, v in (live.switch_states or {}).items() if k.startswith("RSU")}
    if how == "close":
        assert live.wgfmu_channels == [TOP, BOTTOM] and rsu == {"RSU201.OUT": "open", "RSU202.OUT": "open"}
        assert_library_ran_released(seen, "close")
        assert [name for name, _, _ in seen][:2] == ["WGFMU_openSession", "WGFMU_getChannelIdSize"]
        assert st.bus.stats.opens == 2  # the transaction's link, reopened after the read
    else:  # the control: releasing the lock is not enough for this instrument
        assert live.wgfmu_channels is None and rsu == {}
        names = [name for name, _, _ in seen]
        assert names[0] == "WGFMU_openSession" and "WGFMU_getChannelIdSize" not in names


@pytest.mark.parametrize("how", ["close", "unlock"])
def test_safe_shutdown_follows_the_setting_through_a_link_that_refuses_an_open_session(
        how: str, world: VisaWorld, seen: list[tuple[str, bool, bool]]) -> None:
    st = make_station(world, how, refusing=True)
    result = st.service.safe_shutdown(reason="operator stop")
    assert result.cleanup is not None
    steps = [s for s in result.cleanup.steps if s.step == "wgfmu"]
    if how == "close":
        assert result.ok and result.cleanup.verified == "lop" and not result.cleanup.latched_fault, result.message
        assert [s.ok for s in steps] == [True] and steps[0].detail.startswith("flex closed, open_session")
        assert steps[0].detail.endswith("close_session, flex relocked")
        assert_library_ran_released(seen, "close")
    else:  # the hardware verification rests on step 3, which the refusing library never lets run
        assert not result.ok and result.cleanup.verified == "unverified" and result.cleanup.latched_fault
        assert all("open_session FAILED" in s.detail for s in steps)


def test_a_wgfmu_plan_validates_and_runs_with_close_on_a_link_that_refuses_an_open_session(
        world: VisaWorld, seen: list[tuple[str, bool, bool]]) -> None:
    """R-WG-01 needs the channel ids the pre-execute read returns: with ``close`` the plan runs end to end."""
    world.record_rsu_inputs("nmos_wgfmu")
    st = make_station(world, "close", scenario=world.bus("nmos_wgfmu").scenario)
    case = {"recipe_id": "wgfmu.pulsed_iv", "request": {"params": {}, "pin_map": "mosfet-wgfmu",
                                                         "dut_profile": "nmos-wgfmu"}}
    validation, result = run_to_end(st.service, case)
    assert result.ok and result.outcome == "completed" and result.cleanup_verified == "lop", result.message
    assert not any(f.rule_id == "R-WG-01" and f.severity == "block" for f in validation.findings)
    assert_library_ran_released(seen, "close")
    assert "WGFMU_execute" in [name for name, _, _ in seen]
    assert wgfmu_state_safe(st.bus) and st.bus.lock_is_free()


# -- the matrix: flex_during_phase x visa.session --------------------------------------------------------------------


@dataclass(frozen=True)
class Row:
    fault: SimFault | None = None
    raises: type[BaseException] | None = None
    latched: bool = False


ROWS = {
    "clean": Row(),
    "status_fails": Row(WgfmuErrorFault(fn="status", code=3050), WgfmuError),
    "relay_opens_on_retry": Row(WgfmuDisconnectFails(channels=[TOP], count=1), WgfmuSafeStateFailed),
    "stuck_relay": Row(WgfmuDisconnectFails(channels=[TOP]), WgfmuSafeStateFailed, latched=True),
    "interrupt_at_execute": Row(None, KeyboardInterrupt),
}


@pytest.mark.parametrize("row", sorted(ROWS))
@pytest.mark.parametrize(("how", "mode"), MODES)
def test_wgfmu_phase_rows(how: str, mode: str, row: str, world: VisaWorld, seen: list[tuple[str, bool, bool]],
                          monkeypatch: pytest.MonkeyPatch) -> None:
    case = ROWS[row]
    st = make_station(world, how, mode)
    if case.fault is not None:
        st.bus.inject(case.fault)
    if row == "interrupt_at_execute":
        original = LoopWgfmuLibrary.dispatch

        def dispatch(self: LoopWgfmuLibrary, name: str, args: tuple[Any, ...]) -> int:
            if name == "WGFMU_execute":
                raise KeyboardInterrupt
            return original(self, name, args)

        monkeypatch.setattr(LoopWgfmuLibrary, "dispatch", dispatch)
    raised: BaseException | None = None
    tx = None
    try:
        with st.session.transaction(intent=f"wgfmu {row}", envelope=ENVELOPE, run=None) as tx, \
                tx.wgfmu_phase() as wg:
            wg.load(program())
            wg.run()
    except BaseException as exc:  # noqa: BLE001 - KeyboardInterrupt is one of the rows
        raised = exc
    assert tx is not None and tx.cleanup is not None
    assert (None if raised is None else type(raised)) is case.raises, f"expected {case.raises}, got {raised!r}"
    assert tx.cleanup.latched_fault == case.latched
    assert tx.wgfmu_link.phases == (["closed"] if how == "close" else ["unlocked"])
    if row != "interrupt_at_execute":
        assert_library_ran_released(seen, how)
    if case.latched:
        assert st.session.fault_latch.get() is not None
    else:
        assert tx.cleanup.verified == "lop" and wgfmu_state_safe(st.bus), tx.cleanup
    assert st.bus.lock_is_free() and not marker_files(world.state_dir)
    if mode == "transaction":
        assert all(s.closed for s in st.bus.sessions)
    if case.fault is not None and row != "status_fails":  # the cleanup's step 3 released the link as configured
        released = [s.detail for s in tx.cleanup.steps if s.step == "wgfmu"]
        first = ("flex closed" if how == "close" else "flex released") + ", open_session"
        assert released and all(first in d for d in released), released


@pytest.mark.parametrize(("how", "mode"), MODES)
def test_safe_shutdown_rows(how: str, mode: str, world: VisaWorld, seen: list[tuple[str, bool, bool]]) -> None:
    st = make_station(world, how, mode)
    result = st.service.safe_shutdown(reason="operator stop")
    assert result.ok and result.cleanup is not None and result.cleanup.verified == "lop", result.message
    step = next(s for s in result.cleanup.steps if s.step == "wgfmu")
    assert step.ok and step.detail.startswith("flex closed" if how == "close" else "flex released")
    assert_library_ran_released(seen, how)
    names = [name for name, _, _ in seen]
    assert names.count("WGFMU_disconnect") == 2 and "WGFMU_connect" not in names and "WGFMU_execute" not in names
    assert st.bus.lock_is_free()


def crash_inside_a_visa_phase(root: str, bus_dir: str, refusing: bool, ready: Any) -> None:
    """Child process: a transaction and its WGFMU phase on the visa-loop, both channels connected and a long sequencer
    run started; the loop's shared state saved; the process dies without any cleanup (marker, RSUs connected, the
    sequencer running stay behind; the library session dies with the process)."""
    bus = LoopBus(Path(bus_dir), wg_scenario())
    bus.library_needs_closed_link = refusing
    service = B1500Service(paths=Paths.from_env({}, repo_root=Path(root)), bus_factory=bus_factory(bus),
                           registry=RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT), lock_timeout_s=2.0)
    session = service.executor.session(service.config.get())
    tx = session.transaction(intent="crashing wgfmu body", envelope=ENVELOPE, run=None)
    tx.__enter__()
    wg = tx.wgfmu_phase().__enter__()
    wg.load(program(sequences={"201": [["drive", 20]], "202": [["sense", 20]]}))
    wg.api.update()
    wg.connect(TOP)
    wg.connect(BOTTOM)
    wg.api.execute()
    bus.touch()
    bus.sync_out()
    ready.set()
    os._exit(5)


@pytest.mark.parametrize(("how", "mode"), MODES)
def test_recovery_rows(how: str, mode: str, world: VisaWorld, seen: list[tuple[str, bool, bool]]) -> None:
    configure(world.root, how, mode)
    ready = SPAWN.Event()
    child = SPAWN.Process(target=crash_inside_a_visa_phase,
                          args=(str(world.root), str(world.bus_dir), how == "close", ready))
    child.start()
    child.join(120)
    assert ready.is_set() and child.exitcode == 5
    st = make_station(world, how, mode)
    assert not wgfmu_state_safe(st.bus)  # the dead process left both RSUs connected and the sequencer running
    assert [m.marker.intent for m in marker_files(world.state_dir)] == ["crashing wgfmu body"]
    with st.session.transaction(intent="after the crash", envelope=None, run=None) as tx:
        assert tx.recovery is not None and tx.recovery.verified == "lop", tx.recovery
        step = next(s for s in tx.recovery.steps if s.step == "wgfmu")
        assert step.ok and step.detail.startswith("flex closed" if how == "close" else "flex released")
        assert "disconnect 201" in step.detail and "disconnect 202" in step.detail
    assert_library_ran_released(seen, how)
    assert wgfmu_state_safe(st.bus) and st.session.fault_latch.get() is None
    assert not marker_files(world.state_dir) and st.bus.lock_is_free()


def test_the_refusing_mode_bites_inside_a_phase_with_unlock(world: VisaWorld) -> None:
    """The control of the matrix: ``unlock`` on the refusing instrument cannot open the library session at all."""
    st = make_station(world, "unlock", refusing=True)
    with pytest.raises(WgfmuError) as caught, st.session.transaction(intent="refused", envelope=ENVELOPE,
                                                                    run=None) as tx, tx.wgfmu_phase() as wg:
        wg.load(program())
    assert caught.value.rc == api.COMMUNICATION_ERROR and "open session" in str(caught.value)
    assert tx.cleanup is not None
