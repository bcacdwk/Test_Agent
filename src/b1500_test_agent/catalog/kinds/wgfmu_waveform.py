"""``wgfmu_waveform``: one WGFMU ``WaveformProgram`` per run, optionally with an SMU bias held around it (recipes
``wgfmu.*``, ``fecap.pund``, ``fefet.fast_program_read``).

Roles: ``wgfmu`` (through its RSU; measures ``[I]``, ``[V]`` or nothing; settings ``range``, ``force_range`` and
``mode`` ``fastiv``/``pg``, the 50 Ohm voltage-only pulse output whose ranges R-WG-02 checks) and the SMU bias roles
``bias_v``/``ground``. The enum parameter ``builder`` (``waveforms.BUILDERS``) picks the builder; ``_build`` reads its
inputs from role settings and parameters by name (``table``: the ``file`` parameters through ``ParamFiles``). Compile:
the program and its pulse trains (``SourcePlan``: R-WG-02, R-PULSE-01..03), per channel the envelope (no compliance)
and ``WaveformLimits``, the RSU routes (phases ``waveform``, ``rest``) and the FLEX preview of the SMU bias.

Acquire: ``program.json`` before anything is sourced; inside ``tx.wgfmu_phase``: the SMU bias (``wc.smu_bias_on``,
WG Ex. 10 order: ``CN``, ``ERRX?`` gate, ``LOP?`` positive control on hardware, guarded levels, ``ERRX?`` gate),
``wg.load`` (every pattern guard-checked), then ``wg.run`` (status polls at most 1 s apart with abort checks, a
checkpoint every ``CHECKPOINT_S``, raw values archived) or, for ``dc_spot``, per step the guarded DC levels,
``settle`` and the readings; a last checkpoint ``readback`` carries the rows (up to ``PARTIAL_ROWS_MAX``).

Table: one row per stored value or DC reading: ``step``, ``t_s`` (averaging window centre, WG p126 (4-56)), ``cycle``,
``phase``, ``segment``, ``event``, ``<role>_range``, ``<role>_V``/``_I`` + ``_status`` (``V`` at full scale: no
compliance, an over-range reading saturates, WG p16 (1-4); else ``N``) and the SMU bias levels.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal

import numpy as np
import pandas as pd
from pydantic import Field

from b1500_test_agent.catalog import waveforms as wf
from b1500_test_agent.catalog.files import ParamFiles
from b1500_test_agent.catalog.kinds import _wgfmu_common as wc
from b1500_test_agent.catalog.kinds._smu_common import BiasOutput, apply_plan_settings
from b1500_test_agent.catalog.kinds.base import MeasurementKind
from b1500_test_agent.catalog.schema import (
    CompiledKindPlan,
    CompileError,
    RawAcquisition,
    finite_number,
    integer,
    param_value,
    setting_value,
)
from b1500_test_agent.driver.modules import WGFMU_SPEC
from b1500_test_agent.driver.wgfmu import WgfmuDriver, WgfmuTrace, warning_facts
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.common import StrictModel
from b1500_test_agent.models.plan import (
    ChannelBinding,
    ChannelEnvelope,
    CompiledEnvelope,
    Estimate,
    PlanRecord,
    WaveformLimits,
)
from b1500_test_agent.models.recipe import PARAM_REF, Recipe, RoleSpec
from b1500_test_agent.models.sources import (
    SOURCE_PLAN_KEY,
    SourcePlan,
    WaveformProgram,
    WgfmuCurrentRange,
    pulse_envelope,
)
from b1500_test_agent.models.station import StationProfile
from b1500_test_agent.transport.wgfmu.api import CURRENT_RANGE_A, VOLTAGE_RANGE_V

if TYPE_CHECKING:
    from b1500_test_agent.session.transaction import Transaction

KIND_ID: Final = "wgfmu_waveform"
BUILDER_PARAM: Final = "builder"

RANGE_SETTING: Final = "range"
DEFAULT_RANGE: Final[WgfmuCurrentRange] = "1ma"
FORCE_RANGE_SETTING: Final = "force_range"
MODE_SETTING: Final = "mode"
SEQUENCER_MODES: Final = ("fastiv", "pg")
"""Values of a WGFMU role's setting ``mode`` (the DC builders run in DC mode)."""

DC_READ_S: Final = 1e-3
"""Estimated time of one DC reading (TODO(verify)[L8.A3]: the record's ``wgfmu_dc_read_s``)."""

PARTIAL_ROWS_MAX: Final = 200_000
"""Largest table also handed to the last checkpoint as rows (``partial.csv`` of a cancelled asynchronous run)."""


class WaveformKindProgram(StrictModel):
    """The kind's part of ``PlanRecord.program`` (next to ``sources``): builder, WGFMU roles, SMU bias outputs and
    how the table is laid out."""

    builder: str
    roles: list[wf.WgRole] = Field(min_length=1)
    """WGFMU roles in recipe order."""
    biases: list[BiasOutput] = Field(default_factory=list)
    """SMU outputs (bias and grounded SMUs) held around the WGFMU phase."""
    cycle_by: wf.CycleBy = "none"
    segments: dict[str, Literal["fwd", "rev"]] = Field(default_factory=dict)
    phases: dict[str, str] = Field(default_factory=dict)
    """Table ``phase`` of each measure event (``program_read``)."""
    samples: int = Field(default=1, ge=1)
    """``dc_spot``: readings per DC step."""
    settle_s: float = Field(default=0.0, ge=0)
    """``dc_spot``: wait after each DC step."""
    chunks: int = Field(default=1, ge=1)
    """Checkpoints while the sequencer runs (one per ``CHECKPOINT_S``)."""
    rows: int = Field(ge=0)
    """Table rows planned."""

    @property
    def measuring(self) -> list[wf.WgRole]:
        return [r for r in self.roles if r.measure is not None]

    def checkpoints(self, waveform: WaveformProgram) -> int:
        """Checkpoints of the run: one per DC step, else one per ``CHECKPOINT_S`` plus the readback."""
        return waveform.dc_steps if waveform.dc else self.chunks + 1


@dataclass
class WaveformAcquisition(RawAcquisition):
    """``RawAcquisition`` plus the WGFMU readings: the traces of the measuring channels (sequencer builders) or the
    DC rows (``dc_spot``)."""

    traces: dict[int, WgfmuTrace] = field(default_factory=dict)
    dc_rows: list[dict[str, object]] = field(default_factory=list)


def stored(plan: PlanRecord) -> tuple[WaveformKindProgram, WaveformProgram, SourcePlan]:
    """The kind program, the waveform program and the source plan of ``plan``."""
    return wc.stored_waveform(plan, WaveformKindProgram, KIND_ID)


# -- compile helpers -------------------------------------------------------------------------------------------------


def _param(params: Mapping[str, Quantity], name: str, default: Any = None) -> float:
    value = param_value(params, name, default)
    if value is None:
        raise CompileError(f"the recipe gives no parameter {name}")
    return finite_number(value, name)


def wg_role(name: str, spec: RoleSpec, params: Mapping[str, Quantity], channel: int) -> wf.WgRole:
    if len(spec.measure) > 1:
        raise CompileError(f"role {name}: a WGFMU channel measures one quantity (I or V), not {spec.measure}")
    measure = spec.measure[0] if spec.measure else None
    rng = setting_value(spec, RANGE_SETTING, params, DEFAULT_RANGE)
    if rng not in CURRENT_RANGE_A:
        raise CompileError(f"role {name}: {RANGE_SETTING} must be one of {sorted(CURRENT_RANGE_A)}, got {rng!r}")
    force = setting_value(spec, FORCE_RANGE_SETTING, params)
    if force is not None and force not in WGFMU_SPEC.force_ranges:
        raise CompileError(f"role {name}: {FORCE_RANGE_SETTING} must be one of {sorted(WGFMU_SPEC.force_ranges)}, "
                           f"got {force!r}")
    mode = setting_value(spec, MODE_SETTING, params)
    if mode is not None and mode not in SEQUENCER_MODES:
        raise CompileError(f"role {name}: {MODE_SETTING} must be one of {list(SEQUENCER_MODES)}, got {mode!r}")
    return wf.WgRole(role=name, channel=channel, measure=measure, current_range=rng, force_range=force, mode=mode)


def _one(roles: Mapping[str, tuple[wf.WgRole, RoleSpec]], key: str, builder: str) -> str:
    """The one WGFMU role that has setting ``key`` (the pulsed/ramped role of a builder)."""
    found = [name for name, (_, spec) in roles.items() if key in spec.settings]
    if len(found) != 1:
        raise CompileError(f"{builder}: exactly one WGFMU role gives setting {key!r}, found {found or 'none'}")
    return found[0]


def _biases(roles: Mapping[str, tuple[wf.WgRole, RoleSpec]], params: Mapping[str, Quantity],
            skip: str) -> list[tuple[wf.WgRole, float]]:
    return [(role, finite_number(setting_value(spec, "v", params, 0.0), f"{name}.v"))
            for name, (role, spec) in roles.items() if name != skip]


def _levels(start: float, stop: float, points: int) -> list[float]:
    if points < 1:
        raise CompileError(f"points must be >= 1, got {points}")
    if points == 1:
        return [start]
    return [round(start + (stop - start) * i / (points - 1), 12) for i in range(points)]


def _file_name(name: str, spec: RoleSpec) -> str:
    raw = spec.settings.get("wave")
    match = PARAM_REF.match(raw) if isinstance(raw, str) else None
    if match is None:
        raise CompileError(f"table: role {name} needs setting wave: $<file parameter>")
    return match.group(1)


def _build(builder: object, recipe: Recipe, params: Mapping[str, Quantity],
           roles: Mapping[str, tuple[wf.WgRole, RoleSpec]], files: ParamFiles | None) -> wf.BuiltWaveform:
    """The builder's program from the recipe's role settings and parameters, read by name."""
    if builder == "pulsed_iv":
        name = _one(roles, "start", builder)
        role, spec = roles[name]
        points = integer(setting_value(spec, "points", params), f"{name}.points")
        levels = _levels(finite_number(setting_value(spec, "start", params), f"{name}.start"),
                         finite_number(setting_value(spec, "stop", params), f"{name}.stop"), points)
        return wf.pulsed_iv(role, _biases(roles, params, name),
                            base=finite_number(setting_value(spec, "base", params, 0.0), f"{name}.base"),
                            levels=levels,
                            width=_param(params, "width"), period=_param(params, "period"),
                            edge=_param(params, "edge"), settle=_param(params, "settle", 0.0))
    if builder == "pulse_train":
        name = _one(roles, "peak", builder)
        role, spec = roles[name]
        return wf.pulse_train(role, _biases(roles, params, name),
                              base=finite_number(setting_value(spec, "base", params, 0.0), f"{name}.base"),
                              peak=finite_number(setting_value(spec, "peak", params), f"{name}.peak"),
                              width=_param(params, "width"), period=_param(params, "period"),
                              edge=_param(params, "edge"), settle=_param(params, "settle", 0.0),
                              count=integer(param_value(params, "count"), "count"),
                              samples=integer(param_value(params, "samples", 1), "samples"))
    if builder == "fast_iv_ramp":
        name = _one(roles, "stop", builder)
        role, spec = roles[name]
        double = param_value(params, "double", True)
        if not isinstance(double, bool):
            raise CompileError(f"double must be a bool, got {double!r}")
        return wf.fast_iv_ramp(role, _biases(roles, params, name),
                               start=finite_number(setting_value(spec, "start", params), f"{name}.start"),
                               stop=finite_number(setting_value(spec, "stop", params), f"{name}.stop"),
                               ramp=_param(params, "ramp"), interval=_param(params, "interval"),
                               edge=_param(params, "edge"), settle=_param(params, "settle", 0.0), double=double,
                               cycles=integer(param_value(params, "cycles", 1), "cycles"))
    if builder == "dc_spot":
        listed: list[tuple[wf.WgRole, list[float]]] = []
        for name, (role, spec) in roles.items():
            values = setting_value(spec, "values", params)
            if values is None:
                listed.append((role, [finite_number(setting_value(spec, "v", params, 0.0), f"{name}.v")]))
            elif isinstance(values, list) and values:
                listed.append((role, [finite_number(v, f"{name}.values[{i}]") for i, v in enumerate(values)]))
            else:
                raise CompileError(f"role {name}: values must be a non-empty list of volts, got {values!r}")
        if sum(len(levels) > 1 for _, levels in listed) > 1:
            raise CompileError("dc_spot: at most one role steps through a list of levels")
        return wf.dc_spot(listed)
    if builder == "dc_sample":
        interval = _param(params, "interval")
        return wf.dc_sample([(role, finite_number(setting_value(spec, "v", params, 0.0), f"{name}.v"))
                             for name, (role, spec) in roles.items()],
                            points=integer(param_value(params, "points"), "points"), interval=interval,
                            average=_param(params, "average", interval), edge=_param(params, "edge"),
                            settle=_param(params, "settle", 0.0))
    if builder == "table":
        if files is None:
            raise CompileError("table: the waveform files are read through the planner (file parameters)")
        waves = [(role, wf.parse_wave_csv(files.read(_file_name(name, spec)), name=_file_name(name, spec)))
                 for name, (role, spec) in roles.items()]
        events = wf.parse_events_csv(files.read("events"), name="events", channels=len(waves))
        return wf.table(waves, events)
    if builder == "fast_bti":
        from b1500_test_agent.catalog.kinds import stress_wgfmu

        return stress_wgfmu.build(roles, params)[0]
    if builder in ("pund", "program_read"):
        from b1500_test_agent.catalog.kinds import pulse_wgfmu

        return pulse_wgfmu.build_waveform(builder, roles, params)
    raise CompileError(f"{KIND_ID}: {BUILDER_PARAM} must be one of {list(wf.BUILDERS)}, got {builder!r}")


def _rows(built: wf.BuiltWaveform, measuring: Sequence[wf.WgRole], samples: int) -> int:
    program = built.program
    if program.dc:
        return program.dc_steps * samples
    counts = {program.points(r.channel) for r in measuring}
    if len(counts) != 1:
        raise CompileError(f"the measuring channels store different numbers of values {sorted(counts)}; their "
                           "rows cannot be aligned")
    return counts.pop()


# -- the kind --------------------------------------------------------------------------------------------------------


class WgfmuWaveformKind(MeasurementKind):
    """WGFMU waveform kind (module docstring)."""

    kind_id = KIND_ID
    reads_files = True
    """The planner hands ``compile`` the plan's ``file`` parameters (builder ``table``)."""

    def compile(self, recipe: Recipe, params: dict[str, Quantity], binding: ChannelBinding,
                station: StationProfile, files: ParamFiles | None = None) -> CompiledKindPlan:
        builder = param_value(params, BUILDER_PARAM)
        wc.check_functions(KIND_ID, recipe)
        if not any(s.function == wc.WGFMU_FUNCTION for s in recipe.roles.values()):
            raise CompileError(f"{KIND_ID}: recipe {recipe.id} has no wgfmu role")
        roles, routes, complete = wc.wgfmu_roles(recipe, params, binding, wg_role)
        if not complete:  # unbound or wiring unknown: R-PIN-01 blocks the plan
            return wc.unbound_plan(routes)
        biases, smu_envelopes = wc.smu_bias_roles(recipe, params, binding)
        built = _build(builder, recipe, params, roles, files)
        program = built.program
        samples = integer(param_value(params, "samples", 1), "samples") if program.dc else 1
        settle = _param(params, "settle", 0.0) if program.dc else 0.0
        if samples < 1 or settle < 0:
            raise CompileError("samples must be >= 1 and settle >= 0")
        measuring = [r for r, _ in roles.values() if r.measure is not None]
        rows = _rows(built, measuring, samples)
        channels: dict[int, ChannelEnvelope] = dict(smu_envelopes)
        limits: dict[int, WaveformLimits] = {}
        for role, _ in roles.values():
            ch = role.channel
            levels = program.levels(ch) or [0.0]
            trains = built.pulses.get(ch, [])
            pulse = (pulse_envelope(trains, source_ohm=None, short_circuit_a=WGFMU_SPEC.max_output_a)
                     if trains else None)
            channels[ch] = ChannelEnvelope(role=role.role, max_abs_v=max(abs(v) for v in levels), max_abs_i=None,
                                           function=wc.WGFMU_FUNCTION, pulse=pulse)
            limits[ch] = wc.limits(program, ch)
        chunks = max(1, math.ceil(program.total_time_s() / wc.CHECKPOINT_S))
        stored_program = WaveformKindProgram(builder=str(builder), roles=[r for r, _ in roles.values()],
                                             biases=biases, cycle_by=built.cycle_by, segments=built.segments,
                                             phases=built.phases, samples=samples, settle_s=settle, chunks=chunks,
                                             rows=rows)
        data: dict[str, Any] = stored_program.model_dump(mode="json")
        data[SOURCE_PLAN_KEY] = SourcePlan(pulses=built.pulses, waveform=program).model_dump(mode="json")
        ordered, phases = wc.route_phases(routes, station)
        return CompiledKindPlan(
            envelope=CompiledEnvelope(channels=channels, routes=frozenset(ordered), waveform=limits),
            estimate=self._estimate(stored_program, program), flex_preview=wc.bias_preview(biases),
            program=data, routes_by_phase=phases)

    @staticmethod
    def _estimate(program: WaveformKindProgram, waveform: WaveformProgram) -> Estimate:
        checkpoints = program.checkpoints(waveform)
        if waveform.dc:
            step = program.settle_s + program.samples * len(program.measuring) * DC_READ_S
            return Estimate(points=program.rows, duration_s=round(wc.SETUP_OVERHEAD_S + waveform.dc_steps * step, 6),
                            max_segment_s=round(step + wc.SETUP_OVERHEAD_S, 6), checkpoints=checkpoints)
        total = waveform.total_time_s()
        readback = sum(waveform.points(r.channel) for r in program.measuring) * wc.READBACK_S_PER_VALUE
        polls = min(total, 1.0)
        segment = max(min(total, wc.CHECKPOINT_S), readback) + wc.SETUP_OVERHEAD_S
        return Estimate(points=program.rows, duration_s=round(wc.SETUP_OVERHEAD_S + total + polls + readback, 6),
                        max_segment_s=round(segment, 6), checkpoints=checkpoints)

    def acquire(self, tx: Transaction, plan: PlanRecord) -> RawAcquisition:
        program, waveform, _ = stored(plan)
        apply_plan_settings(tx, plan)
        channels = sorted(r.channel for r in program.roles)
        run = wc.write_program(tx, plan, KIND_ID, "waveform", waveform, channels)
        total_checkpoints = program.checkpoints(waveform)
        traces: dict[int, WgfmuTrace] = {}
        dc_rows: list[dict[str, object]] = []
        facts: dict[str, Any] = {"builder": program.builder, "channels": ",".join(str(c) for c in channels)}
        with tx.wgfmu_phase(flex_io=bool(program.biases)) as wg:
            if program.biases:  # after the phase's WGFMU_initialize (WG Ex. 10's order)
                wc.smu_bias_on(tx, program.biases)
            wg.load(waveform)
            if waveform.dc:
                dc_rows = self._run_dc(tx, wg, program, waveform)
                facts.update(dc_steps=waveform.dc_steps, readings=len(dc_rows), **warning_facts(wg.warnings()))
            else:
                done = 0

                def on_poll(elapsed: float, total: float) -> None:
                    nonlocal done
                    reached = min(int(elapsed // wc.CHECKPOINT_S), program.chunks)
                    while done < reached:
                        done += 1
                        tx.checkpoint(done, total_checkpoints, "waveform")

                block = wg.run(check_abort=tx.check_abort, on_poll=on_poll)
                traces = block.traces
                raw_files = wc.archive_traces(run, traces, {})
                facts.update(status=block.status, output_s=round(block.total_s, 9), polls=block.polls,
                             values=sum(len(t) for t in traces.values()), raw_files=raw_files,
                             **warning_facts(block.warnings))
        acquisition = WaveformAcquisition(traces=traces, dc_rows=dc_rows, kind_result=facts,
                                          message=f"{program.builder}: {program.rows} rows from WGFMU channels "
                                                  f"{', '.join(str(c) for c in channels)}")
        if not waveform.dc:
            rows: Callable[[], pd.DataFrame] | None = None
            if program.rows <= PARTIAL_ROWS_MAX:
                rows = (lambda: waveform_table(program, waveform, traces))
            tx.checkpoint(total_checkpoints, total_checkpoints, "readback", rows=rows)
        return acquisition

    @staticmethod
    def _run_dc(tx: Transaction, wg: WgfmuDriver, program: WaveformKindProgram,
                waveform: WaveformProgram) -> list[dict[str, object]]:
        """``dc_spot``: RSU connect, then per step the DC levels, ``settle``, ``samples`` readings (module
        docstring); returns the rows."""
        for role in program.roles:
            wg.connect(role.channel)
        rows: list[dict[str, object]] = []
        steps = waveform.dc_steps
        for step in range(steps):
            for role in program.roles:
                wg.force_dc(role.channel, waveform.dc[role.channel][step])
            if program.settle_s > 0:
                tx.wgfmu_link.host_wait(program.settle_s)
            first = len(rows)
            for _ in range(program.samples):
                row: dict[str, object] = {"step": len(rows)}
                for role in program.roles:
                    level = waveform.dc[role.channel][step]
                    if role.measure is None:
                        row[f"{role.role}_V"] = level
                        continue
                    value = wg.measure_dc(role.channel)
                    setup = waveform.channels[role.channel]
                    full = (CURRENT_RANGE_A[setup.current_range or DEFAULT_RANGE] if role.measure == "I"
                            else VOLTAGE_RANGE_V[setup.voltage_range or "10v"])
                    if role.measure == "I":
                        row[f"{role.role}_V"] = level
                    row[f"{role.role}_{role.measure}"] = value
                    row[f"{role.role}_{role.measure}_status"] = wc.status(value, full)
                row.update({f"{bias.role}_V": bias.level for bias in program.biases})
                rows.append(row)
                tx.check_abort()
            tx.checkpoint(step + 1, steps, "dc", rows=rows[first:])
        return rows

    def to_table(self, raw: RawAcquisition, plan: PlanRecord) -> pd.DataFrame | None:
        """The run table (module docstring).

        Raises:
            ValueError: If the readings do not match the program (missing values, misaligned channels).
        """
        program, waveform, _ = stored(plan)
        if waveform.dc:
            rows = raw.dc_rows if isinstance(raw, WaveformAcquisition) else []
            if len(rows) != program.rows:
                raise ValueError(f"{KIND_ID}: {len(rows)} DC readings, {program.rows} planned")
            return pd.DataFrame(rows)
        traces = raw.traces if isinstance(raw, WaveformAcquisition) else {}
        return waveform_table(program, waveform, traces)


def waveform_table(program: WaveformKindProgram, waveform: WaveformProgram,
                   traces: Mapping[int, WgfmuTrace]) -> pd.DataFrame:
    """The table of a sequencer run (module docstring).

    Raises:
        ValueError: If a measuring channel's trace is missing, has another length than its program stores, or its
            time stamps lie outside the program's averaging windows, or the channels' times differ.
    """
    measuring = program.measuring
    layout: wf.PointLayout | None = None
    times: np.ndarray | None = None
    for role in measuring:
        trace = traces.get(role.channel)
        if trace is None:
            raise ValueError(f"{KIND_ID}: no readback of channel {role.channel} ({role.role})")
        own = wf.point_layout(waveform, role.channel)
        if len(trace) != len(own):
            raise ValueError(f"{KIND_ID}: channel {role.channel} returned {len(trace)} values, the program stores "
                             f"{len(own)}")
        low = own.start_s - 1e-12
        high = own.start_s + own.average_s + wf.TICK_S + 1e-12
        if np.any((trace.time_s < low) | (trace.time_s > high)):
            raise ValueError(f"{KIND_ID}: channel {role.channel} time stamps lie outside the program's measurement "
                             "windows")
        if times is None:
            layout, times = own, np.asarray(trace.time_s, dtype=float)
        elif len(trace) != len(times) or not np.allclose(trace.time_s, times, rtol=0.0, atol=wf.TICK_S):
            raise ValueError(f"{KIND_ID}: the measuring channels were sampled at different times")
    assert layout is not None and times is not None
    n = len(times)
    columns: dict[str, Any] = {"step": np.arange(n, dtype=np.int64), "t_s": times}
    if program.cycle_by == "repeat":
        columns["cycle"] = layout.repeat.astype(np.int64)
    elif program.cycle_by == "point":
        columns["cycle"] = layout.point.astype(np.int64)
    if program.phases:
        phase = np.asarray([program.phases.get(str(e), str(e)) for e in layout.event], dtype=object)
        if program.cycle_by == "op":
            columns["cycle"] = np.where(phase == "read", 0, layout.repeat + 1).astype(np.int64)
        columns["phase"] = phase
    if program.segments:
        columns["segment"] = np.asarray([program.segments.get(str(e), "fwd") for e in layout.event], dtype=object)
    columns["event"] = layout.event
    values: dict[str, Any] = {}
    for role in program.roles:
        ch = role.channel
        setup = waveform.channels[ch]
        if role.measure is None:
            values[f"{role.role}_V"] = wf.program_levels(waveform, ch, times)
            continue
        trace = traces[ch]
        value = np.asarray(trace.value, dtype=float)
        if role.measure == "I":
            own = wf.point_layout(waveform, ch)
            assert own.range is not None
            full = np.asarray([CURRENT_RANGE_A[r] for r in own.range], dtype=float)
            columns[f"{role.role}_range"] = own.range
            values[f"{role.role}_V"] = wf.program_levels(waveform, ch, times)
        else:
            full = np.full(n, VOLTAGE_RANGE_V[setup.voltage_range or "10v"])
        letters = np.where(np.abs(value) >= full * wc.OVERRANGE_FRACTION, wc.SATURATED, wc.NORMAL)
        values[f"{role.role}_{role.measure}"] = value
        values[f"{role.role}_{role.measure}_status"] = letters.astype(object)
    for bias in program.biases:
        values[f"{bias.role}_V"] = np.full(n, bias.level)
    columns.update(values)
    return pd.DataFrame(columns)

