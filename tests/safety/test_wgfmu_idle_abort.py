"""A failed idle WGFMU ``abort`` (no ``connect`` or ``execute`` in this transaction: the shutdown's own library
session) is covered by ``initialize`` ("resets all WGFMU channels", WG p120 (4-50)) when ``initialize`` and every
``disconnect`` succeed: the shutdown verifies, nothing latches and the abort's text stays in the step detail. A failed
``initialize`` or ``disconnect`` still leaves the cleanup unverified and latches the fault; an ``abort`` after a
measurement is never covered, nor in the recovery of a run whose process ended (a stale in-flight marker: its
sequencer may still run), nor while a fault latch is set whose cleanup left the WGFMU safe state unconfirmed
(``FaultRecord.wgfmu_unconfirmed``, which a later such cleanup also sets on a latch already set). The probe's library
session reports a ``status`` failure alone as INFO and still checks the channels. Simulator, visa-loop and fake
ABI only."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from b1500_test_agent.driver.guard import OutputGuard
from b1500_test_agent.driver.wgfmu import WgfmuDriver, WgfmuSafeStateFailed
from b1500_test_agent.models.bringup import ProbeReport
from b1500_test_agent.models.run import FaultRecord
from b1500_test_agent.models.sim import (
    BusLockedFault,
    IgnoreDz,
    ModulesOverride,
    WgfmuDisconnectFails,
    WgfmuErrorFault,
)
from b1500_test_agent.models.sources import ChannelSetup
from b1500_test_agent.models.station import SimSlot
from b1500_test_agent.service import B1500Admin, B1500Service
from b1500_test_agent.service.probe import _Probe
from b1500_test_agent.session import CleanupUnverified
from b1500_test_agent.session import fault as fault_module
from b1500_test_agent.session.fault import FaultLatch
from b1500_test_agent.session.inflight import InflightMarker, write_inflight
from b1500_test_agent.session.wgfmu_live import SessionCheck, check_session
from b1500_test_agent.session.wgfmu_phase import wgfmu_installed
from b1500_test_agent.transport.audit import MemoryAuditSink
from b1500_test_agent.transport.wgfmu import api
from b1500_test_agent.transport.wgfmu.api import WgfmuError
from tests.support.fake_visa import DEFAULT_RESOURCE, LoopBus
from tests.support.plans import lab_station
from tests.support.safety_harness import make_harness
from tests.support.visa_world import VisaWorld, make_visa_world
from tests.support.wgfmu_harness import (
    BOTTOM,
    ENVELOPE,
    SMU,
    TOP,
    FakeApi,
    body,
    make_wg_harness,
    wg_scenario,
)

pytestmark = pytest.mark.wgfmu

COVERED = "abort failed (covered by initialize): "


@pytest.fixture
def world(tmp_path: Path) -> Iterator[VisaWorld]:
    w = make_visa_world(tmp_path)
    yield w
    w.close()


def always(fn: str, code: int = api.UNIDENTIFIED_ERROR, calls: int = 4) -> list[WgfmuErrorFault]:
    """``fn`` fails on each of its first ``calls`` calls (``wgfmu_error`` is one-shot per fault)."""
    return [WgfmuErrorFault(fn=fn, code=code, nth=n) for n in range(1, calls + 1)]


def visa_service(world: VisaWorld, *faults: object) -> B1500Service:
    bus = LoopBus(world.bus_dir, wg_scenario())
    for fault in faults:
        bus.inject(fault)  # type: ignore[arg-type]
    return world.service(bus)


def wgfmu_steps(steps) -> list:
    return [s for s in steps if s.step == "wgfmu"]


def driven() -> tuple[WgfmuDriver, FakeApi]:
    """A guarded driver over ``FakeApi`` whose channel ``TOP`` was configured (DC mode) and connected."""
    fake = FakeApi()
    wg = WgfmuDriver(fake, OutputGuard(ENVELOPE, switches=lab_station().switches))  # type: ignore[arg-type]
    wg.configure(TOP, ChannelSetup(mode="dc"))
    wg.connect(TOP)
    fake.calls.clear()
    return wg, fake


# -- the driver -------------------------------------------------------------------------------------------------------


def test_an_idle_abort_failure_is_covered_by_initialize_and_keeps_its_text() -> None:
    fake = FakeApi()
    fake.fail["abort"] = WgfmuError(api.UNIDENTIFIED_ERROR, "abort: refused", function="abort")
    report = WgfmuDriver(fake, None).safe_state([TOP, BOTTOM])  # type: ignore[arg-type]
    assert fake.names() == ["abort", "initialize", "disconnect", "disconnect"]
    assert report.ok and report.disconnected == (TOP, BOTTOM)
    name, ok, detail = report.steps[0]
    assert name == "abort" and ok and detail.startswith(COVERED) and "abort: refused" in detail
    assert report.detail.startswith(COVERED) and "FAILED" not in report.detail


def test_an_interrupt_during_the_idle_abort_is_still_handed_back() -> None:
    fake = FakeApi()
    fake.fail["abort"] = KeyboardInterrupt()
    report = WgfmuDriver(fake, None).safe_state([TOP])  # type: ignore[arg-type]
    assert isinstance(report.deferred, KeyboardInterrupt) and report.steps[0][2].startswith(COVERED)


def test_an_abort_after_a_run_elsewhere_is_not_covered() -> None:
    """``assume_driven``: a measurement may have run through another driver or process, so the abort is not idle."""
    fake = FakeApi()
    fake.fail["abort"] = WgfmuError(api.UNIDENTIFIED_ERROR, "abort: refused", function="abort")
    wg = WgfmuDriver(fake, None)  # type: ignore[arg-type]
    wg.assume_driven()
    report = wg.safe_state([TOP, BOTTOM])
    assert not report.ok and "abort FAILED" in report.detail and COVERED not in report.detail
    assert report.disconnected == (TOP, BOTTOM)


def test_an_abort_after_a_connect_is_not_covered() -> None:
    """A DC measurement runs no sequencer, but its channels were connected: the abort is not idle."""
    wg, fake = driven()
    fake.fail["abort"] = WgfmuError(api.UNIDENTIFIED_ERROR, "abort: refused", function="abort")
    report = wg.safe_state()
    assert not report.ok and "abort FAILED" in report.detail and report.disconnected == (TOP,)


@pytest.mark.parametrize("failing", ["initialize", "disconnect"])
def test_the_abort_stays_failed_when_initialize_or_a_disconnect_fails(failing: str) -> None:
    fake = FakeApi()
    fake.fail["abort"] = WgfmuError(api.UNIDENTIFIED_ERROR, "abort: refused", function="abort")
    fake.fail[failing] = WgfmuError(3002, f"{failing}: refused", function=failing)
    report = WgfmuDriver(fake, None).safe_state([TOP, BOTTOM])  # type: ignore[arg-type]
    assert not report.ok and "abort FAILED" in report.detail and COVERED not in report.detail
    assert next(name for name, ok, _ in report.steps if not ok) == "abort"


# -- the simulator ----------------------------------------------------------------------------------------------------


def test_sim_shutdown_with_a_failing_idle_abort_verifies_without_a_latch(tmp_path: Path) -> None:
    h = make_wg_harness(tmp_path)
    for fault in always("abort"):
        h.sim.inject(fault)
    report = h.session.safe_shutdown(reason="operator stop")
    assert report.verified == "sim_state" and not report.latched_fault
    steps = wgfmu_steps(report.steps)
    assert len(steps) == 1 and steps[0].ok and COVERED in steps[0].detail
    assert "initialize" in steps[0].detail and steps[0].detail.endswith("close_session, flex relocked")


def test_an_abort_after_a_measurement_is_not_covered(tmp_path: Path) -> None:
    """The phase exit after a measurement: a failed ``abort`` fails the step whatever ``initialize`` did."""
    h = make_wg_harness(tmp_path)
    h.sim.inject(WgfmuErrorFault(fn="abort", code=api.UNIDENTIFIED_ERROR))
    with pytest.raises(WgfmuSafeStateFailed, match="abort FAILED"), h.transaction() as tx:
        body(tx, h)
    assert tx.cleanup is not None and not tx.cleanup.latched_fault  # the cleanup's retry aborts


# -- hardware verification (visa-loop) --------------------------------------------------------------------------------


def test_visa_shutdown_with_a_failing_idle_abort_verifies_without_a_latch(world: VisaWorld) -> None:
    result = visa_service(world, *always("abort")).safe_shutdown(reason="operator stop")
    assert result.ok and result.cleanup is not None and result.cleanup.verified == "lop"
    assert not result.cleanup.latched_fault
    steps = wgfmu_steps(result.cleanup.steps)
    assert len(steps) == 1 and steps[0].ok and COVERED in steps[0].detail
    verify = next(s for s in result.cleanup.steps if s.step == "verify")
    assert "every channel disconnected, session closed, FLEX relocked" in verify.detail


def test_visa_shutdown_with_a_failing_initialize_is_unverified_and_latches(world: VisaWorld) -> None:
    result = visa_service(world, *always("abort"), *always("initialize", 3002)).safe_shutdown(reason="x")
    assert not result.ok and result.cleanup is not None and result.cleanup.verified == "unverified"
    assert result.cleanup.latched_fault
    steps = wgfmu_steps(result.cleanup.steps)
    assert [s.ok for s in steps] == [False, False]
    assert all("initialize FAILED" in s.detail and "abort FAILED" in s.detail for s in steps)


def test_visa_shutdown_with_a_failing_disconnect_latches(world: VisaWorld) -> None:
    result = visa_service(world, *always("abort"), WgfmuDisconnectFails(channels=[TOP])).safe_shutdown(reason="x")
    assert not result.ok and result.cleanup is not None and result.cleanup.verified == "unverified"
    assert result.cleanup.latched_fault
    assert all(f"disconnect {TOP} FAILED" in s.detail and "abort FAILED" in s.detail
               for s in wgfmu_steps(result.cleanup.steps))


def stale_marker(service: B1500Service) -> None:
    """This resource's marker of a transaction whose process ended mid-run (pid 999999: no process, no lock held)."""
    session = service.executor.session(service.config.get())
    write_inflight(session.inflight_path, InflightMarker(
        tx="T20261202T000000Z-dead", intent="crashed WGFMU run", resource=session.transport.resource,
        backend="visa", pid=999_999, host="lab-pc", adapter="mcp", since=datetime.now(UTC)))


def test_visa_recovery_with_a_failing_abort_is_unverified_and_latches(world: VisaWorld) -> None:
    """The next transaction recovers the ended run: its fresh driver has not driven anything, yet the sequencer of the
    ended run may still be running, so a failed ``abort`` stays fatal although ``initialize`` and every ``disconnect``
    succeed."""
    service = visa_service(world, *always("abort"))
    stale_marker(service)
    session = service.executor.session(service.config.get())
    tx = session.transaction(intent="after the crash", envelope=None, run=None)
    with pytest.raises(CleanupUnverified, match="inflight recovery"), tx:
        pytest.fail("the body must not run")  # pragma: no cover
    assert tx.recovery is not None and tx.recovery.verified == "unverified" and tx.recovery.latched_fault
    record = session.fault_latch.get()
    assert record is not None and record.wgfmu_unconfirmed  # its WGFMU step failed
    steps = wgfmu_steps(tx.recovery.steps)
    assert steps and all("abort FAILED" in s.detail and COVERED not in s.detail for s in steps)
    assert all("initialize FAILED" not in s.detail and "disconnect" in s.detail for s in steps)


def test_visa_shutdown_recovering_a_crashed_run_with_a_failing_abort_latches(world: VisaWorld) -> None:
    """``safe_shutdown`` with this resource's stale marker: its cleanup is the recovery, so no abort is idle."""
    service = visa_service(world, *always("abort"))
    stale_marker(service)
    result = service.safe_shutdown(reason="turn start")
    assert not result.ok and result.cleanup is not None and result.cleanup.verified == "unverified"
    assert result.cleanup.latched_fault
    steps = wgfmu_steps(result.cleanup.steps)
    assert steps and all("abort FAILED" in s.detail and COVERED not in s.detail for s in steps)


# -- after a latched fault: the latch's WGFMU flag -------------------------------------------------------------------


def latch(world: VisaWorld, *, wgfmu_unconfirmed: bool) -> FaultRecord:
    """A fault latched before this test (as another process's cleanup leaves it) with its WGFMU flag."""
    first = FaultLatch(world.state_dir, audit=MemoryAuditSink(), backend="visa")
    first.set("cleanup unverified (earlier run)", None, wgfmu_unconfirmed=wgfmu_unconfirmed)
    record = first.get()
    assert record is not None and record.wgfmu_unconfirmed is wgfmu_unconfirmed
    return record


def on_disk(world: VisaWorld) -> FaultRecord:
    return FaultRecord.model_validate_json((world.state_dir / "fault.json").read_text(encoding="utf-8"))


def test_a_wgfmu_unconfirmed_latch_with_a_failing_abort_refuses_the_clear(world: VisaWorld) -> None:
    """The latching cleanup left the WGFMU unconfirmed, so its sequencer may still run: the clear's shutdown gets no
    idle-abort cover, stays unverified and the clear is refused with the first latch kept."""
    before = latch(world, wgfmu_unconfirmed=True)
    service = visa_service(world, *always("abort"))
    result = B1500Admin(service).fault_clear("owner", actor="human", reason="checked the station")
    assert not result.ok and not result.cleared and result.cleanup is not None
    assert result.cleanup.verified == "unverified" and result.reasons
    steps = wgfmu_steps(result.cleanup.steps)
    assert steps and all("abort FAILED" in s.detail and COVERED not in s.detail for s in steps)
    kept = on_disk(world)
    assert kept.set_at == before.set_at and kept.reason == before.reason and kept.wgfmu_unconfirmed


def test_an_smu_caused_latch_keeps_the_idle_abort_cover(world: VisaWorld) -> None:
    """A latch whose cleanup confirmed the WGFMU (or had none to confirm): the clear's own library session is idle,
    so ``initialize`` covers its failed abort and the clear succeeds."""
    latch(world, wgfmu_unconfirmed=False)
    service = visa_service(world, *always("abort"))
    result = B1500Admin(service).fault_clear("owner", actor="human", reason="checked the station")
    assert result.ok and result.cleared and not (world.state_dir / "fault.json").exists()
    assert result.cleanup is not None and result.cleanup.verified == "lop"
    steps = wgfmu_steps(result.cleanup.steps)
    assert len(steps) == 1 and steps[0].ok and COVERED in steps[0].detail


def test_a_later_unconfirmed_cleanup_upgrades_the_latch_and_keeps_its_first_record(world: VisaWorld) -> None:
    """An SMU-caused latch, then a shutdown whose WGFMU step fails (``initialize`` refused): the latch keeps its first
    reason and time but now says the WGFMU is unconfirmed, so the next clear gets no idle-abort cover."""
    before = latch(world, wgfmu_unconfirmed=False)
    failing = visa_service(world, *always("initialize", 3002))
    result = failing.safe_shutdown(reason="operator stop")
    assert not result.ok and result.cleanup is not None and result.cleanup.verified == "unverified"
    assert result.cleanup.latched_fault
    upgraded = on_disk(world)
    assert upgraded.wgfmu_unconfirmed and upgraded.set_at == before.set_at and upgraded.reason == before.reason
    fault_events = [e for e in world.audit_events() if e.ev == "fault"]
    assert fault_events and fault_events[-1].data is not None
    assert fault_events[-1].data["upgraded"] == "fault.json rewritten" and fault_events[-1].data["already_latched"]
    cleared = B1500Admin(visa_service(world, *always("abort"))).fault_clear("owner", actor="human",
                                                                             reason="checked the station")
    assert not cleared.cleared and on_disk(world).set_at == before.set_at
    assert all(COVERED not in s.detail for s in wgfmu_steps(cleared.cleanup.steps))  # type: ignore[union-attr]


def test_a_confirmed_or_smu_only_cleanup_never_downgrades_the_flag(tmp_path: Path) -> None:
    latched = FaultLatch(tmp_path, audit=MemoryAuditSink(), backend="sim")
    first = latched.write("wgfmu step failed", None, wgfmu_unconfirmed=True)
    assert first.durable and first.upgraded is None
    again = latched.write("an SMU cause later", None, wgfmu_unconfirmed=False)
    assert again.already_latched and again.upgraded is None
    record = latched.get()
    assert record is not None and record.wgfmu_unconfirmed and record.reason == "wgfmu step failed"


def test_an_upgrade_that_cannot_be_written_is_held_and_retried(tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    """``fault.json`` cannot be rewritten: this process applies the upgrade to that latch and ``flush`` writes it
    once the disk allows; another process reads the file as it is."""
    latched = FaultLatch(tmp_path, audit=MemoryAuditSink(), backend="sim")
    latched.set("smu cause", None, wgfmu_unconfirmed=False)
    real = fault_module.atomic_write_json

    def refuse(*args: object, **kwargs: object) -> None:
        raise PermissionError("sharing violation")

    monkeypatch.setattr(fault_module, "atomic_write_json", refuse)
    write = latched.write("wgfmu step failed", None, wgfmu_unconfirmed=True)
    assert write.durable and write.upgraded is not None and write.upgraded.startswith("held by this process")
    record = latched.get()
    assert record is not None and record.wgfmu_unconfirmed and record.reason == "smu cause"
    assert not FaultLatch(tmp_path, audit=MemoryAuditSink(), backend="sim").get().wgfmu_unconfirmed  # type: ignore[union-attr]
    latched.flush()  # still refused: kept
    monkeypatch.setattr(fault_module, "atomic_write_json", real)
    latched.flush()
    other = FaultLatch(tmp_path, audit=MemoryAuditSink(), backend="sim").get()
    assert other is not None and other.wgfmu_unconfirmed and other.reason == "smu cause"


def test_a_held_latch_is_upgraded_before_it_reaches_the_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    latched = FaultLatch(tmp_path, audit=MemoryAuditSink(), backend="sim")
    real = fault_module.atomic_write_json
    monkeypatch.setattr(fault_module, "atomic_write_json", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert not latched.write("smu cause", None, wgfmu_unconfirmed=False).durable
    write = latched.write("wgfmu step failed", None, wgfmu_unconfirmed=True)
    assert write.upgraded == "the latch held by this process"
    monkeypatch.setattr(fault_module, "atomic_write_json", real)
    latched.flush()
    record = FaultLatch(tmp_path, audit=MemoryAuditSink(), backend="sim").get()
    assert record is not None and record.wgfmu_unconfirmed and record.reason == "smu cause"


@pytest.mark.parametrize("content", [b"\xff\xfe not utf-8", b"{not json",
                                     b'{"reason": "old", "set_at": "2026-12-01T00:00:00Z"}'])
def test_a_latch_without_a_readable_record_counts_as_wgfmu_unconfirmed(tmp_path: Path, content: bytes) -> None:
    """Fail closed: a corrupt ``fault.json``, or a record without the flag, leaves the WGFMU unconfirmed."""
    (tmp_path / "fault.json").write_bytes(content)
    record = FaultLatch(tmp_path, audit=MemoryAuditSink(), backend="sim").get()
    assert record is not None and record.wgfmu_unconfirmed and "corrupt" in record.reason


def test_the_flag_is_required() -> None:
    with pytest.raises(ValidationError, match="wgfmu_unconfirmed"):
        FaultRecord(reason="x", set_at=datetime.now(UTC))  # type: ignore[call-arg]


SMU_ONLY = ((1, "B1525A"), (3, "B1517A"), (4, "B1517A"), (7, "B1520A"))
"""A mainframe without a WGFMU (the default scenario minus its B1530A)."""


def test_a_shutdown_without_a_cleanup_latches_unconfirmed_when_a_wgfmu_may_be_installed(tmp_path: Path) -> None:
    """The bus could not be taken, so no cleanup ran: a station whose last inventory lists a WGFMU (or none known)
    latches with the WGFMU unconfirmed; one whose inventory shows no WGFMU does not."""
    unknown = make_wg_harness(tmp_path / "unknown")
    unknown.sim.inject(BusLockedFault())
    assert unknown.session.safe_shutdown(reason="operator stop").latched_fault
    assert unknown.session.fault_latch.get().wgfmu_unconfirmed  # type: ignore[union-attr]
    with_wgfmu = make_wg_harness(tmp_path / "wgfmu")
    with_wgfmu.session.snapshot()
    with_wgfmu.sim.inject(BusLockedFault())
    with_wgfmu.session.safe_shutdown(reason="operator stop")
    assert with_wgfmu.session.fault_latch.get().wgfmu_unconfirmed  # type: ignore[union-attr]
    smu_only = make_harness(tmp_path / "smu")
    smu_only.sim.inject(ModulesOverride(slots=[SimSlot(slot=s, model=m) for s, m in SMU_ONLY]))
    assert not wgfmu_installed(smu_only.session.snapshot().inventory)
    smu_only.sim.inject(BusLockedFault())
    assert smu_only.session.safe_shutdown(reason="operator stop").latched_fault
    assert not smu_only.session.fault_latch.get().wgfmu_unconfirmed  # type: ignore[union-attr]


@pytest.mark.parametrize("phase", [False, True])
def test_an_smu_caused_transaction_latch_on_a_wgfmu_station_keeps_the_flag_false(tmp_path: Path, phase: bool) -> None:
    """A stuck SMU output leaves a sourcing transaction's cleanup unverified. Without a WGFMU phase there was nothing
    on the WGFMU to confirm; a phase whose exit confirmed the safe state needs no ``wgfmu`` step either."""
    h = make_wg_harness(tmp_path)
    h.sim.inject(IgnoreDz(channels=[SMU]))
    with pytest.raises(CleanupUnverified), h.transaction() as tx:
        if phase:
            body(tx, h)
        else:
            tx.driver.enable([SMU])
            tx.driver.force_v(SMU, 0.5, icomp=1e-3)
    assert tx.cleanup is not None and tx.cleanup.latched_fault and not wgfmu_steps(tx.cleanup.steps)
    record = h.session.fault_latch.get()
    assert record is not None and not record.wgfmu_unconfirmed


# -- the probe's library session --------------------------------------------------------------------------------------


def test_check_session_keeps_a_status_failure_apart() -> None:
    fake = FakeApi()
    fake.fail["status"] = WgfmuError(3015, "status: refused", function="status")
    result = check_session(fake, "R")  # type: ignore[arg-type]
    assert result.channels == [TOP, BOTTOM] and result.status is None and result.ok
    assert result.error is None and result.status_error is not None and result.status_error.function == "status"
    assert fake.names() == ["open_session", "channel_ids", "status", "close_session"]


def probe(world: VisaWorld, bus: LoopBus) -> ProbeReport:
    return B1500Admin(world.service(bus)).probe(wgfmu_session=True)


def test_the_probe_reports_a_status_failure_alone_as_info(world: VisaWorld) -> None:
    bus = world.bus("lab_station")
    bus.inject(WgfmuErrorFault(fn="status", code=3015))
    report = probe(world, bus)
    session = next(c for c in report.checks if c.name == "wgfmu session")
    assert session.status == "INFO" and "status not read: " in session.detail and "3015" in session.detail
    assert "channels 201, 202" in session.detail and report.ok
    assert bus.instrument.wgfmu_unit.session is None  # closed after the failure


ERR = WgfmuError(3015, "status: refused", function="status")


@pytest.mark.parametrize(("result", "status", "fragment"), [
    (SessionCheck(channels=[201, 202], status_error=ERR), "INFO", "status not read: "),
    (SessionCheck(channels=[201], status_error=ERR), "FAIL", "declares 202 it does not"),
    (SessionCheck(channels=[201, 202, 301, 302], status_error=ERR), "WARN", "installed but not in"),
    (SessionCheck(channels=[201, 202], status_error=ERR,
                  close_error=WgfmuError(api.UNIDENTIFIED_ERROR, "close_session: broken", function="close_session")),
     "FAIL", "closing the session failed"),
    (SessionCheck(error=WgfmuError(api.UNIDENTIFIED_ERROR, "channel_ids: broken", function="channel_ids")),
     "FAIL", "channel_ids: broken"),
])
def test_session_verdicts_with_a_status_failure(world: VisaWorld, result: SessionCheck, status: str,
                                                fragment: str) -> None:
    service = world.service(world.bus("lab_station"))
    checker = _Probe(service.config.get(), DEFAULT_RESOURCE)
    got, detail, _ = checker._session_verdict(result, DEFAULT_RESOURCE)
    assert got == status and fragment in detail, detail
