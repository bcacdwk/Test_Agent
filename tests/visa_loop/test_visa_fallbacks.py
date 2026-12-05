"""The two bring-up fallbacks of ``VisaSettings`` (settings switches, never a raised limit) over the visa-loop
resource: ``read_timeout_scale`` lengthens only the computed timeout of a post-trigger read (never a query,
``timeout_ms`` or a lock wait) and a timed-out read names its effective timeout in the audit; ``block_write`` frames an
``ALW``/``ALS`` block as two writes (``separate``, the default) or one ``write_raw`` (``joined``)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from b1500_test_agent.models.station import VisaSettings
from b1500_test_agent.transport.audit import AuditingTransport, MemoryAuditSink
from b1500_test_agent.transport.base import TransportTimeout
from b1500_test_agent.transport.visa import VisaTransport
from tests.support.fake_visa import DEFAULT_RESOURCE, LoopBus, LoopResource
from tests.support.scenarios import load_scenario, noiseless

SWEEP_FMT5 = ("FMT 5", "CN 3,4", "DV 3,0,0.1,1E-3", "MM 2,3", "WV 4,1,0,0,1.5,151,1E-4", "XE")
"""A 151-step gate sweep of nmos_basic (gate SMU4, drain SMU3): one measurement after ``XE``."""

REPO = Path(__file__).resolve().parents[2]

BLOCK = bytes([0x00, 0x01, 0x0A, 0xFF])
"""A block holding an LF byte: the joined frame must carry it untouched."""


def opened(bus: LoopBus, **cfg: object) -> VisaTransport:
    settings = VisaSettings(**{"resource": DEFAULT_RESOURCE, "timeout_ms": 1000, "lock_timeout_ms": 200, **cfg})
    transport = VisaTransport(settings, rm_factory=bus.manager)
    transport.open()
    transport.lock()
    return transport


def new_bus(tmp_path: Path, name: str) -> LoopBus:
    return LoopBus(tmp_path / name, noiseless(load_scenario("nmos_basic")))


def sweep_duration(tmp_path: Path) -> float:
    """Virtual seconds from ``XE`` to the data of ``SWEEP_FMT5`` on a fresh loop instrument."""
    bus = new_bus(tmp_path, "reference")
    transport = opened(bus)
    for cmd in SWEEP_FMT5:
        transport.write(cmd)
    start = bus.instrument.clock
    transport.read(timeout_s=30.0)
    transport.close()
    return bus.instrument.clock - start


@pytest.fixture
def timeouts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, float]]:
    """``(call, timeout in ms)`` of every resource ``read`` and ``lock_excl``."""
    seen: list[tuple[str, float]] = []
    read, lock = LoopResource.read, LoopResource.lock_excl

    def spy_read(self: LoopResource) -> str:
        seen.append(("read", float(self.timeout)))
        return read(self)

    def spy_lock(self: LoopResource, timeout: float | str = "default") -> None:
        seen.append(("lock", float(timeout)))
        lock(self, timeout)

    monkeypatch.setattr(LoopResource, "read", spy_read)
    monkeypatch.setattr(LoopResource, "lock_excl", spy_lock)
    return seen


def test_scale_2_doubles_a_post_trigger_read_timeout(tmp_path: Path, timeouts: list[tuple[str, float]]) -> None:
    duration = sweep_duration(tmp_path)
    timeout_s = 0.75 * duration  # shorter than the sweep; twice it is longer
    plain = opened(new_bus(tmp_path, "plain"))
    for cmd in SWEEP_FMT5:
        plain.write(cmd)
    with pytest.raises(TransportTimeout, match=r"x read_timeout_scale 1\)"):
        plain.read(timeout_s=timeout_s)
    plain.close()
    timeouts.clear()
    bus = new_bus(tmp_path, "scaled")
    scaled = opened(bus, read_timeout_scale=2.0)
    for cmd in SWEEP_FMT5:
        scaled.write(cmd)
    text = scaled.read(timeout_s=timeout_s)
    assert text.endswith(",") and len(text.split(",")) > 151  # the whole sweep arrived
    assert ("read", pytest.approx(round(2.0 * timeout_s * 1000.0))) in timeouts
    assert scaled._inst.timeout == 1000  # timeout_ms restored after the read
    scaled.close()


def test_a_scaled_read_that_times_out_names_its_effective_timeout_in_the_audit(tmp_path: Path) -> None:
    bus = new_bus(tmp_path, "bus")
    inner = opened(bus, read_timeout_scale=2.0)
    sink = MemoryAuditSink()
    transport = AuditingTransport(inner, sink)
    clock = bus.instrument.clock
    with pytest.raises(TransportTimeout):
        transport.read(timeout_s=0.05)  # nothing pending: waits the whole effective timeout
    assert bus.instrument.clock == pytest.approx(clock + 0.1)
    (event,) = [e for e in sink.events if e.ev == "read"]
    assert event.error is not None
    assert "read timeout 0.1 s = computed 0.05 s x read_timeout_scale 2" in event.error
    assert transport.query("*OPC?") == "1"  # the session survives
    inner.close()


def test_queries_timeout_ms_and_lock_waits_are_never_scaled(tmp_path: Path,
                                                           timeouts: list[tuple[str, float]]) -> None:
    transport = opened(new_bus(tmp_path, "bus"), read_timeout_scale=4.0, timeout_ms=1500, lock_timeout_ms=300)
    assert transport.query("*OPC?", timeout_s=0.5) == "1"
    assert transport.query("*OPC?") == "1"
    transport.write("*OPC?")
    assert transport.read() == "1"
    assert timeouts == [("lock", 300.0), ("read", 500.0), ("read", 1500.0), ("read", 1500.0)]
    assert transport._inst.timeout == 1500
    transport.close()


@pytest.mark.parametrize("value", [0.0, 0.5, 0.999, 10.001, 11.0, 100.0])
def test_a_scale_outside_1_to_10_is_rejected(value: float) -> None:
    with pytest.raises(ValidationError, match="read_timeout_scale"):
        VisaSettings(read_timeout_scale=value)


def test_settings_defaults_bounds_and_example_file() -> None:
    assert VisaSettings().read_timeout_scale == 1.0 and VisaSettings().block_write == "separate"
    assert VisaSettings(read_timeout_scale=10).read_timeout_scale == 10.0
    with pytest.raises(ValidationError, match="block_write"):
        VisaSettings(block_write="header_only")  # type: ignore[arg-type]
    described = VisaSettings.model_fields["read_timeout_scale"].description or ""
    assert "convention" in described and "not an instrument figure" in described.replace("\n", " ")
    example = yaml.safe_load((REPO / "config" / "settings.example.yaml").read_text(encoding="utf-8"))
    visa = VisaSettings(**example["visa"])
    assert visa.read_timeout_scale == 1.0 and visa.block_write == "separate"


@pytest.fixture
def frames(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    """``("write", text)`` and ``("write_raw", bytes)`` as the resource receives them; raw writes are recorded only
    (the simulator parses a block alone, not a joined frame)."""
    seen: list[tuple[str, Any]] = []
    write = LoopResource.write

    def spy_write(self: LoopResource, message: str) -> int:
        seen.append(("write", message))
        return write(self, message)

    def spy_raw(self: LoopResource, message: bytes) -> int:
        seen.append(("write_raw", bytes(message)))
        return len(message)

    monkeypatch.setattr(LoopResource, "write", spy_write)
    monkeypatch.setattr(LoopResource, "write_raw", spy_raw)
    return seen


def test_joined_is_one_write_raw_of_header_termination_and_block(tmp_path: Path,
                                                                 frames: list[tuple[str, Any]]) -> None:
    transport = opened(new_bus(tmp_path, "bus"), block_write="joined")
    transport.write_block("ALS 4", BLOCK)
    assert frames == [("write_raw", b"ALS 4\n" + BLOCK)]
    transport.close()
    frames.clear()
    crlf = opened(new_bus(tmp_path, "crlf"), block_write="joined", write_termination="\r\n")
    crlf.write_block("ALW 101,4", BLOCK)
    assert frames == [("write_raw", b"ALW 101,4\r\n" + BLOCK)]
    crlf.close()


def test_separate_writes_the_header_then_the_block(tmp_path: Path, frames: list[tuple[str, Any]]) -> None:
    transport = opened(new_bus(tmp_path, "bus"))
    assert transport.cfg.block_write == "separate"
    transport.write_block("ALS 4", BLOCK)
    assert frames == [("write", "ALS 4"), ("write_raw", BLOCK)]  # the resource appends the write termination
    transport.close()
