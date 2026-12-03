"""visa-loop: a fake VISA layer whose instrument sessions forward to ``SimInstrument`` (blueprint v2 7.1, 8.1).

The REAL ``VisaTransport`` runs on top of it: ``make_bus(settings, sink, rm_factory=bus.manager)`` hands the transport
a ``LoopManager`` in place of PyVISA's resource manager, and ``open_resource`` returns a ``LoopResource`` with the
attributes and methods of a pyvisa message-based resource that the transport uses (``write_termination``,
``read_termination``, ``timeout`` in ms, ``encoding``, ``chunk_size``; ``write``, ``read``, ``read_stb``, ``clear``,
``lock_excl``, ``unlock``, ``close``). Errors are ``LoopVisaError`` with the VISA completion code in ``error_code``
(the codes come from ``transport.visa.visa_status_codes()``, so they are pyvisa's own); nothing here imports pyvisa
(import lint) and nothing opens a real VISA resource.

What the wire does here:

- terminations: ``write`` appends the write termination and the instrument takes the line up to LF; answers go on
  the wire exactly as the simulator frames them (query answers and FMT 1 data end in CR/LF, FMT 5 data in a comma +
  EOI); ``read`` stops at the last character of the read termination or at the end of the message (EOI) and strips
  the read termination, so with ``\\n`` the transport still sees (and strips) the ``\\r`` of CR/LF (ATV-2);
- chunked reads: one VISA read returns at most ``chunk_size`` bytes and ``read`` loops like pyvisa does
  (``LoopStats.chunks``/``max_chunks``);
- timeouts: the resource ``timeout`` (ms) is the simulator's virtual wait; an answer not ready in time is
  VI_ERROR_TMO (``TransportTimeout`` in the transport, which the transaction's cleanup answers with a device clear);
  ``DZ``/``CL`` writes under the ``cleanup_failure`` fault time out; ``timeout`` on ``read`` as in ``SimTransport``;
- device clear: ``clear`` initialises the instrument (simulator) and discards a partly read message;
- exclusive lock: ``lock_excl(timeout)`` takes the cross-process file lock ``<dir>/<resource>.visa-lock`` (other
  ``LoopBus`` objects, other processes and ``LoopBus.foreign_lock()`` contend for it); not obtained in time ->
  VI_ERROR_TMO; I/O from a session without the lock while another session holds it -> VI_ERROR_RSRC_LOCKED; the
  simulated ``bus_locked`` fault refuses ``lock_excl`` requests the same way (one request per ``lock_excl``);
- link faults: ``disconnect`` -> VI_ERROR_CONN_LOST for every later call (dropped writes logged);
- binary blocks: ``write_raw(data)`` hands the bytes to the instrument as the data block of the ``ALW``/``ALS`` header
  written before it (WP9.1);
- host waits: ``LoopManager.host_wait(seconds)`` lets the simulator's virtual time pass (``VisaTransport.wait`` uses it
  instead of sleeping, so polling an SPGU output runs at simulation speed);
- shared instrument: the persistent state lives in ``<dir>/<resource>.<scenario>.state.json`` (outputs, DUT state,
  command log) and ``<dir>/<resource>.mainframe.json`` (the settings that outlive a transaction, shared by every
  scenario on that resource, as by every DUT on one B1500A; ``transport/sim/state.py``); a session loads them when it
  opens or locks (if another process saved since) and saves them when it unlocks or closes (if this process changed
  them), so several processes share one instrument as they share the real one, and a bus of another scenario on the
  same resource finds the settings a run on the first one left;
- ``signed_errx`` (default on): ``ERRX?`` answers carry a ``+`` sign (``+0,"No Error."``), as the lab's firmware
  does according to the lab code (``lwp/matlab_B1500/lib/*.m`` tests ``startsWith(response, '+0,')``); the simulator
  itself answers the Programming Guide form ``0,"No Error."`` (PG PDF 432);
- ``lop_reads_off`` (default off, test switch): every ``LOP?`` answer reports all slots ``00`` whatever the output
  switches do, i.e. an instrument whose ``LOP?`` cannot verify the cleanup (the v1 ATV-1 failure that the
  transaction's ``LOP?`` positive control must catch);
- the WGFMU instrument library (WP10.2): ``LoopBus.wgfmu_library`` is the ``wgfmu_factory`` of ``make_bus``. It
  returns the REAL ``WgfmuDll`` (platform ``win32`` injected, so its probe reads the synthetic x64 DLL the world wrote)
  whose loader hands it ``LoopWgfmuLibrary``: the ctypes-shaped fake library of ``tests/support/fake_wgfmu.py`` over a
  ``SimWgfmu`` on this bus's instrument. Its online calls fail with a communication error while any session holds the
  exclusive VISA lock (ATV-14); ``openSession`` loads the shared state like a VISA session, every call marks it
  changed, ``closeSession`` saves it;
- ``library_needs_closed_link`` (default off, test switch): the library's online calls also fail while any FLEX
  session of this bus is open, locked or not: the instrument for which releasing the lock is not enough, so only
  ``settings.wgfmu.flex_during_phase: close`` (the ATV-14 fallback) reaches the library;
- ``abort_source_status`` (default ``None``, test switch): the status letter the ``Source_data`` dummy
  (``199.999E+99``) of the steps after an automatic abort carries in FMT 1 data, in place of the simulator's ``W``/``E``
  (the manual does not give it; ``V`` is the letter of the dummy measurement data, PG p53 (1-33); review-v3 T29).
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

import filelock

from b1500_test_agent.models.sim import SimFault
from b1500_test_agent.models.station import SimScenario
from b1500_test_agent.session.lock import resource_slug
from b1500_test_agent.transport.base import TransportTimeout
from b1500_test_agent.transport.sim import SimInstrument
from b1500_test_agent.transport.sim import flex as simflex
from b1500_test_agent.transport.sim.instrument import SimulatedInterrupt
from b1500_test_agent.transport.sim.state import (
    load_mainframe_file,
    load_state_file,
    save_mainframe_file,
    save_state_file,
)
from b1500_test_agent.transport.sim.wgfmu import SimWgfmu
from b1500_test_agent.transport.visa import visa_status_codes
from b1500_test_agent.transport.wgfmu.dll import WgfmuDll
from tests.support.fake_wgfmu import FakeWgfmuLibrary

DEFAULT_RESOURCE = "GPIB0::17::INSTR"
DEFAULT_CHUNK_SIZE = 20 * 1024
"""pyvisa's default ``chunk_size`` (bytes per VISA read)."""

ENV_DIR = "B1500_VISA_LOOP_DIR"
ENV_SCENARIO = "B1500_VISA_LOOP_SCENARIO"
ENV_CHUNK = "B1500_VISA_LOOP_CHUNK"
"""Environment of the child processes of the two-process tests (``serve.py``); test-only names."""

_ERRX_ANSWER = re.compile(r'^\d+,"')
_LOP_ANSWER = re.compile(r"^LOP ?\d\d(,\d\d){9}\r?\n?$")
_DUMMY_SOURCE = re.compile(r"(^|,)[WE]([A-Ja-j][VI]\+199\.999E\+99)")
"""A ``Source_data`` element holding the dummy (status ``W``/``E``, a channel letter, data type ``V``/``I``)."""
LOP_ALL_OFF = "LOP" + ",".join(["00"] * 10)


@cache
def codes() -> dict[str, int]:
    """The VISA completion codes (pyvisa's, through ``visa_status_codes``)."""
    return visa_status_codes()


class LoopVisaError(Exception):
    """Stand-in for pyvisa's ``VisaIOError``: ``error_code`` is the VISA completion code named ``name``."""

    def __init__(self, name: str, detail: str) -> None:
        super().__init__(f"{name}: {detail}")
        self.name = name
        self.error_code = codes()[name]


@dataclass
class LoopStats:
    """What the sessions of one ``LoopBus`` did (assertions and the ATV-13 measurement)."""

    opens: int = 0
    closes: int = 0
    locks: int = 0
    unlocks: int = 0
    lock_refusals: int = 0
    reads: int = 0
    chunks: int = 0
    max_chunks: int = 0
    clears: int = 0
    loads: int = 0
    saves: int = 0
    signed_errx: int = 0
    library: str | None = None
    wgfmu_loads: int = 0


def _mnemonic(part: str) -> str:
    try:
        return simflex.parse_command(part).mnemonic
    except simflex.FlexError:
        return ""


class LoopBus:
    """One simulated GPIB bus with a B1500A at ``resource``, shared through ``directory`` by every ``LoopBus`` (in
    any process) built on the same directory. ``manager`` is the ``rm_factory`` of ``make_bus``/``VisaTransport``."""

    def __init__(self, directory: Path, scenario: SimScenario, *, faults: Iterable[SimFault] = (),
                 resource: str = DEFAULT_RESOURCE, chunk_size: int = DEFAULT_CHUNK_SIZE,
                 signed_errx: bool = True) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.scenario = scenario
        self.resource = resource
        self.chunk_size = chunk_size
        self.signed_errx = signed_errx
        self.lop_reads_off = False
        self.library_needs_closed_link = False
        self.abort_source_status: str | None = None
        self.instrument = SimInstrument(scenario, faults=faults)
        slug = resource_slug(resource)
        self.state_file = self.directory / f"{slug}.{scenario.name}.state.json"
        self.mainframe_file = self.directory / f"{slug}.mainframe.json"
        self.lock_file = self.directory / f"{slug}.visa-lock"
        self.stats = LoopStats()
        self.time_scale = scenario.time_scale
        self.sessions: list[LoopResource] = []
        self._stamp: tuple[int, int, int] | None = None
        self._mainframe_stamp: tuple[int, int, int] | None = None
        self._dirty = False

    # -- construction from the environment (child processes) ----------------------------------------------------------

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> LoopBus:
        """The bus a child process of the two-process tests uses (``ENV_DIR``, ``ENV_SCENARIO``, ``ENV_CHUNK``)."""
        from tests.support.scenarios import load_scenario

        env = os.environ if environ is None else environ
        chunk = int(env.get(ENV_CHUNK) or DEFAULT_CHUNK_SIZE)
        return cls(Path(env[ENV_DIR]), load_scenario(env[ENV_SCENARIO]), chunk_size=chunk)

    def env(self) -> dict[str, str]:
        """The environment entries that make ``from_env`` rebuild this bus in another process."""
        return {ENV_DIR: str(self.directory), ENV_SCENARIO: self.scenario.name, ENV_CHUNK: str(self.chunk_size)}

    # -- the resource-manager factory ----------------------------------------------------------------------------------

    def manager(self, library: str) -> LoopManager:
        """``rm_factory`` for ``VisaTransport``: called with the configured VISA library string."""
        self.stats.library = library
        return LoopManager(self)

    def wgfmu_library(self, path: str) -> WgfmuDll:
        """``wgfmu_factory`` for ``make_bus``: the real binding over ``LoopWgfmuLibrary`` (module docstring)."""

        def load(library_path: str) -> LoopWgfmuLibrary:
            self.stats.wgfmu_loads += 1
            return LoopWgfmuLibrary(self, library_path)

        return WgfmuDll(path, loader=load, platform="win32", bits=64)

    def inject(self, fault: SimFault) -> None:
        self.instrument.inject(fault)

    def clear_faults(self) -> None:
        self.instrument.clear_faults()

    # -- shared instrument state ------------------------------------------------------------------------------------

    @staticmethod
    def _file_stamp(path: Path) -> tuple[int, int, int] | None:
        try:
            st = path.stat()
        except FileNotFoundError:
            return None
        return st.st_ino, st.st_mtime_ns, st.st_size

    def sync_in(self) -> None:
        """Load the shared state and mainframe settings when another bus object (another process, another scenario on
        this resource) saved them since this one last did."""
        stamp = self._file_stamp(self.state_file)
        if stamp is not None and stamp != self._stamp:
            state = load_state_file(self.state_file)
            if state is not None:
                self.instrument.import_state(state)
                self.stats.loads += 1
            self._stamp, self._dirty = stamp, False
        mainframe_stamp = self._file_stamp(self.mainframe_file)
        if mainframe_stamp is not None and mainframe_stamp != self._mainframe_stamp:
            mainframe = load_mainframe_file(self.mainframe_file)
            if mainframe is not None:
                self.instrument.import_mainframe(mainframe)
            self._mainframe_stamp = mainframe_stamp

    def sync_out(self) -> None:
        """Save the state and the mainframe settings when a session of this bus changed them."""
        if not self._dirty:
            return
        save_state_file(self.state_file, self.instrument.export_state())
        save_mainframe_file(self.mainframe_file, self.instrument.export_mainframe())
        self._stamp, self._dirty = self._file_stamp(self.state_file), False
        self._mainframe_stamp = self._file_stamp(self.mainframe_file)
        self.stats.saves += 1

    def touch(self) -> None:
        self._dirty = True

    def wait(self, start_clock: float) -> None:
        """Sleep the scaled virtual time since ``start_clock`` (``timing: scaled`` scenarios only)."""
        if self.time_scale > 0:
            time.sleep(max(0.0, self.instrument.clock - start_clock) * self.time_scale)

    # -- the exclusive VISA lock ---------------------------------------------------------------------------------------

    def visa_lock(self) -> filelock.BaseFileLock:
        """A fresh lock object on the bus lock file: its own file handle, so it contends like another VISA session
        (also inside one process); not bound to a thread (a VISA lock belongs to its session)."""
        return filelock.FileLock(self.lock_file, thread_local=False)

    def library_blocked(self) -> bool:
        """True while the FLEX side keeps the library from its session: a session (of any process) holds the
        exclusive lock, or (``library_needs_closed_link``) a FLEX session of this bus is open at all."""
        if self.library_needs_closed_link and any(not s.closed for s in self.sessions):
            return True
        return not self.lock_is_free()

    def lock_is_free(self) -> bool:
        """True when no session (of any process) holds the exclusive VISA lock."""
        probe = self.visa_lock()
        try:
            probe.acquire(timeout=0)
        except filelock.Timeout:
            return False
        probe.release()
        return True

    @contextmanager
    def foreign_lock(self, timeout_s: float = 5.0) -> Iterator[None]:
        """Hold the exclusive VISA lock as another client would (EasyEXPERT, a second program) for the block."""
        lock = self.visa_lock()
        lock.acquire(timeout=timeout_s)
        try:
            yield
        finally:
            lock.release()

    def quirks(self, message: str) -> str:
        """The answer as the lab firmware sends it (``signed_errx``: ``+`` before an ``ERRX?`` code; ``lop_reads_off``:
        an all-``00`` ``LOP?`` answer; ``abort_source_status``: that letter on the dummy source data of FMT 1 data)."""
        if self.signed_errx and _ERRX_ANSWER.match(message):
            self.stats.signed_errx += 1
            return "+" + message
        if self.lop_reads_off and _LOP_ANSWER.match(message):
            return LOP_ALL_OFF + message[len(message.rstrip("\r\n")):]
        letter = self.abort_source_status
        if letter is not None:
            return _DUMMY_SOURCE.sub(lambda m: f"{m.group(1)}{letter}{m.group(2)}", message)
        return message


class LoopManager:
    """Stands in for PyVISA's resource manager (the parts ``VisaTransport`` and the bring-up probe use)."""

    def __init__(self, bus: LoopBus) -> None:
        self.bus = bus
        self.closed = False

    def list_resources(self, query: str = "?*::INSTR") -> tuple[str, ...]:
        return (self.bus.resource,)

    def open_resource(self, resource_name: str, access_mode: Any = 0, open_timeout: Any = 0,
                      **_: Any) -> LoopResource:
        """A new VISA session; ``access_mode`` 1 (exclusive lock) locks at open, waiting ``open_timeout`` ms."""
        if self.closed:
            raise LoopVisaError("connection_lost", "the resource manager is closed")
        if resource_name != self.bus.resource:
            raise LoopVisaError("resource_not_found", f"no instrument at {resource_name}")
        session = LoopResource(self.bus, resource_name)
        self.bus.sessions.append(session)
        self.bus.stats.opens += 1
        self.bus.sync_in()
        if int(access_mode) == 1:
            session.lock_excl(timeout=float(open_timeout or 0))
        return session

    def close(self) -> None:
        self.closed = True

    def host_wait(self, seconds: float) -> None:
        """The host waits ``seconds`` (``VisaTransport.wait``): virtual time passes on the bus's instrument."""
        instrument = self.bus.instrument
        start = instrument.clock
        instrument.advance(seconds)
        self.bus.touch()
        self.bus.wait(start)


class LoopResource:
    """One VISA session to the simulated instrument (see the module docstring for the modelled behaviour)."""

    def __init__(self, bus: LoopBus, resource_name: str) -> None:
        self.bus = bus
        self.resource_name = resource_name
        self.write_termination = "\r\n"  # pyvisa defaults; VisaTransport sets its own
        self.read_termination: str | None = None
        self.timeout: float = 2000.0
        self.encoding = "ascii"
        self.chunk_size = bus.chunk_size
        self.closed = False
        self._lock: filelock.BaseFileLock | None = None
        self._pending = bytearray()

    @property
    def holds_lock(self) -> bool:
        return self._lock is not None

    def _enter(self, action: str, line: str | None = None) -> None:
        """Common checks of every bus operation: open session, no foreign lock, link up."""
        if self.closed:
            raise LoopVisaError("connection_lost", f"{action} on a closed session")
        if not self.holds_lock and not self.bus.lock_is_free():
            raise LoopVisaError("resource_locked", f"{action}: the resource is locked by another session")
        if self.bus.instrument.faults.link_down():
            if line is not None:
                self.bus.instrument.record_dropped(line)
            raise LoopVisaError("connection_lost", f"{action}: link lost (simulated disconnect)")
        self.bus.touch()

    # -- message-based I/O ------------------------------------------------------------------------------------------

    def write(self, message: str) -> int:
        wire = (message + self.write_termination).encode(self.encoding)
        line = wire.decode(self.encoding)
        line = line.removesuffix("\n")  # the B1500 takes the line up to LF (or EOI)
        self._enter(f"write {message!r}", line)
        faults = self.bus.instrument.faults
        zeroing = any(_mnemonic(part) in simflex.ZEROING_COMMANDS for part in simflex.split_line(line))
        if zeroing and faults.zeroing_times_out():
            self.bus.instrument.record_dropped(line)
            raise LoopVisaError("timeout", f"write {message!r} timed out (simulated cleanup failure)")
        self.bus.instrument.handle(line)
        faults.count_write()
        return len(wire)

    def write_raw(self, message: bytes) -> int:
        """The data block after an ``ALW``/``ALS`` header (no termination added)."""
        self._enter(f"write_raw of {len(message)} bytes", "<block>")
        self.bus.instrument.receive_block(bytes(message))
        self.bus.instrument.faults.count_write()
        return len(message)

    def read(self) -> str:
        self._enter("read")
        instrument = self.bus.instrument
        timeout_s = float(self.timeout) / 1000.0
        start = instrument.clock
        if not self._pending and instrument.take_interrupt():
            raise SimulatedInterrupt("host interrupted while reading a measurement (simulated run_interrupt)")
        try:
            if not self._pending:
                if instrument.faults.read_times_out():
                    instrument.clock += timeout_s
                    raise LoopVisaError("timeout", "read timed out (simulated)")
                try:
                    message = instrument.read_message(timeout_s)
                except TransportTimeout as exc:
                    raise LoopVisaError("timeout", str(exc)) from None
                self._pending = bytearray(self.bus.quirks(message).encode(self.encoding))
            return self._read_chunks()
        finally:
            self.bus.wait(start)

    def _read_chunks(self) -> str:
        """VISA reads of at most ``chunk_size`` bytes until the termination character or the end of the message."""
        term = self.read_termination[-1].encode(self.encoding) if self.read_termination else None
        out = bytearray()
        chunks = 0
        while True:
            chunk = bytes(self._pending[: self.chunk_size])
            if term is not None and term in chunk:
                chunk = chunk[: chunk.index(term) + 1]
            del self._pending[: len(chunk)]
            out += chunk
            chunks += 1
            if (term is not None and chunk.endswith(term)) or not self._pending:
                break
        stats = self.bus.stats
        stats.reads += 1
        stats.chunks += chunks
        stats.max_chunks = max(stats.max_chunks, chunks)
        text = out.decode(self.encoding)
        if self.read_termination and text.endswith(self.read_termination):
            text = text[: -len(self.read_termination)]
        return text

    def read_stb(self) -> int:
        self._enter("serial poll")
        start = self.bus.instrument.clock
        value = self.bus.instrument.serial_poll()
        self.bus.wait(start)
        return value

    def clear(self) -> None:
        self._enter("device clear")
        self.bus.instrument.device_clear()
        self._pending.clear()
        self.bus.stats.clears += 1

    # -- locking and closing ----------------------------------------------------------------------------------------

    def lock_excl(self, timeout: float | str = "default") -> None:
        if self.closed:
            raise LoopVisaError("connection_lost", "lock on a closed session")
        if self._lock is not None:
            return
        if self.bus.instrument.faults.lock_refused():
            self.bus.stats.lock_refusals += 1
            raise LoopVisaError("timeout", "exclusive lock not obtained: another client holds it (simulated "
                                           "bus_locked fault)")
        wait_ms = float(self.timeout) if timeout == "default" else float(timeout)
        lock = self.bus.visa_lock()
        try:
            lock.acquire(timeout=max(0.0, wait_ms / 1000.0))
        except filelock.Timeout:
            self.bus.stats.lock_refusals += 1
            raise LoopVisaError("timeout", f"exclusive lock not obtained within {wait_ms:g} ms") from None
        self._lock = lock
        self.bus.stats.locks += 1
        self.bus.sync_in()

    def unlock(self) -> None:
        if self._lock is None:
            raise LoopVisaError("session_not_locked", "unlock without a lock")
        self.bus.sync_out()
        lock, self._lock = self._lock, None
        lock.release()
        self.bus.stats.unlocks += 1

    def close(self) -> None:
        if self.closed:
            return
        self.bus.sync_out()
        if self._lock is not None:  # closing a VISA session releases its lock
            lock, self._lock = self._lock, None
            lock.release()
        self.closed = True
        self._pending.clear()
        self.bus.stats.closes += 1


class LoopWgfmuLibrary(FakeWgfmuLibrary):
    """The fake ``wgfmu.dll`` of a visa-loop bus: ``SimWgfmu`` on the bus's instrument behind the ctypes-shaped fake;
    the library's session shares the instrument state like a VISA session (module docstring)."""

    def __init__(self, bus: LoopBus, path: str) -> None:
        super().__init__(SimWgfmu(bus.instrument, flex_locked=bus.library_blocked), path=path)
        self.bus = bus

    def dispatch(self, name: str, args: tuple[Any, ...]) -> int:
        if name == "WGFMU_openSession":
            self.bus.sync_in()
        rc = super().dispatch(name, args)
        self.bus.touch()
        if name == "WGFMU_closeSession":
            self.bus.sync_out()
        return rc
