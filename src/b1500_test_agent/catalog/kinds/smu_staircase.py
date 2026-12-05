"""``smu_staircase``: one SMU staircase sweep (``WV``/``WI``, linear or log, single or double) with a synchronous source
(``WSV``/``WSI``, MM 2, same output mode as the primary, PG p97 (2-9)) or further ``WNX`` sweep sources (MM 16, PG p102
(2-14)), constant ``bias_v``/``bias_i`` roles and ``ground``/``measure_only`` SMUs at 0 V.

The first sweep role is the primary (``start``, ``stop``, ``points``, its compliance; ``mode``, ``scale``, ``hold``,
``delay``); followers give ``start``, ``stop`` and their compliance and may repeat the primary-only settings only with
the primary's values. A ground SMU's compliance is ``icomp`` or the sum of what the sources can drive. Each role
measures one quantity (``CMM`` 1/2, ``MM`` order: primary first); ``irange``/``asu_1pa`` set limited auto ranging
(``ranging.py``). The sweep always runs ``WM 2,1``: automatic abort on compliance, overflow or oscillation, then every
source back to its start value.

Acquire order: plan settings, ``FMT 1,1``, ``TSC 0``, ``AAD``/``AIT``, ``CN``, ``ERRX?`` gate, ``LOP?`` positive
control (hardware), ``DV``/``DI`` per bias/ground SMU, the sweep setup, ``RI``, ``ERRX?`` gate, ``XE`` and one read
(``2 x estimate + 10 s`` plus the ranging allowance). ``configure_staircase`` and ``staircase_rows`` serve
``smu_stepped`` and the composite reads too.

Table: ``step``, ``segment`` (double sweeps), the primary source column as returned (empty after an automatic abort),
the followers' programmed values, ``<role>_<I|V>`` + ``_status`` per measured role and the constant bias columns (a
role that measures what it forces gets no source column).
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Literal

import pandas as pd
from pydantic import Field

from b1500_test_agent.catalog.kinds._smu_common import (
    BIAS_FUNCTIONS,
    COMP_SETTINGS,
    LEVEL_SETTINGS,
    SETUP_OVERHEAD_S,
    SWEEP_FUNCTIONS,
    SYNC_FUNCTIONS,
    BiasOutput,
    MeasureColumn,
    Source,
    adc_preset,
    apply_plan_settings,
    bias_command,
    current_ranges,
    drain_or_raise,
    force_bias,
    measurement_time_s,
    norm_channel,
    read_timeout_s,
    require_same,
    single_block,
    source_drive,
    source_envelope,
    source_values,
    unknown_time_channels,
)
from b1500_test_agent.catalog.kinds.base import MeasurementKind
from b1500_test_agent.catalog.kinds.ranging import RangeSetting
from b1500_test_agent.catalog.schema import (
    CompiledKindPlan,
    CompileError,
    RawAcquisition,
    choice,
    finite_number,
    integer,
    setting_value,
)
from b1500_test_agent.driver import flex
from b1500_test_agent.driver.b1500 import ADC_MODE_CODES, ADC_TYPE_CODES, RawBlock, StaircaseSetup, SweepSource
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.common import StrictModel
from b1500_test_agent.models.measurement import Channel, Integration, SweepTiming
from b1500_test_agent.models.plan import ChannelBinding, ChannelEnvelope, CompiledEnvelope, Estimate, PlanRecord
from b1500_test_agent.models.recipe import Recipe, RoleSpec
from b1500_test_agent.models.station import StationProfile
from b1500_test_agent.rules.builtin import COMPLIANCE_SETTING

if TYPE_CHECKING:
    from b1500_test_agent.session.transaction import Transaction

STEP_FUNCTIONS = frozenset({"step_v", "step_i"})
"""Host-stepped role functions (kind ``smu_stepped``)."""

STAIRCASE_FUNCTIONS = frozenset({*SWEEP_FUNCTIONS, *SYNC_FUNCTIONS, *BIAS_FUNCTIONS, "ground", "measure_only"})

PRIMARY_ONLY_SETTINGS = ("points", "mode", "scale", "hold", "delay")
"""Sweep settings only the primary decides (``WNX`` sources follow it, PG p557 (4-239))."""

DATA_FORMAT = (1, 1)
"""``FMT 1,1``: ASCII with header, plus the sweep source value of each step (PG PDF 436-438)."""


class PrimarySweep(StrictModel):
    """The resolved settings of the primary sweep role (compile-time only)."""

    channel: Channel
    source: Source
    start: float
    stop: float
    points: int
    comp: float
    scale: Literal["linear", "log"]
    double: bool
    timing: SweepTiming


class StaircaseProgram(StrictModel):
    """The compiled program stored in ``PlanRecord.program`` (hashed) and executed by ``acquire``."""

    data_format: tuple[int, int] = DATA_FORMAT
    integration: Integration
    enable: list[Channel] = Field(min_length=1)
    biases: list[BiasOutput] = Field(default_factory=list)
    sweep_role: str
    sweep: StaircaseSetup
    follower_roles: list[str] = Field(default_factory=list)
    """Roles of the synchronous or ``WNX`` sources, in ``sweep.followers`` order."""
    measure: list[MeasureColumn] = Field(min_length=1)
    source_columns: dict[str, float] = Field(default_factory=dict)
    """Constant levels of bias roles written as source columns, unless the role measures that quantity."""
    ranges: list[RangeSetting] = Field(default_factory=list)
    """``RI`` limited auto ranging of the roles with ``irange``/``asu_1pa``; empty = auto ranging."""

    @property
    def width(self) -> int:
        """Elements per step: one per measured channel plus the sweep source value (``FMT x,1``)."""
        return len(self.measure) + (1 if self.data_format[1] == 1 else 0)

    @property
    def steps(self) -> int:
        """Sweep steps (``2 x points`` for a double sweep)."""
        return self.sweep.points * (2 if self.sweep.double else 1)

    @property
    def unknown_readings(self) -> int:
        """Readings of one sweep whose time the estimate cannot know: steps x the measured channels not on a fixed
        range (``read_timeout_s``)."""
        fixed = [r.channel for r in self.ranges if r.code < 0]
        return self.steps * unknown_time_channels(self.integration, [m.channel for m in self.measure], fixed)


def configure_staircase(tx: Transaction, program: StaircaseProgram) -> None:
    """Everything before ``XE`` through the guarded driver, in the module's acquire order."""
    driver = tx.driver
    driver.set_format(*program.data_format)
    driver.set_time_stamp(False)
    driver.apply_integration(program.integration, [m.channel for m in program.measure])
    driver.enable(program.enable)
    drain_or_raise(tx, "enabling the outputs")
    tx.mark("outputs enabled")
    tx.lop_positive_control(program.enable)
    for bias in program.biases:
        force_bias(tx, bias)
    driver.staircase(program.sweep)
    for ranged in program.ranges:
        driver.set_range(ranged.channel, "I", ranged.code)
    drain_or_raise(tx, "the sweep setup")
    tx.mark("configured")


def follower_values(program: StaircaseProgram) -> dict[str, list[float]]:
    """Programmed values per step of the synchronous/``WNX`` sources by source column, in the primary's steps."""
    sweep = program.sweep
    out: dict[str, list[float]] = {}
    for role, src in zip(program.follower_roles, sweep.followers, strict=True):
        out[f"{role}_{src.source}"] = source_values(src.start, src.stop, sweep.points, sweep.sweep, sweep.double)
    return out


def staircase_rows(program: StaircaseProgram, block: RawBlock, *, first_step: int = 0) -> list[dict[str, object]]:
    """Table rows of one sweep block (module docstring), ``step`` from ``first_step``; the dummy ``199.999E+99`` of
    an automatic abort is kept as read with status ``V`` and empties the primary source column. A measured slot also
    takes the dummy in other status, channel or data type letters (channel ``Z``, PG p54 (1-34);
    ``is_dummy_any_letters``): an empty cell with the status letter read.

    Raises:
        ValueError: If the block does not hold ``steps x width`` elements in the programmed order (an element with a
            real value must carry its slot's channel and data type).
    """
    if len(block.points) != program.steps * program.width:
        raise ValueError(f"expected {program.steps * program.width} elements ({program.steps} steps x "
                         f"{program.width}), got {len(block.points)}")
    measured = {f"{m.role}_{m.quantity}" for m in program.measure}
    primary = f"{program.sweep_role}_{program.sweep.source}"
    sweep_source = None if primary in measured else primary
    followers = {column: values for column, values in follower_values(program).items() if column not in measured}
    constants = {column: level for column, level in program.source_columns.items() if column not in measured}
    rows: list[dict[str, object]] = []
    for index, elements in enumerate(block.steps(program.width)):
        row: dict[str, object] = {"step": first_step + index}
        if program.sweep.double:
            row["segment"] = "fwd" if index < program.sweep.points else "rev"
        source = elements[-1] if program.data_format[1] == 1 else None
        if sweep_source is not None:
            if source is None or not source.fills_source_slot:
                raise ValueError(f"step {index}: the last element is not the sweep source value")
            row[sweep_source] = source.source_value
        for column, values in followers.items():
            row[column] = values[index]
        for column, element in zip(program.measure, elements, strict=False):
            identical = not element.is_source and element.channel_number is not None \
                and norm_channel(element.channel_number) == norm_channel(column.channel) \
                and element.data_type == column.quantity
            if not identical and not element.is_dummy_any_letters:
                raise ValueError(f"step {index}: element {element.raw!r} is not {column.quantity} of channel "
                                 f"{column.channel}")
            name = f"{column.role}_{column.quantity}"
            row[name] = element.value if identical else math.nan  # a dummy in other letters: an empty cell
            row[f"{name}_status"] = str(element.status.value)
        for column, level in constants.items():
            row[column] = level
        rows.append(row)
    return rows


class SmuStaircaseKind(MeasurementKind):
    """Staircase sweep (MM 2, or MM 16 with several sweep roles) with synchronous, bias and ground roles."""

    kind_id = "smu_staircase"

    def compile(self, recipe: Recipe, params: dict[str, Quantity], binding: ChannelBinding,
                station: StationProfile) -> CompiledKindPlan:
        sweeps, syncs = self._check_roles(recipe)
        integration = adc_preset(params)
        primary = sweeps[0]
        primary_source = SWEEP_FUNCTIONS[recipe.roles[primary].function]
        channels: dict[int, ChannelEnvelope] = {}
        biases: list[BiasOutput] = []
        grounds: list[tuple[str, int, RoleSpec]] = []
        sweep_setup: PrimarySweep | None = None
        followers: list[tuple[str, SweepSource]] = []
        sourcing = 0.0
        for name, role in recipe.roles.items():
            bound = binding.roles.get(name)
            if bound is None or bound.channel is None:
                continue  # unbound or GNDU: R-PIN-01 decides whether that is allowed
            channel = bound.channel
            function = role.function
            if name == primary:
                sweep_setup = self._primary(name, role, params, channel)
                levels = [sweep_setup.start, sweep_setup.stop]
                channels[channel] = source_envelope(name, function, sweep_setup.source, levels, sweep_setup.comp)
                sourcing += source_drive(sweep_setup.source, levels, sweep_setup.comp)
            elif function in SWEEP_FUNCTIONS or function in SYNC_FUNCTIONS:
                source = SWEEP_FUNCTIONS.get(function) or SYNC_FUNCTIONS[function]
                follower = self._follower(name, role, params, channel, source, recipe.roles[primary], primary)
                followers.append((name, follower))
                channels[channel] = source_envelope(name, function, source, [follower.start, follower.stop],
                                                     follower.comp)
                sourcing += source_drive(source, [follower.start, follower.stop], follower.comp)
            elif function in BIAS_FUNCTIONS:
                source = BIAS_FUNCTIONS[function]
                level = finite_number(setting_value(role, LEVEL_SETTINGS[source], params),
                                      f"{name}.{LEVEL_SETTINGS[source]}")
                comp = finite_number(setting_value(role, COMP_SETTINGS[source], params),
                                     f"{name}.{COMP_SETTINGS[source]}")
                biases.append(BiasOutput(role=name, channel=channel, source=source, level=level, comp=comp))
                channels[channel] = source_envelope(name, function, source, [level], comp)
                sourcing += source_drive(source, [level], comp)
            else:  # ground or measure_only on an SMU: 0 V
                grounds.append((name, channel, role))
        for name, channel, role in grounds:
            explicit = setting_value(role, COMPLIANCE_SETTING, params)
            icomp = finite_number(explicit, f"{name}.{COMPLIANCE_SETTING}") if explicit is not None else sourcing
            channels[channel] = ChannelEnvelope(role=name, max_abs_v=0.0, max_abs_i=abs(icomp),
                                                function=role.function, v_start=0.0, v_stop=0.0)
            if icomp != 0:
                biases.append(BiasOutput(role=name, channel=channel, level=0.0, comp=icomp))
        envelope = CompiledEnvelope(channels=channels)
        if sweep_setup is None:  # the primary sweep role is unbound: R-PIN-01 blocks the plan
            return CompiledKindPlan(envelope=envelope, estimate=Estimate(points=0, duration_s=0.0))
        measure = self._measure(recipe, binding, primary)
        enable = [b.channel for name in recipe.roles if (b := binding.roles.get(name)) is not None
                  and b.channel is not None]
        multi = len(sweeps) > 1
        try:
            setup = StaircaseSetup(
                channel=sweep_setup.channel, start=sweep_setup.start, stop=sweep_setup.stop,
                points=sweep_setup.points, source=primary_source, sweep=sweep_setup.scale,
                double=sweep_setup.double, timing=sweep_setup.timing,
                icomp=sweep_setup.comp if primary_source == "V" else None,
                vcomp=sweep_setup.comp if primary_source == "I" else None,
                sync=followers[0][1] if syncs and followers else None,
                multi_channel=multi, sources=tuple(f for _, f in followers) if multi else (),
                measure=tuple(m.channel for m in measure),
                operation={m.channel: (1 if m.quantity == "I" else 2) for m in measure},
                auto_abort=True, post="start",
            )
        except ValueError as exc:
            raise CompileError(f"invalid sweep: {exc}") from None
        measured = {f"{m.role}_{m.quantity}" for m in measure}
        compliance = {b.role: b.comp for b in biases if b.source == "V"}  # current compliance of V-forcing roles
        compliance.update({name: f.comp for name, f in followers if f.source == "V"})
        if sweep_setup.source == "V":
            compliance[primary] = sweep_setup.comp
        program = StaircaseProgram(
            integration=integration,
            enable=enable,
            biases=biases,
            sweep_role=primary,
            sweep=setup,
            follower_roles=[name for name, _ in followers],
            measure=measure,
            source_columns={b.column: b.level for b in biases
                            if recipe.roles[b.role].function in BIAS_FUNCTIONS and b.column not in measured},
            ranges=current_ranges(recipe, params, binding, station, measure, compliance),
        )
        estimate = Estimate(points=program.steps, duration_s=self._duration(program))
        return CompiledKindPlan(envelope=envelope, estimate=estimate, flex_preview=self.preview(program),
                                program=program.model_dump(mode="json"))

    def _check_roles(self, recipe: Recipe) -> tuple[list[str], list[str]]:
        """Sweep and synchronous role names (recipe order) after the role-function checks."""
        sweeps = [name for name, role in recipe.roles.items() if role.function in SWEEP_FUNCTIONS]
        syncs = [name for name, role in recipe.roles.items() if role.function in SYNC_FUNCTIONS]
        if not sweeps:
            raise CompileError(f"{self.kind_id} needs a sweep_v or sweep_i role; recipe {recipe.id} has none")
        stepped = [name for name, role in recipe.roles.items() if role.function in STEP_FUNCTIONS]
        if stepped:
            raise CompileError(f"step roles {stepped} need kind smu_stepped, not {self.kind_id}")
        other = sorted(f"{name} ({role.function})" for name, role in recipe.roles.items()
                       if role.function not in STAIRCASE_FUNCTIONS)
        if other:
            raise CompileError(f"{self.kind_id} cannot execute role(s) {', '.join(other)}; it supports "
                               f"{', '.join(sorted(STAIRCASE_FUNCTIONS))}")
        if len(syncs) > 1:
            raise CompileError(f"{self.kind_id}: at most one synchronous role (WSV/WSI); recipe {recipe.id} has "
                               f"{syncs}")
        if syncs and len(sweeps) > 1:
            raise CompileError(f"{self.kind_id}: a synchronous role ({syncs[0]}) belongs to a single-sweep "
                               "staircase; with several sweep roles every further one is a multi-channel sweep source")
        if syncs:
            primary_source = SWEEP_FUNCTIONS[recipe.roles[sweeps[0]].function]
            if SYNC_FUNCTIONS[recipe.roles[syncs[0]].function] != primary_source:
                raise CompileError(f"{self.kind_id}: {syncs[0]} must force what the primary {sweeps[0]} forces "
                                   f"({'sync_v' if primary_source == 'V' else 'sync_i'}; PG p97 (2-9))")
        return sweeps, syncs

    @staticmethod
    def _primary(name: str, role: RoleSpec, params: dict[str, Quantity], channel: int) -> PrimarySweep:
        source = SWEEP_FUNCTIONS[role.function]
        comp_name = COMP_SETTINGS[source]
        start = finite_number(setting_value(role, "start", params), f"{name}.start")
        stop = finite_number(setting_value(role, "stop", params), f"{name}.stop")
        points = integer(setting_value(role, "points", params), f"{name}.points", 1)
        comp = finite_number(setting_value(role, comp_name, params), f"{name}.{comp_name}")
        mode = choice(setting_value(role, "mode", params, "single"), ("single", "double"), f"{name}.mode")
        scale = choice(setting_value(role, "scale", params, "linear"), ("linear", "log"), f"{name}.scale")
        hold = finite_number(setting_value(role, "hold", params, 0.0), f"{name}.hold")
        delay = finite_number(setting_value(role, "delay", params, 0.0), f"{name}.delay")
        try:
            timing = SweepTiming(hold_s=hold, delay_s=delay)
        except ValueError as exc:
            raise CompileError(f"{name}: invalid sweep timing: {exc}") from None
        return PrimarySweep(channel=channel, source=source, start=start, stop=stop, points=points, comp=comp,
                            scale=scale, double=mode == "double", timing=timing)  # type: ignore[arg-type]

    @staticmethod
    def _follower(name: str, role: RoleSpec, params: dict[str, Quantity], channel: int, source: Source,
                  primary: RoleSpec, primary_name: str) -> SweepSource:
        """A synchronous or ``WNX`` source: ``start``, ``stop`` and its compliance."""
        wanted = {key: setting_value(primary, key, params) for key in PRIMARY_ONLY_SETTINGS}
        require_same([name], {name: role}, params, wanted,
                     f"a following sweep source uses the primary's {{key}} ({primary_name}); remove the setting")
        comp_name = COMP_SETTINGS[source]
        start = finite_number(setting_value(role, "start", params), f"{name}.start")
        stop = finite_number(setting_value(role, "stop", params), f"{name}.stop")
        comp = finite_number(setting_value(role, comp_name, params), f"{name}.{comp_name}")
        try:
            return SweepSource(channel=channel, source=source, start=start, stop=stop, comp=comp)
        except ValueError as exc:
            raise CompileError(f"{name}: {exc}") from None

    def _measure(self, recipe: Recipe, binding: ChannelBinding, sweep_role: str) -> list[MeasureColumn]:
        order = [sweep_role, *(name for name in recipe.roles if name != sweep_role)]
        measure: list[MeasureColumn] = []
        for name in order:
            role = recipe.roles[name]
            bound = binding.roles.get(name)
            if not role.measure or bound is None or bound.channel is None:
                continue
            if len(role.measure) > 1:
                raise CompileError(f"role {name} measures {role.measure}; {self.kind_id} measures one quantity per "
                                   "channel")
            measure.append(MeasureColumn(channel=bound.channel, role=name, quantity=role.measure[0]))
        if not measure:
            raise CompileError(f"recipe {recipe.id}: no bound role measures anything")
        return measure

    @staticmethod
    def _duration(program: StaircaseProgram) -> float:
        per_measurement = measurement_time_s(program.integration)
        timing = program.sweep.timing
        per_step = timing.delay_s + max(len(program.measure) * per_measurement, timing.step_delay_s)
        return round(SETUP_OVERHEAD_S + timing.hold_s + program.steps * per_step, 6)

    @staticmethod
    def preview(program: StaircaseProgram) -> list[str]:
        """The writes ``acquire`` sends, in order (``ERRX?`` drains are not listed)."""
        integration = program.integration
        adc = ADC_TYPE_CODES[integration.adc]
        lines = [flex.fmt(*program.data_format), flex.tsc(False)]
        lines += [flex.aad(m.channel, adc) for m in program.measure]
        lines.append(flex.ait(adc, ADC_MODE_CODES[integration.mode], integration.n))
        lines.append(flex.cn(program.enable))
        lines += [bias_command(b) for b in program.biases]
        lines += program.sweep.commands()
        lines += [flex.ri(r.channel, r.code) for r in program.ranges]
        lines.append(flex.XE)
        return lines

    def acquire(self, tx: Transaction, plan: PlanRecord) -> RawAcquisition:
        program = StaircaseProgram.model_validate(plan.program)
        apply_plan_settings(tx, plan)
        configure_staircase(tx, program)
        block = tx.driver.execute_and_read(expected_points=program.steps * program.width,
                                           timeout_s=read_timeout_s(plan.estimate.duration_s,
                                                                    program.unknown_readings))
        tx.mark("data read")
        return RawAcquisition(blocks=[block])

    def to_table(self, raw: RawAcquisition, plan: PlanRecord) -> pd.DataFrame:
        program = StaircaseProgram.model_validate(plan.program)
        return pd.DataFrame(staircase_rows(program, single_block(raw, self.kind_id)))
