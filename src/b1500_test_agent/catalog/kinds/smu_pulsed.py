"""``smu_pulsed``: SMU pulsed measurements: ``MM 3`` pulsed spot, ``MM 4`` pulsed sweep, ``MM 5`` staircase sweep with
pulsed bias, ``MM 27``/``MM 28`` multi-channel pulsed spot/sweep.

Roles and mode selection: ``pulsed_roles.py`` (``pulse_v`` roles; ``sweep_v``/``sweep_i``, ``sync_v``/``sync_i``,
``bias_v``/``bias_i``, ``ground`` and ``measure_only`` as in ``smu_staircase``). Each measuring role measures one
quantity (MM 3/4/5: exactly one, PG p93 (2-5)); ``irange``/``asu_1pa`` set limited auto ranging (in a pulsed measurement
auto ranging means the compliance range, PG Table 4-3 p337 (4-19)). Current pulses have no role function. Compile:
per-channel envelope (pulse roles: |V| up to the largest level, |I| = ``icomp`` and the ``PulseEnvelope`` of their
trains) and the ``SourcePlan`` (one ``PulseTrain`` per pulse channel, repeated per host value; R-PULSE-01 checks it
against the SMU pulse specs, R-PULSE-02/03 against the DUT and ``policy.pulse``).

Acquire: plan settings, ``FMT 1,<mode>``, ``TSC 0``, ``CN``, ``ERRX?`` gate, ``LOP?`` positive control (hardware), the
constant outputs, the pulsed setup (``AIT 2,3``, ``MM``, ``CMM``, ``PT``/``MCPT``/``MCPNT``, sources, ``WM``), limited
``RI``, ``ERRX?`` gate; then per trigger (host values: ``pulsed_update`` and an ``ERRX?`` gate first) ``XE``, one read
and a checkpoint. Sweeps run ``WM 2,1``; the loop stops after a trigger reporting compliance, overflow or oscillation.

Table: one row per step, ``step`` over the run, ``segment`` (double sweeps), the returned source column, the other
sweeping sources' programmed values, each pulsed bias role's level, constant bias columns and ``<role>_<I|V>`` +
``_status``; a role that measures what it forces gets no source column.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

import pandas as pd
from pydantic import Field

from b1500_test_agent.catalog.kinds import pulsed_roles as roles_
from b1500_test_agent.catalog.kinds._smu_common import (
    BIAS_FUNCTIONS,
    COMP_SETTINGS,
    LEVEL_SETTINGS,
    READ_TIMEOUT_MARGIN_S,
    SETUP_OVERHEAD_S,
    SWEEP_FUNCTIONS,
    SYNC_FUNCTIONS,
    BiasOutput,
    MeasureColumn,
    apply_plan_settings,
    bias_command,
    current_ranges,
    drain_or_raise,
    force_bias,
    norm_channel,
    source_drive,
    source_envelope,
    source_values,
)
from b1500_test_agent.catalog.kinds.base import MeasurementKind
from b1500_test_agent.catalog.kinds.pulsed_roles import PULSE_FUNCTION
from b1500_test_agent.catalog.kinds.ranging import RangeSetting
from b1500_test_agent.catalog.schema import CompiledKindPlan, CompileError, RawAcquisition, finite_number, setting_value
from b1500_test_agent.driver import flex
from b1500_test_agent.driver.b1500 import PulsedSetup, PulseSource, RawBlock, SweepSource
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.common import StrictModel
from b1500_test_agent.models.measurement import Channel
from b1500_test_agent.models.plan import ChannelBinding, ChannelEnvelope, CompiledEnvelope, Estimate, PlanRecord
from b1500_test_agent.models.recipe import Recipe
from b1500_test_agent.models.sources import SOURCE_PLAN_KEY, PulseTrain, SourcePlan, pulse_envelope
from b1500_test_agent.models.station import StationProfile

if TYPE_CHECKING:
    from b1500_test_agent.session.transaction import Transaction


TRIGGER_OVERHEAD_S = 0.2
"""Allowance per trigger for the source update, the ``ERRX?`` drain and the data transfer in the estimate."""

STOP_STATUSES = frozenset("CTVX")
"""Status letters after which the host loop stops (as ``smu_stepped``)."""


class PulsedProgram(StrictModel):
    """The compiled program stored in ``PlanRecord.program`` (hashed) and executed by ``acquire``."""

    data_format: tuple[int, int]
    enable: list[Channel] = Field(min_length=1)
    biases: list[BiasOutput] = Field(default_factory=list)
    setup: PulsedSetup
    pulse_roles: list[str]
    """Roles of ``setup.pulses`` (same order)."""
    stair_roles: list[str] = Field(default_factory=list)
    """Roles of ``setup.followers`` (MM 5 staircase, synchronous source, MM 28 ``WNX``; same order)."""
    measure: list[MeasureColumn] = Field(min_length=1)
    host_role: str | None = None
    host_values: list[float] = Field(default_factory=list)
    """A host list of pulse levels of one pulsed bias role (one trigger per value), else empty."""
    source_columns: dict[str, float] = Field(default_factory=dict)
    ranges: list[RangeSetting] = Field(default_factory=list)
    trigger_estimate_s: float = Field(ge=0)
    sources: SourcePlan

    @property
    def triggers(self) -> list[float | None]:
        """The host values (one trigger each), or one trigger."""
        return list(self.host_values) if self.host_values else [None]

    @property
    def width(self) -> int:
        """Elements per step: one per measured channel plus the returned source value."""
        return len(self.measure) + (1 if self.data_format[1] != 0 else 0)

    def setup_for(self, value: float | None) -> PulsedSetup:
        """The setup of the trigger with host value ``value`` (``None``: as compiled)."""
        if value is None or self.host_role is None:
            return self.setup
        index = self.pulse_roles.index(self.host_role)
        pulses = list(self.setup.pulses)
        pulses[index] = pulses[index].with_peak(value)
        return self.setup.model_copy(update={"pulses": tuple(pulses)})

    def dump(self) -> dict[str, Any]:
        """The JSON program (the source plan under ``SOURCE_PLAN_KEY``)."""
        data = self.model_dump(mode="json", exclude={"sources"})
        data[SOURCE_PLAN_KEY] = self.sources.model_dump(mode="json")
        return data

    @classmethod
    def load(cls, program: dict[str, Any]) -> PulsedProgram:
        data = dict(program)
        data["sources"] = data.pop(SOURCE_PLAN_KEY)
        return cls.model_validate(data)


class SmuPulsedKind(MeasurementKind):
    """SMU pulsed measurements MM 3/4/5/27/28."""

    kind_id = "smu_pulsed"

    def compile(self, recipe: Recipe, params: dict[str, Quantity], binding: ChannelBinding,
                station: StationProfile) -> CompiledKindPlan:
        pulse_names, sweep_names, sync_names = roles_.check_roles(self.kind_id, recipe)
        multi = roles_.is_multi(recipe, pulse_names)
        bound = {name: b.channel for name in recipe.roles if (b := binding.roles.get(name)) is not None
                 and b.channel is not None}
        pulses = {name: roles_.pulse_role(name, recipe.roles[name], params) for name in pulse_names if name in bound}
        hosts = [p.name for p in pulses.values() if p.values is not None]
        if len(hosts) > 1:
            raise CompileError(f"{self.kind_id}: at most one pulse role gives a host list (values), got {hosts}")
        sweeping_pulses = [n for n in pulse_names if n in pulses and pulses[n].sweeping]
        stairs = [n for n in sweep_names if n in bound]
        mode = self._mode(multi, sweeping_pulses, stairs, sync_names)
        primary_pulse = next((n for n in pulse_names if n in pulses), None)
        channels: dict[int, ChannelEnvelope] = {}
        if primary_pulse is None:  # no pulse role bound: R-PIN-01 blocks the plan
            return CompiledKindPlan(envelope=CompiledEnvelope(channels={}), estimate=Estimate(points=0, duration_s=0))
        timing = roles_.timing(primary_pulse, recipe.roles, list(pulses), params)
        sweeping = [n for n in recipe.roles if n in sweeping_pulses or n in stairs]
        step_info = roles_.steps(sweeping[0], recipe.roles, sweeping, params) if sweeping else roles_.Steps()
        if mode in (4, 5) and step_info.scale != "linear":
            raise CompileError(f"mode {mode} sweeps linearly only (PG error 226, p579 (5-7)); log sweeps need a "
                               "multi-channel pulsed sweep")
        followers: list[tuple[str, SweepSource]] = []
        for name in [*stairs, *(n for n in sync_names if n in bound)]:
            role = recipe.roles[name]
            source = SWEEP_FUNCTIONS.get(role.function) or SYNC_FUNCTIONS[role.function]
            comp_name = COMP_SETTINGS[source]
            start = finite_number(setting_value(role, "start", params), f"{name}.start")
            stop = finite_number(setting_value(role, "stop", params), f"{name}.stop")
            comp = finite_number(setting_value(role, comp_name, params), f"{name}.{comp_name}")
            try:
                followers.append((name, SweepSource(channel=bound[name], source=source, start=start, stop=stop,
                                                    comp=comp)))
            except ValueError as exc:
                raise CompileError(f"{name}: {exc}") from None
        if sync_names and (mode not in (4, 5)):
            raise CompileError(f"{self.kind_id}: a synchronous role belongs to mode 4 or mode 5, not mode {mode}")
        sourcing = 0.0
        pulse_sources: list[PulseSource] = []
        for name in pulse_names:
            if name not in pulses:
                continue
            role = pulses[name]
            peak = role.values[0] if role.values is not None else role.peak
            try:
                pulse_sources.append(PulseSource(channel=bound[name], base=role.base, peak=peak, start=role.start,
                                                 stop=role.stop, comp=role.icomp, width=timing.width))
            except ValueError as exc:
                raise CompileError(f"{name}: {exc}") from None
            sourcing += abs(role.icomp)
        for name, follower in followers:
            channels[follower.channel] = source_envelope(name, recipe.roles[name].function, follower.source,
                                                   [follower.start, follower.stop], follower.comp)
            sourcing += source_drive(follower.source, [follower.start, follower.stop], follower.comp)
        biases: list[BiasOutput] = []
        grounds: list[tuple[str, int]] = []
        for name, role in recipe.roles.items():
            if name not in bound or role.function in (PULSE_FUNCTION, *SWEEP_FUNCTIONS, *SYNC_FUNCTIONS):
                continue
            if role.function in BIAS_FUNCTIONS:
                source = BIAS_FUNCTIONS[role.function]
                level = finite_number(setting_value(role, LEVEL_SETTINGS[source], params),
                                      f"{name}.{LEVEL_SETTINGS[source]}")
                comp = finite_number(setting_value(role, COMP_SETTINGS[source], params),
                                     f"{name}.{COMP_SETTINGS[source]}")
                biases.append(BiasOutput(role=name, channel=bound[name], source=source, level=level, comp=comp))
                channels[bound[name]] = source_envelope(name, role.function, source, [level], comp)
                sourcing += source_drive(source, [level], comp)
            else:
                grounds.append((name, bound[name]))
        for name, channel in grounds:
            explicit = setting_value(recipe.roles[name], "icomp", params)
            icomp = finite_number(explicit, f"{name}.icomp") if explicit is not None else sourcing
            channels[channel] = ChannelEnvelope(role=name, max_abs_v=0.0, max_abs_i=abs(icomp),
                                                function=recipe.roles[name].function, v_start=0.0, v_stop=0.0)
            if icomp != 0:
                biases.append(BiasOutput(role=name, channel=channel, level=0.0, comp=icomp))
        measure = self._measure(recipe, bound, mode)
        stair = [f for n, f in followers if n in stairs]
        sync = [f for n, f in followers if n in sync_names]
        try:
            setup = PulsedSetup(
                mode=mode, measure=tuple(m.channel for m in measure),
                operation={m.channel: (1 if m.quantity == "I" else 2) for m in measure},
                hold=timing.hold, period=timing.period, meas_time=timing.meas_time, pulses=tuple(pulse_sources),
                staircase=stair[0] if mode == 5 else None, sync=sync[0] if sync else None,
                wnx=tuple(stair) if mode == 28 else (), points=step_info.points if mode in (4, 5, 28) else 1,
                sweep=step_info.scale if mode in (4, 5, 28) else "linear",
                double=step_info.double if mode in (4, 5, 28) else False,
                average=timing.average if mode in (27, 28) else 1, auto_abort=True, post="start")
        except ValueError as exc:
            raise CompileError(f"invalid pulsed measurement: {exc}") from None
        if timing.average != 1 and mode not in (27, 28):
            raise CompileError(f"{primary_pulse}.average: averaging over pulses (MCPT) belongs to mode 27/28")
        host = hosts[0] if hosts else None
        host_values = list(pulses[host].values or []) if host else []
        triggers = max(1, len(host_values))
        trains: dict[int, list[PulseTrain]] = {}
        for name, source in zip([n for n in pulse_names if n in pulses], pulse_sources, strict=True):
            levels = pulses[name].levels()
            tops = levels[1:]
            extreme = max(tops, key=abs)
            trains[source.channel] = [PulseTrain(base_v=source.base, peak_v=extreme, width_s=timing.width,
                                                 period_s=timing.period, count=setup.pulses_per_trigger,
                                                 repeat=triggers, levels=tuple(tops) if len(set(tops)) > 1 else ())]
            envelope = source_envelope(name, PULSE_FUNCTION, "V", levels, source.comp)
            channels[source.channel] = envelope.model_copy(
                update={"pulse": pulse_envelope(trains[source.channel], source_ohm=None)})
        envelope = CompiledEnvelope(channels=channels)
        enable = [bound[name] for name in recipe.roles if name in bound]
        measured = {f"{m.role}_{m.quantity}" for m in measure}
        compliance = {b.role: b.comp for b in biases if b.source == "V"}  # current compliance of V-forcing roles
        compliance.update({name: f.comp for name, f in followers if f.source == "V"})
        compliance.update({name: p.comp for name, p in zip([n for n in pulse_names if n in pulses], pulse_sources,
                                                           strict=True) if p.source == "V"})
        trigger_s = timing.hold + setup.steps * timing.average * timing.period + TRIGGER_OVERHEAD_S
        program = PulsedProgram(
            data_format=(1, setup.format_mode), enable=enable, biases=biases, setup=setup,
            pulse_roles=[n for n in pulse_names if n in pulses], stair_roles=[n for n, _ in followers],
            measure=measure, host_role=host, host_values=host_values,
            source_columns={b.column: b.level for b in biases
                            if recipe.roles[b.role].function in BIAS_FUNCTIONS and b.column not in measured},
            ranges=current_ranges(recipe, params, binding, station, measure, compliance),
            trigger_estimate_s=round(trigger_s, 6),
            sources=SourcePlan(pulses=trains))
        estimate = Estimate(points=triggers * setup.steps, duration_s=round(SETUP_OVERHEAD_S + triggers * trigger_s, 6),
                            max_segment_s=round(trigger_s, 6), checkpoints=triggers)
        return CompiledKindPlan(envelope=envelope, estimate=estimate, flex_preview=self.preview(program),
                                program=program.dump())

    @staticmethod
    def _mode(multi: bool, sweeping_pulses: list[str], stairs: list[str], syncs: list[str]) -> int:
        if multi:
            return 28 if sweeping_pulses or stairs else 27
        if len(stairs) > 1:
            raise CompileError("a single-channel pulsed measurement has at most one staircase role (MM 5); more "
                               "need a multi-channel pulsed sweep (two pulse or measuring roles)")
        if sweeping_pulses and stairs:
            raise CompileError("a pulsed sweep (MM 4) has no staircase role; a staircase with pulsed bias (MM 5) "
                               "needs a pulse role with a peak")
        if sweeping_pulses:
            return 4
        return 5 if stairs else 3

    def _measure(self, recipe: Recipe, bound: dict[str, int], mode: int) -> list[MeasureColumn]:
        measure: list[MeasureColumn] = []
        for name, role in recipe.roles.items():
            if not role.measure or name not in bound:
                continue
            if len(role.measure) > 1:
                raise CompileError(f"role {name} measures {role.measure}; {self.kind_id} measures one quantity per "
                                   "channel")
            measure.append(MeasureColumn(channel=bound[name], role=name, quantity=role.measure[0]))
        if not measure:
            raise CompileError(f"recipe {recipe.id}: no bound role measures anything")
        if mode in (3, 4, 5) and len(measure) != 1:
            raise CompileError(f"mode {mode} measures exactly one channel (PG p93 (2-5)); {len(measure)} roles measure")
        return measure

    @staticmethod
    def preview(program: PulsedProgram) -> list[str]:
        """The writes ``acquire`` sends, in order (``ERRX?`` drains and queries are not listed)."""
        lines = [flex.fmt(*program.data_format), flex.tsc(False), flex.cn(program.enable)]
        lines += [bias_command(b) for b in program.biases]
        lines += program.setup.commands()
        lines += [flex.ri(r.channel, r.code) for r in program.ranges]
        for index, value in enumerate(program.triggers):
            if index > 0:
                lines += program.setup_for(value).source_commands()
            lines.append(flex.XE)
        return lines

    def acquire(self, tx: Transaction, plan: PlanRecord) -> RawAcquisition:
        program = PulsedProgram.load(plan.program)
        apply_plan_settings(tx, plan)
        driver = tx.driver
        driver.set_format(*program.data_format)
        driver.set_time_stamp(False)
        driver.enable(program.enable)
        drain_or_raise(tx, "enabling the outputs")
        tx.mark("outputs enabled")
        tx.lop_positive_control(program.enable)
        for bias in program.biases:
            force_bias(tx, bias)
        driver.pulsed_setup(program.setup)
        for ranged in program.ranges:
            driver.set_range(ranged.channel, "I", ranged.code)
        drain_or_raise(tx, "the pulsed setup")
        tx.mark("configured")
        timeout = 2.0 * program.trigger_estimate_s + READ_TIMEOUT_MARGIN_S
        expected = program.setup.steps * program.width
        blocks: list[RawBlock] = []
        triggers = program.triggers
        stop_reason = ""
        for index, value in enumerate(triggers):
            if index > 0:
                driver.pulsed_update(program.setup_for(value))
                drain_or_raise(tx, f"setting pulse level {index}")
            if value is not None:
                tx.mark(f"trigger {index}: {program.host_role} pulse {value:g} V")
            block = driver.execute_and_read(expected_points=expected, timeout_s=timeout)
            blocks.append(block)
            tx.checkpoint(index + 1, len(triggers), "pulse",
                          rows=lambda i=index, v=value, b=block: trigger_rows(program, i, v, b))
            flagged = sorted({str(p.status.value) for p in block.points if str(p.status.value) in STOP_STATUSES})
            if flagged and index < len(triggers) - 1:
                stop_reason = (f"trigger {index} reported status {','.join(flagged)}; the remaining "
                               f"{len(triggers) - 1 - index} trigger(s) were not run")
                tx.mark("stopped: " + stop_reason)
                break
        tx.mark("data read")
        result: dict[str, Any] = {"triggers_planned": len(triggers), "triggers_done": len(blocks),
                                  "stopped_early": bool(stop_reason), "stop_reason": stop_reason,
                                  "measurement_mode": program.setup.mode}
        return RawAcquisition(blocks=blocks, kind_result=result)

    def to_table(self, raw: RawAcquisition, plan: PlanRecord) -> pd.DataFrame:
        program = PulsedProgram.load(plan.program)
        triggers = program.triggers
        if not raw.blocks or len(raw.blocks) > len(triggers):
            raise ValueError(f"{self.kind_id} expects 1..{len(triggers)} data blocks, got {len(raw.blocks)}")
        rows: list[dict[str, object]] = []
        for index, (block, value) in enumerate(zip(raw.blocks, triggers, strict=False)):
            rows += trigger_rows(program, index, value, block)
        return pd.DataFrame(rows)


def _step_values(program: PulsedProgram) -> dict[str, list[float]]:
    """Programmed per-step values of every sweeping source, by source column."""
    setup = program.setup
    out: dict[str, list[float]] = {}
    for role, pulse in zip(program.pulse_roles, setup.pulses, strict=True):
        if pulse.sweeping:
            assert pulse.start is not None and pulse.stop is not None
            out[f"{role}_{pulse.source}"] = source_values(pulse.start, pulse.stop, setup.points, setup.sweep,
                                                          setup.double)
    for role, follower in zip(program.stair_roles, setup.followers, strict=True):
        out[f"{role}_{follower.source}"] = source_values(follower.start, follower.stop, setup.points, setup.sweep,
                                                         setup.double)
    return out


def trigger_rows(program: PulsedProgram, index: int, value: float | None, block: RawBlock) -> list[dict[str, object]]:
    """Table rows of trigger ``index`` (host value ``value``), ``step`` continuing over the run (also the
    ``partial.csv`` rows). A measured slot also takes the dummy ``199.999E+99`` of an automatic abort in any status,
    channel or data type letters (channel ``Z``, PG p54 (1-34); ``is_dummy_any_letters``): an empty cell with the
    status letter read; in its own letters it is kept as read.

    Raises:
        ValueError: If the block does not hold ``steps x width`` elements in the programmed order (an element with a
            real value must carry its slot's channel and data type).
    """
    setup = program.setup_for(value)
    steps = setup.steps
    if len(block.points) != steps * program.width:
        raise ValueError(f"expected {steps * program.width} elements ({steps} steps x {program.width}), got "
                         f"{len(block.points)}")
    measured = {f"{m.role}_{m.quantity}" for m in program.measure}
    returned_channel = setup.returned_source
    roles_by_channel = {norm_channel(p.channel): (r, p.source) for r, p in zip(program.pulse_roles, setup.pulses,
                                                                         strict=True)}
    roles_by_channel |= {norm_channel(f.channel): (r, f.source) for r, f in zip(program.stair_roles, setup.followers,
                                                                         strict=True)}
    returned = None
    if returned_channel is not None and program.data_format[1] != 0:
        role, source = roles_by_channel[norm_channel(returned_channel)]
        returned = f"{role}_{source}"
    per_step = {c: v for c, v in _step_values(program).items() if c not in measured and c != returned}
    levels = {f"{r}_{p.source}": float(p.peak) for r, p in zip(program.pulse_roles, setup.pulses, strict=True)
              if not p.sweeping and p.peak is not None and f"{r}_{p.source}" not in measured}
    constants = {c: v for c, v in program.source_columns.items() if c not in measured}
    rows: list[dict[str, object]] = []
    for position, elements in enumerate(block.steps(program.width)):
        row: dict[str, object] = {"step": index * steps + position}
        if setup.double:
            row["segment"] = "fwd" if position < setup.points else "rev"
        if returned is not None:
            source = elements[-1]
            if not source.fills_source_slot:  # source data, or the dummy after an automatic abort
                raise ValueError(f"step {position}: the last element is not the source value")
            if returned not in measured:
                row[returned] = source.source_value
        for column, values in per_step.items():
            row[column] = values[position]
        row.update(levels)
        for column, element in zip(program.measure, elements, strict=False):
            identical = not element.is_source and element.channel_number is not None \
                and norm_channel(element.channel_number) == norm_channel(column.channel) \
                and element.data_type == column.quantity
            if not identical and not element.is_dummy_any_letters:
                raise ValueError(f"step {position}: element {element.raw!r} is not {column.quantity} of channel "
                                 f"{column.channel}")
            name = f"{column.role}_{column.quantity}"
            row[name] = element.value if identical else math.nan  # a dummy in other letters: an empty cell
            row[f"{name}_status"] = str(element.status.value)
        row.update(constants)
        rows.append(row)
    return rows
