"""The ``Transport`` protocol, the instrument ``Bus`` and the transport errors.

A transport moves FLEX text to and from one instrument and knows nothing about FLEX semantics, plans or policy:
``VisaTransport`` (real B1500A), ``SimTransport`` (in-process simulator) and the ``AuditingTransport`` wrapper. Every
method raises only ``TransportError`` subclasses on I/O problems. The session opens the link per transaction and per
status snapshot (``open -> lock -> ... -> unlock -> close``), so no process holds the VISA session or its exclusive
lock between calls and the CLI and the MCP server coexist; ``lock()``/``unlock()`` also release the bus inside an open
session (the WGFMU library phase, the ``visa.session: process`` fallback). Reads return the message text with the
read termination and any trailing ``\\r`` removed.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING, ClassVar, NamedTuple, Protocol, runtime_checkable

from b1500_test_agent.errors import B1500Error
from b1500_test_agent.models.common import Backend, ErrorCode

if TYPE_CHECKING:
    from b1500_test_agent.transport.wgfmu.api import WgfmuApi


class TransportError(B1500Error):
    """An I/O problem with the instrument link (result code ``transport_error``)."""

    code: ClassVar[ErrorCode] = "transport_error"


class TransportTimeout(TransportError):
    """The instrument did not answer (or accept a command) within the timeout."""


class TransportClosed(TransportError):
    """The transport is not open (never opened, or already closed)."""


class BusLocked(TransportError):
    """Another client holds the instrument's exclusive bus lock (a second VISA program on this PC, the simulated
    ``bus_locked`` fault); nothing was sent. Result code ``instrument_busy``. EasyEXPERT runs on the B1500A itself and
    does not take this PC's VISA lock (PG p23 (1-3): it is ended there before FLEX control)."""

    code: ClassVar[ErrorCode] = "instrument_busy"


@runtime_checkable
class Transport(Protocol):
    """Message-based link to one instrument; ``resource`` is e.g. ``GPIB0::17::INSTR`` or ``SIM::<scenario>``."""

    backend: Backend
    resource: str

    def open(self) -> None:
        """Connect (without taking the exclusive lock); calling it on an open transport does nothing."""
        ...

    def close(self) -> None:
        """Release the lock if held and disconnect; calling it on a closed transport does nothing; never raises."""
        ...

    def lock(self) -> None:
        """Take the exclusive bus lock (VISA ``lock_excl`` when ``visa.exclusive_lock``; a no-op otherwise and on
        the simulator). Raises ``BusLocked`` when another client holds it; calling it while locked does nothing."""
        ...

    def unlock(self) -> None:
        """Release the exclusive bus lock; calling it while unlocked does nothing."""
        ...

    def write(self, cmd: str) -> None:
        """Send one command line (the write termination is added by the transport)."""
        ...

    def read(self, *, timeout_s: float | None = None, scaled: bool = True) -> str:
        """Read one message; ``timeout_s`` overrides the default I/O timeout for this call. A link with a read-timeout
        scale (VISA ``read_timeout_scale``) applies it to ``timeout_s`` when ``scaled`` (the computed post-trigger
        reads); ``scaled=False`` waits exactly ``timeout_s`` (the cleanup's short read of what ``AB`` left)."""
        ...

    def query(self, cmd: str, *, timeout_s: float | None = None) -> str:
        """``write(cmd)`` then ``read()``."""
        ...

    def serial_poll(self) -> int:
        """The status byte, read without touching the output buffer."""
        ...

    def device_clear(self) -> None:
        """Selected device clear (SDC); recovery path only."""
        ...


@runtime_checkable
class BlockWriter(Protocol):
    """A link that sends a command header followed by a binary data block (the HV-SPGU ``ALW``/``ALS`` ALWG data):
    ``VisaTransport``, ``SimTransport`` and the wrappers that forward to them."""

    def write_block(self, cmd: str, data: bytes) -> None:
        """Send ``cmd`` (with the write termination), then ``data`` as raw bytes right after it."""
        ...


@runtime_checkable
class HostClock(Protocol):
    """A link that lets time pass on the host side without bus traffic (between status polls of an SPGU output, a
    held bias): the simulator advances its virtual clock, the VISA link sleeps."""

    def wait(self, seconds: float) -> None:
        """Let ``seconds`` (>= 0) pass."""
        ...

    def now(self) -> float:
        """The link's monotonic clock (s; only differences within one process mean anything): the host's
        ``time.monotonic()`` on VISA (the clock of ``RawBlock.xe_monotonic``), the virtual clock in the simulator."""
        ...


class Bus(NamedTuple):
    """The instrument links of one station (``make_bus``): ``flex`` carries FLEX text (VISA or simulator); ``wgfmu``
    is the WGFMU library (``WgfmuApi``, audited by ``AuditingWgfmu``): the simulated one, the ctypes binding
    ``WgfmuDll`` on visa (loaded at its first call) or ``None`` (fault ``wgfmu_dll_missing``). The session opens
    ``flex`` per transaction; the transaction's WGFMU phase opens and closes the library session."""

    flex: Transport
    wgfmu: WgfmuApi | None = None


@runtime_checkable
class StatefulTransport(Protocol):
    """A transport whose instrument state persists outside the process (the simulator): the session calls
    ``load_state()`` right after acquiring the instrument lock and ``save_state()`` right before releasing it."""

    def load_state(self) -> None:
        """Replace the persistent part of the instrument state with the stored one (no-op if nothing is stored)."""
        ...

    def save_state(self) -> None:
        """Store the persistent part of the instrument state (atomic write)."""
        ...


def link_clock(transport: object) -> Callable[[], float]:
    """``HostClock.now`` of the innermost link behind ``transport`` (``unwrap``), else the host's ``time.monotonic``
    (a link without its own clock lets real time pass)."""
    now = getattr(unwrap(transport), "now", None)
    return now if callable(now) else time.monotonic


def unwrap(transport: object) -> object:
    """The innermost transport behind wrappers that expose ``inner`` (such as ``AuditingTransport``)."""
    seen: set[int] = set()
    while id(transport) not in seen and hasattr(transport, "inner"):
        seen.add(id(transport))
        transport = transport.inner
    return transport


def state_hooks(transport: object) -> StatefulTransport | None:
    """The persistent-state hooks of ``transport`` (looking through wrappers), or ``None`` for stateless links."""
    inner = unwrap(transport)
    return inner if isinstance(inner, StatefulTransport) else None
