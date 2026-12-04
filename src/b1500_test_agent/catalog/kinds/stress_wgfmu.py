"""The WGFMU path of kind ``stress_measure`` (fast BTI): the WGFMU holds the stress and senses for microseconds between
holds, so the shift hardly recovers; SMU roles hold a DC bias (WG Ex. 10) and, when they measure, are read once between
two WGFMU executions (WG Ex. 11). Schedule, table and analyses are the kind's.

Roles: ``wgfmu`` (through its RSU; measures ``[I]`` or nothing) with ``stress`` (required), ``recovery`` (default 0),
``range`` and sense levels: exactly one swept role gives ``start``/``stop``/``points`` (the staircase reads) and ``v``
(its spot level), every other role ``v`` (default 0); SMU roles ``bias_v`` (``v``, ``icomp``; may measure ``[I]``) and
``ground``. Parameters: the schedule's, ``read_kind`` (``staircase``, or ``spot``: the stress and recovery reads sense
once at ``v``), the sense timing ``edge``, ``width``, ``settle``. The first execution holds only the reference read: a
saturated one stops the run before any stress.

Acquire: ``program.json``; inside ``tx.wgfmu_phase``: the whole program guard-checked, then per execution ``wg.load``
(before the first run, the SMU bias in WG Ex. 10 order: ``CN``, ``ERRX?`` gate, ``LOP?`` positive control on hardware,
guarded levels, the spot setup of the measuring SMUs, ``ERRX?`` gate), ``wg.run`` (status polls at most 1 s apart with
abort checks, checkpoints every ``CHECKPOINT_S``), the raw values archived, an ``ERRX?`` gate while SMUs are on, one SMU
read, a checkpoint with the rows. A saturated WGFMU value or an SMU reading with a ``STOP_STATUSES`` letter stops the
run; the phase exit's safe state ends the stress. Table: ``step``, ``t_s``, ``cycle``, ``phase``, per WGFMU role
``<role>_V`` (sense or hold level) and, when it measures, ``<role>_I`` + ``_status``, per SMU role ``<role>_V``; SMU
readings are ``kind_result`` facts (``<role>_I_first``/``_last``/``_max_abs``/``_reads``/``_status``).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal

import pandas as pd
from pydantic import Field, ValidationError

from b1500_test_agent.catalog import fast_bti as fb
from b1500_test_agent.catalog import waveforms as wf
from b1500_test_agent.catalog.blocks import STOP_STATUSES, spot_once
from b1500_test_agent.catalog.kinds import _wgfmu_common as wc
from b1500_test_agent.catalog.kinds._smu_common import READ_TIMEOUT_MARGIN_S, BiasOutput, MeasureColumn, drain_or_raise
from b1500_test_agent.catalog.kinds.stress_measure import (
    READ_KIND_PARAM,
    RECOVERY_SETTING,
    STRESS_SETTING,
    schedule,
    segments_of,
)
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
from b1500_test_agent.driver.errors import FlexParseError
from b1500_test_agent.driver.wgfmu import WgfmuTrace, warning_facts
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.common import StrictModel
from b1500_test_agent.models.measurement import Integration
from b1500_test_agent.models.plan import (
    ChannelBinding,
    ChannelEnvelope,
    CompiledEnvelope,
    Estimate,
    PlanRecord,
    WaveformLimits,
)
from b1500_test_agent.models.recipe import Recipe, RoleSpec
from b1500_test_agent.models.sources import (
    SOURCE_PLAN_KEY,
    WGFMU_SEQUENCE_GAP_S,
    DcStress,
    SourcePlan,
    StressSchedule,
    WaveformProgram,
)
from b1500_test_agent.models.station import StationProfile
from b1500_test_agent.transport.wgfmu.api import CURRENT_RANGE_A

if TYPE_CHECKING:
    from b1500_test_agent.session.transaction import Transaction

SWEEP_SETTINGS: Final = ("start", "stop", "points")
LEVEL_SETTING: Final = "v"
RANGE_SETTING: Final = "range"
DEFAULT_RANGE: Final = "1ma"

EDGE_PARAM, WIDTH_PARAM, SETTLE_PARAM = "edge", "width", "settle"
DEFAULT_TIMING: Final = {EDGE_PARAM: 1e-7, WIDTH_PARAM: 1e-6, SETTLE_PARAM: 5e-7}

SMU_READ_S: Final = 0.05
"""Estimated time of one SMU spot reading between two executions (TODO(verify)[L9.A9]: part of ``run_boundary``)."""

SMU_READ_INTEGRATION: Final = Integration(adc="high_speed", mode="auto", n=1)
"""The A/D converter of the SMU readings: the instrument's initial setting (high-speed ADC, auto, N 1; PG p180
(2-92) Table 2-13), which ``SMU_READ_S`` assumes; set explicitly, as another program may have left another."""



class WgfmuStressProgram(StrictModel):
    """The kind's part of ``PlanRecord.program`` for the WGFMU path (next to ``sources``)."""

    path: Literal["wgfmu"] = wc.PATH
    read_kind: fb.ReadKind
    channels: list[fb.BtiChannel] = Field(min_length=1)
    ops: list[fb.BtiOp] = Field(min_length=1)
    runs: list[tuple[int, int]] = Field(min_length=1)
    """Sequence-entry ranges ``[start, stop)`` of the WGFMU executions (entry ``i`` = operation ``i``; the last
    entry is the tail)."""
    biases: list[BiasOutput] = Field(default_factory=list)
    smu_measure: list[MeasureColumn] = Field(default_factory=list)
    columns: list[str] = Field(min_length=4)
    read_s: float = Field(gt=0)
    """Time one stress or recovery read keeps the channels off their phase level (s)."""
    reference_read_s: float = Field(gt=0)
    timing: fb.SenseTiming

    def steps(self, op: fb.BtiOp) -> int:
        """Sense steps of a read (the staircase for the reference read and staircase reads, else one)."""
        return len(self.channels[0].sweep) if op.phase == "reference" or self.read_kind == "staircase" else 1

    def levels(self, channel: fb.BtiChannel, op: fb.BtiOp) -> list[float]:
        """The programmed level of ``channel`` during each row of ``op`` (sense levels or the hold level)."""
        if op.kind == "hold":
            return [channel.stress if op.phase == "stress" else channel.recovery]
        if op.phase == "reference" or self.read_kind == "staircase":
            return list(channel.sweep)
        return [channel.spot]

    @property
    def measuring(self) -> list[fb.BtiChannel]:
        return [c for c in self.channels if c.role.measure is not None]


@dataclass
class WgfmuStressAcquisition(RawAcquisition):
    """``RawAcquisition`` plus the readings of each completed WGFMU execution: the traces of the measuring channels
    and the block of the SMU reading after it (``None`` when none was taken)."""

    traces: list[dict[int, WgfmuTrace]] = field(default_factory=list)
    smu: list[RawBlock | None] = field(default_factory=list)


def stored(plan: PlanRecord) -> tuple[WgfmuStressProgram, WaveformProgram]:
    """The kind program and the whole fast-BTI waveform program of ``plan``."""
    program, waveform, _ = wc.stored_waveform(plan, WgfmuStressProgram, "WGFMU stress")
    return program, waveform


# -- compile ---------------------------------------------------------------------------------------------------------


def _sweep(name: str, spec: RoleSpec, params: Mapping[str, Quantity]) -> list[float]:
    start = finite_number(setting_value(spec, "start", params), f"{name}.start")
    stop = finite_number(setting_value(spec, "stop", params), f"{name}.stop")
    points = integer(setting_value(spec, "points", params), f"{name}.points")
    if points < 2:
        raise CompileError(f"{name}.points must be >= 2 (the staircase of the reference read), got {points}")
    return [round(start + (stop - start) * i / (points - 1), 12) for i in range(points)]


def bti_channels(roles: Mapping[str, tuple[wf.WgRole, RoleSpec]], params: Mapping[str, Quantity],
                 read_kind: str) -> list[fb.BtiChannel]:
    """The ``BtiChannel`` of each WGFMU role (exactly one swept role).

    Raises:
        CompileError: Without exactly one swept role, without a stress level or with unusable settings.
    """
    swept = [name for name, (_, spec) in roles.items() if all(k in spec.settings for k in SWEEP_SETTINGS)]
    if len(swept) != 1:
        raise CompileError(f"fast_bti: exactly one WGFMU role gives the sense staircase (settings start, stop, "
                           f"points), found {swept or 'none'}")
    sweep = _sweep(swept[0], roles[swept[0]][1], params)
    out: list[fb.BtiChannel] = []
    for name, (role, spec) in roles.items():
        stress = setting_value(spec, STRESS_SETTING, params)
        if stress is None:
            raise CompileError(f"{name}: a WGFMU stress role needs setting {STRESS_SETTING} (its level during the "
                               "stress, V)")
        recovery = finite_number(setting_value(spec, RECOVERY_SETTING, params, 0.0), f"{name}.{RECOVERY_SETTING}")
        if name == swept[0]:
            spot = setting_value(spec, LEVEL_SETTING, params)
            if spot is None and read_kind == "spot":
                raise CompileError(f"read_kind spot senses the swept role {name} at its setting {LEVEL_SETTING}, "
                                   "which it lacks")
            levels, level = sweep, finite_number(sweep[0] if spot is None else spot, f"{name}.{LEVEL_SETTING}")
        else:
            level = finite_number(setting_value(spec, LEVEL_SETTING, params, 0.0), f"{name}.{LEVEL_SETTING}")
            levels = [level] * len(sweep)
        out.append(fb.BtiChannel(role=role, stress=finite_number(stress, f"{name}.{STRESS_SETTING}"), recovery=recovery,
                                 sweep=levels, spot=level))
    return out


def bti_ops(params: Mapping[str, Quantity]) -> list[fb.BtiOp]:
    """The run's operations from the ``stress_measure`` schedule on the 10 ns grid: the reference read, then per cycle
    the hold and the read that ends it."""
    stress, recovery = schedule(dict(params), grid=wf.TICK_S, min_read=fb.MIN_FIRST_READ_S)
    ops = [fb.BtiOp(kind="read", cycle=0, phase="reference")]
    t = 0.0
    for segment in segments_of(stress, recovery, grid=wf.TICK_S):
        t = round(t + segment.seconds, 12)
        ops.append(fb.BtiOp(kind="hold", cycle=segment.cycle, phase=segment.phase, seconds=segment.seconds, t_s=t))
        ops.append(fb.BtiOp(kind="read", cycle=segment.cycle, phase=segment.phase, t_s=t))
    return ops


def timing_of(params: Mapping[str, Quantity]) -> fb.SenseTiming:
    """The sense timing parameters ``edge``, ``width`` and ``settle``."""
    values = {k: finite_number(param_value(params, k, default), k) for k, default in DEFAULT_TIMING.items()}
    try:
        return fb.SenseTiming(**values)
    except ValidationError as exc:
        raise CompileError(f"sense timing: {exc.errors()[0]['msg']} ({values})") from None


def build(roles: Mapping[str, tuple[wf.WgRole, RoleSpec]], params: Mapping[str, Quantity]
          ) -> tuple[wf.BuiltWaveform, list[fb.BtiChannel], list[fb.BtiOp], fb.SenseTiming, fb.ReadKind]:
    """The ``fast_bti`` program of a recipe's WGFMU roles and parameters (also kind ``wgfmu_waveform``'s builder
    ``fast_bti``, which runs it in one execution)."""
    read_kind = choice(param_value(params, READ_KIND_PARAM, "staircase"), fb.READ_KINDS, READ_KIND_PARAM)
    channels = bti_channels(roles, params, read_kind)
    ops = bti_ops(params)
    timing = timing_of(params)
    return fb.fast_bti(channels, ops, timing=timing, read_kind=read_kind), channels, ops, timing, read_kind


def _wg_role(name: str, spec: RoleSpec, params: Mapping[str, Quantity], channel: int) -> wf.WgRole:
    if spec.measure not in ([], ["I"]):
        raise CompileError(f"role {name}: a WGFMU stress role measures [I] (the current at the sense levels and "
                           f"the stress monitor) or nothing, not {spec.measure}")
    rng = setting_value(spec, RANGE_SETTING, params, DEFAULT_RANGE)
    if rng not in CURRENT_RANGE_A:
        raise CompileError(f"role {name}: {RANGE_SETTING} must be one of {sorted(CURRENT_RANGE_A)}, got {rng!r}")
    return wf.WgRole(role=name, channel=channel, measure="I" if spec.measure else None, current_range=rng)


def _smu_roles(recipe: Recipe, params: Mapping[str, Quantity], binding: ChannelBinding
               ) -> tuple[list[BiasOutput], list[MeasureColumn], dict[int, ChannelEnvelope]]:
    """The SMU bias roles (``wc.smu_bias_roles``) and the ``bias_v`` roles that measure ``[I]``."""
    biases, envelopes = wc.smu_bias_roles(recipe, params, binding)
    measure: list[MeasureColumn] = []
    for bias in biases:
        spec = recipe.roles[bias.role]
        if spec.measure not in ([], ["I"]) or (spec.measure and spec.function != "bias_v"):
            raise CompileError(f"role {bias.role}: an SMU role of a WGFMU stress measures [I] (bias_v only) or "
                               "nothing")
        if spec.measure:
            measure.append(MeasureColumn(channel=bias.channel, role=bias.role, quantity="I"))
    return biases, measure, envelopes


def _columns(channels: Sequence[fb.BtiChannel], biases: Sequence[BiasOutput]) -> list[str]:
    sources = [f"{c.role.role}_V" for c in channels] + [f"{b.role}_V" for b in biases]
    measured: list[str] = []
    for c in channels:
        if c.role.measure is not None:
            measured += [f"{c.role.role}_I", f"{c.role.role}_I_status"]
    return ["step", "t_s", "cycle", "phase", *sources, *measured]


def run_ranges(program: WaveformProgram, ops: Sequence[fb.BtiOp]) -> list[tuple[int, int]]:
    """The WGFMU executions: the reference read alone, then ``fast_bti.batches`` of the rest."""
    if len(ops) == 1:
        return [(0, 2)]
    rest = fb.batches(program, ops)
    first, *others = rest
    return [(0, 1), (1, first[1]), *others] if first[1] > 1 else [(0, 1), *others]


def compile_plan(kind_id: str, recipe: Recipe, params: dict[str, Quantity], binding: ChannelBinding,
                 station: StationProfile) -> CompiledKindPlan:
    """The WGFMU stress plan: the ``fast_bti`` program of the whole run (R-WG-02 checks it, the guard admits every
    pattern), its WGFMU executions, the envelope, the source plan (``DcStress``, ``StressSchedule``) and the FLEX
    preview of the SMU roles."""
    wc.check_functions(kind_id, recipe)
    roles, routes, complete = wc.wgfmu_roles(recipe, params, binding, _wg_role)
    if not complete:  # unbound or wiring unknown: R-PIN-01 blocks the plan
        return wc.unbound_plan(routes)
    biases, measure, smu_envelopes = _smu_roles(recipe, params, binding)
    built, channels, ops, timing, read_kind = build(roles, params)
    program = built.program
    runs = run_ranges(program, ops)
    envelopes: dict[int, ChannelEnvelope] = dict(smu_envelopes)
    limits: dict[int, WaveformLimits] = {}
    for channel in channels:
        ch = channel.role.channel
        envelopes[ch] = ChannelEnvelope(role=channel.role.role, max_abs_v=max(abs(v) for v in program.levels(ch)),
                                        max_abs_i=None, function=wc.WGFMU_FUNCTION)
        limits[ch] = wc.limits(program, ch)
    stress_times = [op.t_s for op in ops if op.kind == "read" and op.phase == "stress"]
    recovery_times = [op.t_s for op in ops if op.kind == "read" and op.phase == "recovery"]
    t_stress = stress_times[-1]
    sources = SourcePlan(
        waveform=program,
        stress={c.role.channel: DcStress(level_v=c.stress, recovery_v=c.recovery) for c in channels},
        schedule=StressSchedule(stress_s=t_stress, reads=len(stress_times),
                                recovery_s=round(recovery_times[-1] - t_stress, 12) if recovery_times else 0.0,
                                recovery_reads=len(recovery_times)))
    read_steps = len(channels[0].sweep) if read_kind == "staircase" else 1
    stored_program = WgfmuStressProgram(
        read_kind=read_kind, channels=channels, ops=ops, runs=runs, biases=biases, smu_measure=measure,
        columns=_columns(channels, biases), read_s=fb.read_seconds(timing, read_steps),
        reference_read_s=fb.read_seconds(timing, len(channels[0].sweep)), timing=timing)
    data: dict[str, Any] = stored_program.model_dump(mode="json")
    data[SOURCE_PLAN_KEY] = sources.model_dump(mode="json")
    ordered, phases = wc.route_phases(routes, station)
    return CompiledKindPlan(
        envelope=CompiledEnvelope(channels=envelopes, routes=frozenset(ordered), waveform=limits),
        estimate=_estimate(stored_program, program), flex_preview=preview(stored_program), program=data,
        routes_by_phase=phases)


def _run_seconds(program: WaveformProgram, start: int, stop: int) -> float:
    return fb.slice_program(program, start, stop).total_time_s()


def _estimate(program: WgfmuStressProgram, waveform: WaveformProgram) -> Estimate:
    values = {c.role.channel: fb.entry_values(waveform, c.role.channel) for c in program.measuring}
    duration = wc.SETUP_OVERHEAD_S
    segment = 0.0
    for index, (start, stop) in enumerate(program.runs):
        seconds = _run_seconds(waveform, start, stop)
        readback = sum(sum(v[start:stop]) for v in values.values()) * wc.READBACK_S_PER_VALUE
        smu = SMU_READ_S if program.smu_measure and index < len(program.runs) - 1 else 0.0
        duration += seconds + wc.RUN_OVERHEAD_S + readback + smu
        segment = max(segment, min(seconds, wc.CHECKPOINT_S) + wc.RUN_OVERHEAD_S + readback + smu)
    return Estimate(points=_row_count(program), duration_s=round(duration, 6), max_segment_s=round(segment, 6),
                    checkpoints=len(program.ops))


def _row_count(program: WgfmuStressProgram) -> int:
    return sum(program.steps(op) if op.kind == "read" else 1 for op in program.ops)


def preview(program: WgfmuStressProgram) -> list[str]:
    """The FLEX writes of the SMU roles: ``CN``, the levels, the spot setup and one ``XE`` per reading between two
    WGFMU executions (the library calls are no FLEX)."""
    lines = wc.bias_preview(program.biases)
    if program.smu_measure:
        adc = ADC_TYPE_CODES[SMU_READ_INTEGRATION.adc]
        lines += [flex.fmt(1, 0), flex.tsc(False), *(flex.aad(m.channel, adc) for m in program.smu_measure),
                  flex.ait(adc, ADC_MODE_CODES[SMU_READ_INTEGRATION.mode], SMU_READ_INTEGRATION.n),
                  flex.mm(1, [m.channel for m in program.smu_measure]),
                  *(flex.cmm(m.channel, 1) for m in program.smu_measure)]
        lines += [flex.XE] * (len(program.runs) - 1)
    return lines


# -- table -----------------------------------------------------------------------------------------------------------


class _Rows:
    """Table rows of the WGFMU executions in order (shared by the checkpoints and ``to_table``)."""

    def __init__(self, program: WgfmuStressProgram, waveform: WaveformProgram) -> None:
        self.program = program
        self.waveform = waveform
        self.step = 0
        self.values = {c.role.channel: fb.entry_values(waveform, c.role.channel) for c in program.measuring}

    def _row(self, **fields: object) -> dict[str, object]:
        row = {c: fields.get(c, "") for c in self.program.columns}
        row["step"] = self.step
        self.step += 1
        return row

    def run(self, index: int, traces: Mapping[int, WgfmuTrace]) -> list[dict[str, object]]:
        """Rows of execution ``index`` (one per sense step of each read, one per hold).

        Raises:
            ValueError: If a measuring channel returned another number of values than the execution stores.
        """
        program = self.program
        start, stop = program.runs[index]
        cursor: dict[int, int] = {}
        for channel in program.measuring:
            ch = channel.role.channel
            trace = traces.get(ch)
            expected = sum(self.values[ch][start:stop])
            if trace is None or len(trace) != expected:
                got = "no readback" if trace is None else f"{len(trace)} values"
                raise ValueError(f"WGFMU stress execution {index + 1}: channel {ch} returned {got}, the program stores "
                                 f"{expected}")
            cursor[ch] = 0
        rows: list[dict[str, object]] = []
        biases = {f"{b.role}_V": b.level for b in program.biases}
        for op in program.ops[start:min(stop, len(program.ops))]:
            count = program.steps(op) if op.kind == "read" else 1
            for k in range(count):
                fields: dict[str, object] = {"t_s": op.t_s, "cycle": op.cycle,
                                             "phase": "read" if op.kind == "read" else op.phase, **biases}
                for channel in program.channels:
                    fields[f"{channel.role.role}_V"] = program.levels(channel, op)[k]
                    if channel.role.measure is None:
                        continue
                    ch = channel.role.channel
                    value = float(traces[ch].value[cursor[ch]])
                    cursor[ch] += 1
                    full = CURRENT_RANGE_A[channel.role.current_range]
                    fields[f"{channel.role.role}_I"] = value
                    fields[f"{channel.role.role}_I_status"] = wc.status(value, full)
                rows.append(self._row(**fields))
        return rows


def stop_reason(rows: Sequence[Mapping[str, object]], index: int) -> str:
    """Why the run stops after execution ``index`` (a saturated WGFMU value), or ``""``."""
    flagged, first = wc.flagged(rows, STOP_STATUSES)
    if first is None:
        return ""
    where = f"cycle {first['cycle']} ({first['phase']}, t_s {first['t_s']} s)"
    return (f"WGFMU execution {index + 1} reported status {flagged} first at {where}: a saturated range "
            "(V: a broken gate, a short or a range below the current)")


class SmuMonitor:
    """The SMU readings between executions: ``kind_result`` facts, never table rows."""

    def __init__(self, columns: Sequence[MeasureColumn]) -> None:
        self.columns = list(columns)
        self.values: dict[str, list[float]] = {f"{c.role}_I": [] for c in self.columns}
        self.letters: dict[str, list[str]] = {f"{c.role}_I": [] for c in self.columns}

    def add(self, block: RawBlock, index: int) -> str:
        """Record one reading; returns the stop reason (``""`` when the reading is fine).

        Raises:
            FlexParseError: If the block does not hold one element per measuring SMU (the run fails during its
                acquisition, the raw block is archived).
        """
        if len(block.points) != len(self.columns):
            raise FlexParseError(f"SMU reading: expected {len(self.columns)} elements, got {len(block.points)}",
                                 raw=block.raw)
        flagged = []
        for column, element in zip(self.columns, block.points, strict=True):
            name = f"{column.role}_I"
            letter = str(element.status.value)
            self.values[name].append(float(element.value))
            self.letters[name].append(letter)
            if letter in STOP_STATUSES:
                flagged.append(f"{name} {letter}")
        if not flagged:
            return ""
        return (f"the SMU reading after WGFMU execution {index + 1} reported {', '.join(flagged)} (compliance, "
                "overflow or oscillation of the bias SMU)")

    def facts(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name, values in self.values.items():
            out[f"{name}_reads"] = len(values)
            if values:
                letters = self.letters[name]
                out.update({f"{name}_first": values[0], f"{name}_last": values[-1],
                            f"{name}_max_abs": max(abs(v) for v in values),
                            f"{name}_status": next((x for x in letters if x != "N"), "N")})
        return out


def to_table(raw: RawAcquisition, plan: PlanRecord) -> pd.DataFrame:
    """The run table of a WGFMU stress run (module docstring).

    Raises:
        ValueError: If no execution completed or the readings do not match the program.
    """
    program, waveform = stored(plan)
    if not isinstance(raw, WgfmuStressAcquisition) or not raw.traces:
        raise ValueError("WGFMU stress: no completed WGFMU execution")
    builder = _Rows(program, waveform)
    rows: list[dict[str, object]] = []
    for index, traces in enumerate(raw.traces):
        rows += builder.run(index, traces)
    return pd.DataFrame(rows, columns=program.columns)


# -- acquire ---------------------------------------------------------------------------------------------------------


def _smu_read_setup(tx: Transaction, program: WgfmuStressProgram) -> None:
    """The spot setup of the measuring SMU roles (inside ``wc.smu_bias_on``, before its last ``ERRX?`` gate)."""
    driver = tx.driver
    measured = [m.channel for m in program.smu_measure]
    driver.set_format(1, 0)
    driver.set_time_stamp(False)
    driver.apply_integration(SMU_READ_INTEGRATION, measured)
    driver.spot_setup(measured, dict.fromkeys(measured, 1))


def _done_by(program: WgfmuStressProgram, waveform: WaveformProgram, start: int, stop: int, elapsed: float) -> int:
    """Operations complete ``elapsed`` seconds into execution ``[start, stop)``."""
    times = fb.entry_seconds(waveform, program.channels[0].role.channel)
    end = 0.0
    done = start
    for index in range(start, min(stop, len(program.ops))):
        end += times[index] + (WGFMU_SEQUENCE_GAP_S if index > start else 0.0)
        if end > elapsed + 1e-12:
            break
        done = index + 1
    return done


def acquire(kind_id: str, tx: Transaction, plan: PlanRecord) -> WgfmuStressAcquisition:
    """Execute the stored WGFMU stress program (module docstring); every level passes the guard."""
    program, waveform = stored(plan)
    ops = program.ops
    total = len(ops)
    channels = sorted(c.role.channel for c in program.channels)
    run = wc.write_program(tx, plan, kind_id, "stress", waveform, channels)
    rows = _Rows(program, waveform)
    monitor = SmuMonitor(program.smu_measure)
    result = WgfmuStressAcquisition()
    reason = ""
    warnings: list[str] = []
    offsets = dict.fromkeys(channels, 0)
    timeout = 2.0 * SMU_READ_S + READ_TIMEOUT_MARGIN_S
    with tx.wgfmu_phase(flex_io=bool(program.biases)) as wg:
        wg.check_program(waveform)  # the whole schedule before its first pattern reaches the library
        for index, (start, stop) in enumerate(program.runs):
            wg.load(fb.slice_program(waveform, start, stop))
            if index == 0 and program.biases:
                wc.smu_bias_on(tx, program.biases,
                               (lambda: _smu_read_setup(tx, program)) if program.smu_measure else None)
            tx.mark(f"WGFMU execution {index + 1} of {len(program.runs)}: operations {start + 1}..{min(stop, total)}")
            due = wc.every()

            def on_poll(elapsed: float, _total: float, start: int = start, stop: int = stop,
                        due: Callable[[float], bool] = due) -> None:
                if not due(elapsed):
                    return
                done = _done_by(program, waveform, start, stop, elapsed)
                running = ops[done] if done < total else ops[-1]
                tx.checkpoint(done, total, "read" if running.kind == "read" else running.phase)

            block = wg.run(check_abort=tx.check_abort, on_poll=on_poll)
            traces = dict(block.traces)
            warnings.extend(block.warnings)
            wc.archive_traces(run, traces, offsets)
            smu: RawBlock | None = None
            if program.biases:
                drain_or_raise(tx, f"the SMU bias after WGFMU execution {index + 1}")
            if program.smu_measure and stop < total:
                smu = spot_once(tx, program.smu_measure, timeout)
            result.traces.append(traces)
            result.smu.append(smu)
            taken = rows.run(index, traces)
            done = min(stop, total)
            tx.checkpoint(done, total, "read", rows=taken)
            reason = stop_reason(taken, index) or (monitor.add(smu, index) if smu is not None else "")
            if reason:
                tx.mark("stopped: " + reason)
                break
    tx.mark("data read")
    result.kind_result = {**_result(program, len(result.traces), reason), **monitor.facts(), **warning_facts(warnings)}
    return result


def _result(program: WgfmuStressProgram, runs_done: int, reason: str) -> dict[str, Any]:
    ops = program.ops
    done = ops[:min(program.runs[runs_done - 1][1], len(ops))] if runs_done else []
    holds = [op for op in ops if op.kind == "hold"]
    finished = [op for op in done if op.kind == "hold"]
    stress_end = max((op.t_s for op in holds if op.phase == "stress"), default=0.0)
    recovery_end = max((op.t_s for op in holds if op.phase == "recovery"), default=stress_end)
    stress_done = max((op.t_s for op in finished if op.phase == "stress"), default=0.0)
    recovery_done = max((op.t_s for op in finished if op.phase == "recovery"), default=stress_done)
    return {"path": wc.PATH, "read_kind": program.read_kind, "reads_planned": sum(op.kind == "read" for op in ops),
            "reads_done": sum(op.kind == "read" for op in done), "holds_planned": len(holds),
            "holds_done": len(finished), "stress_s_planned": stress_end, "stress_s_done": stress_done,
            "recovery_s_planned": round(recovery_end - stress_end, 12),
            "recovery_s_done": round(max(0.0, recovery_done - stress_end), 12),
            "stopped_early": len(done) < len(ops), "stop_reason": reason, "runs_planned": len(program.runs),
            "runs_done": runs_done, "read_s": program.read_s, "reference_read_s": program.reference_read_s,
            "edge_s": program.timing.edge}

