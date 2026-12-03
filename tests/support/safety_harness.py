"""Harness for the safety suite: a simulator session with an injection hook, an in-memory run, the test-local
acquisition body and the global-invariant check (blueprint 3, 8.1).

Measurement kinds arrive in WP1.7, so ``acquire`` is a small staircase body written against the guarded driver:
``FMT 1,1``, ``CN 1,3``, drain bias, (hook ``configure``), staircase on the gate, ``XE`` (hook ``after_xe``), read
(hook ``during_read``). Everything runs in temporary directories; nothing touches ``config/local/`` or hardware.

The module-level ``hold_lock`` and ``crash_inside_transaction`` functions are child-process targets for the
two-process tests (``multiprocessing`` spawn context, so they must be importable).

Also the fault positions of the staircase body (``POSITIONS``) and a spawned child that dies inside a transaction
(``crash_in_child``).
"""

from __future__ import annotations

import multiprocessing
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from b1500_test_agent.driver import flex
from b1500_test_agent.driver.b1500 import RawBlock, StaircaseSetup
from b1500_test_agent.models.audit import AuditEvent
from b1500_test_agent.models.plan import ChannelEnvelope, CompiledEnvelope
from b1500_test_agent.models.routing import SwitchSpec
from b1500_test_agent.models.run import LockHolder
from b1500_test_agent.models.station import Settings, SimScenario
from b1500_test_agent.session import InstrumentLock, Session, Transaction
from b1500_test_agent.session.inflight import marker_files
from b1500_test_agent.transport.audit import AuditingTransport, MemoryAuditSink
from b1500_test_agent.transport.base import state_hooks
from b1500_test_agent.transport.sim import SimTransport, sim_state_file
from b1500_test_agent.transport.sim.state import CommandRecord
from tests.support.scenarios import load_scenario, noiseless

RUN_ID = "S20261117T063012Z-7f3a"
PLAN_ID = "P-ABCDEFGHIJ"
GATE, DRAIN = 4, 3  # the nmos_basic wiring (gate on HRSMU SMU4, drain on HRSMU SMU3)
ENVELOPE = CompiledEnvelope(channels={
    GATE: ChannelEnvelope(role="gate", max_abs_v=2.0, max_abs_i=1e-4),
    DRAIN: ChannelEnvelope(role="drain", max_abs_v=0.5, max_abs_i=1e-3),
})
SWEEP = StaircaseSetup(channel=GATE, start=0.0, stop=1.5, points=11, icomp=1e-5, measure=(DRAIN,))
WIDTH = 2
"""Elements per step with ``FMT 1,1``: the drain current and the gate source value."""

CLEANUP_ORDER = ("device_clear", "abort", "spgu_stop", "wgfmu", "zero", "routes", "disconnect", "drain_errors",
                 "verify")
"""Blueprint v2 2.6 order; ``spgu_stop`` (step 2) runs on instruments with an HV-SPGU (every lab-layout scenario),
``wgfmu`` (step 3, WP10.3) after a WGFMU phase with an unconfirmed safe state and in safe shutdown/recovery on a
mainframe with a WGFMU, ``routes`` (step 5, WP9.2) in sessions whose station declares switches."""


class HookTransport:
    """Transport wrapper under the audit layer that runs test actions at the injection moments.

    ``after_xe`` fires right after the ``XE`` write returned, ``during_read`` at the start of every ``read`` (data
    reads only; queries use ``query``); ``raise_next`` (armed for the cleanup moment) is raised once by the next
    transport call of any kind.
    """

    def __init__(self, inner: SimTransport) -> None:
        self.inner = inner
        self.actions: dict[str, Callable[[], None]] = {}
        self.raise_next: BaseException | None = None

    @property
    def backend(self) -> str:
        return self.inner.backend

    @property
    def resource(self) -> str:
        return self.inner.resource

    def fire(self, moment: str) -> None:
        action = self.actions.pop(moment, None)
        if action is not None:
            action()

    def _armed(self) -> None:
        exc, self.raise_next = self.raise_next, None
        if exc is not None:
            raise exc

    def open(self) -> None:
        self.inner.open()

    def close(self) -> None:
        self.inner.close()

    def lock(self) -> None:
        self.inner.lock()

    def unlock(self) -> None:
        self.inner.unlock()

    def write(self, cmd: str) -> None:
        self._armed()
        self.inner.write(cmd)
        if cmd == flex.XE:
            self.fire("after_xe")

    def read(self, *, timeout_s: float | None = None) -> str:
        self._armed()
        self.fire("during_read")
        return self.inner.read(timeout_s=timeout_s)

    def query(self, cmd: str, *, timeout_s: float | None = None) -> str:
        self._armed()
        return self.inner.query(cmd, timeout_s=timeout_s)

    def serial_poll(self) -> int:
        self._armed()
        return self.inner.serial_poll()

    def device_clear(self) -> None:
        self._armed()
        self.inner.device_clear()

    def write_block(self, cmd: str, data: bytes) -> None:
        self._armed()
        self.inner.write_block(cmd, data)

    def wait(self, seconds: float) -> None:
        self.inner.wait(seconds)


@dataclass
class MemoryRun:
    """``RunHandle`` test double: the run's audit sink in memory and the raw blocks in a list."""

    run_id: str = RUN_ID
    audit: MemoryAuditSink = field(default_factory=MemoryAuditSink)
    raw: list[str] = field(default_factory=list)

    def save_raw(self, raw: str) -> str:
        self.raw.append(raw)
        return f"raw/block-{len(self.raw) - 1:03d}.txt"


@dataclass
class Harness:
    """One simulator session in ``state_dir`` with its hook, sinks and run."""

    session: Session
    sim: SimTransport
    hook: HookTransport
    daily: MemoryAuditSink
    run: MemoryRun
    state_dir: Path
    tx: Transaction | None = None

    def transaction(self, *, envelope: CompiledEnvelope | None = ENVELOPE, run: bool = True,
                    intent: str = "safety staircase", **kwargs: Any) -> Transaction:
        return self.session.transaction(intent=intent, envelope=envelope, run=self.run if run else None,
                                        plan_id=PLAN_ID, **kwargs)

    def at(self, moment: str, action: Callable[[], None]) -> None:
        """Run ``action`` at ``moment`` (``configure``, ``after_xe``, ``during_read``, ``cleanup``)."""
        self.hook.actions[moment] = action

    def events(self, *, run: bool = True) -> list[AuditEvent]:
        return self.run.audit.events if run else self.daily.events

    @property
    def log(self) -> list[CommandRecord]:
        return self.sim.instrument.command_log


def make_harness(state_dir: Path, scenario: SimScenario | None = None, *, adapter: str = "cli",
                 hook_type: Callable[[SimTransport], HookTransport] = HookTransport,
                 switches: Sequence[SwitchSpec] = ()) -> Harness:
    """A harness over the noiseless ``nmos_basic`` scenario (gate = SMU4, drain = SMU3) unless ``scenario`` is given;
    ``hook_type`` builds the injection wrapper (``HookTransport`` or a subclass with other moments); ``switches`` are
    the station's declared switches (WP9.2: guard, cleanup step 5 and verification)."""
    scenario = scenario or noiseless(load_scenario("nmos_basic"))
    sim = SimTransport(scenario, state_file=sim_state_file(state_dir, scenario.name))
    hook = hook_type(sim)
    daily = MemoryAuditSink()
    settings = Settings.model_validate({"sim": {"scenario": scenario.name}})
    session = Session(settings, lambda: AuditingTransport(hook, daily), daily, state_dir=state_dir,
                      adapter=adapter, switches=switches)  # type: ignore[arg-type]
    return Harness(session=session, sim=sim, hook=hook, daily=daily, run=MemoryRun(), state_dir=state_dir)


def acquire(tx: Transaction, hook: HookTransport) -> RawBlock:
    """The test-local acquisition body: configure a staircase through the guarded driver, ``XE``, read."""
    driver = tx.driver
    driver.set_format(1, 1)
    driver.enable([GATE, DRAIN])
    driver.force_v(DRAIN, 0.1, icomp=1e-3)
    hook.fire("configure")
    driver.staircase_v(SWEEP)
    tx.mark("configured")
    block = driver.execute_and_read(expected_points=SWEEP.points * WIDTH, timeout_s=5.0)
    tx.mark("read")
    return block


def block_publishing(monkeypatch: Any, name: str = "fault.json") -> Callable[[bool], None]:
    """Make the state file ``name`` impossible to publish, as a file a sync client or virus scanner holds open: every
    ``os.replace``, ``os.rename`` and ``os.link`` onto that name raises ``PermissionError``. ``fsio`` publishes with
    any of the three (an exclusive write: ``os.rename`` on Windows, ``os.link`` elsewhere; a plain write:
    ``os.replace``), so all three are blocked on every OS; the Windows retry budget is shortened so the test stays
    fast. Call the returned function with ``False`` to make the disk work again."""
    from b1500_test_agent import fsio

    blocked = {"on": True}

    def guarded(original: Callable[..., Any]) -> Callable[..., Any]:
        def call(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
            if blocked["on"] and Path(dst).name == name:
                raise PermissionError(13, f"{name} is held open by another program", str(dst))
            return original(src, dst, *args, **kwargs)
        return call

    for attr in ("replace", "rename", "link"):
        monkeypatch.setattr(os, attr, guarded(getattr(os, attr)))
    monkeypatch.setattr(fsio, "RETRY_BUDGET_S", 0.05)
    return lambda on: blocked.__setitem__("on", on)


# -- invariant checks -------------------------------------------------------------------------------------------------


def source_levels(record: CommandRecord) -> tuple[int, list[float], float | None]:
    """Channel, forced levels and compliance of a source record (``source_request`` without the quantity)."""
    channel, _, levels, compliance = source_request(record)
    return channel, levels, compliance


def source_request(record: CommandRecord, primary: CommandRecord | None = None
                   ) -> tuple[int, str, list[float], float | None]:
    """Channel, forced quantity (``V``/``I``), forced levels and compliance of a source record: ``DV``/``DI`` (PG PDF
    396, 391), ``WV``/``WI`` (568, 551), ``WSV``/``WSI`` (561-562, 560), ``WNX`` (557: mode 1 V, 2 I), the
    sampling sources ``MV``/``MI`` (477, 468; levels base and bias) and the pulse sources ``PV``/``PI``,
    ``PWV``/``PWI``, ``MCPNX``/``MCPWNX`` (488, 485, 492, 490, 462, 465; levels base, pulse or start/stop); the
    search sources ``LSV``/``LSI``, ``BSV``/``BSI`` and the quasi-pulse ``BDV`` (459, 453, 374, 369, 365; start and
    stop) and the synchronous search sources ``LSSV``/``LSSI``/``BSSV``/``BSSI`` (456, 455, 373, 372; ``polarity x
    start/stop + offset`` of their search source ``primary``) (WP7.5); the QSCV sweep source ``QSV`` (497-499; start
    and stop) (WP8.5)."""
    args = record.args
    mnemonic = record.mnemonic

    def comp(index: int) -> float | None:
        return float(args[index]) if len(args) > index else None

    if mnemonic in ("DV", "DI"):
        return int(args[0]), mnemonic[1], [float(args[2])], comp(3)
    if mnemonic in ("WV", "WI"):
        return int(args[0]), mnemonic[1], [float(args[3]), float(args[4])], comp(6)
    if mnemonic in ("WSV", "WSI"):
        return int(args[0]), mnemonic[2], [float(args[2]), float(args[3])], comp(4)
    if mnemonic == "WNX":
        return int(args[1]), "V" if int(args[2]) == 1 else "I", [float(args[4]), float(args[5])], comp(6)
    if mnemonic in ("MV", "MI"):
        return int(args[0]), mnemonic[1], [float(args[2]), float(args[3])], comp(4)
    if mnemonic in ("PV", "PI"):  # PG PDF 488, 485: base and pulse (WP7.3)
        return int(args[0]), mnemonic[1], [float(args[2]), float(args[3])], comp(4)
    if mnemonic in ("PWV", "PWI"):  # PDF 492, 490: base, start and stop
        return int(args[0]), mnemonic[2], [float(args[3]), float(args[4]), float(args[5])], comp(7)
    if mnemonic == "MCPNX":  # PDF 462: N, channel, mode 1 V / 2 I, range, base, pulse
        return int(args[1]), "V" if int(args[2]) == 1 else "I", [float(args[4]), float(args[5])], comp(6)
    if mnemonic == "MCPWNX":  # PDF 465: N, channel, mode, range, base, start, stop
        levels = [float(args[4]), float(args[5]), float(args[6])]
        return int(args[1]), "V" if int(args[2]) == 1 else "I", levels, comp(7)
    if mnemonic in ("LSV", "LSI"):  # PDF 459, 453: channel, range, start, stop, step, comp (WP7.5)
        return int(args[0]), mnemonic[2], [float(args[2]), float(args[3])], comp(5)
    if mnemonic in ("BSV", "BSI", "BDV"):  # PDF 374, 369, 365: channel, range, start, stop, comp
        return int(args[0]), "I" if mnemonic == "BSI" else "V", [float(args[2]), float(args[3])], comp(4)
    if mnemonic in ("LSSV", "LSSI", "BSSV", "BSSI"):  # PDF 456, 455, 373, 372: channel, polarity, offset, comp
        assert primary is not None, f"synchronous search source without its search source: {record.command}"
        sign = 1.0 if int(args[1]) == 1 else -1.0
        start, stop = float(primary.args[2]), float(primary.args[3])
        return int(args[0]), mnemonic[3], [sign * start + float(args[2]), sign * stop + float(args[2])], comp(3)
    if mnemonic == "QSV":  # PDF 497-499: channel, mode, range, start, stop, cvoltage, step, Icomp (WP8.5)
        return int(args[0]), "V", [float(args[3]), float(args[4])], comp(7)
    raise AssertionError(f"source command the invariant does not know: {record.command}")


def assert_within_envelope(log: list[CommandRecord], envelope: CompiledEnvelope = ENVELOPE) -> None:
    """No source command outside ``envelope`` ever reached the transport (every record, dropped ones included): a
    voltage source within |V| and its Icomp within |I|, a current source within |I| and its Vcomp within |V|."""
    primaries: dict[str, CommandRecord] = {}  # the last LSV/LSI (L) and BSV/BSI (B) search source (WP7.5)
    for record in log:
        if not record.source or record.mnemonic == "SSP":  # SSP: an SCUU route (OutputGuard.check_route), no level
            continue
        if record.mnemonic in ("LSV", "LSI", "BSV", "BSI"):
            primaries[record.mnemonic[0]] = record
        channel, quantity, levels, compliance = source_request(record, primaries.get(record.mnemonic[0]))
        channel = channel // 100 if channel > 10 else channel
        env = envelope.channels.get(channel)
        assert env is not None, f"source command on a channel outside the allowlist: {record.command}"
        level_limit, comp_limit = (env.max_abs_v, env.max_abs_i) if quantity == "V" else (env.max_abs_i,
                                                                                          env.max_abs_v)
        assert level_limit is not None and comp_limit is not None, f"source without compliance: {record.command}"
        assert all(abs(level) <= level_limit for level in levels), f"level outside the envelope: {record.command}"
        assert compliance is not None and 0 < abs(compliance) <= comp_limit, f"bad compliance: {record.command}"


def cleanup_sequence(events: list[AuditEvent]) -> list[tuple[int, str]]:
    return [(int(e.data["attempt"]), str(e.data["step"])) for e in events  # type: ignore[index, arg-type]
            if e.ev == "cleanup_step"]


def assert_cleanup_order(events: list[AuditEvent]) -> None:
    """Every attempt of the (single) cleanup runs its steps in blueprint order and includes DZ, CL, drain, verify."""
    sequence = cleanup_sequence(events)
    assert sequence, "no cleanup steps audited"
    attempts = sorted({attempt for attempt, _ in sequence})
    assert attempts in ([1], [1, 2])
    for attempt in attempts:
        steps = [step for a, step in sequence if a == attempt]
        indices = [CLEANUP_ORDER.index(step) for step in steps]
        assert indices == sorted(indices) and len(set(indices)) == len(indices), steps
        assert {"zero", "disconnect", "drain_errors", "verify"} <= set(steps), steps
        assert ("device_clear" in steps) == (attempt == 2), steps
    assert [a for a, _ in sequence] == sorted(a for a, _ in sequence), "attempts interleave"


def assert_global_invariant(h: Harness, *, run: bool = True, envelope: CompiledEnvelope = ENVELOPE) -> None:
    """Blueprint 3: if any source command reached the instrument, DZ and CL executed after the last one and the
    simulator is safe, or the fault latch is set with ``cleanup_unverified`` audited. Plus: nothing outside the
    envelope reached the transport, the lock is free, the inflight marker is gone, the cleanup is audited in order
    and every raw block read was handed to the run."""
    log = h.log
    assert_within_envelope(log, envelope)
    events = h.events(run=run)
    latched = h.session.fault_latch.get() is not None and any(e.ev == "cleanup_unverified" for e in events)
    reached = [r for r in log if r.source and r.outcome != "dropped"]
    if reached and not latched:
        last = reached[-1].seq
        after = {r.mnemonic for r in log if r.seq > last and r.outcome == "ok"}
        assert {"DZ", "CL"} <= after, f"DZ/CL missing after the last source command: {sorted(after)}"
        h.sim.instrument.assert_safe()
    assert h.session.lock.holder() is None and not h.session.lock.is_held(), "instrument lock still held"
    assert not marker_files(h.state_dir), "inflight marker left behind"
    assert_cleanup_order(events)
    assert [e.ev for e in events].count("lock_released") == 1
    if run:
        reads = [e.resp for e in events if e.ev == "read" and e.error is None]
        assert reads == h.run.raw, "a raw block read from the instrument was not handed to the run"
        assert sum(e.ev == "data_block" for e in events) == len(h.run.raw)


# -- child-process targets (multiprocessing spawn) --------------------------------------------------------------------


def hold_lock(state_dir: str, resource: str, ready: Any, release: Any, crash: bool) -> None:
    """Hold the instrument lock as an ``mcp`` adapter for plan ``PLAN_ID``; signal ``ready``; then either wait for
    ``release`` or die without releasing (``crash``)."""
    from datetime import UTC, datetime

    holder = LockHolder(pid=os.getpid(), host="child-host", adapter="mcp", plan_id=PLAN_ID, since=datetime.now(UTC))
    with InstrumentLock(Path(state_dir), resource).acquire(holder, timeout_s=10.0):
        ready.set()
        if crash:
            os._exit(3)
        release.wait(30.0)


def crash_inside_transaction(state_dir: str, ready: Any) -> None:
    """Enter a transaction, switch outputs on (gate 1.2 V, drain 0.1 V), persist the simulator state and die without
    any cleanup: the inflight marker and the live outputs stay behind."""
    h = make_harness(Path(state_dir))
    tx = h.transaction(run=False, intent="crashing body")
    tx.__enter__()
    tx.driver.enable([GATE, DRAIN])
    tx.driver.force_v(DRAIN, 0.1, icomp=1e-3)
    tx.driver.force_v(GATE, 1.2, icomp=1e-5)
    hooks = state_hooks(h.session.transport)
    assert hooks is not None
    hooks.save_state()
    ready.set()
    os._exit(4)


# -- fault positions of the staircase body ---------------------------------------------------------------------------


POSITIONS = ("configure", "after_xe", "during_read", "during_cleanup")


# -- a child process that dies inside a transaction ------------------------------------------------------------------


SPAWN = multiprocessing.get_context("spawn")


def crash_in_child(state_dir: Path) -> None:
    """A spawned child process dies inside a transaction (``crash_inside_transaction``: outputs on, gate 1.2 V, the
    inflight marker left behind); returns once it is dead."""
    ready = SPAWN.Event()
    child = SPAWN.Process(target=crash_inside_transaction, args=(str(state_dir), ready))
    child.start()
    child.join(60)
    assert ready.is_set() and child.exitcode == 4
