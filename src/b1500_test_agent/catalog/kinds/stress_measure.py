"""``stress_measure``: composite stress -> reads at log or list times -> optional recovery reads, built from
``catalog/blocks.py``; recipes choose read, schedule and levels by parameters only. ``wgfmu`` roles take the WGFMU path
(``stress_wgfmu.py``: microsecond senses between WGFMU holds); schedule, table contract and analyses are shared.

Roles (SMUs forcing voltage, one measured quantity each): at most one ``sweep_v`` (the read sweep of a staircase read,
single sweeps only, or held at ``v`` in a spot read), ``bias_v`` (read level ``v``), both with ``stress`` (required),
``recovery`` (default 0) and ``icomp`` in every phase; ``ground``/``measure_only`` at 0 V. Parameters: ``read_kind``
(``staircase`` or ``spot``, as ``smu_staircase``/``smu_spot`` compile it), those of ``schedule``, ``recovery_time`` (0:
none), ``integration``, ``samples``; times on the 10 ms hold grid, at most ``MAX_READS`` reads after the reference read.

Acquire: ``apply_routes`` (ASU or selector routes, phase ``setup``), ``open_outputs`` (``TSC 0``, ``AAD``/``AIT``,
``CN``, ``ERRX?`` gate, ``LOP?`` positive control on hardware), the reference read (cycle 0), then per cycle
``hold_bias`` at the stress or recovery levels (falling levels first; instrument-timed ``MM 10`` blocks, one monitor
sample of every measured role each) and the read; one checkpoint per hold block and per read. A ``STOP_STATUSES`` letter
stops the run (``kind_result.stop_reason``); the outputs never return to 0 V between phases.

Table: ``step``, ``t_s`` (stress reads and hold rows: the cumulative hold time, stress, then stress plus recovery;
recovery reads: the stress time plus the measured time since the stress ended, see below), ``cycle`` (the read index;
hold rows carry the cycle they lead to), ``phase`` (``read``, ``stress``, ``recovery``), ``<role>_V`` (read or hold
levels), ``<role>_range`` labels and every ``<role>_<I|V>`` + ``_status``.

Measured read times (``ReadTimer``, shared with the retention reads of ``pulse_read``): the stress ends when the last
stress hold returns (link clock); a recovery read's time is its trigger (``XE``) on the link clock minus that end, so
the read durations, which the device spends recovering, count (``kind_result.recovery_read_t_s``, comma-separated, in
read order; the holds stay as planned). The latency between the host's ``XE`` and the instrument's trigger is not
measured (unverified on the bus).
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import TYPE_CHECKING, Any, Literal

import pandas as pd
from pydantic import Field

from b1500_test_agent.catalog.blocks import (
    HOLD_GRID_S,
    HOLD_OVERHEAD_S,
    HoldResult,
    Monitor,
    ReadSpec,
    RouteStep,
    apply_routes,
    flagged_statuses,
    hold_bias,
    hold_chunks,
    hold_grid,
    hold_lines,
    open_outputs,
    ordered,
    read,
    read_blocks,
    read_lines,
    read_spec,
    route_lines,
    route_steps,
)
from b1500_test_agent.catalog.kinds._smu_common import SETUP_OVERHEAD_S, BiasOutput, apply_plan_settings, bias_command
from b1500_test_agent.catalog.kinds._wgfmu_common import WGFMU_FUNCTION, is_wgfmu_plan
from b1500_test_agent.catalog.kinds.base import MeasurementKind
from b1500_test_agent.catalog.kinds.smu_spot import SmuSpotKind
from b1500_test_agent.catalog.kinds.smu_staircase import SmuStaircaseKind
from b1500_test_agent.catalog.schema import (
    CompiledKindPlan,
    CompileError,
    RawAcquisition,
    choice,
    finite_number,
    integer,
    param_value,
    setting_value,
)
from b1500_test_agent.driver import flex
from b1500_test_agent.driver.b1500 import ADC_MODE_CODES, ADC_TYPE_CODES, RawBlock
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.common import StrictModel
from b1500_test_agent.models.measurement import Channel, Integration
from b1500_test_agent.models.plan import ChannelBinding, CompiledEnvelope, Estimate, PlanRecord
from b1500_test_agent.models.recipe import Recipe, RoleSpec
from b1500_test_agent.models.sources import DcStress, SourcePlan, StressSchedule
from b1500_test_agent.models.station import StationProfile
from b1500_test_agent.rules.builtin import COMPLIANCE_SETTING
from b1500_test_agent.transport.base import link_clock

if TYPE_CHECKING:
    from b1500_test_agent.session.transaction import Transaction

STRESS_FUNCTIONS = frozenset({"sweep_v", "bias_v", "ground", "measure_only"})
"""Role functions this kind executes."""

LEVELED_FUNCTIONS = frozenset({"sweep_v", "bias_v"})
"""Roles with a level per phase (settings ``stress``, ``recovery`` and the read levels)."""

STRESS_SETTING = "stress"
RECOVERY_SETTING = "recovery"
READ_LEVEL_SETTING = "v"

READ_KIND_PARAM = "read_kind"
SCHEDULE_PARAM = "schedule"
STRESS_TIME_PARAM = "stress_time"
FIRST_READ_PARAM = "first_read"
READS_PER_DECADE_PARAM = "reads_per_decade"
READ_TIMES_PARAM = "read_times"
RECOVERY_TIME_PARAM = "recovery_time"
READ_KINDS = ("staircase", "spot")
SCHEDULES = ("log", "list")

MAX_READS = 200
"""Most reads of one plan after the reference read (stress and recovery reads together)."""

MIN_READ_S = 0.02
"""Shortest time to the first read (s): one hold block of the monitor interval."""

MAX_READS_PER_DECADE = 20

Phase = Literal["stress", "recovery"]


class HoldSegment(StrictModel):
    """The hold before read ``cycle``: its phase and programmed length (s, on the 10 ms grid)."""

    cycle: int = Field(ge=1)
    phase: Phase
    seconds: float = Field(gt=0)


class StressProgram(StrictModel):
    """The compiled program stored in ``PlanRecord.program`` (hashed) and executed by ``acquire``."""

    integration: Integration
    enable: list[Channel] = Field(min_length=1)
    routes: list[RouteStep] = Field(default_factory=list)
    read: ReadSpec
    monitor: Monitor
    stress: list[BiasOutput] = Field(default_factory=list)
    """Levels of the ``sweep_v``/``bias_v`` roles during a stress hold (grounded SMUs stay at 0 V from the reads)."""
    recovery: list[BiasOutput] = Field(default_factory=list)
    hold_columns: dict[str, dict[str, float]] = Field(default_factory=dict)
    """Source columns of the hold rows per phase (``<role>_V`` at the hold level)."""
    segments: list[HoldSegment] = Field(default_factory=list)
    sources: SourcePlan = Field(default_factory=SourcePlan)
    """The typed stress levels and schedule (``plan.program["sources"]``, ``models.sources``) the plan summary shows."""
    columns: list[str] = Field(min_length=2)
    """Every column of every row, in order (``partial.csv`` keeps one header)."""
    read_estimate_s: float = Field(ge=0)

    @property
    def reads(self) -> int:
        """Reads including the reference read."""
        return 1 + len(self.segments)

    def outputs(self, phase: Phase) -> list[BiasOutput]:
        return self.stress if phase == "stress" else self.recovery

    @property
    def stress_s(self) -> float:
        """The cumulative stress time (s): the sum of the stress holds as the timeline counts them."""
        return max((op.t_s for op in self.timeline() if op.kind == "hold" and op.phase == "stress"), default=0.0)

    def recovery_read(self, op: Op) -> bool:
        """Whether ``op`` is a read after a recovery hold (its time is measured, module docstring)."""
        return op.kind == "read" and op.cycle > 0 and self.segments[op.cycle - 1].phase == "recovery"

    def timeline(self) -> list[Op]:
        """Every checkpoint of the run in order: the reference read, then per segment its hold blocks and its read,
        with the cumulative hold time ``t_s`` at the end of each."""
        ops = [Op(0, "read", 0, "read")]
        t = 0.0
        for segment in self.segments:
            for h_bias in hold_chunks(segment.seconds, self.monitor.period):
                t += h_bias + self.monitor.period
                ops.append(Op(len(ops), "hold", segment.cycle, segment.phase, h_bias, round(t, 9)))
            ops.append(Op(len(ops), "read", segment.cycle, "read", 0.0, round(t, 9)))
        return ops


@dataclass(frozen=True)
class Op:
    """One checkpoint unit of the run: a read or one hold block (``h_bias``), its cycle and phase, and the cumulative
    hold time ``t_s`` at its end."""

    index: int
    kind: Literal["read", "hold"]
    cycle: int
    phase: Literal["read", "stress", "recovery"]
    h_bias: float = 0.0
    t_s: float = 0.0


# -- measured read times ---------------------------------------------------------------------------------------------

RECOVERY_TIMES_KEY = "recovery_read_t_s"
"""``kind_result`` key: the measured ``t_s`` of every recovery read done (``join_times``)."""


class ReadTimer:
    """Read times measured on the link clock (``transport.base.link_clock``: the host's ``time.monotonic()`` on VISA,
    the virtual clock in the simulator) from an origin (``start``): ``elapsed`` now, and per read (``read``) the time of
    its trigger, the ``RawBlock.xe_monotonic`` of its first block (the host's monotonic clock at ``XE``) moved onto the
    link clock by the offset between the two clocks sampled just before the read (zero on VISA; the virtual clock
    moves only while the host waits or a measurement runs, and neither happens between that sample and ``XE``)."""

    def __init__(self, transport: object) -> None:
        self._now = link_clock(transport)
        self.origin: float | None = None

    def now(self) -> float:
        """The link clock (s)."""
        return self._now()

    def start(self, origin: float) -> None:
        """Set the origin (a link-clock time) the following times count from."""
        self.origin = origin

    def elapsed(self) -> float | None:
        """Seconds since the origin (``None`` before ``start``)."""
        return None if self.origin is None else self._now() - self.origin

    def read(self, take: Callable[[], list[RawBlock]]) -> tuple[list[RawBlock], float | None]:
        """Run one read (``take``) and return its blocks and the time of its trigger since the origin (s, rounded to
        1 us; ``None`` before ``start``; the link clock after the read for a block without ``xe_monotonic``)."""
        offset = self._now() - time.monotonic()
        blocks = take()
        if self.origin is None:
            return blocks, None
        xe = blocks[0].xe_monotonic if blocks else None
        at = self._now() if xe is None else xe + offset
        return blocks, round(at - self.origin, 6)


def join_times(times: Sequence[float]) -> str:
    """Times (s) as one ``kind_result`` text (comma-separated, 1 us resolution): ``kind_result`` holds scalars only."""
    return ",".join(f"{t:.6f}" for t in times)


class MeasuredTimes:
    """The times ``join_times`` wrote, handed out in read order (``take``). Without the text (an acquisition that
    stored none) every read has an empty ``t_s``; a stored text with fewer times than reads is a ``ValueError``."""

    def __init__(self, text: object, what: str) -> None:
        self.what = what
        self._times: Iterator[float] | None = None if text is None else iter(
            [float(t) for t in str(text).split(",")] if text else [])

    def take(self, read: str) -> float | None:
        """The next time (s), or ``None`` when none were stored."""
        if self._times is None:
            return None
        found = next(self._times, None)
        if found is None:
            raise ValueError(f"no measured time for {read} in kind_result {self.what}")
        return found


# -- helpers ---------------------------------------------------------------------------------------------------------


def _snap(value: float, grid: float) -> float:
    """``value`` on ``grid`` (the 10 ms hold grid as ``hold_grid``; finer grids rounded to 1e-12 s)."""
    if grid == HOLD_GRID_S:
        return hold_grid(value)
    return round(round(value / grid) * grid, 12)


def _seconds(params: dict[str, Quantity], name: str, default: float | None = None, *, minimum: float,
             grid: float = HOLD_GRID_S) -> float:
    value = finite_number(param_value(params, name, default), name)
    if value < minimum:
        raise CompileError(f"{name} must be at least {minimum:g} s, got {value:g}")
    return _snap(value, grid)


def log_times(first: float, last: float, per_decade: int, *, grid: float = HOLD_GRID_S) -> list[float]:
    """Read times ``first x 10^(k/per_decade)`` below ``last``, then ``last``; on ``grid`` (10 ms), increasing."""
    times: list[float] = []
    k = 0
    while True:
        t = _snap(first * 10.0 ** (k / per_decade), grid)
        if t >= last - grid * 1e-7:
            break
        if t > 0 and (not times or t > times[-1]):
            times.append(t)
        k += 1
    times.append(_snap(last, grid))
    return times


def schedule(params: dict[str, Quantity], *, grid: float = HOLD_GRID_S,
             min_read: float = MIN_READ_S) -> tuple[list[float], list[float]]:
    """``(stress read times, recovery read times)``: cumulative stress times, then cumulative recovery times (s), on
    ``grid`` (the SMU hold grid of 10 ms by default; the WGFMU path passes its 10 ns grid and its shortest read).
    Parameters: ``schedule`` (``log``: ``first_read x 10^(k/reads_per_decade)`` below ``stress_time``, then
    ``stress_time``; ``list``: ``read_times``), ``stress_time``, ``first_read`` (at least ``min_read``),
    ``reads_per_decade``, ``read_times`` and ``recovery_time``."""
    mode = choice(param_value(params, SCHEDULE_PARAM, "log"), SCHEDULES, SCHEDULE_PARAM)
    stress_time = _seconds(params, STRESS_TIME_PARAM, minimum=min_read, grid=grid)
    first = _seconds(params, FIRST_READ_PARAM, 1.0, minimum=min_read, grid=grid)
    per_decade = integer(param_value(params, READS_PER_DECADE_PARAM, 3), READS_PER_DECADE_PARAM, 1,
                         MAX_READS_PER_DECADE)
    if mode == "log":
        stress = log_times(first, stress_time, per_decade, grid=grid)
    else:
        listed = param_value(params, READ_TIMES_PARAM)
        if not isinstance(listed, list) or not listed:
            raise CompileError(f"{SCHEDULE_PARAM} list needs {READ_TIMES_PARAM} (cumulative stress times, s)")
        stress = [_snap(finite_number(v, f"{READ_TIMES_PARAM}[{i}]"), grid) for i, v in enumerate(listed)]
        if any(t < min_read for t in stress) or any(b <= a for a, b in pairwise(stress)):
            unit = "10 ms" if grid == HOLD_GRID_S else f"{grid:g} s"
            raise CompileError(f"{READ_TIMES_PARAM} must increase strictly from at least {min_read:g} s on the "
                               f"{unit} grid, got {listed}")
        if stress[-1] > stress_time + 1e-9:
            raise CompileError(f"{READ_TIMES_PARAM} ends at {stress[-1]:g} s, after {STRESS_TIME_PARAM} "
                               f"{stress_time:g} s")
        if stress[-1] < stress_time - 1e-9:
            stress.append(stress_time)
    recovery_time = finite_number(param_value(params, RECOVERY_TIME_PARAM, 0.0), RECOVERY_TIME_PARAM)
    if recovery_time < 0:
        raise CompileError(f"{RECOVERY_TIME_PARAM} must be >= 0 s, got {recovery_time:g}")
    recovery = log_times(first, _snap(recovery_time, grid), per_decade, grid=grid) if recovery_time > 0 else []
    if recovery and recovery[-1] < min_read:
        raise CompileError(f"{RECOVERY_TIME_PARAM} must be 0 or at least {min_read:g} s")
    if len(stress) + len(recovery) > MAX_READS:
        raise CompileError(f"{len(stress) + len(recovery)} reads exceed {MAX_READS}; use fewer "
                           f"{READS_PER_DECADE_PARAM} or a shorter list")
    return stress, recovery


def segments_of(stress: Sequence[float], recovery: Sequence[float], *,
                grid: float = HOLD_GRID_S) -> list[HoldSegment]:
    """The holds between consecutive reads (cumulative times -> lengths, on ``grid``)."""
    out: list[HoldSegment] = []
    for phase, times in (("stress", stress), ("recovery", recovery)):
        previous = 0.0
        for t in times:
            out.append(HoldSegment(cycle=len(out) + 1, phase=phase,  # type: ignore[arg-type]
                                   seconds=_snap(t - previous, grid)))
            previous = t
    return out


# -- table -----------------------------------------------------------------------------------------------------------


class _Rows:
    """Turns the blocks of one run, op by op, into table rows with one column set (shared by ``acquire``'s
    checkpoints and ``to_table``)."""

    def __init__(self, program: StressProgram) -> None:
        self.program = program
        self.step = 0

    def _uniform(self, row: dict[str, object]) -> dict[str, object]:
        missing = [c for c in self.program.columns if c not in row and not c.endswith("_range")]
        if missing:
            raise ValueError(f"row {row.get('step')} lacks {missing}")
        return {c: row.get(c, "") for c in self.program.columns}

    def read(self, op: Op, blocks: Sequence[RawBlock], t_s: float | None = None, *,
             measured: bool = False) -> list[dict[str, object]]:
        """Rows of one read (``read_blocks``) with the context columns; ``t_s`` the cumulative hold time ``op.t_s``,
        or with ``measured`` the measured time of a recovery read (empty when none was stored)."""
        rows = read_blocks(self.program.read, blocks, first_step=self.step)
        t = t_s if measured else op.t_s
        out = [self._uniform({**row, "t_s": t, "cycle": op.cycle, "phase": "read"}) for row in rows]
        self.step += len(out)
        return out

    def hold(self, op: Op, block: RawBlock) -> list[dict[str, object]]:
        """The monitor row of one hold block: hold levels and the measured values at its end."""
        row: dict[str, object] = {"step": self.step, "t_s": op.t_s, "cycle": op.cycle, "phase": op.phase,
                                  **self.program.hold_columns.get(op.phase, {})}
        for column, value, status in self.program.monitor.values(block):
            name = f"{column.role}_{column.quantity}"
            row[name] = value
            row[f"{name}_status"] = status
        self.step += 1
        return [self._uniform(row)]


# -- the kind --------------------------------------------------------------------------------------------------------


class StressMeasureKind(MeasurementKind):
    """Composite stress -> reads -> recovery reads."""

    kind_id = "stress_measure"

    def compile(self, recipe: Recipe, params: dict[str, Quantity], binding: ChannelBinding,
                station: StationProfile) -> CompiledKindPlan:
        if any(role.function == WGFMU_FUNCTION for role in recipe.roles.values()):
            from b1500_test_agent.catalog.kinds import stress_wgfmu

            return stress_wgfmu.compile_plan(self.kind_id, recipe, params, binding, station)
        sweeps = self._check_roles(recipe)
        read_kind = choice(param_value(params, READ_KIND_PARAM, "staircase" if sweeps else "spot"), READ_KINDS,
                           READ_KIND_PARAM)
        levels = self._levels(recipe, params)
        base = self._read_plan(recipe, params, binding, station, read_kind, sweeps)
        channels = dict(base.envelope.channels)
        stress: list[BiasOutput] = []
        recovery: list[BiasOutput] = []
        hold_columns: dict[str, dict[str, float]] = {"stress": {}, "recovery": {}}
        measured = {(name, q) for name, role in recipe.roles.items() for q in role.measure}
        for name, (stress_v, recovery_v, icomp) in levels.items():
            bound = binding.roles.get(name)
            if bound is None or bound.channel is None:
                continue
            entry = channels.get(bound.channel)
            if entry is not None:
                peak = max(entry.max_abs_v, abs(stress_v), abs(recovery_v))
                channels[bound.channel] = entry.model_copy(update={"max_abs_v": peak})
            stress.append(BiasOutput(role=name, channel=bound.channel, level=stress_v, comp=icomp))
            recovery.append(BiasOutput(role=name, channel=bound.channel, level=recovery_v, comp=icomp))
            if (name, "V") not in measured:
                hold_columns["stress"][f"{name}_V"] = stress_v
                hold_columns["recovery"][f"{name}_V"] = recovery_v
        routes = route_steps(binding, station, kind_id=self.kind_id)
        envelope = CompiledEnvelope(channels=channels, routes=frozenset(s.route for s in routes))
        if not base.program:
            # A read role is not bound to a channel: the plan-phase rules block the plan (R-PIN-01).
            return CompiledKindPlan(envelope=envelope, estimate=Estimate(points=0, duration_s=0.0))
        spec, integration, read_points, read_s = read_spec(
            read_kind, base, "a stress read is a single sweep (mode single): the segment of a double sweep has no "
                             "meaning on the stress rows")
        stress_times, recovery_times = schedule(params)
        monitor = Monitor.of(spec.measure, integration)
        enable = [b.channel for name in recipe.roles if (b := binding.roles.get(name)) is not None
                  and b.channel is not None]
        sources = SourcePlan(
            stress={o.channel: DcStress(level_v=o.level, recovery_v=r.level) for o, r in zip(stress, recovery,
                                                                                              strict=True)},
            schedule=StressSchedule(stress_s=stress_times[-1], reads=len(stress_times),
                                    recovery_s=recovery_times[-1] if recovery_times else 0.0,
                                    recovery_reads=len(recovery_times)))
        program = StressProgram(
            integration=integration, enable=enable, routes=routes, read=spec, monitor=monitor, stress=stress,
            recovery=recovery, hold_columns={k: v for k, v in hold_columns.items() if v},
            segments=segments_of(stress_times, recovery_times), sources=sources,
            columns=self._columns(spec, hold_columns), read_estimate_s=round(read_s, 6))
        ops = program.timeline()
        holds = [op for op in ops if op.kind == "hold"]
        spans = [op.h_bias + monitor.period + HOLD_OVERHEAD_S for op in holds]
        duration = SETUP_OVERHEAD_S + program.reads * read_s + sum(spans)
        estimate = Estimate(points=program.reads * read_points + len(holds), duration_s=round(duration, 6),
                            max_segment_s=round(max([read_s, *spans]), 6), checkpoints=len(ops))
        routes_by_phase = {"setup": [s.route for s in routes]} if routes else {}
        return CompiledKindPlan(envelope=envelope, estimate=estimate, flex_preview=self.preview(program),
                                program=program.model_dump(mode="json"), routes_by_phase=routes_by_phase)

    def _check_roles(self, recipe: Recipe) -> list[str]:
        """The ``sweep_v`` role names after the role-function checks (``CompileError``)."""
        other = sorted(f"{name} ({role.function})" for name, role in recipe.roles.items()
                       if role.function not in STRESS_FUNCTIONS)
        if other:
            raise CompileError(f"{self.kind_id} cannot execute role(s) {', '.join(other)}; it supports "
                               f"{', '.join(sorted(STRESS_FUNCTIONS))}")
        sweeps = [name for name, role in recipe.roles.items() if role.function == "sweep_v"]
        if len(sweeps) > 1:
            raise CompileError(f"{self.kind_id} reads with at most one sweep_v role; recipe {recipe.id} has {sweeps}")
        if not any(role.measure for role in recipe.roles.values()):
            raise CompileError(f"recipe {recipe.id}: no role measures anything")
        return sweeps

    @staticmethod
    def _levels(recipe: Recipe, params: dict[str, Quantity]) -> dict[str, tuple[float, float, float]]:
        """``{role: (stress level, recovery level, icomp)}`` of every ``sweep_v``/``bias_v`` role."""
        levels: dict[str, tuple[float, float, float]] = {}
        for name, role in recipe.roles.items():
            if role.function not in LEVELED_FUNCTIONS:
                continue
            stress = setting_value(role, STRESS_SETTING, params)
            if stress is None:
                raise CompileError(f"{name}: a {role.function} role needs setting {STRESS_SETTING} (its level during "
                                   "the stress, V)")
            icomp = finite_number(setting_value(role, COMPLIANCE_SETTING, params), f"{name}.{COMPLIANCE_SETTING}")
            recovery = finite_number(setting_value(role, RECOVERY_SETTING, params, 0.0), f"{name}.{RECOVERY_SETTING}")
            levels[name] = (finite_number(stress, f"{name}.{STRESS_SETTING}"), recovery, icomp)
        return levels

    def _read_plan(self, recipe: Recipe, params: dict[str, Quantity], binding: ChannelBinding,
                   station: StationProfile, read_kind: str, sweeps: list[str]) -> CompiledKindPlan:
        """The read compiled by its own kind: ``smu_staircase`` as is, or ``smu_spot`` with the sweep role held at its
        read level ``v``."""
        if read_kind == "staircase":
            if not sweeps:
                raise CompileError(f"{READ_KIND_PARAM} staircase needs a sweep_v role (the read sweep)")
            return SmuStaircaseKind().compile(recipe, params, binding, station)
        roles: dict[str, RoleSpec] = {}
        for name, role in recipe.roles.items():
            if role.function == "sweep_v":
                if READ_LEVEL_SETTING not in role.settings:
                    raise CompileError(f"{READ_KIND_PARAM} spot reads the sweep role {name} at its setting "
                                       f"{READ_LEVEL_SETTING}, which it lacks")
                role = role.model_copy(update={"function": "bias_v"})
            if "values" in role.settings or "ranges" in role.settings:
                raise CompileError(f"{name}: level lists and range surveys belong to smu_spot, not to a stress read")
            roles[name] = role
        return SmuSpotKind().compile(recipe.model_copy(update={"roles": roles}), params, binding, station)

    @staticmethod
    def _columns(spec: ReadSpec, hold_columns: dict[str, dict[str, float]]) -> list[str]:
        """The run's columns: context, range labels (ranged spot reads), source columns, measured values + status."""
        ranges = [f"{r.role}_range" for r in spec.spot.ranges] if spec.spot is not None else []
        sources = list(hold_columns["stress"])
        measured: list[str] = []
        for m in spec.measure:
            measured += [f"{m.role}_{m.quantity}", f"{m.role}_{m.quantity}_status"]
        return ["step", "t_s", "cycle", "phase", *ranges, *sources, *measured]

    @staticmethod
    def preview(program: StressProgram) -> list[str]:
        """Every write ``acquire`` sends, in order (``ERRX?`` drains and the ``LOP?`` control are not listed)."""
        integration = program.integration
        adc = ADC_TYPE_CODES[integration.adc]
        measure = program.read.measure
        lines = route_lines(program.routes)
        lines.append(flex.tsc(False))
        lines += [flex.aad(m.channel, adc) for m in measure]
        lines.append(flex.ait(adc, ADC_MODE_CODES[integration.mode], integration.n))
        lines.append(flex.cn(program.enable))
        after_read = program.read.levels_after()
        lines += read_lines(program.read, None)
        for segment in program.segments:
            outputs = program.outputs(segment.phase)
            lines += [bias_command(o) for o in ordered(outputs, after_read)]
            lines += hold_lines(program.monitor, segment.seconds)
            lines += read_lines(program.read, {o.channel: o.level for o in outputs})
        return lines

    def acquire(self, tx: Transaction, plan: PlanRecord) -> RawAcquisition:
        apply_plan_settings(tx, plan)
        if is_wgfmu_plan(plan):
            from b1500_test_agent.catalog.kinds import stress_wgfmu

            return stress_wgfmu.acquire(self.kind_id, tx, plan)
        program = StressProgram.model_validate(plan.program)
        ops = program.timeline()
        total = len(ops)
        rows = _Rows(program)
        blocks: list[RawBlock] = []
        position = 0
        stop_reason = ""
        timer = ReadTimer(tx.driver.transport)
        stress_s = program.stress_s
        recovery_times: list[float] = []
        apply_routes(tx, program.routes)
        open_outputs(tx, program.integration, program.read.measure, program.enable)

        def do_read(op: Op, previous: dict[int, float] | None) -> list[RawBlock]:
            taken, since = timer.read(lambda: read(tx, program.read, previous))
            recovery = program.recovery_read(op)
            t_s = None
            if recovery and since is not None:
                t_s = round(stress_s + since, 6)
                recovery_times.append(t_s)
            blocks.extend(taken)
            tx.checkpoint(op.index + 1, total, "read", rows=lambda: rows.read(op, taken, t_s, measured=recovery))
            return taken

        reference = do_read(ops[0], None)
        after_read = program.read.levels_after()
        flagged = flagged_statuses(reference)
        if flagged:
            stop_reason = f"the reference read reported status {','.join(flagged)}"
        for segment in [] if stop_reason else program.segments:
            position = next(i for i, op in enumerate(ops) if op.cycle == segment.cycle and op.kind == "hold")
            tx.mark(f"cycle {segment.cycle}: {segment.phase} {segment.seconds:g} s")

            def on_block(index: int, _h_bias: float, block: RawBlock, first: int = position) -> None:
                op = ops[first + index]
                tx.checkpoint(op.index + 1, total, op.phase, rows=lambda: rows.hold(op, block))

            outputs = program.outputs(segment.phase)
            held: HoldResult = hold_bias(tx, outputs, segment.seconds, program.monitor, on_block=on_block,
                                         label=f"{segment.phase} cycle {segment.cycle}", previous=after_read)
            blocks.extend(held.blocks)
            if held.stopped:
                stop_reason = held.reason
                break
            if segment.phase == "stress":
                timer.start(timer.now())  # the stress ends when its hold returns: recovery times count from here
            taken = do_read(ops[position + len(held.blocks)], {o.channel: o.level for o in outputs})
            flagged = flagged_statuses(taken)
            if flagged:
                stop_reason = f"read {segment.cycle} reported status {','.join(flagged)}"
                break
        if stop_reason:
            tx.mark("stopped: " + stop_reason)
        tx.mark("data read")
        result = self._result(program, ops, len(blocks), stop_reason)
        if any(program.recovery_read(op) for op in ops):
            result[RECOVERY_TIMES_KEY] = join_times(recovery_times)
        return RawAcquisition(blocks=blocks, kind_result=result)

    @staticmethod
    def _result(program: StressProgram, ops: list[Op], read_blocks_done: int, stop_reason: str) -> dict[str, Any]:
        done = _replay(program, ops, read_blocks_done)
        holds = [op for op in ops if op.kind == "hold"]
        stress_end = max((op.t_s for op in holds if op.phase == "stress"), default=0.0)
        recovery_end = max((op.t_s for op in holds if op.phase == "recovery"), default=stress_end)
        finished = [op for op in done if op.kind == "hold"]
        stress_done = max((op.t_s for op in finished if op.phase == "stress"), default=0.0)
        recovery_done = max((op.t_s for op in finished if op.phase == "recovery"), default=stress_done)
        return {"read_kind": program.read.kind, "reads_planned": program.reads,
                "reads_done": sum(1 for op in done if op.kind == "read"), "holds_planned": len(holds),
                "holds_done": len(finished), "stress_s_planned": stress_end, "stress_s_done": stress_done,
                "recovery_s_planned": round(recovery_end - stress_end, 9),
                "recovery_s_done": round(max(0.0, recovery_done - stress_end), 9),
                "stopped_early": len(done) < len(ops), "stop_reason": stop_reason}

    def to_table(self, raw: RawAcquisition, plan: PlanRecord) -> pd.DataFrame:
        if is_wgfmu_plan(plan):
            from b1500_test_agent.catalog.kinds import stress_wgfmu

            return stress_wgfmu.to_table(raw, plan)
        program = StressProgram.model_validate(plan.program)
        ops = program.timeline()
        rows = _Rows(program)
        table: list[dict[str, object]] = []
        cursor = 0
        done = _replay(program, ops, len(raw.blocks))
        measured = MeasuredTimes(raw.kind_result.get(RECOVERY_TIMES_KEY), RECOVERY_TIMES_KEY)
        for op in done:
            width = program.read.blocks if op.kind == "read" else 1
            chunk = raw.blocks[cursor:cursor + width]
            cursor += width
            if op.kind == "hold":
                table += rows.hold(op, chunk[0])
                continue
            if program.recovery_read(op):
                table += rows.read(op, chunk, measured.take(f"recovery read {op.cycle}"), measured=True)
            else:
                table += rows.read(op, chunk)
        if not table:
            raise ValueError(f"{self.kind_id}: no data block")
        return pd.DataFrame(table)


def _replay(program: StressProgram, ops: list[Op], blocks: int) -> list[Op]:
    """The ops completed by ``blocks`` data blocks, in order.

    Raises:
        ValueError: If ``blocks`` does not end at an op boundary or exceeds the plan.
    """
    left = blocks
    done: list[Op] = []
    for op in ops:
        width = program.read.blocks if op.kind == "read" else 1
        if left <= 0:
            break
        if left < width:
            raise ValueError(f"{left} block(s) left for {op.kind} {op.index} ({width} expected)")
        done.append(op)
        left -= width
    if left:
        raise ValueError(f"{blocks} blocks exceed the {len(ops)} reads and hold blocks of the plan")
    return done
