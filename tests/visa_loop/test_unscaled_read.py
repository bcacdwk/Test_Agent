"""The unscaled read form of the transport protocol (``Transport.read(timeout_s, scaled=False)``): the VISA link waits
exactly the given timeout whatever ``read_timeout_scale`` says, every wrapper forwards the flag, and the cleanup's
short read of what ``AB`` left in the output buffer uses it (a fixed host-side wait, not a computed measurement
time). ``HostClock.now``: the VISA link's is the host's monotonic clock, the simulator's its virtual clock."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from b1500_test_agent.driver.b1500 import B1500Driver
from b1500_test_agent.models.station import VisaSettings
from b1500_test_agent.session.cleanup import PARTIAL_READ_TIMEOUT_S, run_cleanup
from b1500_test_agent.session.raw_capture import RawCapture
from b1500_test_agent.transport.audit import AuditingTransport, MemoryAuditSink
from b1500_test_agent.transport.base import TransportTimeout, link_clock
from b1500_test_agent.transport.readonly import ReadOnlyTransport
from b1500_test_agent.transport.visa import VisaTransport
from tests.support.fake_visa import DEFAULT_RESOURCE, LoopBus
from tests.support.safety_harness import MemoryRun
from tests.support.scenarios import load_scenario, noiseless
from tests.support.spgu import open_sim
from tests.support.spy_transport import LOP_OFF, NO_ERROR, HwSpy, Recorder, SpyTransport


def opened(tmp_path: Path, **cfg: object) -> tuple[LoopBus, VisaTransport]:
    bus = LoopBus(tmp_path / "bus", noiseless(load_scenario("nmos_basic")))
    settings = VisaSettings(**{"resource": DEFAULT_RESOURCE, "timeout_ms": 1000, "lock_timeout_ms": 200, **cfg})
    transport = VisaTransport(settings, rm_factory=bus.manager)
    transport.open()
    transport.lock()
    return bus, transport


def test_an_unscaled_read_waits_exactly_its_timeout(tmp_path: Path) -> None:
    """Nothing pending: the scaled read waits 4 x 0.05 s of the loop's virtual time, the unscaled one 0.05 s and names
    scale 1 in its timeout error; ``timeout_ms`` is restored after both."""
    bus, transport = opened(tmp_path, read_timeout_scale=4.0)
    start = bus.instrument.clock
    with pytest.raises(TransportTimeout, match=r"read timeout 0.2 s = computed 0.05 s x read_timeout_scale 4\)"):
        transport.read(timeout_s=0.05)
    assert bus.instrument.clock == pytest.approx(start + 0.2)
    start = bus.instrument.clock
    with pytest.raises(TransportTimeout, match=r"read timeout 0.05 s = computed 0.05 s x read_timeout_scale 1\)"):
        transport.read(timeout_s=0.05, scaled=False)
    assert bus.instrument.clock == pytest.approx(start + 0.05)
    assert transport._inst.timeout == 1000
    transport.close()


def test_every_wrapper_forwards_the_flag() -> None:
    spy = SpyTransport(reads=["a", "b", "c"])
    AuditingTransport(spy, MemoryAuditSink()).read(timeout_s=1.0, scaled=False)
    ReadOnlyTransport(spy).read(timeout_s=1.0, scaled=False)
    RawCapture(spy, MemoryRun(), lambda *_a, **_k: None).read(timeout_s=1.0)  # type: ignore[arg-type]
    assert spy.scaled == [False, False, True] and spy.timeouts == [1.0, 1.0, 1.0]


def test_the_cleanup_reads_what_ab_left_unscaled() -> None:
    spy = HwSpy(answers={"ERRX?": NO_ERROR, "LOP?": LOP_OFF, "*LRN? 0": "CL"}, reads=["1.0E-9,2.0E-9,"])
    driver = B1500Driver(spy)
    driver._measurement_pending = True  # XE was issued and its read never completed
    outcome = run_cleanup(driver, always_abort=False, emit=Recorder())
    abort = outcome.report.steps[0]
    assert abort.step == "abort" and abort.ok and "the 14 characters measured before it" in abort.detail
    assert spy.scaled == [False] and spy.timeouts[0] == PARTIAL_READ_TIMEOUT_S


def test_the_link_clocks() -> None:
    sim = open_sim()
    audited = AuditingTransport(sim, MemoryAuditSink())
    assert link_clock(audited)() == sim.instrument.clock  # the wrapper's clock is the inner link's
    audited.wait(1.5)
    assert link_clock(audited)() == pytest.approx(sim.instrument.clock) == pytest.approx(1.5)
    before = time.monotonic()
    visa_now = VisaTransport(VisaSettings()).now()
    assert before <= visa_now <= time.monotonic()
    assert link_clock(SpyTransport()) is time.monotonic  # a link without its own clock lets real time pass
