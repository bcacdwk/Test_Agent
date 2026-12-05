"""``smu_stepped``: a host loop over one step role, one ``smu_staircase`` sweep per step value (output families such
as Id-Vd, transfer families at several drain or bulk biases, bipolar output families over base currents).

Roles: everything ``smu_staircase`` accepts plus exactly one SMU step role, ``step_v`` (``DV`` per step, ``icomp``) or
``step_i`` (``DI`` per step, ``vcomp``), with ``values`` (a ``float_list``) or ``start``/``stop``/``points`` (linear).
Step values are rounded to 1 nV / 1 fA and must be distinct (each curve is named by its value); the step role may
measure the other quantity only.

Compile: the staircase with the step role as a bias at the first value (its other settings, such as ``irange`` or
``asu_1pa``, kept: its limited auto range is set once before the first step, refused above its compliance range as on
any role), the step channel's envelope widened to every value, ``max_segment_s`` = one sweep + ``STEP_OVERHEAD_S``
(one checkpoint per step).

Acquire (one transaction): ``configure_staircase``, then per step ``DV``/``DI``, ``ERRX?`` gate, ``XE`` and one read,
``tx.checkpoint`` with the curve's rows. Each sweep runs ``WM 2,1``; the loop also stops after a sweep that reported
one of ``STOP_STATUSES`` (``kind_result``: ``steps_planned``, ``steps_done``, ``stopped_early``, ``stop_reason``).

Table: the staircase rows of every curve with ``step`` running over the run and the step source column (``gate_V``,
``base_I``) right after the primary sweep column, so ``groupby(step column, sort=False)`` yields the family in order.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pandas as pd
from pydantic import Field

from b1500_test_agent.catalog.kinds._smu_common import (
    COMP_SETTINGS,
    LEVEL_SETTINGS,
    SETUP_OVERHEAD_S,
    Source,
    apply_plan_settings,
    drain_or_raise,
    read_timeout_s,
)
from b1500_test_agent.catalog.kinds.base import MeasurementKind
from b1500_test_agent.catalog.kinds.smu_staircase import (
    SmuStaircaseKind,
    StaircaseProgram,
    configure_staircase,
    staircase_rows,
)
from b1500_test_agent.catalog.schema import (
    CompiledKindPlan,
    CompileError,
    RawAcquisition,
    finite_number,
    integer,
    setting_value,
)
from b1500_test_agent.driver import flex
from b1500_test_agent.driver.b1500 import RawBlock
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.common import StrictModel
from b1500_test_agent.models.measurement import Channel
from b1500_test_agent.models.plan import ChannelBinding, ChannelEnvelope, CompiledEnvelope, Estimate, PlanRecord
from b1500_test_agent.models.recipe import Recipe, RoleSpec
from b1500_test_agent.models.station import StationProfile

if TYPE_CHECKING:
    from b1500_test_agent.session.transaction import Transaction

STEP_OVERHEAD_S = 0.2
"""Allowance per step for the step ``DV``, the ``ERRX?`` drain and the data transfer in the duration estimate."""

MAX_STEP_VALUES = 1001
"""Most step values one plan may hold (R-RUN-01 limits the points and the duration on top of this)."""

STOP_STATUSES = frozenset("CTVX")
"""Status letters after which the loop stops: compliance (``C``, other channel ``T``), overflow or invalid data
(``V``), oscillation (``X``): the conditions that make ``WM 2`` abort a sweep."""

STEP_FUNCTIONS: dict[str, Source] = {"step_v": "V", "step_i": "I"}

STEP_LEVEL_SETTINGS = frozenset({"values", "start", "stop", "points"})
"""Settings that define the step levels; the bias role built from the step role replaces them with one level."""

STEP_DIGITS: dict[Source, int] = {"V": 9, "I": 15}
"""Step values are rounded to this many decimal places (1 nV, 1 fA)."""


class SteppedProgram(StrictModel):
    """The compiled program stored in ``PlanRecord.program`` (hashed) and executed by ``acquire``."""

    staircase: StaircaseProgram
    """The sweep run at every step; its biases and source columns exclude the step role."""
    step_role: str
    step_channel: Channel
    step_source: Source = "V"
    step_comp: float
    """Compliance of the step role: A for ``step_v`` (``DV``), V for ``step_i`` (``DI``)."""
    step_values: list[float] = Field(min_length=1, max_length=MAX_STEP_VALUES)
    sweep_estimate_s: float = Field(ge=0)
    """Estimated duration of one sweep with the setup allowance: the base of the per-read timeout."""

    @property
    def points(self) -> int:
        return len(self.step_values) * self.staircase.steps

    @property
    def step_column(self) -> str:
        return f"{self.step_role}_{self.step_source}"

    def step_command(self, value: float) -> str:
        """The FLEX text that sets the step role to ``value`` (preview)."""
        build = flex.dv if self.step_source == "V" else flex.di
        return build(self.step_channel, 0, value, self.step_comp)


def step_values(name: str, role: RoleSpec, params: dict[str, Quantity], source: Source = "V") -> list[float]:
    """The step levels of role ``name``: ``values`` or linear ``start``/``stop``/``points``, rounded, distinct."""
    listed = setting_value(role, "values", params)
    ranged = [key for key in ("start", "stop", "points") if key in role.settings]
    if listed is not None or "values" in role.settings:
        if ranged:
            raise CompileError(f"{name}: give either values or start/stop/points, not both")
        if not isinstance(listed, list) or not listed:
            raise CompileError(f"{name}.values must be a non-empty list of levels, got {listed!r}")
        raw = [finite_number(v, f"{name}.values[{i}]") for i, v in enumerate(listed)]
    else:
        start = finite_number(setting_value(role, "start", params), f"{name}.start")
        stop = finite_number(setting_value(role, "stop", params), f"{name}.stop")
        points = integer(setting_value(role, "points", params), f"{name}.points", 1)
        if points > MAX_STEP_VALUES:
            raise CompileError(f"{name}.points {points} exceeds {MAX_STEP_VALUES}")
        raw = [start] if points == 1 else [start + (stop - start) * i / (points - 1) for i in range(points)]
    if len(raw) > MAX_STEP_VALUES:
        raise CompileError(f"{name}: {len(raw)} step values exceed {MAX_STEP_VALUES}")
    values = [round(v, STEP_DIGITS[source]) + 0.0 for v in raw]  # + 0.0 turns -0.0 into 0.0
    if len(set(values)) != len(values):
        raise CompileError(f"{name}: step values must be distinct (each curve is identified by its step value), "
                           f"got {values}")
    return values


class SmuSteppedKind(MeasurementKind):
    """Host loop over a ``step_v``/``step_i`` role with one staircase sweep per step."""

    kind_id = "smu_stepped"

    def compile(self, recipe: Recipe, params: dict[str, Quantity], binding: ChannelBinding,
                station: StationProfile) -> CompiledKindPlan:
        steps = [name for name, role in recipe.roles.items() if role.function in STEP_FUNCTIONS]
        if len(steps) != 1:
            raise CompileError(f"{self.kind_id} needs exactly one step_v or step_i role; recipe {recipe.id} has "
                               f"{steps}")
        step_name = steps[0]
        step_role = recipe.roles[step_name]
        source = STEP_FUNCTIONS[step_role.function]
        if source in step_role.measure:
            raise CompileError(f"step role {step_name} must not measure {source}: its programmed level is the "
                               f"{step_name}_{source} column")
        values = step_values(step_name, step_role, params, source)
        comp_name = COMP_SETTINGS[source]
        comp = finite_number(setting_value(step_role, comp_name, params), f"{step_name}.{comp_name}")
        # The step levels become the bias level; every other setting (irange, asu_1pa, ...) stays, so its limited
        # auto range and the compliance check of ``limited_range`` apply to the step role as to any other role.
        kept = {key: value for key, value in step_role.settings.items() if key not in STEP_LEVEL_SETTINGS}
        as_bias = step_role.model_copy(update={
            "function": "bias_v" if source == "V" else "bias_i",
            "settings": {**kept, LEVEL_SETTINGS[source]: values[0], comp_name: comp}})
        base_recipe = recipe.model_copy(update={"roles": {**recipe.roles, step_name: as_bias}})
        try:
            base = SmuStaircaseKind().compile(base_recipe, params, binding, station)
        except CompileError as exc:
            raise CompileError(f"{self.kind_id} (per-step sweep): {exc}") from None
        channels = dict(base.envelope.channels)
        bound = binding.roles.get(step_name)
        step_channel = bound.channel if bound is not None else None
        if step_channel is not None:
            peak = max(abs(v) for v in values)
            if source == "V":
                channels[step_channel] = ChannelEnvelope(role=step_name, max_abs_v=peak, max_abs_i=abs(comp),
                                                         function="step_v", v_start=values[0], v_stop=values[-1])
            else:
                channels[step_channel] = ChannelEnvelope(role=step_name, max_abs_v=abs(comp), max_abs_i=peak,
                                                         function="step_i", i_start=values[0], i_stop=values[-1])
        envelope = CompiledEnvelope(channels=channels)
        if not base.program or step_channel is None:  # the sweep or the step role is unbound: R-PIN-01 blocks it
            return CompiledKindPlan(envelope=envelope, estimate=Estimate(points=0, duration_s=0.0))
        sweep = StaircaseProgram.model_validate(base.program)
        sweep_estimate = base.estimate.duration_s
        step_column = f"{step_name}_{source}"
        staircase = sweep.model_copy(update={
            "biases": [b for b in sweep.biases if b.role != step_name],
            "source_columns": {c: v for c, v in sweep.source_columns.items() if c != step_column},
        })
        program = SteppedProgram(staircase=staircase, step_role=step_name, step_channel=step_channel,
                                 step_source=source, step_comp=comp, step_values=values,
                                 sweep_estimate_s=sweep_estimate)
        duration = SETUP_OVERHEAD_S + len(values) * (sweep_estimate - SETUP_OVERHEAD_S + STEP_OVERHEAD_S)
        estimate = Estimate(points=program.points, duration_s=round(duration, 6),
                            max_segment_s=round(sweep_estimate + STEP_OVERHEAD_S, 6), checkpoints=len(values))
        return CompiledKindPlan(envelope=envelope, estimate=estimate, flex_preview=self.preview(program),
                                program=program.model_dump(mode="json"))

    @staticmethod
    def preview(program: SteppedProgram) -> list[str]:
        """The writes ``acquire`` sends: the staircase setup, then ``DV``/``DI`` + ``XE`` per step value."""
        lines = SmuStaircaseKind.preview(program.staircase)[:-1]  # everything but the final XE
        for value in program.step_values:
            lines.append(program.step_command(value))
            lines.append(flex.XE)
        return lines

    def acquire(self, tx: Transaction, plan: PlanRecord) -> RawAcquisition:
        program = SteppedProgram.model_validate(plan.program)
        sweep = program.staircase
        apply_plan_settings(tx, plan)
        configure_staircase(tx, sweep)
        timeout = read_timeout_s(program.sweep_estimate_s, sweep.unknown_readings)
        blocks: list[RawBlock] = []
        stop_reason = ""
        last = len(program.step_values) - 1
        total = len(program.step_values)
        unit = "V" if program.step_source == "V" else "A"
        for index, value in enumerate(program.step_values):
            if program.step_source == "V":
                tx.driver.force_v(program.step_channel, value, icomp=program.step_comp)
            else:
                tx.driver.force_i(program.step_channel, value, vcomp=program.step_comp)
            drain_or_raise(tx, f"setting {program.step_role} to step {index}")
            tx.mark(f"step {index}: {program.step_role} = {value:g} {unit}")
            block = tx.driver.execute_and_read(expected_points=sweep.steps * sweep.width, timeout_s=timeout)
            blocks.append(block)
            tx.checkpoint(index + 1, total, "sweep",
                          rows=lambda i=index, v=value, b=block: self.curve_rows(program, i, v, b))
            flagged = sorted({str(p.status.value) for p in block.points if str(p.status.value) in STOP_STATUSES})
            if flagged and index < last:
                stop_reason = (f"step {index} ({program.step_role} = {value:g} {unit}) reported status "
                               f"{','.join(flagged)}; the remaining {last - index} step(s) were not run")
                tx.mark("stopped: " + stop_reason)
                break
        tx.mark("data read")
        result: dict[str, Any] = {"steps_planned": len(program.step_values), "steps_done": len(blocks),
                                  "stopped_early": bool(stop_reason), "stop_reason": stop_reason}
        return RawAcquisition(blocks=blocks, kind_result=result)

    def to_table(self, raw: RawAcquisition, plan: PlanRecord) -> pd.DataFrame:
        program = SteppedProgram.model_validate(plan.program)
        if not raw.blocks or len(raw.blocks) > len(program.step_values):
            raise ValueError(f"{self.kind_id} expects 1..{len(program.step_values)} data blocks, got "
                             f"{len(raw.blocks)}")
        rows: list[dict[str, object]] = []
        for index, (block, value) in enumerate(zip(raw.blocks, program.step_values, strict=False)):
            rows += self.curve_rows(program, index, value, block)
        return pd.DataFrame(rows)

    @staticmethod
    def curve_rows(program: SteppedProgram, index: int, value: float, block: RawBlock) -> list[dict[str, object]]:
        """Rows of curve ``index`` at step level ``value`` (also the ``partial.csv`` rows)."""
        sweep = program.staircase
        sweep_source = f"{sweep.sweep_role}_{sweep.sweep.source}"
        rows: list[dict[str, object]] = []
        for row in staircase_rows(sweep, block, first_step=index * sweep.steps):
            ordered: dict[str, object] = {}
            for key, cell in row.items():
                ordered[key] = cell
                if key == sweep_source:
                    ordered[program.step_column] = value
            if program.step_column not in ordered:
                ordered[program.step_column] = value
            rows.append(ordered)
        return rows
