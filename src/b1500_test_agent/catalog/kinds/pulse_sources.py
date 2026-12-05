"""Pulse sources of kind ``pulse_read``: one class per source family behind ``PulseSourceKind`` (``family``, the role
``function`` it serves, a pure ``compile(request)`` with one op per ``OpRequest``, the channel's pulse trains and pulse
envelope; ``seconds``/``segment_s`` for the estimate), so a source is added without touching the kind's schedules,
routes, reads or table. The FLEX sources (``FlexSourceKind``) add ``preview`` and ``run`` (one operation through the
guarded driver); the WGFMU source's operations are patterns the WGFMU path (``pulse_wgfmu.py``) runs.

Operations (``OpRequest``, from the schedule): ``program`` or ``erase`` with its peak ``level``, ``width``, ``runs``,
pulse ``count`` and ``period`` (default: the parameters ``count``, default 1, and ``period``); ``setting_op`` reads one
from the pulse role's settings. A bipolar cycling burst (``then``) is ``count`` periods of two opposite pulses, the
second half a period later; every operation is bounded by its pulse count.

- HV-SPGU (``pgu``; ``lead``, ``trail``, ``load_ohm``: R-SPGU-01): one ``SpguPulseProgram`` per operation, two-level or,
  for a burst, three-level (PG p146 (2-58)), run by ``blocks.spgu_burst``; envelope with the SPGU's 50 Ohm output.
- SMU pulse (``pulse_v``; ``icomp``: R-COMP-01, ``meas_time``): one ``MM 3`` ``PulsedSetup`` per operation, run by
  ``blocks.smu_pulse_burst``; no cycling burst (one trigger per pulse would take hours). The SMU stays its pad's read
  source.
- WGFMU (``wgfmu``; ``lead``, ``trail``, ``base``): one ``WgfmuOp`` per operation, one sequence entry; no compliance
  (Fast IV; the envelope's short-circuit bound is the WGFMU's largest output current).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal, Protocol

from pydantic import Field, ValidationError

from b1500_test_agent.catalog.blocks import smu_pulse_burst, smu_pulse_s, spgu_burst, spgu_poll_s
from b1500_test_agent.catalog.ferro_waveforms import PulseShape, burst_vectors, duration_ticks, op_vectors
from b1500_test_agent.catalog.kinds._wgfmu_common import CHECKPOINT_S, RUN_OVERHEAD_S
from b1500_test_agent.catalog.kinds.pulsed_roles import default_meas_time
from b1500_test_agent.catalog.kinds.spgu_train import CONFIGURE_OVERHEAD_S, DEFAULT_LEAD_S, WAIT_SEGMENT_S
from b1500_test_agent.catalog.schema import CompileError, finite_number, integer, param_value, setting_value
from b1500_test_agent.catalog.waveforms import merge_trains
from b1500_test_agent.driver import flex
from b1500_test_agent.driver.b1500 import B1500Driver, PulsedSetup, RawBlock
from b1500_test_agent.driver.b1500 import PulseSource as SmuPulse
from b1500_test_agent.driver.modules import SPGU_SPEC, WGFMU_SPEC
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.common import StrictModel
from b1500_test_agent.models.plan import PulseEnvelope
from b1500_test_agent.models.recipe import RoleSpec
from b1500_test_agent.models.run import ProgramSource
from b1500_test_agent.models.sources import PulseTrain, pulse_envelope
from b1500_test_agent.models.spgu import SPGU_PROGRAMS_KEY, SpguChannel, SpguProgram, SpguPulseProgram, SpguSource

if TYPE_CHECKING:
    from b1500_test_agent.session.transaction import Transaction

OpName = Literal["program", "erase"]
"""The pulse operations of a program/read sequence (the read rows of each carry its name as ``phase``)."""


def other_op(name: OpName) -> OpName:
    """The opposite operation (``program`` <-> ``erase``)."""
    return "erase" if name == "program" else "program"

PERIOD_PARAM, COUNT_PARAM = "period", "count"
WIDTH_SETTING, ERASE_WIDTH_SETTING, BASE_SETTING = "width", "erase_width", "base"

MAX_COUNT: Final = 1_000_000
"""Most pulses of one operation (the HV-SPGU's ``SPRM 1`` count limit)."""

SMU_SETUP_OVERHEAD_S: Final = 0.05
"""Estimated bus time of one SMU pulse setup (``FMT``, ``AIT``, ``MM``, ``CMM``, ``PT``, ``PV``, the drain)."""

WGFMU_EDGE_S: Final = 1e-7
"""Default leading/trailing time of a WGFMU pulse (Fast IV; the WGFMU's 10 ns vectors would allow less)."""



# -- operations ------------------------------------------------------------------------------------------------------


class SpguOp(StrictModel):
    """One HV-SPGU operation: ``count`` pulses at ``level`` (set level) of ``width``; ``program`` indexes the stored
    ``SpguPulseProgram``; ``chunks`` = checkpoint units (one per ``WAIT_SEGMENT_S`` of output, at least one).
    ``bipolar``: a cycling burst of ``count`` periods, each this operation's pulse and then the opposite operation's
    (the stored program is three-level, PG p146 (2-58))."""

    source: Literal["spgu"] = "spgu"
    name: OpName
    level: float
    width: float = Field(gt=0)
    count: int = Field(ge=1, le=MAX_COUNT)
    program: int = Field(ge=0)
    output_s: float = Field(gt=0)
    chunks: int = Field(ge=1)
    bipolar: bool = False


class SmuOp(StrictModel):
    """One SMU pulse operation: ``count`` triggers of the ``MM 3`` ``setup`` (one pulse each); a checkpoint every
    ``chunk`` pulses (``chunks`` units)."""

    source: Literal["smu"] = "smu"
    name: OpName
    level: float
    width: float = Field(gt=0)
    count: int = Field(ge=1, le=MAX_COUNT)
    setup: PulsedSetup
    chunk: int = Field(ge=1)
    chunks: int = Field(ge=1)


class WgfmuOp(StrictModel):
    """One WGFMU operation: ``count`` periods of ``period`` from the shape's base, each one pulse at ``level`` of
    ``width`` (flat) with the shape's edges, or (``then`` = the second pulse's ``(level, width)``) one bipolar cycle;
    ``output_s`` = ``count x period`` (the period on the 10 ns grid)."""

    source: Literal["wgfmu"] = "wgfmu"
    name: OpName
    level: float
    width: float = Field(gt=0)
    count: int = Field(ge=1, le=MAX_COUNT)
    period: float = Field(gt=0)
    shape: PulseShape
    then: tuple[float, float] | None = None
    output_s: float = Field(gt=0)
    chunks: int = Field(default=1, ge=1)

    def vectors(self) -> list[tuple[float, float]]:
        """The pattern of one period (``ferro_waveforms.op_vectors`` / ``burst_vectors``)."""
        if self.then is None:
            return op_vectors(self.level, self.width, self.period, self.shape)
        return burst_vectors((self.level, self.width), self.then, self.period, self.shape)


AnyOp = SpguOp | SmuOp | WgfmuOp
PulseOp = Annotated[AnyOp, Field(discriminator="source")]
"""A compiled operation of any source."""


@dataclass(frozen=True)
class OpRequest:
    """One operation the plan runs: ``key`` in the compiled ``ops``, the operation ``name``, its peak set ``level``
    (V) and ``width`` (s), how often the plan ``runs`` it, its pulse ``count`` and ``period`` (``None``: the recipe
    parameters) and, for a bipolar cycling burst, ``then`` = the second pulse's ``(level, width)`` half a period
    later."""

    key: str
    name: OpName
    level: float
    width: float
    runs: int = 1
    count: int | None = None
    period: float | None = None
    then: tuple[float, float] | None = None


@dataclass(frozen=True)
class SourceRequest:
    """What a source compiles from: the pulse role, its channel, the recipe parameters and the operations the plan
    runs (``OpRequest``, in the order the ops are stored)."""

    role: str
    spec: RoleSpec
    channel: int
    params: dict[str, Quantity]
    ops: tuple[OpRequest, ...]

    def setting(self, key: str, default: object = None) -> object:
        return setting_value(self.spec, key, self.params, default)


@dataclass
class CompiledSource:
    """A source's compiled part: the operations by key, the channel's pulse trains and envelope (``None`` without a
    train: a WGFMU plan whose reads are its only pulses), the most |V| and |I| (``None``: no compliance) the channel
    outputs, and extra program keys (``spgu_programs``)."""

    ops: dict[str, AnyOp]
    trains: list[PulseTrain]
    pulse: PulseEnvelope | None
    max_abs_v: float
    max_abs_i: float | None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class OpResult:
    """What one operation did: pulses applied, the SMU readings (one block per pulse), the host time waited, the
    ``SPP`` fallback, whether the HV-SPGU output ended early (``blocks.spgu_early_end``: ``SPST?`` read 0 more than two
    polls before the planned time, so fewer pulses than planned may have reached the DUT), the checkpoint units
    reported, and whether a reading stopped it (``reason``)."""

    pulses: int = 0
    blocks: list[RawBlock] = field(default_factory=list)
    waited_s: float = 0.0
    stopped_by_spp: bool = False
    early_end: bool = False
    chunks_reported: int = 0
    stopped: bool = False
    reason: str = ""


class PulseSourceKind(Protocol):
    """One pulse source family of ``pulse_read`` (module docstring)."""

    family: ProgramSource
    function: str

    def compile(self, request: SourceRequest) -> CompiledSource: ...

    def seconds(self, op: AnyOp) -> float: ...

    def segment_s(self, op: AnyOp) -> float: ...


class FlexSourceKind(PulseSourceKind, Protocol):
    """A pulse source driven over FLEX (HV-SPGU, SMU pulse): it also previews and runs one operation."""

    def preview(self, op: AnyOp, programs: Sequence[SpguProgram]) -> list[str]: ...

    def run(self, tx: Transaction, op: AnyOp, programs: Sequence[SpguProgram], *,
            on_chunk: Callable[[], None], label: str) -> OpResult: ...


# -- shared resolution -----------------------------------------------------------------------------------------------


def _count(request: SourceRequest, op: OpRequest) -> int:
    """Pulses per run of ``op``: its own count or the recipe parameter ``count`` (default 1)."""
    if op.count is not None:
        if not 1 <= op.count <= MAX_COUNT:
            raise CompileError(f"operation {op.key}: {op.count} pulses per start is outside 1 to {MAX_COUNT}")
        return op.count
    return integer(param_value(request.params, COUNT_PARAM, 1), f"{COUNT_PARAM} (pulses per operation)", 1, MAX_COUNT)


def _period(request: SourceRequest, op: OpRequest) -> float:
    """The pulse period of ``op``: its own or the recipe parameter ``period`` (required)."""
    if op.period is not None:
        return op.period
    value = param_value(request.params, PERIOD_PARAM)
    if value is None:
        raise CompileError(f"parameter {PERIOD_PARAM} (s) is required: the pulse period of every operation")
    period = finite_number(value, PERIOD_PARAM)
    if period <= 0:
        raise CompileError(f"{PERIOD_PARAM} must be positive, got {period:g}")
    return period


def setting_op(role: str, spec: RoleSpec, params: dict[str, Quantity], name: OpName, *, key: str | None = None,
               runs: int = 1) -> OpRequest:
    """The operation ``name`` as the pulse role's settings give it: level ``program``/``erase``, width ``width``
    (``erase_width`` for an erase, default ``width``).

    Raises:
        CompileError: If the level or the width is missing or not a positive number.
    """
    width = setting_value(spec, WIDTH_SETTING, params)
    if name == "erase":
        width = setting_value(spec, ERASE_WIDTH_SETTING, params, width)
    if width is None:
        raise CompileError(f"role {role}: setting {WIDTH_SETTING} (s) is required")
    width_s = finite_number(width, f"{role}.{ERASE_WIDTH_SETTING if name == 'erase' else WIDTH_SETTING}")
    level = setting_value(spec, name, params)
    if level is None:
        raise CompileError(f"role {role}: the plan runs {name} pulses, so setting {name} (V, the pulse level) is "
                           "required")
    if width_s <= 0:
        raise CompileError(f"role {role}: the {name} pulse width must be positive, got {width_s:g}")
    return OpRequest(key=key or name, name=name, level=finite_number(level, f"{role}.{name}"), width=width_s, runs=runs)


def _chunks(seconds: float) -> int:
    return max(1, math.ceil(seconds / WAIT_SEGMENT_S - 1e-9))


# -- HV-SPGU ---------------------------------------------------------------------------------------------------------


class SpguSourceKind:
    """HV-SPGU pulses through ``blocks.spgu_burst`` (module docstring)."""

    family: ProgramSource = "spgu"
    function = "pgu"

    def compile(self, request: SourceRequest) -> CompiledSource:
        base = finite_number(request.setting(BASE_SETTING, 0.0), f"{request.role}.{BASE_SETTING}")
        lead = finite_number(request.setting("lead", DEFAULT_LEAD_S), f"{request.role}.lead")
        trail_raw = request.setting("trail")
        trail = None if trail_raw is None else finite_number(trail_raw, f"{request.role}.trail")
        load = request.setting("load_ohm")
        if load is None:
            raise CompileError(f"role {request.role}: setting load_ohm (the SER load, Ohm) is required for an HV-SPGU "
                               "pulse (R-SPGU-01)")
        load_ohm = finite_number(load, f"{request.role}.load_ohm")
        ops: dict[str, AnyOp] = {}
        programs: list[SpguPulseProgram] = []
        trains: list[PulseTrain] = []
        for req in request.ops:
            count, period = _count(request, req), _period(request, req)
            first = SpguSource(width_s=round(req.width, 12), lead_s=lead, trail_s=trail, base_v=round(base, 9),
                               peak_v=round(req.level, 9))
            if req.then is None:
                channel = SpguChannel(load_ohm=load_ohm, sources={1: first})
            else:
                channel = self._bipolar_channel(request, req, first, period, load_ohm, base)
            try:
                program = SpguPulseProgram(period_s=period, count=count, channels={request.channel: channel})
            except ValidationError as exc:
                problems = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
                raise CompileError(f"role {request.role}: the {req.key} pulse is not a valid SPGU program "
                                   f"({problems})") from None
            output = program.output_time_s()
            ops[req.key] = SpguOp(name=req.name, level=req.level, width=req.width, count=count,
                                  program=len(programs), output_s=output, chunks=_chunks(output),
                                  bipolar=req.then is not None)
            programs.append(program)
            trains.append(program.guard_train(request.channel).model_copy(update={"repeat": req.runs}))
        trains = merge_trains(trains)
        envelope = pulse_envelope(trains, source_ohm=SPGU_SPEC.output_ohm)
        return CompiledSource(ops=ops, trains=trains, pulse=envelope, max_abs_v=envelope.max_abs_v_dut,
                              max_abs_i=None,
                              extra={SPGU_PROGRAMS_KEY: [p.model_dump(mode="json") for p in programs]})

    @staticmethod
    def _bipolar_channel(request: SourceRequest, req: OpRequest, first: SpguSource, period: float, load_ohm: float,
                         base: float) -> SpguChannel:
        """A cycling burst's three-level channel: ``first`` at delay 0, the second pulse at half the period; both
        windows (with the trailing edge) must fit their half period.

        Raises:
            CompileError: If a pulse does not fit its half period.
        """
        assert req.then is not None
        level2, width2 = req.then
        half = round(period / 2.0, 12)
        need = max(req.width, width2) + first.trailing_s / SPGU_SPEC.edge_fraction
        if half < need - 1e-15:
            raise CompileError(f"role {request.role}: a cycling period of {period:g} s is too short for pulses of "
                               f"{req.width:g} s and {width2:g} s: each needs half a period of at least {need:g} s "
                               f"(width + trailing / 0.8), so the cycle period must be at least {2 * need:g} s")
        second = SpguSource(delay_s=half, width_s=round(width2, 12), lead_s=first.lead_s, trail_s=first.trail_s,
                            base_v=0.0, peak_v=round(level2 - base, 9))
        return SpguChannel(load_ohm=load_ohm, levels="three_level", sources={1: first, 2: second})

    def seconds(self, op: AnyOp) -> float:
        assert isinstance(op, SpguOp)
        return CONFIGURE_OVERHEAD_S + op.output_s + spgu_poll_s(op.output_s)

    def segment_s(self, op: AnyOp) -> float:
        assert isinstance(op, SpguOp)
        return CONFIGURE_OVERHEAD_S + min(op.output_s, WAIT_SEGMENT_S) + spgu_poll_s(op.output_s)

    def preview(self, op: AnyOp, programs: Sequence[SpguProgram]) -> list[str]:
        assert isinstance(op, SpguOp)
        return B1500Driver.spgu_preview(programs[op.program])

    def run(self, tx: Transaction, op: AnyOp, programs: Sequence[SpguProgram], *,
            on_chunk: Callable[[], None], label: str) -> OpResult:
        assert isinstance(op, SpguOp)
        result = OpResult(pulses=op.count)

        def on_wait(elapsed: float) -> None:
            reached = min(int(elapsed // WAIT_SEGMENT_S), op.chunks - 1)
            while result.chunks_reported < reached:
                result.chunks_reported += 1
                on_chunk()

        burst = spgu_burst(tx, programs[op.program], on_wait=on_wait, label=label)
        result.waited_s, result.stopped_by_spp, result.early_end = burst.waited_s, burst.stopped_by_spp, burst.early_end
        return result


# -- SMU pulse -------------------------------------------------------------------------------------------------------


class SmuPulseSourceKind:
    """SMU voltage pulses through ``blocks.smu_pulse_burst`` (module docstring)."""

    family: ProgramSource = "smu"
    function = "pulse_v"

    def compile(self, request: SourceRequest) -> CompiledSource:
        base = finite_number(request.setting(BASE_SETTING, 0.0), f"{request.role}.{BASE_SETTING}")
        icomp = request.setting("icomp")
        if icomp is None:
            raise CompileError(f"role {request.role}: setting icomp (A) is required for an SMU pulse (R-COMP-01)")
        comp = finite_number(icomp, f"{request.role}.icomp")
        ops: dict[str, AnyOp] = {}
        trains: list[PulseTrain] = []
        for req in request.ops:
            if req.then is not None:
                raise CompileError(f"role {request.role}: bipolar cycling ({req.key}) needs the HV-SPGU source (a pgu "
                                   "pulse role); an SMU pulses once per trigger, far too slow for cycling bursts")
            count, period = _count(request, req), _period(request, req)
            level, width = req.level, req.width
            meas = finite_number(request.setting("meas_time", default_meas_time(width)), f"{request.role}.meas_time")
            try:
                setup = PulsedSetup(mode=flex.PULSED_SPOT_MODE, measure=(request.channel,),
                                    operation={request.channel: 1}, period=period, meas_time=meas,
                                    pulses=(SmuPulse(channel=request.channel, base=base, peak=level, comp=comp,
                                                     width=width),))
            except ValidationError as exc:
                problems = "; ".join(e["msg"] for e in exc.errors())
                raise CompileError(f"role {request.role}: the {req.key} pulse is not a valid SMU pulse ({problems})") \
                    from None
            chunk = max(1, int(WAIT_SEGMENT_S // smu_pulse_s(setup)))
            ops[req.key] = SmuOp(name=req.name, level=level, width=width, count=count, setup=setup, chunk=chunk,
                                 chunks=math.ceil(count / chunk))
            trains.append(PulseTrain(base_v=base, peak_v=level, width_s=width, period_s=period, count=1,
                                     repeat=count * req.runs))
        trains = merge_trains(trains)
        envelope = pulse_envelope(trains, source_ohm=None)
        levels = [abs(base), *(abs(t.peak_v) for t in trains)]
        return CompiledSource(ops=ops, trains=trains, pulse=envelope, max_abs_v=max(levels), max_abs_i=abs(comp))

    def seconds(self, op: AnyOp) -> float:
        assert isinstance(op, SmuOp)
        return SMU_SETUP_OVERHEAD_S + op.count * smu_pulse_s(op.setup)

    def segment_s(self, op: AnyOp) -> float:
        assert isinstance(op, SmuOp)
        return SMU_SETUP_OVERHEAD_S + min(op.chunk, op.count) * smu_pulse_s(op.setup)

    def preview(self, op: AnyOp, programs: Sequence[SpguProgram]) -> list[str]:
        assert isinstance(op, SmuOp)
        return [flex.fmt(1, op.setup.format_mode), *op.setup.commands(), *([flex.XE] * op.count)]

    def run(self, tx: Transaction, op: AnyOp, programs: Sequence[SpguProgram], *,
            on_chunk: Callable[[], None], label: str) -> OpResult:
        assert isinstance(op, SmuOp)
        result = OpResult()

        def on_pulse(index: int, _block: RawBlock) -> None:
            if (index + 1) % op.chunk == 0 and index + 1 < op.count:
                result.chunks_reported += 1
                on_chunk()

        burst = smu_pulse_burst(tx, op.setup, op.count, on_pulse=on_pulse, label=label)
        result.blocks, result.pulses = burst.blocks, len(burst.blocks)
        result.stopped, result.reason = burst.stopped, burst.reason
        return result


# -- WGFMU -----------------------------------------------------------------------------------------------------------


class WgfmuSourceKind:
    """WGFMU pulses as sequence entries of the kind's WGFMU executions (module docstring)."""

    family: ProgramSource = "wgfmu"
    function = "wgfmu"

    def compile(self, request: SourceRequest) -> CompiledSource:
        base = finite_number(request.setting(BASE_SETTING, 0.0), f"{request.role}.{BASE_SETTING}")
        lead = finite_number(request.setting("lead", WGFMU_EDGE_S), f"{request.role}.lead")
        trail = finite_number(request.setting("trail", lead), f"{request.role}.trail")
        if lead <= 0 or trail <= 0:
            raise CompileError(f"role {request.role}: lead and trail must be positive, got {lead:g} / {trail:g} s")
        shape = PulseShape(base=base, lead=lead, trail=trail)
        ops: dict[str, AnyOp] = {}
        trains: list[PulseTrain] = []
        for req in request.ops:
            count, period = _count(request, req), _period(request, req)
            draft = WgfmuOp(name=req.name, level=req.level, width=req.width, count=count, period=period, shape=shape,
                            then=req.then, output_s=count * period)
            ticks = duration_ticks(draft.vectors())  # the timing checks; the period on the 10 ns grid
            grid = round(ticks * 1e-8, 12)
            op = draft.model_copy(update={"period": grid, "output_s": round(count * grid, 12)})
            ops[req.key] = op
            second = round((ticks // 2) * 1e-8, 12)  # burst_vectors: the second pulse starts at half the period
            pulses = [(req.level, req.width, 0.0)] + ([(req.then[0], req.then[1], second)] if req.then else [])
            for level, width, delay in pulses:
                try:
                    train = PulseTrain(base_v=base, peak_v=level, width_s=width, period_s=grid, lead_s=lead,
                                       trail_s=trail, delay_s=delay, count=count, repeat=req.runs)
                except ValidationError as exc:
                    raise CompileError(f"role {request.role}: the {req.key} pulse is not a valid pulse train "
                                       f"({exc.errors()[0]['msg']})") from None
                trains.append(train)
        trains = merge_trains(trains)
        envelope = pulse_envelope(trains, source_ohm=None, short_circuit_a=WGFMU_SPEC.max_output_a) if trains else None
        levels = [abs(base), *(abs(t.peak_v) for t in trains)]
        return CompiledSource(ops=ops, trains=trains, pulse=envelope, max_abs_v=max(levels), max_abs_i=None)

    def seconds(self, op: AnyOp) -> float:
        assert isinstance(op, WgfmuOp)
        return RUN_OVERHEAD_S + op.output_s

    def segment_s(self, op: AnyOp) -> float:
        assert isinstance(op, WgfmuOp)
        return RUN_OVERHEAD_S + min(op.output_s, CHECKPOINT_S)


# -- registry --------------------------------------------------------------------------------------------------------

FLEX_SOURCES: Final[dict[str, FlexSourceKind]] = {"pgu": SpguSourceKind(), "pulse_v": SmuPulseSourceKind()}
"""The FLEX sources by the pulse role function they serve."""

SOURCES: Final[dict[str, PulseSourceKind]] = {**FLEX_SOURCES, "wgfmu": WgfmuSourceKind()}
"""Every source by the pulse role function it serves (HV-SPGU, SMU pulse, WGFMU)."""


def source_for(role: str, function: str, kind_id: str) -> PulseSourceKind:
    """The source that serves pulse role ``role`` of ``function``.

    Raises:
        CompileError: For a function no source serves.
    """
    source = SOURCES.get(function)
    if source is not None:
        return source
    raise CompileError(f"{kind_id}: no pulse source serves role {role} ({function}); sources: "
                       f"{', '.join(sorted(SOURCES))}")
