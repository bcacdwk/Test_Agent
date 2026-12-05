"""``VisaTransport``: the real B1500A over VISA, opened per transaction (``visa.session: process`` keeps it open).

The ONLY module that imports ``pyvisa`` (layering lint), lazily in ``open()``. Library: ``VisaSettings.library`` or
the vendor stack ``@ivi``. Terminations (settings): write ``\\n``, read ``\\n``, a trailing ``\\r`` stripped;
responses decode as latin-1, so raw data archive losslessly. A lock held by another VISA client on this PC, or I/O
refused because of it, raises ``BusLocked`` (``instrument_busy``, nothing sent); EasyEXPERT runs on the B1500A itself
and must be ended there before FLEX control (PG p23 (1-3); what a FLEX client sees while it runs is
TODO(verify)[L0.A8]). A timeout raises ``TransportTimeout``; the cleanup then sends a device clear. A read with a
computed timeout (the post-trigger read) waits it times ``read_timeout_scale``; a query, a read with ``scaled=False``
(the cleanup's partial read after ``AB``), ``timeout_ms`` and lock waits are never scaled, and a timed-out read names
its effective timeout (it lands in the audit event's ``error``). ``now`` is the host's ``time.monotonic()``.
``block_write`` frames an ``ALW``/``ALS`` block (``write_block``). ``rm_factory``
injects the resource manager (the visa-loop tests run this class against the simulator). TODO(verify)[L0.P4, L1.A4]:
open + lock + unlock + close per transaction stays below 100 ms over GPIB (``bus_*`` audit events carry ``dur_ms``).
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from b1500_test_agent.models.station import VisaSettings
from b1500_test_agent.transport.base import BusLocked, TransportClosed, TransportError, TransportTimeout

DEFAULT_LIBRARY = "@ivi"
"""PyVISA backend used when ``VisaSettings.library`` is empty: the installed vendor VISA (Keysight IO or NI)."""

RESOURCE_METHODS = ("write", "read", "read_stb", "clear", "lock_excl", "unlock", "close")
"""What an opened resource must offer (a pyvisa message-based resource, or the visa-loop test resource)."""

RmFactory = Callable[[str], Any]
"""Builds the resource manager for a VISA library string (default: PyVISA's resource manager class)."""

INSTRUMENT_QUERY = "?*::INSTR"
"""``list_resources`` pattern: every instrument resource the VISA library knows (VPP-4.3 resource expression)."""


@dataclass(frozen=True)
class VisaListing:
    """What ``VisaTransport.list_resources`` found: the library string used, the library file the resource manager
    reports (``None`` when it does not say) and the instrument resources it lists."""

    library: str
    library_path: str | None
    resources: tuple[str, ...]


def _pyvisa() -> tuple[Any, Any]:
    """``(pyvisa, pyvisa.constants)``, imported on first use."""
    try:
        import pyvisa
        from pyvisa import constants
    except ImportError as exc:  # pragma: no cover - pyvisa is a runtime dependency
        raise TransportError(f"pyvisa is not installed: {exc}") from exc
    return pyvisa, constants


def visa_status_codes() -> dict[str, int]:
    """The VISA completion codes this transport interprets (``pyvisa.constants.StatusCode``, VISA VPP-4.3):
    ``timeout`` (VI_ERROR_TMO), ``resource_locked`` (VI_ERROR_RSRC_LOCKED), ``connection_lost``
    (VI_ERROR_CONN_LOST), ``session_not_locked`` (VI_ERROR_SESN_NLOCKED), ``resource_not_found``
    (VI_ERROR_RSRC_NFOUND). The visa-loop test resource raises exactly these codes."""
    _, constants = _pyvisa()
    status = constants.StatusCode
    return {
        "timeout": int(status.error_timeout),
        "resource_locked": int(status.error_resource_locked),
        "connection_lost": int(status.error_connection_lost),
        "session_not_locked": int(status.error_session_not_locked),
        "resource_not_found": int(status.error_resource_not_found),
    }


class VisaTransport:
    """Message-based VISA session to one resource (``GPIB0::17::INSTR`` by default), opened per transaction."""

    backend: Literal["visa"] = "visa"

    def __init__(self, cfg: VisaSettings, *, rm_factory: RmFactory | None = None) -> None:
        self.cfg = cfg
        self.resource = cfg.resource
        self.library = cfg.library or DEFAULT_LIBRARY
        self._rm_factory = rm_factory
        self._rm: Any = None
        self._inst: Any = None
        self._codes: dict[str, int] = {}
        self.locked = False
        """True while this session holds the exclusive VISA lock."""

    @property
    def is_open(self) -> bool:
        """True while the VISA session is open."""
        return self._inst is not None

    # -- helpers ------------------------------------------------------------------------------------------------------

    def _require_open(self) -> Any:
        if self._inst is None:
            raise TransportClosed(f"VISA session to {self.resource} is not open.")
        return self._inst

    def _translate(self, exc: BaseException, action: str) -> TransportError:
        code = getattr(exc, "error_code", None)
        if code is not None and code == self._codes.get("timeout"):
            return TransportTimeout(f"{action} on {self.resource} timed out: {exc}")
        if code is not None and code == self._codes.get("resource_locked"):
            return BusLocked(f"{action} on {self.resource} refused: another VISA client on this PC (a second "
                             f"program) holds the instrument's lock: {exc}")
        if isinstance(exc, NotImplementedError):
            return TransportError(f"{action} is not supported by VISA library {self.library!r}.")
        return TransportError(f"{action} on {self.resource} failed: {type(exc).__name__}: {exc}")

    def _io(self, action: str, fn: Any, *args: Any) -> Any:
        self._require_open()
        try:
            return fn(*args)
        except TransportError:
            raise
        except Exception as exc:  # pyvisa raises VisaIOError, InvalidSession, NotImplementedError, OSError ...
            raise self._translate(exc, action) from exc

    # -- Transport protocol -------------------------------------------------------------------------------------------

    def open(self) -> None:
        """Open the VISA session without a lock (``lock()`` takes it); idempotent."""
        if self._inst is not None:
            return
        pyvisa, constants = _pyvisa()
        self._codes = visa_status_codes()
        factory: RmFactory = self._rm_factory or pyvisa.ResourceManager
        try:
            rm = factory(self.library)
        except Exception as exc:
            raise TransportError(f"Cannot load VISA library {self.library!r}: {type(exc).__name__}: {exc}") from exc
        try:
            inst = rm.open_resource(self.resource, access_mode=constants.AccessModes.no_lock)
            missing = [name for name in RESOURCE_METHODS if not hasattr(inst, name)]
            if missing:
                raise TypeError(f"{self.resource} is not a message-based instrument resource (no {missing})")
            inst.write_termination = self.cfg.write_termination
            inst.read_termination = self.cfg.read_termination
            inst.timeout = self.cfg.timeout_ms
            inst.encoding = "latin-1"
        except Exception as exc:
            with contextlib.suppress(Exception):  # best-effort cleanup of a failed open
                rm.close()
            raise self._translate(exc, "open") from exc
        self._rm, self._inst = rm, inst
        self.locked = False

    def list_resources(self, query: str = INSTRUMENT_QUERY) -> VisaListing:
        """Load the VISA library and list its instrument resources without opening any (``b1500 doctor --probe``);
        the resource manager is closed again. Raises ``TransportError`` when loading or listing fails."""
        pyvisa, _ = _pyvisa()
        self._codes = self._codes or visa_status_codes()
        factory: RmFactory = self._rm_factory or pyvisa.ResourceManager
        try:
            rm = factory(self.library)
        except Exception as exc:
            raise TransportError(f"Cannot load VISA library {self.library!r}: {type(exc).__name__}: {exc}") from exc
        try:
            found = tuple(str(name) for name in rm.list_resources(query))
        except Exception as exc:
            code = getattr(exc, "error_code", None)
            if code is not None and code == self._codes.get("resource_not_found"):
                found = ()  # VISA reports "no resource found" as an error; pyvisa itself returns ()
            else:
                raise TransportError(f"Listing VISA resources with {self.library!r} failed: "
                                     f"{type(exc).__name__}: {exc}") from exc
        finally:
            with contextlib.suppress(Exception):  # closing must never raise
                rm.close()
        path = getattr(getattr(rm, "visalib", None), "library_path", None)
        return VisaListing(library=self.library, library_path=None if path is None else str(path), resources=found)

    def close(self) -> None:
        """Unlock (if locked) and close the session and its resource manager; never raises."""
        inst, rm = self._inst, self._rm
        locked = self.locked
        self._inst = self._rm = None
        self.locked = False
        if inst is not None and locked:
            with contextlib.suppress(Exception):  # closing the session releases its lock anyway
                inst.unlock()
        for item in (inst, rm):
            if item is None:
                continue
            with contextlib.suppress(Exception):  # closing must never raise
                item.close()

    def lock(self) -> None:
        """``lock_excl`` (only with ``exclusive_lock``), waiting up to ``lock_timeout_ms``; ``BusLocked`` when another
        client keeps the lock. Idempotent while locked."""
        inst = self._require_open()
        if not self.cfg.exclusive_lock or self.locked:
            return
        try:
            inst.lock_excl(timeout=self.cfg.lock_timeout_ms)
        except Exception as exc:
            code = getattr(exc, "error_code", None)
            if code is not None and code in (self._codes.get("timeout"), self._codes.get("resource_locked")):
                raise BusLocked(f"{self.resource}: the exclusive VISA lock was not obtained within "
                                f"{self.cfg.lock_timeout_ms} ms; another VISA client on this PC (a second program) "
                                f"holds the instrument; nothing was sent") from exc
            raise self._translate(exc, "lock") from exc
        self.locked = True

    def unlock(self) -> None:
        """Release the exclusive lock (no-op when not locked)."""
        inst = self._inst
        if inst is None or not self.locked:
            return
        self.locked = False
        try:
            inst.unlock()
        except Exception as exc:
            raise self._translate(exc, "unlock") from exc

    def write(self, cmd: str) -> None:
        self._io(f"write {cmd!r}", self._require_open().write, cmd)

    def read(self, *, timeout_s: float | None = None, scaled: bool = True) -> str:
        """One message. ``timeout_s`` (the computed timeout of a read after a measurement trigger) is multiplied by
        ``read_timeout_scale`` unless ``scaled`` is false; without it the session's ``timeout_ms`` applies unscaled."""
        return self._read(timeout_s, scale=self.cfg.read_timeout_scale if scaled else 1.0)

    def query(self, cmd: str, *, timeout_s: float | None = None) -> str:
        """``cmd`` then its answer; a query's ``timeout_s`` is never scaled."""
        self.write(cmd)
        return self._read(timeout_s, scale=1.0)

    def _read(self, timeout_s: float | None, *, scale: float) -> str:
        inst = self._require_open()
        if timeout_s is None:
            text = self._io("read", inst.read)
        else:
            effective_ms = max(1, round(timeout_s * scale * 1000.0))
            previous = inst.timeout
            inst.timeout = effective_ms
            try:
                text = self._io("read", inst.read)
            except TransportTimeout as exc:
                raise TransportTimeout(f"{exc} (read timeout {effective_ms / 1000.0:g} s = computed "
                                       f"{timeout_s:g} s x read_timeout_scale {scale:g})") from exc
            finally:
                inst.timeout = previous
        return str(text).rstrip("\r\n")

    def serial_poll(self) -> int:
        return int(self._io("serial poll", self._require_open().read_stb))

    def device_clear(self) -> None:
        self._io("device clear", self._require_open().clear)

    def write_block(self, cmd: str, data: bytes) -> None:
        """``cmd`` and ``data`` as raw bytes (PG p360 (4-42) ``ALS``, p361 (4-43) ``ALW``: the data go "just after"
        the command). ``block_write: separate`` (default): ``cmd`` with the write termination, then one ``write_raw``
        of ``data``; ``joined``: one ``write_raw`` of ``cmd`` + write termination + ``data``. TODO(verify)[L7.A4] which
        form the B1500 takes; the human flips ``block_write`` in the settings after a refusal."""
        inst = self._require_open()
        writer = getattr(inst, "write_raw", None)
        if not callable(writer):
            raise TransportError(f"write_block {cmd!r}: the VISA resource {self.resource} has no write_raw")
        if self.cfg.block_write == "joined":
            frame = (cmd + self.cfg.write_termination).encode("latin-1") + bytes(data)
            self._io(f"write {cmd!r} joined with a block of {len(data)} bytes", writer, frame)
            return
        self._io(f"write {cmd!r}", inst.write, cmd)
        self._io(f"write block of {len(data)} bytes after {cmd!r}", writer, bytes(data))

    def wait(self, seconds: float) -> None:
        """Host wait between polls (``HostClock``): a sleep; a resource manager that simulates the instrument (the
        visa-loop tests' ``rm_factory``) may provide ``host_wait(seconds)`` to let its virtual time pass instead."""
        waiter = getattr(self._rm, "host_wait", None)
        if callable(waiter):
            waiter(seconds)
        else:
            time.sleep(seconds)

    def now(self) -> float:
        """The link clock (``HostClock``): the host's ``time.monotonic()``, the clock of ``RawBlock.xe_monotonic``."""
        return time.monotonic()
