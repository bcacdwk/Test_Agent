"""WGFMU waveform builders ``pund`` and ``program_read`` and the pattern pieces the WGFMU path of ``pulse_read``
(``kinds/pulse_wgfmu.py``) builds its executions from (``op_vectors``, ``burst_vectors``, ``read_vectors``,
``pund_vectors``, ``hold_vectors``); pure and deterministic like ``waveforms.py``, on the 10 ns grid.

PUND (the switching-current method of the ferroelectric capacitor): the forcing channel outputs, from 0 V, an optional
negative *preset* pulse, then ``P`` (+A), ``U`` (+A), ``N`` (-A), ``D`` (-A): trapezoids of ``rise``, ``top`` flat (0 =
a triangle), ``rise`` back to 0 V, then ``delay`` at 0 V; the other channels hold 0 V (the virtual ground of the current
measurement). Each measuring channel samples every measured pulse contiguously, so the readings times ``interval`` sum
to the charge the pulse moved; ``I_P - I_U`` is the switching current.

Program/read: per operation ``count`` trapezoid gate pulses, then a staircase read (``SenseTiming``) microseconds later;
the other channels hold ``pulse_bias`` during the pulses and ``v`` during the reads.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final, Literal

from pydantic import Field

from b1500_test_agent.catalog.fast_bti import SenseTiming
from b1500_test_agent.catalog.schema import CompileError
from b1500_test_agent.catalog.waveforms import (
    HOLD_VECTOR_MAX_S,
    MAX_AVERAGE_S,
    BuiltWaveform,
    WgRole,
    _program,
    _setup,
    _train,
    grid_ticks,
    merge_trains,
    secs,
    ticks,
)
from b1500_test_agent.driver.modules import WGFMU_SPEC
from b1500_test_agent.models.common import StrictModel
from b1500_test_agent.models.sources import MeasureEvent, Pattern, PulseTrain, WaveformEvent

PUND: Final = "pund"
PROGRAM_READ: Final = "program_read"

PUND_EVENTS: Final = ("P", "U", "N", "D")
"""The measured pulses of a PUND sequence, in output order (event names)."""

PRESET: Final = "preset"
MIN_PUND_POINTS: Final = 4
"""Fewest points per measured PUND pulse (the switching peak needs a few points on each side)."""

READ_EVENT: Final = "read"
"""Event of the reference read of ``program_read`` (table phase ``read``, cycle 0)."""

OpName = Literal["program", "erase"]
Vector = tuple[float, float]


# -- pieces ----------------------------------------------------------------------------------------------------------


class PulseShape(StrictModel):
    """Trapezoid pulses of an operation: ``lead``/``trail`` transition times, ``base`` level between pulses (V)."""

    base: float = 0.0
    lead: float = Field(gt=0)
    trail: float = Field(gt=0)


def op_vectors(level: float, width: float, period: float, shape: PulseShape) -> list[Vector]:
    """One pulse period from ``shape.base``: ``lead`` to ``level``, ``width`` flat, ``trail`` back to the base, the
    rest of ``period`` at the base (the sequence count repeats it).

    Raises:
        CompileError: If the period does not exceed lead + width + trail by at least 10 ns.
    """
    lead, flat, trail = (grid_ticks(shape.lead, "lead"), grid_ticks(width, "width"), grid_ticks(shape.trail, "trail"))
    rest = grid_ticks(period, "period") - lead - flat - trail
    if rest < 1:
        raise CompileError(f"period {period:g} s must exceed lead + width + trail = {secs(lead + flat + trail):g} s "
                           "(the pulse returns to its base before the next one)")
    return [(secs(lead), level), (secs(flat), level), (secs(trail), shape.base), (secs(rest), shape.base)]


def burst_vectors(first: tuple[float, float], second: tuple[float, float], period: float,
                  shape: PulseShape) -> list[Vector]:
    """One bipolar cycle: the ``first`` ``(level, width)`` pulse at the start of ``period``, the ``second`` half a
    period later (each a trapezoid of ``shape`` back to its base).

    Raises:
        CompileError: If a pulse does not fit its half period.
    """
    total = grid_ticks(period, "cycle_period")
    halves = (total // 2, total - total // 2)
    out: list[Vector] = []
    for (level, width), half in zip((first, second), halves, strict=True):
        try:
            out += op_vectors(level, width, secs(half), shape)
        except CompileError:
            need = grid_ticks(shape.lead, "lead") + grid_ticks(width, "width") + grid_ticks(shape.trail, "trail") + 1
            raise CompileError(f"a cycle period of {period:g} s is too short for a pulse of {width:g} s: each half "
                               f"period needs at least {secs(need):g} s (lead + width + trail + 10 ns), so the cycle "
                               f"period must be at least {secs(2 * need):g} s") from None
    return out


def read_vectors(levels: Sequence[float], end: float, timing: SenseTiming) -> list[Vector]:
    """A staircase read: per level ``edge`` to it and ``width`` flat, then ``edge`` to ``end`` (fast_bti's sense
    shape)."""
    edge, width = grid_ticks(timing.edge, "edge"), grid_ticks(timing.width, "width")
    vectors: list[Vector] = []
    for level in levels:
        vectors += [(secs(edge), level), (secs(width), level)]
    vectors.append((secs(edge), end))
    return vectors


def read_event(pattern: str, event: str, offset: float, steps: int, timing: SenseTiming) -> MeasureEvent:
    """The measure event of a staircase read starting ``offset`` seconds into ``pattern``: one point per step,
    averaged over the step's ``width`` minus ``settle``.

    Raises:
        CompileError: For timing that leaves no averaging window or one longer than the WGFMU averages.
    """
    edge, width = grid_ticks(timing.edge, "edge"), grid_ticks(timing.width, "width")
    settle = grid_ticks(timing.settle, "settle", minimum=0)
    if width - settle < 1:
        raise CompileError(f"read width {secs(width):g} s leaves no averaging window after settle {secs(settle):g} s")
    if width - settle > ticks(MAX_AVERAGE_S):
        raise CompileError(f"read width - settle = {secs(width - settle):g} s exceeds the longest averaging time "
                           f"{MAX_AVERAGE_S:g} s")
    return MeasureEvent(pattern=pattern, event=event, t=secs(ticks(offset) + edge + settle), points=steps,
                        interval=secs(edge + width), average=secs(width - settle))


def hold_vectors(level: float, seconds: float) -> list[Vector]:
    """``level`` for ``seconds`` (vectors of at most ``HOLD_VECTOR_MAX_S``, the library's longest vector)."""
    total = grid_ticks(seconds, "hold")
    limit = ticks(HOLD_VECTOR_MAX_S)
    out: list[Vector] = []
    while total > 0:
        step = min(total, limit)
        out.append((secs(step), level))
        total -= step
    return out


def duration_ticks(vectors: Sequence[Vector]) -> int:
    """Length of ``vectors`` in 10 ns ticks."""
    return sum(ticks(dt) for dt, _ in vectors)


# -- PUND ------------------------------------------------------------------------------------------------------------


class PundTiming(StrictModel):
    """A PUND sequence (module docstring): ``amplitude`` (V, > 0), ``rise`` and ``top`` (s; ``top`` 0 = triangular
    pulses), ``delay`` at 0 V after each pulse, sampling ``interval`` (s; averaging = interval) and ``preset``."""

    amplitude: float = Field(gt=0)
    rise: float = Field(gt=0)
    top: float = Field(default=0.0, ge=0)
    delay: float = Field(gt=0)
    interval: float = Field(gt=0)
    preset: bool = True

    def pulses(self) -> list[tuple[str, float]]:
        """``(name, level)`` of every pulse in output order (the preset first when set)."""
        a = self.amplitude
        return [*([(PRESET, -a)] if self.preset else []), ("P", a), ("U", a), ("N", -a), ("D", -a)]


class _PundTicks:
    """``PundTiming`` in ticks, checked (module docstring)."""

    def __init__(self, timing: PundTiming) -> None:
        self.rise = grid_ticks(timing.rise, "rise")
        self.top = grid_ticks(timing.top, "top", minimum=0)
        self.delay = grid_ticks(timing.delay, "delay")
        self.interval = grid_ticks(timing.interval, "interval")
        span = 2 * self.rise + self.top
        self.points, rest = divmod(span, self.interval)
        if rest:
            raise CompileError(f"a PUND pulse lasts 2 x rise + top = {secs(span):g} s, which is not a whole number of "
                               f"sampling intervals {secs(self.interval):g} s")
        if self.points < MIN_PUND_POINTS:
            raise CompileError(f"a PUND pulse of {secs(span):g} s gives {self.points} points at "
                               f"{secs(self.interval):g} s; use an interval of at most "
                               f"{secs(span // MIN_PUND_POINTS):g} s")
        if self.interval > ticks(MAX_AVERAGE_S):
            raise CompileError(f"interval {secs(self.interval):g} s exceeds the longest averaging time "
                               f"{MAX_AVERAGE_S:g} s")
        if timing.amplitude > WGFMU_SPEC.max_abs_v:
            raise CompileError(f"PUND amplitude {timing.amplitude:g} V exceeds the WGFMU's {WGFMU_SPEC.max_abs_v:g} V")

    @property
    def span(self) -> int:
        return 2 * self.rise + self.top

    @property
    def period(self) -> int:
        return self.span + self.delay


def pund_vectors(timing: PundTiming) -> tuple[list[Vector], dict[str, int]]:
    """The forcing channel's PUND vectors from 0 V and the start tick of each pulse by name (module docstring)."""
    tk = _PundTicks(timing)
    vectors: list[Vector] = []
    starts: dict[str, int] = {}
    at = 0
    for name, level in timing.pulses():
        starts[name] = at
        vectors.append((secs(tk.rise), level))
        if tk.top:
            vectors.append((secs(tk.top), level))
        vectors += [(secs(tk.rise), 0.0), (secs(tk.delay), 0.0)]
        at += tk.period
    return vectors, starts


def pund_events(pattern: str, timing: PundTiming, *, offset: float = 0.0) -> list[MeasureEvent]:
    """The four measure events of a PUND sequence starting ``offset`` seconds into ``pattern``: one per measured pulse,
    ``(2 rise + top) / interval`` points averaged over the whole interval."""
    tk = _PundTicks(timing)
    _, starts = pund_vectors(timing)
    base = ticks(offset)
    return [MeasureEvent(pattern=pattern, event=name, t=secs(base + starts[name]), points=tk.points,
                         interval=secs(tk.interval), average=secs(tk.interval)) for name in PUND_EVENTS]


def pund_trains(timing: PundTiming, *, repeat: int = 1) -> list[PulseTrain]:
    """The PUND pulses as nominal trains (positive: P, U; negative: N, D and the preset), ``repeat`` sequences:
    width = rise + top (the time above half the amplitude), period = 2 rise + top + delay."""
    tk = _PundTicks(timing)
    width, period, rise = secs(tk.rise + tk.top), secs(tk.period), secs(tk.rise)
    positive = _train(0.0, timing.amplitude, width, period, rise, 2)
    negative = _train(0.0, -timing.amplitude, width, period, rise, 3 if timing.preset else 2)
    return [t.model_copy(update={"repeat": repeat}) for t in (positive, negative)]


def pund(force: WgRole, others: Sequence[WgRole], timing: PundTiming) -> BuiltWaveform:
    """The PUND program (module docstring): ``force`` outputs the sequence, ``others`` hold 0 V; every measuring role
    samples the four measured pulses (events ``P``, ``U``, ``N``, ``D``).

    Raises:
        CompileError: For unusable timing or levels, or when no role measures.
    """
    vectors, _ = pund_vectors(timing)
    total = duration_ticks(vectors)
    patterns = {force.role: Pattern(v0=0.0, vectors=vectors)}
    channels = {force.channel: _setup(force, [0.0, timing.amplitude, -timing.amplitude])}
    for role in others:
        patterns[role.role] = Pattern(v0=0.0, vectors=hold_vectors(0.0, secs(total)))
        channels[role.channel] = _setup(role, [0.0])
    events: list[WaveformEvent] = []
    for role in (force, *others):
        if role.measure is not None:
            events += pund_events(role.role, timing)
    if not events:
        raise CompileError("pund: no role measures (give the bottom electrode's role measure: [I])")
    sequences = {r.channel: [(r.role, 1.0)] for r in (force, *others)}
    program = _program(PUND, channels=channels, patterns=patterns, events=events, sequences=sequences)
    return BuiltWaveform(program=program, pulses={force.channel: pund_trains(timing)})


# -- program_read ----------------------------------------------------------------------------------------------------


class ReadChannel(StrictModel):
    """A non-gate WGFMU channel of ``program_read``: its role, read level ``v`` and pulse level (V)."""

    role: WgRole
    read_level: float = 0.0
    pulse_level: float = 0.0


class ProgramOp(StrictModel):
    """One operation of ``program_read``: its name (the table phase of the read after it), level (V), width (s)."""

    name: OpName
    level: float
    width: float = Field(gt=0)


def program_read(gate: WgRole, others: Sequence[ReadChannel], *, sweep: Sequence[float], ops: Sequence[ProgramOp],
                 shape: PulseShape, period: float, count: int, timing: SenseTiming, cycles: int,
                 initial_read: bool = True) -> BuiltWaveform:
    """The fast program/read program: per operation of the sequence ``count`` trapezoid pulses on the gate (``lead``,
    ``width`` flat, ``trail`` to ``base``, the rest of ``period`` at ``base``), then a staircase read. Patterns: an
    optional reference read ``<role>_ref`` and the cycle ``<role>_cycle`` repeated ``cycles`` times, with
    ``_lead``/``_tail`` ramps from and to 0 V when a rest level is not 0 V.

    Raises:
        CompileError: For unusable timing, levels or counts, an operation named twice, or when no role measures.
    """
    if not ops:
        raise CompileError("program_read needs at least one operation (program or erase)")
    if len({op.name for op in ops}) != len(ops):
        raise CompileError("program_read: each operation appears once per cycle")
    if not sweep:
        raise CompileError("program_read: the read needs at least one gate level")
    for name, value in (("count", count), ("cycles", cycles)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise CompileError(f"{name} must be a positive integer, got {value!r}")
    rests = {gate.role: shape.base, **{c.role.role: c.pulse_level for c in others}}
    reads = {gate.role: list(sweep), **{c.role.role: [c.read_level] * len(sweep) for c in others}}
    roles = [gate, *(c.role for c in others)]
    patterns: dict[str, Pattern] = {}
    events: list[WaveformEvent] = []
    sequences: dict[int, list[tuple[str, float]]] = {}
    ramp = any(level != 0.0 for level in rests.values())
    edge = secs(grid_ticks(timing.edge, "edge"))
    for role in roles:
        name, rest = role.role, rests[role.role]
        read = read_vectors(reads[name], rest, timing)
        cycle: list[Vector] = []
        offsets: dict[str, float] = {}
        for op in ops:
            pulse = op_vectors(op.level, op.width, period, shape)
            cycle += pulse * count if role is gate else hold_vectors(rest, secs(duration_ticks(pulse) * count))
            offsets[op.name] = secs(duration_ticks(cycle))
            cycle += read
        entries: list[tuple[str, float]] = []
        if ramp:
            patterns[f"{name}_lead"] = Pattern(v0=0.0, vectors=[(edge, rest)])
            entries.append((f"{name}_lead", 1.0))
        if initial_read:
            patterns[f"{name}_ref"] = Pattern(v0=rest, vectors=read)
            entries.append((f"{name}_ref", 1.0))
        patterns[f"{name}_cycle"] = Pattern(v0=rest, vectors=cycle)
        entries.append((f"{name}_cycle", float(cycles)))
        if ramp:
            patterns[f"{name}_tail"] = Pattern(v0=rest, vectors=[(edge, 0.0)])
            entries.append((f"{name}_tail", 1.0))
        sequences[role.channel] = entries
        if role.measure is not None:
            if initial_read:
                events.append(read_event(f"{name}_ref", READ_EVENT, 0.0, len(sweep), timing))
            events += [read_event(f"{name}_cycle", op_name, offset, len(sweep), timing)
                       for op_name, offset in offsets.items()]
    if not events:
        raise CompileError("program_read: no role measures (give the drain role measure: [I])")
    setups = {gate.channel: _setup(gate, [0.0, shape.base, *sweep, *(op.level for op in ops)])}
    for c in others:
        setups[c.role.channel] = _setup(c.role, [0.0, c.read_level, c.pulse_level])
    program = _program(PROGRAM_READ, channels=setups, patterns=patterns, events=events, sequences=sequences)
    period_s = secs(grid_ticks(period, "period"))
    trains = merge_trains([_train(shape.base, op.level, secs(grid_ticks(op.width, "width")), period_s, shape.lead,
                                  count).model_copy(update={"trail_s": shape.trail, "repeat": cycles}) for op in ops])
    return BuiltWaveform(program=program, pulses={gate.channel: trains}, cycle_by="op",
                         phases={READ_EVENT: "read", **{op.name: op.name for op in ops}})

