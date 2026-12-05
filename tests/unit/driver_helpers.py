"""Test doubles for the driver and session tests: a spy transport that records every command and answers from scripts
(``SpyTransport``), the same spy posing as hardware, answering ``UNT?`` and ``*LRN? 0`` by default (``HwSpy``), and a
cleanup event recorder (``Recorder``)."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Iterable, Mapping

from b1500_test_agent.models.plan import ChannelEnvelope, CompiledEnvelope


class SpyTransport:
    """A structural ``Transport`` (no ``transport/``, no simulator): records writes and queries in ``sent`` (bus order)
    and ``log`` (with the operation); answers queries from ``answers`` (per command, in order; a plain string is reused
    forever) and reads from ``reads``. An ``Exception`` instance in either script is raised instead of answered."""

    backend = "sim"
    resource = "SPY::unit"

    def __init__(
        self,
        answers: Mapping[str, str | Iterable[str | Exception]] | None = None,
        reads: Iterable[str | Exception] = (),
        stb: int = 0,
    ) -> None:
        self.sent: list[str] = []
        self.log: list[tuple[str, str]] = []
        self.timeouts: list[float | None] = []
        self.scaled: list[bool] = []
        """``scaled`` of every ``read`` (a read's read-timeout-scale flag), in order."""
        self._fixed: dict[str, str] = {}
        self._queued: dict[str, deque[str | Exception]] = defaultdict(deque)
        for cmd, answer in (answers or {}).items():
            if isinstance(answer, str):
                self._fixed[cmd] = answer
            else:
                self._queued[cmd].extend(answer)
        self._reads: deque[str | Exception] = deque(reads)
        self.stb = stb
        self.closed = False

    def open(self) -> None:
        self.log.append(("open", ""))

    def close(self) -> None:
        self.closed = True
        self.log.append(("close", ""))

    def lock(self) -> None:
        self.log.append(("lock", ""))

    def unlock(self) -> None:
        self.log.append(("unlock", ""))

    def write(self, cmd: str) -> None:
        self.sent.append(cmd)
        self.log.append(("write", cmd))

    def read(self, *, timeout_s: float | None = None, scaled: bool = True) -> str:
        self.log.append(("read", ""))
        self.timeouts.append(timeout_s)
        self.scaled.append(scaled)
        item = self._reads.popleft()
        if isinstance(item, Exception):
            raise item
        return item

    def query(self, cmd: str, *, timeout_s: float | None = None) -> str:
        self.sent.append(cmd)
        self.log.append(("query", cmd))
        self.timeouts.append(timeout_s)
        if self._queued.get(cmd):
            item = self._queued[cmd].popleft()
        elif cmd in self._fixed:
            item = self._fixed[cmd]
        else:
            raise AssertionError(f"SpyTransport has no answer for {cmd!r}")
        if isinstance(item, Exception):
            raise item
        return item

    def serial_poll(self) -> int:
        self.log.append(("poll", ""))
        return self.stb

    def device_clear(self) -> None:
        self.log.append(("device_clear", ""))


class ReadTimeout(Exception):
    """Stand-in for ``TransportTimeout`` (the driver never catches transport errors)."""


def envelope(**channels: tuple[float, float]) -> CompiledEnvelope:
    """``envelope(ch1=(3.0, 1e-3))`` -> allowlist {1: max |V| 3 V, max |I| 1 mA}; keys are ``ch<number>``."""
    return CompiledEnvelope(
        channels={
            int(name.removeprefix("ch")): ChannelEnvelope(role=name, max_abs_v=v, max_abs_i=i)
            for name, (v, i) in channels.items()
        }
    )


# -- a hardware-like spy (LOP? answers) and an event recorder for the session tests ----------------------------------


LOP_OFF = "LOP" + ",".join(["00"] * 10)

NO_ERROR = '0,"No Error."'

LRN0_ALL_OFF = "CL"
"""``*LRN? 0`` with every output switch OFF (PG p447 (4-129)): the hardware spy's default answer."""

UNT_NO_SPGU = ";".join(["B1511B,0", "B1511B,0", "B1517A,0", "B1517A,0"] + ["0,0"] * 6)
"""``UNT?`` of a mainframe without an HV-SPGU: the cleanup reads it once and skips its SPGU step."""


class Recorder:
    """Collects ``run_cleanup`` emit calls."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object] | None, str | None]] = []

    def __call__(self, ev: str, data: dict[str, object] | None = None, *, error: str | None = None) -> None:
        self.events.append((ev, data, error))


class HwSpy(SpyTransport):
    """``SpyTransport`` posing as hardware (``UNT?`` without an SPGU, ``*LRN? 0`` all off, unless a test answers
    them); ``fail_writes`` maps a command to exceptions raised on its writes."""

    backend = "visa"

    def __init__(self, *args: object, fail_writes: dict[str, list[Exception]] | None = None, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.fail_writes = fail_writes or {}
        self._fixed.setdefault("UNT?", UNT_NO_SPGU)  # no SPGU unless a test answers UNT? itself
        self._fixed.setdefault("*LRN? 0", LRN0_ALL_OFF)  # all output switches off unless a test answers it itself

    def write(self, cmd: str) -> None:
        failures = self.fail_writes.get(cmd)
        if failures:
            self.log.append(("write-failed", cmd))
            raise failures.pop(0)
        super().write(cmd)
