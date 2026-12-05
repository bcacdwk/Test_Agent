"""``pulse_read``: composite program/read kind, route -> pulse source -> route back -> read per cycle, built from
``catalog/blocks.py`` and the sources of ``pulse_sources.py``; recipes choose the source (by the pulse role's function),
the operations, the read and the schedule by parameters only. ``wgfmu`` roles take the WGFMU path (``pulse_wgfmu.py``).

Roles: one pulse role, ``pgu`` (HV-SPGU) or ``pulse_v`` (SMU pulse; ``start``/``stop``/``points`` also make it the read
sweep, ``v`` its spot level); read roles ``sweep_v``, ``bias_v`` (``v``; ``pulse_bias`` while pulses run), ``ground``,
``measure_only``, at least one measuring. A read role on the pulse role's pad declares it (``RoleSpec.terminal``); the
switch target routes each role to its resource (``SEL1.OUT1`` -> ``pgu`` for pulses, ``smu`` for reads). Parameters:
``schedule`` (``pulse_schedules.py``), ``read_kind`` (``staircase`` or ``spot``, as ``smu_staircase``/``smu_spot``
compile it), ``settle``, ``integration``, ``samples``, ``period``, ``count``; route phases: one per operation
(``cycling`` for HV-SPGU bursts), ``read``, ``rest``.

Acquire: with an HV-SPGU ``SPST?`` must read 0; phase ``read``; ``TSC 0``, ``AAD``/``AIT``, ``CN``, ``ERRX?`` gate,
``LOP?`` positive control (hardware); then the steps (``build_steps``): an operation sets every SMU to its pulse level
(falling first), its route phase, the source's ``run``, phase ``read``, ``settle``; a read sets the read levels and runs
``blocks.read``; a retention hold runs ``blocks.hold_bias``; finally phase ``rest``. A ``STOP_STATUSES`` letter in a
read, pulse reading or hold block stops the run (the rest phase still runs). Table: per read point ``step``, ``t_s``
(retention: measured, below), ``cycle`` (0 = reference read), ``phase``, range labels, the read's source columns and
``<role>_<I|V>`` + ``_status``; pulse readings and hold samples go to ``kind_result``. With an HV-SPGU,
``early_ends`` counts the outputs whose ``SPST?`` read 0 more than two polls before their planned time
(``blocks.spgu_early_end``), which the message names as ``cycle <N> <phase>``.

Retention timing (``stress_measure.ReadTimer``, on the link clock: the host's ``time.monotonic()`` on VISA, the
virtual clock in the simulator): ``t0``, the estimated end of a write, is the time after ``SRP`` returns plus the end
of the last pulse (``SpguPulseProgram.last_pulse_end_s``: ``(count - 1) x period + delay + width + trailing/0.8``, PG
p145 (2-57) Fig. 2-31; the link clock when the operation returns, less its measured wait for the output's end, which
starts right after ``SRP``; on hardware this also includes the ``ERRX?`` check after the output; SMU pulses: the link
clock when the operation returns). A read's ``t_s`` is its trigger (``XE``) minus ``t0``. Two latencies are not
measured (unverified on the bus, TODO(verify)[L9.A8]): from ``SRP`` returning to the output's start, and from the
host's ``XE`` to the instrument's trigger. A read lasts ``read_duration_s`` (its ``XE`` to its data on the link
clock), so a quantity it extracts (Vth) belongs somewhere in ``[t_s, t_s + read_duration_s]``. Read ``k``'s planned
time stays in the plan (``read_times[k-1]``) and the hold before it lasts ``max(one hold block, planned - elapsed)`` on
the 10 ms grid, never longer than planned, so reads land on schedule where they can. ``kind_result``: ``read_t_s``
(the measured times, comma-separated, in read order), ``read_duration_s`` (each read's duration, in the same order),
``read_lateness_max_s`` (the largest ``t_s - planned``) and ``late_reads`` (reads that started after the next read's
planned time: the schedule could not be kept; the message names them). The WGFMU path keeps its planned holds and
times (``pulse_wgfmu.py``).

Pulse ``width`` per source: HV-SPGU, the ``SPT`` width from the start of the leading edge to the start of the trailing
edge (PG p145 (2-57), Fig. 2-31; with equal edges the FWHM), ``lead`` the 10-90 % time (error 2111 "Leading/0.8 must be
within Width value", PG p591 (5-19)), so the time at the full level is ``width - lead/0.8`` (``spgu_flat_top_s``); a
grid plan stores it per grid point (``PulseReadProgram.grid_flat_top_s``; the run table's columns are fixed by the
run-table contract) and reports it in ``kind_result`` as ``flat_top_s@<width>s``. SMU pulses: ``PT`` width; WGFMU:
the flat top (``pulse_wgfmu.py``).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Final, Literal

import pandas as pd
from pydantic import Field

from b1500_test_agent.catalog.blocks import (
    HOLD_OVERHEAD_S,
    Monitor,
    ReadSpec,
    RouteStep,
    apply_routes,
    flagged_statuses,
    hold_bias,
    hold_chunks,
    hold_grid,
    hold_lines,
    ordered,
    read,
    read_blocks,
    read_lines,
    read_spec,
    route_lines,
    route_steps,
    set_levels,
    wait,
)
from b1500_test_agent.catalog.kinds._smu_common import (
    SETUP_OVERHEAD_S,
    BiasOutput,
    apply_plan_settings,
    bias_command,
    drain_or_raise,
)
from b1500_test_agent.catalog.kinds._wgfmu_common import WGFMU_FUNCTION, is_wgfmu_plan
from b1500_test_agent.catalog.kinds.base import MeasurementKind
from b1500_test_agent.catalog.kinds.pulse_schedules import (
    CYCLING_PHASE,
    MAX_STRESS_CYCLES,
    MIN_READ_S,
    RETENTION_PHASE,
    GridPoint,
    ReadStep,
    Schedule,
    build_steps,
    param_choice,
    parse_schedule,
    settle_chunk_count,
    settle_wait_segments,
)
from b1500_test_agent.catalog.kinds.pulse_sources import (
    FLEX_SOURCES,
    CompiledSource,
    FlexSourceKind,
    OpName,
    OpResult,
    PulseOp,
    SourceRequest,
    SpguOp,
    source_for,
)
from b1500_test_agent.catalog.kinds.smu_spot import SmuSpotKind
from b1500_test_agent.catalog.kinds.smu_staircase import SmuStaircaseKind
from b1500_test_agent.catalog.kinds.stress_measure import MeasuredTimes, ReadTimer, join_times
from b1500_test_agent.catalog.schema import (
    CompiledKindPlan,
    CompileError,
    RawAcquisition,
    finite_number,
    load_program,
    param_value,
    setting_value,
)
from b1500_test_agent.driver import flex
from b1500_test_agent.driver.b1500 import ADC_MODE_CODES, ADC_TYPE_CODES, RawBlock
from b1500_test_agent.driver.errors import DriverError
from b1500_test_agent.driver.modules import SPGU_SPEC
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.common import StrictModel
from b1500_test_agent.models.measurement import Channel, Integration
from b1500_test_agent.models.plan import ChannelBinding, ChannelEnvelope, CompiledEnvelope, Estimate, PlanRecord
from b1500_test_agent.models.recipe import Recipe, RoleSpec
from b1500_test_agent.models.routing import SELECTOR_SETTLE_S, Route
from b1500_test_agent.models.sources import SOURCE_PLAN_KEY, SourcePlan
from b1500_test_agent.models.spgu import SpguProgram, SpguPulseProgram, spgu_programs
from b1500_test_agent.models.station import StationProfile

if TYPE_CHECKING:
    from b1500_test_agent.session.transaction import Transaction

PULSE_FUNCTIONS: Final = frozenset({"pgu", "pulse_v", "wgfmu"})
"""Role functions of a pulse role (one per plan): HV-SPGU, SMU pulse, WGFMU (the WGFMU path)."""

READ_FUNCTIONS: Final = frozenset({"sweep_v", "bias_v", "ground", "measure_only"})
"""Role functions of the read roles."""

READ_KINDS: Final = ("staircase", "spot", "wgfmu")
"""Read kinds: SMU staircase and spot reads (FLEX path); ``wgfmu``: the WGFMU path's read (``pulse_wgfmu``)."""

READ_KIND_PARAM, SETTLE_PARAM = "read_kind", "settle"
PULSE_BIAS_SETTING, READ_LEVEL_SETTING = "pulse_bias", "v"

ROUTE_OVERHEAD_S: Final = 0.05
"""Estimated bus time of one route phase besides the relay settle time (``ERMOD``, ``ERSSP``, read-back)."""

LEVEL_OVERHEAD_S: Final = 0.05
"""Allowance per operation for setting the SMU outputs to their pulse levels."""

PHASE_READ, PHASE_PULSE, PHASE_REST = "read", "pulse", "rest"

READ_TIMES_KEY: Final = "read_t_s"
"""``kind_result`` key of the measured ``t_s`` of every retention read done (``stress_measure.join_times``)."""

READ_DURATIONS_KEY: Final = "read_duration_s"
"""``kind_result`` key of the duration of every retention read done, in the order of ``read_t_s``: the link clock
after its data less its trigger (``join_times``)."""

LATE_LISTED: Final = 5
"""Late reads the run message names (``late_reads`` counts them all)."""

FLAT_TOP_KEY: Final = "flat_top_s"
"""``kind_result`` key prefix of the HV-SPGU time at the full level per grid width (``flat_top_s@<width>s``)."""


def spgu_flat_top_s(width_s: float, lead_s: float) -> float:
    """Time an HV-SPGU pulse spends at the full level: ``width - lead/0.8``. ``width`` is the ``SPT`` width (start of
    the leading edge to start of the trailing edge, PG p145 (2-57), Fig. 2-31), ``lead`` the 10-90 % time, so the full
    ramp takes ``lead/0.8`` (error 2111, PG p591 (5-19)); 0 at ``width = lead/0.8`` (a triangle, which 2111 still
    allows), rounded to 1 ps."""
    return max(0.0, round(width_s - lead_s / SPGU_SPEC.edge_fraction, 12))


class PulseReadProgram(StrictModel):
    """The compiled program stored in ``PlanRecord.program`` (hashed; the ``SourcePlan`` and the SPGU programs are
    stored beside it under their own keys) and executed by ``acquire``."""

    source: Literal["spgu", "smu"]
    pulse_role: str
    pulse_channel: Channel
    ops: dict[str, PulseOp] = Field(min_length=1)
    """Compiled operations by key: ``program``/``erase`` (from the role's settings), ``g<n>`` (grid point n),
    ``cycling_<count>`` (a bipolar cycling burst of ``count`` periods)."""
    sequence: list[OpName] = Field(min_length=1)
    cycles: int = Field(ge=1, le=MAX_STRESS_CYCLES)
    initial_read: bool = True
    read: ReadSpec
    integration: Integration
    smu: list[Channel] = Field(min_length=1)
    """SMU output switches (the read roles' and an SMU pulse role's channels)."""
    pulse_levels: list[BiasOutput] = Field(default_factory=list)
    """Every SMU output while the pulses run (read roles at their pulse level, an SMU pulse role at its base); the
    retention holds keep these levels too."""
    routes: dict[str, list[RouteStep]] = Field(default_factory=dict)
    """Route steps per kind of phase: ``read``, ``pulse`` (applied as an operation's phase or as ``cycling``),
    ``rest``."""
    settle_s: float = Field(default=0.0, ge=0)
    read_estimate_s: float = Field(ge=0)
    schedule: Literal["cycles", "grid", "retention"] = "cycles"
    cycle_reads: Literal["every", "log", "list"] = "every"
    checkpoints: list[int] = Field(default_factory=list)
    """Endurance: the cumulative cycle count of each checkpoint (``cycle_reads`` log or list)."""
    cycle_period: float | None = Field(default=None, gt=0)
    """Period of one bipolar cycle of the cycling bursts (s)."""
    grid: list[GridPoint] = Field(default_factory=list)
    grid_mode: Literal["reset", "ispp"] = "reset"
    grid_flat_top_s: list[float] = Field(default_factory=list)
    """HV-SPGU grid: ``spgu_flat_top_s`` of each grid point, in ``grid`` order (empty for other sources)."""
    reset_read: bool = True
    read_times: list[float] = Field(default_factory=list)
    """Retention: the read times after each write (s, on the 10 ms grid)."""
    monitor: Monitor | None = None
    """Retention: the monitor sample of the hold blocks (the read's measured channels)."""
    precycles: int = Field(default=0, ge=0)

    def steps(self) -> list[ReadStep]:
        """Every checkpoint step in run order (``pulse_schedules.build_steps``)."""
        return build_steps(self)

    def op_chunks(self, key: str) -> int:
        """Checkpoint units of operation ``key``."""
        return self.ops[key].chunks

    @property
    def settle_chunks(self) -> int:
        """Checkpoint units of one settle wait (``pulse_schedules.settle_chunk_count``)."""
        return settle_chunk_count(self.settle_s)

    def settle_segments(self) -> list[float]:
        """The settle wait in checkpoint segments (``pulse_schedules.settle_wait_segments``)."""
        return settle_wait_segments(self.settle_s)

    @property
    def reads(self) -> int:
        return sum(1 for s in self.steps() if s.action == "read")

    @property
    def pulse_source(self) -> FlexSourceKind:
        return next(s for s in FLEX_SOURCES.values() if s.family == self.source)

    @property
    def enable(self) -> list[Channel]:
        """``CN`` channels: the SMUs and, for the HV-SPGU source, the pulse channel."""
        return [*self.smu, *([self.pulse_channel] if self.source == "spgu" else [])]

    def flat_top_facts(self) -> dict[str, float]:
        """``kind_result`` entries ``flat_top_s@<width>s`` of the grid (one per width: every grid point of a width
        shares the role's ``lead``)."""
        return {f"{FLAT_TOP_KEY}@{p.width:g}s": top for p, top in zip(self.grid, self.grid_flat_top_s, strict=True)}


def grid_flat_tops(grid: Sequence[GridPoint], ops: dict[str, PulseOp], programs: Sequence[SpguProgram],
                   channel: Channel) -> list[float]:
    """``spgu_flat_top_s`` of every grid point: its width and the leading time of its stored SPGU program (empty when
    the operations are not HV-SPGU ones)."""
    tops: list[float] = []
    for point in grid:
        op = ops[point.op]
        stored = programs[op.program] if isinstance(op, SpguOp) else None
        if not isinstance(stored, SpguPulseProgram):
            return []
        tops.append(spgu_flat_top_s(op.width, stored.channels[channel].sources[1].lead_s))
    return tops


def stored_program(plan: PlanRecord) -> tuple[PulseReadProgram, list[SpguProgram]]:
    """The ``PulseReadProgram`` and the SPGU programs stored in ``plan.program``."""
    return load_program(plan, PulseReadProgram, "pulse_read"), spgu_programs(plan.program)


# -- helpers ---------------------------------------------------------------------------------------------------------


def _sub_binding(binding: ChannelBinding, names: Sequence[str]) -> ChannelBinding:
    return ChannelBinding(pin_map=binding.pin_map, roles={n: b for n, b in binding.roles.items() if n in names})


def _rest_steps(steps: Sequence[RouteStep], station: StationProfile) -> list[RouteStep]:
    """Each routed output back to its switch's rest state (once per output)."""
    rest: list[RouteStep] = []
    seen: set[tuple[str, str]] = set()
    for step in steps:
        switch = station.switch(step.route.switch)
        key = (step.route.switch, step.route.output)
        if switch is None or key in seen:
            continue
        seen.add(key)
        rest.append(step.model_copy(update={"route": Route(switch=switch.id, output=step.route.output,
                                                            state=switch.rest)}))
    return rest


def _route_text(steps: Sequence[RouteStep]) -> str:
    return ",".join(str(s.route) for s in steps)


class _Rows:
    """Turns read blocks into table rows (``read_blocks`` + ``t_s`` for retention, ``cycle`` and ``phase``), step by
    step; shared by the checkpoints (``partial.csv``) and ``to_table``."""

    def __init__(self, program: PulseReadProgram) -> None:
        self.program = program
        self.step = 0

    def of(self, step: ReadStep, blocks: Sequence[RawBlock], t_s: float | None = None) -> list[dict[str, object]]:
        """Rows of one read; ``t_s`` its measured time (retention reads; empty for the reference read)."""
        rows = read_blocks(self.program.read, blocks, first_step=self.step)
        timed = {"t_s": t_s} if self.program.schedule == "retention" else {}
        out = [{"step": row["step"], **timed, "cycle": step.cycle, "phase": step.phase,
                **{k: v for k, v in row.items() if k != "step"}} for row in rows]
        self.step += len(out)
        return out


def _schedule_fields(plan: Schedule, spec: ReadSpec, integration: Integration) -> dict[str, Any]:
    """The schedule part of a ``PulseReadProgram`` (``pulse_schedules.Schedule``; retention: the hold monitor)."""
    fields: dict[str, Any] = {"schedule": plan.kind, "cycle_reads": plan.cycle_reads, "checkpoints": plan.checkpoints,
                              "cycle_period": plan.cycle_period, "grid": plan.grid, "grid_mode": plan.grid_mode,
                              "reset_read": plan.reset_read, "read_times": plan.read_times,
                              "precycles": plan.precycles}
    if plan.kind == "retention":
        fields["monitor"] = Monitor.of(spec.measure, integration)
    return fields


# -- the kind --------------------------------------------------------------------------------------------------------


class PulseReadKind(MeasurementKind):
    """Composite route -> pulse source -> route back -> read."""

    kind_id = "pulse_read"

    def compile(self, recipe: Recipe, params: dict[str, Quantity], binding: ChannelBinding,
                station: StationProfile) -> CompiledKindPlan:
        if any(role.function == WGFMU_FUNCTION for role in recipe.roles.values()):
            from b1500_test_agent.catalog.kinds import pulse_wgfmu

            return pulse_wgfmu.compile_plan(self.kind_id, recipe, params, binding, station)
        pulse_role, reads = self._check_roles(recipe)
        spec = recipe.roles[pulse_role]
        source = source_for(pulse_role, spec.function, self.kind_id)
        smu_source = source.family == "smu"
        plan = parse_schedule(params, source=source.family)
        sweeps = [n for n in reads if recipe.roles[n].function == "sweep_v"]
        sweeps += [pulse_role] if smu_source and "start" in spec.settings else []
        read_kind = param_choice(params, READ_KIND_PARAM, READ_KINDS, "staircase" if sweeps else "spot")
        if read_kind == "wgfmu":
            raise CompileError(f"{READ_KIND_PARAM} wgfmu reads inside the WGFMU source's library phase: pulse with a "
                               f"wgfmu role (pulse role {pulse_role} is {spec.function}); SMU reads are staircase or "
                               "spot")
        settle = finite_number(param_value(params, SETTLE_PARAM, 0.0), SETTLE_PARAM)
        if settle < 0:
            raise CompileError(f"{SETTLE_PARAM} must not be negative, got {settle:g}")
        read_names = [*reads, *([pulse_role] if smu_source else [])]
        all_steps = route_steps(binding, station, kind_id=self.kind_id)
        read_routes = route_steps(_sub_binding(binding, read_names), station, kind_id=self.kind_id)
        pulse_routes = [] if smu_source else route_steps(_sub_binding(binding, [pulse_role]), station,
                                                         kind_id=self.kind_id)
        allowed = frozenset(s.route for s in all_steps)
        bound = binding.roles.get(pulse_role)
        base = self._read_plan(recipe, params, binding, station, read_kind, reads, pulse_role if smu_source else None)
        if bound is None or bound.channel is None or not base.program:
            # A role is unbound or its wiring is unknown: the plan-phase rules block the plan (R-PIN-01).
            return CompiledKindPlan(envelope=CompiledEnvelope(channels=dict(base.envelope.channels), routes=allowed),
                                    estimate=Estimate(points=0, duration_s=0.0))
        compiled = source.compile(SourceRequest(role=pulse_role, spec=spec, channel=bound.channel, params=params,
                                                ops=tuple(plan.op_requests(pulse_role, spec, params))))
        spec, integration, read_points, read_s = read_spec(
            read_kind, base, "a pulse read is a single sweep (mode single): a double sweep would program the device on "
                             "its way back")
        channels = self._channels(recipe, params, base.envelope.channels, pulse_role, bound.channel, compiled,
                                  smu_source)
        smu = [b.channel for name in recipe.roles if name in read_names and (b := binding.roles.get(name)) is not None
               and b.channel is not None]
        programs = spgu_programs(compiled.extra)
        program = PulseReadProgram(
            source=source.family, pulse_role=pulse_role, pulse_channel=bound.channel,  # type: ignore[arg-type]
            ops=compiled.ops, sequence=plan.sequence, cycles=plan.cycles, initial_read=plan.initial_read,
            read=spec, integration=integration, smu=list(dict.fromkeys(smu)),
            pulse_levels=self._pulse_levels(recipe, params, spec, pulse_role, smu_source, compiled),
            routes={phase: steps for phase, steps in ((PHASE_READ, read_routes), (PHASE_PULSE, pulse_routes),
                                                      (PHASE_REST, _rest_steps(all_steps, station))) if steps},
            settle_s=settle, read_estimate_s=round(read_s, 6), **_schedule_fields(plan, spec, integration),
            grid_flat_top_s=grid_flat_tops(plan.grid, compiled.ops, programs, bound.channel))  # type: ignore[arg-type]
        stored: dict[str, Any] = program.model_dump(mode="json")
        stored.update(compiled.extra)
        stored[SOURCE_PLAN_KEY] = SourcePlan(pulses={bound.channel: compiled.trains}).model_dump(mode="json")
        return CompiledKindPlan(envelope=CompiledEnvelope(channels=channels, routes=allowed),
                                estimate=self._estimate(program, read_s, read_points),
                                flex_preview=self.preview(program, programs), program=stored,
                                routes_by_phase=self._phases(program, pulse_routes))

    @staticmethod
    def _phases(program: PulseReadProgram, pulse_routes: Sequence[RouteStep]) -> dict[str, list[Route]]:
        """``routes_by_phase``: the pulse phases (``cycling`` first when the plan bursts, then the operations in
        the sequence's order), ``read``, ``rest`` (the S12 contract order)."""
        names: list[str] = []
        if pulse_routes:
            if any(s.action == "burst" for s in program.steps()):
                names.append(CYCLING_PHASE)
            names += list(dict.fromkeys(program.sequence))
        phases: dict[str, list[Route]] = {name: [s.route for s in pulse_routes] for name in names}
        phases.update({phase: [s.route for s in program.routes[phase]] for phase in (PHASE_READ, PHASE_REST)
                       if program.routes.get(phase)})
        return phases

    def _check_roles(self, recipe: Recipe) -> tuple[str, list[str]]:
        """``(pulse role, read roles)`` after the role-function checks (``CompileError``)."""
        pulses = [name for name, role in recipe.roles.items() if role.function in PULSE_FUNCTIONS]
        if len(pulses) != 1:
            raise CompileError(f"{self.kind_id} needs exactly one pulse role (pgu: HV-SPGU, pulse_v: SMU pulse, "
                               f"wgfmu: WGFMU); recipe {recipe.id} has {pulses or 'none'}")
        other = sorted(f"{name} ({role.function})" for name, role in recipe.roles.items()
                       if name not in pulses and role.function not in READ_FUNCTIONS)
        if other:
            raise CompileError(f"{self.kind_id} cannot execute role(s) {', '.join(other)}; read roles are "
                               f"{', '.join(sorted(READ_FUNCTIONS))}")
        pulse = recipe.roles[pulses[0]]
        if pulse.function != "pulse_v" and pulse.measure:
            raise CompileError(f"role {pulses[0]} ({pulse.function}) cannot measure; reads belong to SMU roles (a read "
                               "role on the same pad declares terminal)")
        reads = [name for name in recipe.roles if name != pulses[0]]
        if not any(role.measure for name, role in recipe.roles.items() if name in reads or role.function == "pulse_v"):
            raise CompileError(f"recipe {recipe.id}: no read role measures anything")
        return pulses[0], reads

    def _read_plan(self, recipe: Recipe, params: dict[str, Quantity], binding: ChannelBinding,
                   station: StationProfile, read_kind: str, reads: list[str], smu_pulse: str | None) \
            -> CompiledKindPlan:
        """The read compiled by its own kind: ``smu_staircase`` with exactly one sweep, or ``smu_spot`` with every
        sweep held at its read level ``v`` (an SMU pulse role reads as the sweep or at its ``v``)."""
        roles: dict[str, RoleSpec] = {}
        sweeps: list[str] = []
        for name in [*reads, *([smu_pulse] if smu_pulse else [])]:
            role = recipe.roles[name]
            if "values" in role.settings or "ranges" in role.settings:
                raise CompileError(f"{name}: level lists and range surveys belong to smu_spot, not to a pulse read")
            sweeping = role.function == "sweep_v" or (name == smu_pulse and "start" in role.settings)
            if read_kind == "staircase" and sweeping:
                role = role.model_copy(update={"function": "sweep_v"})
                sweeps.append(name)
            elif sweeping or name == smu_pulse:
                if READ_LEVEL_SETTING not in role.settings:
                    raise CompileError(f"{READ_KIND_PARAM} {read_kind} holds role {name} at its read level setting "
                                       f"{READ_LEVEL_SETTING}, which it lacks")
                role = role.model_copy(update={"function": "bias_v"})
            roles[name] = role
        sub = recipe.model_copy(update={"roles": roles})
        if read_kind == "staircase":
            if len(sweeps) != 1:
                raise CompileError(f"{READ_KIND_PARAM} staircase sweeps exactly one role per read; recipe {recipe.id} "
                                   f"gives {sweeps or 'none'} (a sweep_v role, or start/stop on an SMU pulse role)")
            return SmuStaircaseKind().compile(sub, params, binding, station)
        return SmuSpotKind().compile(sub, params, binding, station)

    @staticmethod
    def _channels(recipe: Recipe, params: dict[str, Quantity], read_channels: dict[int, ChannelEnvelope],
                  pulse_role: str, pulse_channel: int, compiled: CompiledSource,
                  smu_source: bool) -> dict[int, ChannelEnvelope]:
        """The read envelope, widened by the bias roles' pulse levels, plus the pulse channel (an SMU pulse role's
        entry merges its read and its pulses)."""
        channels = dict(read_channels)
        assert compiled.pulse is not None  # every FLEX plan pulses
        for channel, entry in read_channels.items():
            role = recipe.roles.get(entry.role)
            if role is not None and role.function == "bias_v":
                level = finite_number(setting_value(role, PULSE_BIAS_SETTING, params, 0.0),
                                f"{entry.role}.{PULSE_BIAS_SETTING}")
                channels[channel] = entry.model_copy(update={"max_abs_v": max(entry.max_abs_v, abs(level))})
        if smu_source:
            entry = channels.get(pulse_channel)
            assert entry is not None and entry.max_abs_i is not None and compiled.max_abs_i is not None
            channels[pulse_channel] = entry.model_copy(update={
                "function": "pulse_v", "max_abs_v": max(entry.max_abs_v, compiled.max_abs_v),
                "max_abs_i": max(entry.max_abs_i, compiled.max_abs_i), "pulse": compiled.pulse})
        else:
            channels[pulse_channel] = ChannelEnvelope(role=pulse_role, max_abs_v=compiled.max_abs_v, max_abs_i=None,
                                                      function="pgu", v_start=None, v_stop=None, pulse=compiled.pulse)
        return channels

    @staticmethod
    def _pulse_levels(recipe: Recipe, params: dict[str, Quantity], spec: ReadSpec, pulse_role: str,
                      smu_source: bool, compiled: CompiledSource) -> list[BiasOutput]:
        """Every SMU output while the pulses run: the read's constant outputs and sweep source at their pulse level
        (``pulse_bias`` of a bias role, else 0 V; an SMU pulse role at its base level)."""
        outputs = list(spec.outputs)
        if spec.kind == "staircase":
            assert spec.staircase is not None
            sweep = spec.staircase.sweep
            outputs.append(BiasOutput(role=spec.staircase.sweep_role, channel=sweep.channel, level=sweep.start,
                                      comp=sweep.icomp if sweep.icomp is not None else 0.0))
        base = next((op.setup.pulses[0].base for op in compiled.ops.values() if op.source == "smu"), 0.0)
        levels: list[BiasOutput] = []
        for output in outputs:
            role = recipe.roles[output.role]
            if smu_source and output.role == pulse_role:
                level = base
            elif role.function == "bias_v":
                level = finite_number(setting_value(role, PULSE_BIAS_SETTING, params, 0.0),
                                f"{output.role}.{PULSE_BIAS_SETTING}")
            else:
                level = 0.0
            levels.append(output.model_copy(update={"level": level}))
        return levels

    @staticmethod
    def _estimate(program: PulseReadProgram, read_s: float, read_points: int) -> Estimate:
        route_s = SELECTOR_SETTLE_S + ROUTE_OVERHEAD_S
        source = program.pulse_source
        pulse_routes = 2 * route_s if program.routes.get(PHASE_PULSE) else 0.0
        duration = SETUP_OVERHEAD_S + sum(route_s for phase in (PHASE_READ, PHASE_REST) if program.routes.get(phase))
        segment = read_s
        reads = 0
        steps = program.steps()
        for step in steps:
            if step.action == "read":
                duration += read_s
                reads += 1
                continue
            if step.action == "hold":
                assert program.monitor is not None
                spans = [h + program.monitor.period + HOLD_OVERHEAD_S
                         for h in hold_chunks(step.seconds, program.monitor.period)]
                duration += LEVEL_OVERHEAD_S + sum(spans)
                segment = max(segment, *spans)
                continue
            op = program.ops[step.op]
            extra = LEVEL_OVERHEAD_S + pulse_routes
            settle = program.settle_s if step.action == "pulse" else 0.0
            duration += extra + source.seconds(op) + settle
            segment = max(segment, extra + source.segment_s(op),
                          *(program.settle_segments() if step.action == "pulse" else []))
        return Estimate(points=reads * read_points, duration_s=round(duration, 6), max_segment_s=round(segment, 6),
                        checkpoints=sum(s.chunks for s in steps))

    @staticmethod
    def preview(program: PulseReadProgram, programs: Sequence[SpguProgram]) -> list[str]:
        """Every write ``acquire`` sends, in order (``ERRX?``/``SPST?``/``ERSSP?`` queries, the ``LOP?`` control and the
        ``SPP`` fallback are not listed)."""
        source = program.pulse_source
        adc = ADC_TYPE_CODES[program.integration.adc]
        lines = route_lines(program.routes.get(PHASE_READ, []))
        lines.append(flex.tsc(False))
        lines += [flex.aad(m.channel, adc) for m in program.read.measure]
        lines.append(flex.ait(adc, ADC_MODE_CODES[program.integration.mode], program.integration.n))
        lines.append(flex.cn(program.enable))
        previous: dict[int, float] | None = None
        pulse_levels = {o.channel: o.level for o in program.pulse_levels}
        for step in program.steps():
            if step.action == "read":
                lines += read_lines(program.read, previous)
                previous = program.read.levels_after()
                continue
            lines += [bias_command(o) for o in ordered(program.pulse_levels, previous)]
            previous = pulse_levels
            if step.action == "hold":
                assert program.monitor is not None
                lines += hold_lines(program.monitor, step.seconds)
                continue
            if program.routes.get(PHASE_PULSE):
                lines += route_lines(program.routes[PHASE_PULSE])
            lines += source.preview(program.ops[step.op], programs)
            if program.routes.get(PHASE_PULSE):
                lines += route_lines(program.routes.get(PHASE_READ, []))
        return lines + route_lines(program.routes.get(PHASE_REST, []))

    def acquire(self, tx: Transaction, plan: PlanRecord) -> RawAcquisition:
        apply_plan_settings(tx, plan)
        if is_wgfmu_plan(plan):
            from b1500_test_agent.catalog.kinds import pulse_wgfmu

            return pulse_wgfmu.acquire(self.kind_id, tx, plan)
        program, programs = stored_program(plan)
        driver = tx.driver
        if program.source == "spgu" and driver.pulse_output_active():
            raise DriverError("an SPGU output is already running (SPST? 1); run safe_shutdown first")
        steps = program.steps()
        run = _Run(tx, program, programs, total=sum(s.chunks for s in steps))
        run.route(PHASE_READ, "start")
        driver.set_time_stamp(False)
        driver.apply_integration(program.integration, [m.channel for m in program.read.measure])
        driver.enable(program.enable)
        drain_or_raise(tx, "enabling the outputs")
        tx.mark("outputs enabled")
        tx.lop_positive_control(program.smu)
        rows = _Rows(program)
        for step in steps:
            if step.action == "read":
                taken, t_s = run.take_read(step)
                run.blocks.extend(taken)
                run.reads_done += 1
                run.done += 1
                tx.checkpoint(run.done, run.total, step.phase, rows=lambda s=step, t=taken, ts=t_s: rows.of(s, t, ts))
                run.previous = program.read.levels_after()
                flagged = flagged_statuses(taken)
                if flagged:
                    run.stop_reason = (f"read {run.reads_done} (cycle {step.cycle}, {step.phase}) reported status "
                                       f"{','.join(flagged)}")
                    break
            elif step.action == "hold":
                run.hold(step)
            else:
                run.operation(step)
            if run.stop_reason:
                break
        run.route(PHASE_REST, "end")
        if run.stop_reason:
            tx.mark("stopped: " + run.stop_reason)
        tx.mark("data read")
        return RawAcquisition(blocks=run.blocks, kind_result=run.facts(steps), message=run.message())

    def to_table(self, raw: RawAcquisition, plan: PlanRecord) -> pd.DataFrame | None:
        """The table over every read; ``None`` when the run stopped before its first read."""
        if is_wgfmu_plan(plan):
            from b1500_test_agent.catalog.kinds import pulse_wgfmu

            return pulse_wgfmu.to_table(raw, plan)
        program, _ = stored_program(plan)
        reads = [s for s in program.steps() if s.action == "read"]
        width = program.read.blocks
        if len(raw.blocks) % width or len(raw.blocks) > len(reads) * width:
            raise ValueError(f"{self.kind_id} expects whole reads of {width} block(s) (at most {len(reads)}), got "
                             f"{len(raw.blocks)} blocks")
        if not raw.blocks:
            return None
        rows = _Rows(program)
        table: list[dict[str, object]] = []
        measured = MeasuredTimes(raw.kind_result.get(READ_TIMES_KEY), READ_TIMES_KEY)
        for index, step in enumerate(reads[:len(raw.blocks) // width]):
            t_s = None if step.t_s is None else measured.take(f"retention read {step.cycle} ({step.phase})")
            table += rows.of(step, raw.blocks[index * width:(index + 1) * width], t_s)
        return pd.DataFrame(table)


class _Run:
    """What one ``acquire`` does and did: the checkpoint count, the read blocks, the routes it applied
    (``kind_result.routes``), the pulse operations, bursts and holds and their readings, and why it stopped early."""

    def __init__(self, tx: Transaction, program: PulseReadProgram, programs: Sequence[SpguProgram], *,
                 total: int) -> None:
        self.tx = tx
        self.program = program
        self.programs = programs
        self.total = total
        self.done = 0
        self.previous: dict[int, float] | None = None
        self.blocks: list[RawBlock] = []
        self.log: list[str] = []
        self.reads_done = 0
        self.ops_done = 0
        self.bursts_done = 0
        self.burst_cycles = 0
        self.precycles_done = 0
        self.pulses = 0
        self.waited_s = 0.0
        self.spp = 0
        self.early: list[str] = []
        self.readings: list[tuple[float, str]] = []
        self.holds = 0
        self.held_s = 0.0
        self.monitor_max = 0.0
        self.timer = ReadTimer(tx.driver.transport)
        self.read_times: list[float] = []
        self.read_durations: list[float] = []
        self.lateness: list[float] = []
        self.late: list[str] = []
        self.stop_reason = ""

    def route(self, phase: str, when: str, label: str | None = None) -> None:
        """Apply the routes of ``phase`` (``read``, ``pulse``, ``rest``) as plan phase ``label`` (default ``phase``;
        a pulse phase is named after its operation, or ``cycling``) and log it."""
        steps = self.program.routes.get(phase, [])
        if steps:
            name = label or phase
            apply_routes(self.tx, steps, phase=name)
            self.log.append(f"{when} {name} {_route_text(steps)}")

    def operation(self, step: ReadStep) -> None:
        """One pulse operation or cycling burst: pulse levels, its route phase, the source, back to ``read``, the
        settle wait (operations only); one checkpoint per chunk."""
        tx, program = self.tx, self.program
        op = program.ops[step.op]
        burst = step.action == "burst"
        what = f"{op.count} cycle(s) at {op.level:g} V / opposite, {op.width:g} s" if burst else \
            f"{op.count} pulse(s) at {op.level:g} V, {op.width:g} s"
        tx.mark(f"cycle {step.cycle}: {step.phase}, {what}")
        set_levels(tx, program.pulse_levels, self.previous)
        self.previous = {o.channel: o.level for o in program.pulse_levels}
        self.route(PHASE_PULSE, f"c{step.cycle}", step.phase)
        reported = 0

        def on_chunk() -> None:
            nonlocal reported
            self.done += 1
            reported += 1
            tx.checkpoint(self.done, self.total, step.phase)

        result = program.pulse_source.run(tx, op, self.programs, on_chunk=on_chunk,
                                          label=f"cycle {step.cycle} {step.phase}")
        if program.schedule == "retention" and not burst:
            self.timer.start(self.write_end(op, result))
        self.record(result, burst=burst, count=op.count, pre=burst and step.cycle == 0)
        if result.early_end:
            self.early.append(f"cycle {step.cycle} {step.phase}")
        if program.routes.get(PHASE_PULSE):
            self.route(PHASE_READ, f"c{step.cycle}")
        settle = [] if burst or result.stopped else program.settle_segments()
        self.done += step.chunks - (0 if burst else program.settle_chunks) - reported
        tx.checkpoint(self.done, self.total, step.phase)
        for seconds in settle:
            wait(tx, seconds, tx.driver.host_wait)
            self.done += 1
            tx.checkpoint(self.done, self.total, step.phase)
        if result.stopped:
            self.stop_reason = result.reason

    def write_end(self, op: PulseOp, result: OpResult) -> float:
        """``t0`` of the retention reads after a write (module docstring): HV-SPGU, the link clock now less the measured
        wait for the output's end plus the end of the last pulse (an ALWG program: its output time); SMU pulses, the
        link clock now."""
        now = self.timer.now()
        if isinstance(op, SpguOp):
            stored = self.programs[op.program]
            end = stored.last_pulse_end_s(SPGU_SPEC.edge_fraction) if isinstance(stored, SpguPulseProgram) \
                else stored.output_time_s()
            return now - result.waited_s + end
        return now

    def hold_seconds(self, step: ReadStep) -> float:
        """The hold before retention read ``step.cycle``: ``max(one hold block, planned - elapsed)`` on the 10 ms grid,
        at most the planned ``step.seconds`` (holds only shrink)."""
        elapsed = self.timer.elapsed()
        if elapsed is None:
            return step.seconds
        planned = self.program.read_times[step.cycle - 1]
        return min(step.seconds, max(MIN_READ_S, hold_grid(planned - elapsed)))

    def take_read(self, step: ReadStep) -> tuple[list[RawBlock], float | None]:
        """One read and, for a retention read, its measured ``t_s`` (``ReadTimer``), its duration (the link clock after
        its data less ``t_s``), its lateness against the planned time and whether it started after the next read's
        planned time."""
        program = self.program
        taken, since = self.timer.read(lambda: read(self.tx, program.read, self.previous))
        elapsed = self.timer.elapsed()
        if step.t_s is None or since is None or elapsed is None:
            return taken, None
        self.read_times.append(since)
        self.read_durations.append(max(0.0, elapsed - since))
        self.lateness.append(since - step.t_s)
        following = program.read_times[step.cycle] if step.cycle < len(program.read_times) else None
        if following is not None and since > following:
            self.late.append(f"read {step.cycle} ({step.phase}) at {since:g} s, after read {step.cycle + 1}'s planned "
                             f"{following:g} s")
        return taken, since

    def hold(self, step: ReadStep) -> None:
        """One retention hold (``hold_seconds``): the read SMUs at their pulse levels in ``MM 10`` blocks, one
        checkpoint per block (the blocks a shortened hold leaves out count when it ends); a flagged block stops the
        run."""
        tx, program = self.tx, self.program
        assert program.monitor is not None
        monitor = program.monitor
        seconds = self.hold_seconds(step)
        tx.mark(f"retention: hold {seconds:g} s before read {step.cycle} (planned {step.seconds:g} s)")

        def on_block(_index: int, h_bias: float, block: RawBlock) -> None:
            self.holds += 1
            self.held_s += h_bias + monitor.period
            self.monitor_max = max([self.monitor_max, *(abs(v) for _, v, _ in monitor.values(block))])
            self.done += 1
            tx.checkpoint(self.done, self.total, RETENTION_PHASE)

        held = hold_bias(tx, program.pulse_levels, seconds, monitor, on_block=on_block,
                         label=f"retention hold {step.cycle}", previous=self.previous)
        self.previous = {o.channel: o.level for o in program.pulse_levels}
        if held.stopped:
            self.stop_reason = held.reason
        elif len(held.blocks) < step.chunks:
            self.done += step.chunks - len(held.blocks)
            tx.checkpoint(self.done, self.total, RETENTION_PHASE)

    def record(self, result: OpResult, *, burst: bool, count: int, pre: bool) -> None:
        if burst:
            self.bursts_done += 1
            self.burst_cycles += count
            self.precycles_done += count if pre else 0
        else:
            self.ops_done += 1
        self.pulses += result.pulses * (2 if burst else 1)
        self.waited_s += result.waited_s
        self.spp += int(result.stopped_by_spp)
        for block in result.blocks:
            self.readings += [(abs(p.value), str(p.status.value)) for p in block.points]

    def facts(self, steps: list[ReadStep]) -> dict[str, Any]:
        program = self.program
        pulse_steps = [s for s in steps if s.action == "pulse"]
        read_steps = [s for s in steps if s.action == "read"][:self.reads_done]
        facts: dict[str, Any] = {
            "source": program.source, "schedule": program.schedule, "sequence": ",".join(program.sequence),
            "cycles_planned": self._cycles_planned(), "cycles_done": self._cycles_done(read_steps),
            "reads_planned": len([s for s in steps if s.action == "read"]), "reads_done": self.reads_done,
            "pulse_ops_planned": len(pulse_steps), "pulse_ops_done": self.ops_done, "pulses_applied": self.pulses,
            "routes": "; ".join(self.log), "route_phases": len(self.log),
            "stopped_early": self.reads_done < len([s for s in steps if s.action == "read"]),
            "stop_reason": self.stop_reason,
        }
        bursts = [s for s in steps if s.action == "burst"]
        if bursts:
            facts.update(bursts_planned=len(bursts), bursts_done=self.bursts_done,
                         burst_cycles_done=self.burst_cycles, precycles=program.precycles)
        if program.schedule == "cycles" and program.cycle_reads != "every":
            facts.update(cycle_reads=program.cycle_reads, checkpoints_planned=len(program.checkpoints))
        if program.schedule == "grid":
            facts.update(grid_mode=program.grid_mode, grid_points_planned=len(program.grid),
                         grid_points_done=len({s.cycle for s in read_steps
                                               if s.cycle > 0 and s.phase == program.sequence[1]}))
            if program.grid_flat_top_s:
                facts.update(program.flat_top_facts())
        if program.schedule == "retention":
            facts.update(hold_blocks=self.holds, held_s=round(self.held_s, 6), hold_i_max_a=self.monitor_max,
                         retention_s_planned=program.read_times[-1])
            facts[READ_TIMES_KEY] = join_times(self.read_times)
            facts[READ_DURATIONS_KEY] = join_times(self.read_durations)
            facts.update(read_lateness_max_s=round(max(self.lateness), 6) if self.lateness else None,
                         late_reads=len(self.late))
        if program.source == "spgu":
            facts.update(waited_s=round(self.waited_s, 6), spp_fallbacks=self.spp, early_ends=len(self.early))
        else:
            facts.update(pulse_readings=len(self.readings),
                         pulse_i_max_a=max((v for v, _ in self.readings), default=None),
                         pulse_statuses="".join(sorted({s for _, s in self.readings})))
        return facts

    def _cycles_planned(self) -> int:
        """Program/erase cycles the plan applies: the precycles plus, for schedule ``cycles``, its cycles."""
        program = self.program
        return program.precycles + (program.cycles if program.schedule == "cycles" else 0)

    def _cycles_done(self, read_steps: list[ReadStep]) -> int:
        """Cycles applied and accounted for: the precycles run, plus for schedule ``cycles`` the cycles whose reads all
        ran (every cycle: their number; endurance: the cumulative count of the last such checkpoint)."""
        program = self.program
        if program.schedule != "cycles":
            return self.precycles_done
        per_cycle = [s.cycle for s in read_steps if s.cycle > 0]
        complete = [c for c in set(per_cycle) if per_cycle.count(c) == len(program.sequence)]
        reached = len(complete) if program.cycle_reads == "every" else max(complete, default=0)
        return self.precycles_done + reached

    def message(self) -> str:
        text = (f"{self.ops_done} pulse operation(s) ({self.pulses} pulses, {self.program.source}) and "
                f"{self.reads_done} read(s)")
        if self.bursts_done:
            text += f"; {self.bursts_done} cycling burst(s), {self.burst_cycles} bipolar cycle(s)"
        if self.holds:
            text += f"; {self.holds} retention hold block(s), {self.held_s:g} s"
        if self.spp:
            text += f"; {self.spp} output(s) stopped by SPP after SPST? stayed 1"
        if self.late:
            more = f" and {len(self.late) - LATE_LISTED} more" if len(self.late) > LATE_LISTED else ""
            text += (f"; {len(self.late)} retention read(s) started after the next read's planned time (the schedule "
                     f"could not be kept): {'; '.join(self.late[:LATE_LISTED])}{more}")
        if self.early:
            text += (f"; output(s) {', '.join(self.early)} ended early (SPST? 0 more than two polls before the planned "
                     "output time): fewer pulses than planned may have been output")
        return text + (f"; stopped: {self.stop_reason}" if self.stop_reason else "")
