"""Shared measurement blocks of the composite kinds (``stress_measure``, ``pulse_read``, ``spgu_pulse``): composite
kinds are Python code built from these blocks, never a step language in the recipes. Every block talks only to the
transaction's guarded driver (source levels pass the ``OutputGuard`` before the first byte is written, command texts
come from ``driver/flex/``) and drains ``ERRX?`` before it triggers, so an instrument error aborts before ``XE``.
Blocks never clean up: the transaction's cleanup runs on any exit.

Blocks: routes (``route_steps``, ``apply_routes``), outputs (``open_outputs``, ``set_levels``), reads (one staircase
sweep or spot read as ``smu_staircase``/``smu_spot`` compiled it), pulses (``spgu_burst``, ``smu_pulse_burst``) and
holds (single-sample ``MM 10`` blocks timed by the instrument; host round trips between them add unrecorded stress:
TODO(verify)[L9.A2, L9.A4], the time stamps of a long run).
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from pydantic import Field

from b1500_test_agent.catalog.kinds._smu_common import (
    READ_TIMEOUT_MARGIN_S,
    SETUP_OVERHEAD_S,
    BiasOutput,
    MeasureColumn,
    bias_command,
    drain_or_raise,
    force_bias,
    measurement_time_s,
    norm_channel,
    read_timeout_s,
)
from b1500_test_agent.catalog.kinds.smu_spot import SmuSpotKind, SpotProgram
from b1500_test_agent.catalog.kinds.smu_staircase import StaircaseProgram, staircase_rows
from b1500_test_agent.catalog.schema import CompiledKindPlan, CompileError
from b1500_test_agent.driver import flex
from b1500_test_agent.driver.b1500 import PulsedSetup, RawBlock, SamplingSetup
from b1500_test_agent.driver.errors import DriverError, SpguStillActive
from b1500_test_agent.driver.sampling import parse_sampling
from b1500_test_agent.models.common import StrictModel
from b1500_test_agent.models.measurement import Channel, Integration
from b1500_test_agent.models.plan import ChannelBinding
from b1500_test_agent.models.routing import SELECTOR_KIND, Route, SwitchKind
from b1500_test_agent.models.spgu import SpguProgram
from b1500_test_agent.models.station import StationProfile

if TYPE_CHECKING:
    from b1500_test_agent.session.transaction import Transaction

SEGMENT_S = 25.0
"""Longest hold block (s): with the per-block allowance it keeps every checkpoint within the default
``policy.run_limits.segment_max_s`` (30 s) of R-RUN-02 (the ``smu_sampling`` chain uses the same 25 s)."""

HOLD_GRID_S = flex.MT_HOLD_RESOLUTION_S
"""Resolution of a hold block's length and of ``MT h_bias`` (10 ms, PG p475 (4-157))."""

MONITOR_INTERVAL_S = 0.02
"""``MT`` interval of a hold block (one sample): the longest time its monitor sample may take; longer integrations are
shortened to it by the instrument (PG p475 (4-157))."""

HOLD_OVERHEAD_S = 0.5
"""Allowance per hold block for the trigger, the data transfer and the checkpoint in the duration estimate."""

STOP_STATUSES = frozenset("CTVX")
"""Status letters after which a composite run stops: compliance (``C``, another channel ``T``), overflow or invalid
data (``V``), oscillation (``X``)."""

READ_OVERHEAD_S = 0.2
"""Allowance per read for its level and setup commands and the ``ERRX?`` drain in the duration estimate."""

ASU_KIND: SwitchKind = "asu"
DRIVER_ROUTE_KINDS: frozenset[str] = frozenset({ASU_KIND, SELECTOR_KIND})
"""Switch kinds ``apply_routes`` routes (the ASU's ``SAP``, the 16440A selector's ``ERSSP``)."""


# -- routes ----------------------------------------------------------------------------------------------------------


class RouteStep(StrictModel):
    """One route a plan applies: the route, its switch kind and the port index the driver addresses (``SAP``: the
    SMU channel the ASU belongs to; ``ERSSP``: the selector port)."""

    route: Route
    switch_kind: SwitchKind
    index: int = Field(ge=0)


def route_steps(binding: ChannelBinding, station: StationProfile, *, kind_id: str) -> list[RouteStep]:
    """The routes of the roles bound through a switch target, resolved for ``apply_routes`` (compile time, pure); a
    role whose switch is undeclared or whose wiring is unknown is skipped (R-PIN-01 blocks the plan). Raises
    ``CompileError`` for a switch kind without this path (SCUU, RSU)."""
    steps: list[RouteStep] = []
    for bound in binding.roles.values():
        if bound.via is None or bound.channel is None:
            continue
        switch = station.switch(bound.via.switch)
        if switch is None or bound.via.output not in switch.ports:
            continue
        if switch.kind not in DRIVER_ROUTE_KINDS:
            raise CompileError(f"{kind_id}: role {bound.role} reaches its terminal through {switch.id} "
                               f"({switch.kind}); this kind routes only ASU and 16440A selector paths (an SCUU is "
                               "routed by the MFCMU kinds, an RSU by the WGFMU kinds): wire the terminal directly")
        step = RouteStep(route=bound.via, switch_kind=switch.kind, index=switch.ports[bound.via.output].index)
        if step not in steps:
            steps.append(step)
    return steps


def route_lines(steps: Sequence[RouteStep]) -> list[str]:
    """The writes ``apply_routes`` sends for ``steps`` (FLEX preview), in the driver's order: ``ERMOD 1`` and one
    ``ERSSP`` per selector route, then one ``SAP`` per ASU route."""
    selectors = [s for s in steps if s.switch_kind == SELECTOR_KIND]
    lines = [flex.ermod(flex.ERMOD_SELECTOR)] if selectors else []
    lines += [flex.erssp(s.index, flex.ERSSP_CODES[s.route.state]) for s in selectors]
    lines += [flex.sap(s.index, flex.ASU_PATH_CODES[s.route.state]) for s in steps if s.switch_kind == ASU_KIND]
    return lines


def apply_routes(tx: Transaction, steps: Sequence[RouteStep], *, phase: str = "setup") -> None:
    """Apply ``steps`` as one phase through ``Transaction.apply_routes`` (guarded, ``ERMOD 1`` before ``ERSSP``,
    settle time, read-back verified); nothing for an empty list. Call before ``CN``: a route connects or disconnects
    the output at the DUT.

    Raises:
        ValueError: For a switch kind without this path or a switch the station does not declare.
        EnvelopeViolation: A route is neither the plan's nor a rest state (nothing of the phase is sent).
        RouteNotVerified: An output does not read back the state just set.
    """
    for step in steps:
        if step.switch_kind not in DRIVER_ROUTE_KINDS:
            raise ValueError(f"route {step.route}: no driver path for a {step.switch_kind} route")
    if steps:
        tx.apply_routes([s.route for s in steps], phase=phase)
        tx.mark("routes set: " + ", ".join(str(s.route) for s in steps))


# -- outputs ---------------------------------------------------------------------------------------------------------


def open_outputs(tx: Transaction, integration: Integration, measure: Sequence[MeasureColumn],
                 enable: Sequence[Channel]) -> None:
    """The one-time setup of a composite run: ``TSC 0``, ``AAD``/``AIT`` of the measured channels, ``CN``, ``ERRX?``
    drain (interlock or any error aborts) and, on hardware, the ``LOP?`` positive control. Levels follow
    (``set_levels`` or a read)."""
    driver = tx.driver
    driver.set_time_stamp(False)
    driver.apply_integration(integration, [m.channel for m in measure])
    driver.enable(list(enable))
    drain_or_raise(tx, "enabling the outputs")
    tx.mark("outputs enabled")
    tx.lop_positive_control(list(enable))


Levels = Mapping[int, float]
"""Programmed DC level per channel (V for voltage outputs) at the end of a phase."""


def ordered(outputs: Sequence[BiasOutput], previous: Levels | None) -> list[BiasOutput]:
    """``outputs`` with those whose |level| falls (or stays) against ``previous`` before those whose |level| rises, so
    a phase change never passes through a bias combination above both phases (stable within each group; unchanged
    order without ``previous``)."""
    if not previous:
        return list(outputs)
    before = {norm_channel(ch): level for ch, level in previous.items()}

    def rises(output: BiasOutput) -> bool:
        return abs(output.level) > abs(before.get(norm_channel(output.channel), 0.0))

    return [o for o in outputs if not rises(o)] + [o for o in outputs if rises(o)]


def set_levels(tx: Transaction, outputs: Sequence[BiasOutput], previous: Levels | None = None) -> None:
    """Every output of a phase to its level (``force_bias``: guarded ``DV``/``DI``), in ``ordered`` order."""
    for output in ordered(outputs, previous):
        force_bias(tx, output)


def flagged_statuses(blocks: Sequence[RawBlock]) -> list[str]:
    """The ``STOP_STATUSES`` letters reported by any element of ``blocks`` (sorted, distinct)."""
    return sorted({str(p.status.value) for b in blocks for p in b.points if str(p.status.value) in STOP_STATUSES})


# -- reads -----------------------------------------------------------------------------------------------------------


def staircase_read(tx: Transaction, program: StaircaseProgram, timeout_s: float,
                   previous: Levels | None = None) -> RawBlock:
    """One staircase sweep with the outputs already on: ``FMT`` of the program, the constant outputs at their read
    levels (``set_levels`` after ``previous``), the sweep setup (``MM``/``CMM``/``WV``/``WT``/``WM``), ``RI`` per
    ranged role, ``ERRX?`` drain, ``XE`` and one read of ``steps x width`` elements."""
    driver = tx.driver
    driver.set_format(*program.data_format)
    set_levels(tx, program.biases, previous)
    driver.staircase(program.sweep)
    for ranged in program.ranges:
        driver.set_range(ranged.channel, "I", ranged.code)
    drain_or_raise(tx, "the read setup")
    return driver.execute_and_read(expected_points=program.steps * program.width, timeout_s=timeout_s)


def spot_once(tx: Transaction, measure: Sequence[MeasureColumn], timeout_s: float) -> RawBlock:
    """One spot measurement of the set-up ``MM 1`` channels: ``XE``, one read of one element per channel, then
    ``tx.check_abort`` (a cancel acts within one spot measurement)."""
    block = tx.driver.execute_and_read(expected_points=len(measure), timeout_s=timeout_s)
    tx.check_abort()
    return block


def spot_read(tx: Transaction, program: SpotProgram, previous: Levels | None = None) -> list[RawBlock]:
    """One spot read with the outputs already on: ``FMT`` of the program, the constant outputs at their read levels
    (``set_levels`` after ``previous``), ``MM 1``/``CMM``, ``RI`` per ranged role, ``ERRX?`` drain, then
    ``program.samples`` x ``spot_once`` (a range survey is not a read: the caller refuses it)."""
    driver = tx.driver
    driver.set_format(*program.data_format)
    set_levels(tx, program.outputs, previous)
    driver.spot_setup([m.channel for m in program.measure], {m.channel: 1 if m.quantity == "I" else 2
                                                             for m in program.measure})
    for ranged in program.ranges:
        driver.set_range(ranged.channel, "I", ranged.code)
    drain_or_raise(tx, "the read setup")
    timeout = 2.0 * program.row_estimate_s + READ_TIMEOUT_MARGIN_S
    return [spot_once(tx, program.measure, timeout) for _ in range(program.samples)]


ReadKind = Literal["staircase", "spot"]


class ReadSpec(StrictModel):
    """What one read measures: a staircase sweep (``staircase``) or ``samples`` spot measurements (``spot``)."""

    kind: ReadKind
    staircase: StaircaseProgram | None = None
    spot: SpotProgram | None = None
    timeout_s: float = Field(gt=0)
    """Read timeout of a staircase sweep (``smu_staircase.read_timeout_s``: ``2 x estimate + 10 s`` plus the ranging
    allowance); spot reads derive theirs per measurement."""

    @property
    def measure(self) -> list[MeasureColumn]:
        program = self.staircase if self.kind == "staircase" else self.spot
        assert program is not None
        return list(program.measure)

    @property
    def blocks(self) -> int:
        """Data blocks one read returns (one sweep, or one block per spot sample)."""
        if self.kind == "staircase":
            return 1
        assert self.spot is not None
        return self.spot.samples

    @property
    def outputs(self) -> list[BiasOutput]:
        """The constant outputs the read sets (bias and grounded SMUs; a spot read's former sweep role too)."""
        if self.kind == "staircase":
            assert self.staircase is not None
            return list(self.staircase.biases)
        assert self.spot is not None
        return list(self.spot.outputs)

    def levels_after(self) -> dict[int, float]:
        """The programmed levels when the read ends: its constant outputs and, for a sweep, the sweep source back at
        its start value (``WM 2,1``)."""
        levels = {o.channel: o.level for o in self.outputs}
        if self.kind == "staircase":
            assert self.staircase is not None
            levels[self.staircase.sweep.channel] = self.staircase.sweep.start
        return levels


def read(tx: Transaction, spec: ReadSpec, previous: Levels | None = None) -> list[RawBlock]:
    """One read (``staircase_read`` or ``spot_read``) after the phase that left ``previous``; returns its data blocks
    in order."""
    if spec.kind == "staircase":
        assert spec.staircase is not None
        return [staircase_read(tx, spec.staircase, spec.timeout_s, previous)]
    assert spec.spot is not None
    return spot_read(tx, spec.spot, previous)


def read_blocks(spec: ReadSpec, blocks: Sequence[RawBlock], *, first_step: int) -> list[dict[str, object]]:
    """Table rows of one read's blocks, ``step`` from ``first_step`` (``staircase_rows`` / ``SpotProgram.rows_of``);
    raises ``ValueError`` when the blocks do not hold the programmed elements."""
    if spec.kind == "staircase":
        assert spec.staircase is not None
        if len(blocks) != 1:
            raise ValueError(f"a staircase read is one block, got {len(blocks)}")
        return staircase_rows(spec.staircase, blocks[0], first_step=first_step)
    assert spec.spot is not None
    rows = SmuSpotKind.rows_of(spec.spot, list(blocks))
    for offset, row in enumerate(rows):
        row["step"] = first_step + offset
    return rows


def read_spec(read_kind: str, base: CompiledKindPlan, double_error: str) -> tuple[ReadSpec, Integration, int, float]:
    """The read ``smu_staircase`` or ``smu_spot`` compiled (``base``) with its integration, points and estimated
    duration (s); a staircase read is a single sweep (``double_error`` otherwise)."""
    seconds = base.estimate.duration_s - SETUP_OVERHEAD_S + READ_OVERHEAD_S
    if read_kind == "staircase":
        staircase = StaircaseProgram.model_validate(base.program)
        if staircase.sweep.double:
            raise CompileError(double_error)
        spec = ReadSpec(kind="staircase", staircase=staircase,
                        timeout_s=read_timeout_s(base.estimate.duration_s, staircase.unknown_readings))
        return spec, staircase.integration, staircase.steps, seconds
    spot = SpotProgram.model_validate(base.program)
    spec = ReadSpec(kind="spot", spot=spot, timeout_s=2.0 * spot.row_estimate_s + READ_TIMEOUT_MARGIN_S)
    return spec, spot.integration, spot.rows, seconds


def read_lines(spec: ReadSpec, previous: Levels | None) -> list[str]:
    """The writes of one ``read`` after the phase that left ``previous`` (FLEX preview)."""
    if spec.kind == "staircase":
        assert spec.staircase is not None
        staircase = spec.staircase
        return [flex.fmt(*staircase.data_format), *(bias_command(b) for b in ordered(staircase.biases, previous)),
                *staircase.sweep.commands(), *(flex.ri(r.channel, r.code) for r in staircase.ranges), flex.XE]
    assert spec.spot is not None
    spot = spec.spot
    return [flex.fmt(*spot.data_format), *(bias_command(o) for o in ordered(spot.outputs, previous)),
            flex.mm(1, [m.channel for m in spot.measure]),
            *(flex.cmm(m.channel, 1 if m.quantity == "I" else 2) for m in spot.measure),
            *(flex.ri(r.channel, r.code) for r in spot.ranges), *([flex.XE] * spot.samples)]


def wait(tx: Transaction, seconds: float, host_wait: Callable[[float], None]) -> None:
    """A host wait of ``seconds`` in pieces of at most one second, each followed by an abort check."""
    left = seconds
    while left > 1e-12:
        piece = min(1.0, left)
        host_wait(piece)
        tx.check_abort()
        left -= piece


# -- SPGU output -----------------------------------------------------------------------------------------------------

SPGU_POLL_S = 0.1
"""Shortest host wait between two ``SPST?`` polls (the lab code polls every 0.1 s, lwp ``SPGU_pulse.m``)."""

SPGU_MAX_POLL_S = 1.0
"""Longest host wait between two ``SPST?`` polls: abort checks stay within a second."""

SPGU_STOP_MARGIN_S = 2.0
"""Extra time after the planned output time before the fallback stops the output with ``SPP`` (at least this, and
5 % of the output time; the lab code waits 5 s)."""


def spgu_poll_s(output_s: float) -> float:
    """Host wait between ``SPST?`` polls for an output of ``output_s``: 1/50 of it within 0.1 to 1 s."""
    return min(SPGU_MAX_POLL_S, max(SPGU_POLL_S, output_s / 50.0))


def spgu_stop_timeout_s(output_s: float) -> float:
    """How long ``spgu_burst`` polls before the ``SPP`` fallback: the output time plus ``SPGU_STOP_MARGIN_S`` (at
    least 5 % of it)."""
    return output_s + max(SPGU_STOP_MARGIN_S, 0.05 * output_s)


def spgu_early_end(output_s: float, waited_s: float, poll_s: float) -> bool:
    """Whether an output planned for ``output_s`` ended early: it is longer than two polls and ``SPST?`` read 0 more
    than two polls before its end (``waited_s < output_s - 2 poll_s``); a shorter output can end within the polling
    granularity, so it never counts as early."""
    margin = 2.0 * poll_s
    return output_s > margin and waited_s < output_s - margin


@dataclass
class BurstResult:
    """What ``spgu_burst`` did: the host time waited for the end (s; the larger of the summed poll waits and the
    host's monotonic clock over the same span, so the ``SPST?`` query times count on hardware while the virtual
    clock of the simulator and the visa-loop links stays the measure there), whether the fallback stopped the output
    with ``SPP``, what ``during`` returned, and whether the output ended early (``spgu_early_end``; only judged without
    ``during``, whose read time the wait does not count)."""

    waited_s: float = 0.0
    stopped_by_spp: bool = False
    during: object = None
    early_end: bool = False


def spgu_burst(tx: Transaction, program: SpguProgram, *, during: Callable[[], object] | None = None,
               on_wait: Callable[[float], None] | None = None, label: str = "pulse") -> BurstResult:
    """One guarded SPGU output of ``program`` (setup, ``SPUPD``, ``ERRX?`` gate, ``SRP``, ``during`` while the train
    runs, ``SPST?`` polls with abort checks; when ``SPST?`` stays 1 past ``spgu_stop_timeout_s``, ``SPP``, verified by
    ``SPST?`` 0); the channels' output switches are already on.

    Raises:
        EnvelopeViolation: A channel is outside its pulse envelope (nothing of the setup written).
        AcquisitionError: The instrument reported an error after the setup (nothing started) or after the output.
        DriverError: The train ended before ``during`` returned, or the output did not stop after ``SPP``.
    """
    driver = tx.driver
    driver.configure_spgu(program)
    driver.apply_pulse_setup()
    drain_or_raise(tx, f"the {label} setup")
    driver.start_pulses()
    tx.mark(f"{label}: SPGU output started ({program.output_time_s():g} s planned)")
    result = BurstResult()
    if during is not None:
        result.during = during()
        if not driver.pulse_output_active():
            raise DriverError(f"{label}: the SPGU output ended before the measurement during it finished (SPST? 0); "
                              "a read during a train needs a longer train (duration or count)")
    output = program.output_time_s()
    poll = spgu_poll_s(output)
    elapsed = 0.0
    started = time.monotonic()

    def waited(slept: float) -> float:
        # The poll waits leave out every SPST? query; a sleep never ends early, so on hardware the monotonic span is
        # the larger, while on a virtual-time link the host clock barely moves and the waits are the measure.
        return max(slept, time.monotonic() - started)

    def check() -> None:
        nonlocal elapsed
        elapsed += poll
        tx.check_abort()
        if on_wait is not None:
            on_wait(elapsed)

    try:
        result.waited_s = waited(driver.wait_pulses_stopped(timeout_s=spgu_stop_timeout_s(output), poll_s=poll,
                                                            check=check))
    except SpguStillActive as exc:
        result.waited_s, result.stopped_by_spp = waited(exc.waited_s), True
        tx.mark(f"{label}: SPST? still 1 after {result.waited_s:g} s (planned {output:g} s); fallback: SPP")
        driver.stop_pulses()
        if driver.pulse_output_active():
            raise DriverError(f"{label}: the SPGU output did not stop (SPST? 1 after SPP)") from exc
    drain_or_raise(tx, f"the {label} output")
    result.early_end = during is None and spgu_early_end(output, result.waited_s, poll)
    tx.mark(f"{label}: SPGU output ended after {result.waited_s:g} s" + (" (SPP)" if result.stopped_by_spp else "")
            + (f", early (planned {output:g} s)" if result.early_end else ""))
    return result


# -- SMU pulses ------------------------------------------------------------------------------------------------------

PULSE_TRIGGER_OVERHEAD_S = 0.2
"""Allowance per SMU pulse trigger for the ``XE``, the data transfer and the abort check (as kind ``smu_pulsed``)."""


def smu_pulse_s(setup: PulsedSetup) -> float:
    """Estimated time of one SMU pulse trigger: hold + period + ``PULSE_TRIGGER_OVERHEAD_S``."""
    return setup.hold + setup.period + PULSE_TRIGGER_OVERHEAD_S


@dataclass
class PulseBurstResult:
    """What ``smu_pulse_burst`` did: the readings in pulse order (one block each) and whether a reading ended the
    burst early (``reason``)."""

    blocks: list[RawBlock] = field(default_factory=list)
    stopped: bool = False
    reason: str = ""


def smu_pulse_burst(tx: Transaction, setup: PulsedSetup, count: int, *,
                    on_pulse: Callable[[int, RawBlock], None] | None = None,
                    label: str = "pulse") -> PulseBurstResult:
    """``count`` single SMU pulses of the ``MM 3`` ``setup``, one per ``XE`` (PG p93 (2-5)); a reading with a
    ``STOP_STATUSES`` letter ends the burst. The output switch is already on.

    Raises:
        ValueError: If ``setup`` is not a pulsed spot measurement (``MM 3``) or ``count`` is not positive.
        EnvelopeViolation: A level or the train is outside the channel's envelope (nothing of the setup written).
        AcquisitionError: The instrument reported an error after the setup (no pulse started).
    """
    if setup.mode != flex.PULSED_SPOT_MODE:
        raise ValueError(f"smu_pulse_burst runs single pulses (pulsed spot, measurement mode {flex.PULSED_SPOT_MODE}), "
                         f"not mode {setup.mode}")
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ValueError(f"smu_pulse_burst needs a positive pulse count, got {count!r}")
    driver = tx.driver
    driver.set_format(1, setup.format_mode)
    driver.pulsed_setup(setup)
    drain_or_raise(tx, f"the {label} setup")
    timeout = 2.0 * smu_pulse_s(setup) + READ_TIMEOUT_MARGIN_S
    result = PulseBurstResult()
    for index in range(count):
        block = driver.execute_and_read(expected_points=len(setup.measure), timeout_s=timeout)
        result.blocks.append(block)
        tx.check_abort()
        if on_pulse is not None:
            on_pulse(index, block)
        flagged = flagged_statuses([block])
        if flagged:
            result.stopped = True
            result.reason = f"{label} pulse {index + 1} of {count} reported status {','.join(flagged)}"
            break
    tx.mark(f"{label}: {len(result.blocks)} SMU pulse(s)" + (f"; stopped: {result.reason}" if result.stopped else ""))
    return result


# -- holds -----------------------------------------------------------------------------------------------------------


class Monitor(StrictModel):
    """The monitor sample of a hold block: the measured channels (``MM 10`` order), the ``MT`` interval and the
    expected measurement time ``period`` of the sample (PG p474-476 (4-156))."""

    measure: list[MeasureColumn] = Field(min_length=1, max_length=flex.MAX_CHANNELS_MM)
    interval: float = MONITOR_INTERVAL_S
    period: float = Field(gt=0)

    @classmethod
    def of(cls, measure: Sequence[MeasureColumn], integration: Integration) -> Monitor:
        """The monitor of ``measure`` at ``integration`` (``period`` = min(interval, channels x measurement time))."""
        period = min(MONITOR_INTERVAL_S, len(measure) * measurement_time_s(integration))
        return cls(measure=list(measure), period=round(period, 9))

    @property
    def width(self) -> int:
        """Elements of one sample with ``FMT 1,1`` and no time stamps: the sampling index plus one per channel."""
        return 1 + len(self.measure)

    def setup(self, h_bias: float) -> SamplingSetup:
        """The ``MM 10`` setup of one block: linear, ``MT h_bias,interval,1,0``, automatic abort, no sampling sources
        (the DC outputs hold the levels)."""
        return SamplingSetup(mode=flex.LINEAR_SAMPLING, h_bias=h_bias, interval=self.interval, number=1, h_base=0.0,
                             abort=True, post="bias", sources=(), measure=tuple(m.channel for m in self.measure),
                             operation={m.channel: (1 if m.quantity == "I" else 2) for m in self.measure})

    def timeout_s(self, h_bias: float) -> float:
        """Read timeout of one block: ``2 x (h_bias + period + allowance) + 10 s``."""
        return 2.0 * (h_bias + self.period + HOLD_OVERHEAD_S) + READ_TIMEOUT_MARGIN_S

    def values(self, block: RawBlock) -> list[tuple[MeasureColumn, float, str]]:
        """``(column, value, status)`` of the block's sample, in ``MM`` order; raises ``FlexParseError`` when the
        block is not one sample of the monitored channels and ``ValueError`` when it holds no complete sample."""
        data = parse_sampling(block.points, [m.channel for m in self.measure])
        if len(data.samples) != 1:
            raise ValueError(f"a hold block holds one sample, got {len(data.samples)}")
        sample = data.samples[0]
        return [(column, element.value, str(element.status.value))
                for column, element in zip(self.measure, sample.values, strict=True)]


def hold_grid(value: float) -> float:
    """``value`` on the 10 ms hold grid."""
    return round(round(value / HOLD_GRID_S) * HOLD_GRID_S, 2)


def hold_chunks(seconds: float, period: float) -> list[float]:
    """``MT h_bias`` of the blocks that hold for ``seconds``: ``SEGMENT_S`` blocks and a shorter last one, each
    ``h_bias = length - period`` on the 10 ms grid (at least 0); ``seconds`` must be a positive multiple of that grid
    (``ValueError``)."""
    if not (math.isfinite(seconds) and seconds > 0) or abs(seconds / HOLD_GRID_S - round(seconds / HOLD_GRID_S)) > 1e-6:
        raise ValueError(f"a hold lasts a positive multiple of {HOLD_GRID_S} s, got {seconds!r}")
    count = max(1, math.ceil(seconds / SEGMENT_S - 1e-9))
    lengths = [SEGMENT_S] * (count - 1) + [hold_grid(seconds - (count - 1) * SEGMENT_S)]
    return [max(0.0, hold_grid(length - period)) for length in lengths]


def hold_lines(monitor: Monitor, seconds: float) -> list[str]:
    """The writes of one hold after its levels (FLEX preview): ``FMT 1,1``, the ``MM 10`` setup, ``MT`` when a
    block's length changes, ``XE`` per block."""
    lines = [flex.fmt(1, 1)]
    last: float | None = None
    for h_bias in hold_chunks(seconds, monitor.period):
        setup = monitor.setup(h_bias)
        if last is None:
            lines += [flex.mcc(), flex.ml(setup.mode), flex.mt(h_bias, setup.interval, 1, 0.0),
                      flex.msc(setup.abort, setup.post), flex.mm(flex.SAMPLING_MODE, setup.measure),
                      *(flex.cmm(ch, op) for ch, op in setup.operation.items())]
        elif h_bias != last:
            lines.append(flex.mt(h_bias, setup.interval, 1, 0.0))
        last = h_bias
        lines.append(flex.XE)
    return lines


@dataclass
class HoldResult:
    """What ``hold_bias`` did: the blocks read in order and whether a block ended the hold early (``reason``)."""

    blocks: list[RawBlock] = field(default_factory=list)
    stopped: bool = False
    reason: str = ""


def hold_bias(tx: Transaction, outputs: Sequence[BiasOutput], seconds: float, monitor: Monitor, *,
              on_block: Callable[[int, float, RawBlock], None], label: str = "hold",
              previous: Levels | None = None) -> HoldResult:
    """Hold ``outputs`` at their levels for ``seconds``: ``set_levels`` (after ``previous``), ``FMT 1,1``, the first
    block's ``MM 10`` setup, then per block (``MT`` again when its length changes) ``ERRX?`` drain, ``XE``, one read
    and ``on_block(index, h_bias, block)`` (the caller records the rows and calls ``tx.checkpoint``, which may raise
    ``RunCancelled``). A block whose sample reports a ``STOP_STATUSES`` letter ends the hold."""
    driver = tx.driver
    set_levels(tx, outputs, previous)
    driver.set_format(1, 1)
    result = HoldResult()
    last: float | None = None
    for index, h_bias in enumerate(hold_chunks(seconds, monitor.period)):
        if last is None:  # the setup is built only when it is sent: once, and when the block length changes
            driver.sampling_setup(monitor.setup(h_bias))
        elif h_bias != last:
            driver.sampling_update(monitor.setup(h_bias), timing=True, sources=False)
        last = h_bias
        drain_or_raise(tx, f"{label} block {index + 1}")
        block = driver.execute_and_read(expected_points=monitor.width, timeout_s=monitor.timeout_s(h_bias))
        result.blocks.append(block)
        on_block(index, h_bias, block)
        flagged = flagged_statuses([block])
        if flagged:
            result.stopped = True
            result.reason = f"{label} block {index + 1} reported status {','.join(flagged)}"
            break
    return result
