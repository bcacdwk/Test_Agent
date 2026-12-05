"""Built-in rules R-PULSE-01, R-PULSE-02, R-PULSE-03, R-SPGU-01, R-WG-01 and R-WG-02 (table order): the pulse and
waveform sources.

A pulse channel is an envelope channel whose role applies pulses (``pulse_v``, ``pgu``) or that carries a pulse
envelope (a WGFMU pulse builder). The rules read its ``PulseEnvelope`` (what ``OutputGuard.check_pulse`` enforces) and
the ``SourcePlan`` in ``plan.program["sources"]`` (nominal trains, WGFMU program). SPGU arithmetic: a 50 Ohm source
without compliance, level adjusted to the declared load ``SER``, so an open load sees ``|V| (SER + 50) / SER`` and a
short behind ``min_series_ohm`` draws ``V_open / (50 + min_series_ohm)``, within the hard compliance limit unless the
human declared the terminal ``high_z`` (an accepted residual, shown as ``Isc<=X A residual``). Through a 16440A
selector the same short also loads the selector's PGU input, rated 0.4 A peak to peak (SEL p27 (21)), behind its
3.4 Ohm PGU path (SEL p29 (23)): that bound, taken from the channel's open-load swing (largest minus smallest level,
0 V included), holds whatever the terminal's impedance.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Final

from pydantic import ValidationError

from b1500_test_agent.driver.modules import SMU_PULSE_SPECS, SPEC_SYMBOL, SPGU_SPEC, WGFMU_SPEC, SpecProblem
from b1500_test_agent.models.pads import node
from b1500_test_agent.models.plan import BoundChannel, ChannelEnvelope
from b1500_test_agent.models.policy import DutTerminal
from b1500_test_agent.models.sources import (
    MeasureEvent,
    PulseTrain,
    RangeEvent,
    SourcePlan,
    WaveformProgram,
    on_grid,
    short_circuit_current,
    total_on_time_s,
    total_pulses,
)
from b1500_test_agent.models.spgu import SPGU_PROGRAMS_KEY, SpguProgram, spgu_programs
from b1500_test_agent.models.station import SMU_TYPES, ModuleSlot
from b1500_test_agent.rules.builtin.common import (
    PULSE_FUNCTIONS,
    channel_envelope,
    dut_terminal,
    envelope_items,
    hard_limit_a,
    hard_limit_v,
    node_pads,
    norm_channel,
    role_function,
    scalar,
    source_plan_of,
    who,
)
from b1500_test_agent.rules.engine import Finding, RuleContext, RuleEnv, block, confirm, info, rule

_TOL = 1e-12
"""Absolute slack (s) for 'ends within its pattern' comparisons of floating-point sums."""

SELECTOR_PGU_MAX_A: Final = 0.4
"""16440A selector PGU input: maximum current 0.4 A peak to peak, for a 50 Ohm load; below 50 Ohm "SPGU output
voltage should be decreased for preventing the selector from over current" (SEL p27 (21))."""
SELECTOR_PGU_RESIDUAL_OHM: Final = 3.4
"""Residual resistance of the 16440A PGU channel (SEL p29 (23))."""
SELECTOR_PGU_SYMBOL: Final = "b1500_test_agent.rules.builtin.pulse.SELECTOR_PGU_MAX_A (SEL p27 (21))"


@dataclass(frozen=True)
class PulseChannel:
    """One pulse channel of the plan: channel, envelope entry, role, role function and module."""

    channel: int
    entry: ChannelEnvelope
    role: str
    function: str | None
    module: ModuleSlot | None

    @property
    def name(self) -> str:
        return who(self.entry, self.channel)

    @property
    def source_ohm(self) -> float | None:
        """Output resistance of a level-adjusted source (HV-SPGU), else ``None``."""
        return SPGU_SPEC.output_ohm if self.module is not None and self.module.type == "HVSPGU" else None


def pulse_channels(ctx: RuleContext) -> list[PulseChannel]:
    """Envelope channels with a pulse role or a pulse envelope, in channel order."""
    found = []
    for channel, entry in envelope_items(ctx):
        function = role_function(ctx, entry.role, entry)
        if function in PULSE_FUNCTIONS or entry.pulse is not None:
            found.append(PulseChannel(channel, entry, entry.role, function,
                                      ctx.station.module_for_channel(channel)))
    return found


def _train_src(env: RuleEnv, channel: int, index: int, field: str | None = None) -> str:
    return env.plan(f"program.sources.pulses.{channel}[{index}]" + (f".{field}" if field else ""))


# -- R-PULSE-01 ------------------------------------------------------------------------------------------------------


@rule("R-PULSE-01", {"plan"})
def pulse_module_spec(ctx: RuleContext, env: RuleEnv) -> Iterator[Finding]:
    """Every pulse channel has a pulse envelope and compiled pulse trains; every train lies inside its module's
    spec (HV-SPGU: levels, period, width, delay, transitions, resolutions, width >= leading / 0.8, period >= delay +
    width + trailing / 0.8, count or duration bounded, ``SER`` range; SMU: the ``PT`` width/period table; WGFMU: the
    10 ns grid) and inside the channel's pulse envelope (else the guard would refuse it at run time). Trains on a
    channel that is not a pulse channel, and a source plan that does not validate, block. When the kind stores the
    HV-SPGU programs it starts (``plan.program["spgu_programs"]``, kind ``spgu_pulse``), the HV-SPGU channels are
    checked program by program instead (``SPGU_SPEC.program_problems``: every pulse source of a two- or three-level
    channel, the three-level sum, the open-load level; ALWG levels, vector times and counts), every channel a
    program drives must be a pulse channel, and each program channel's guard train must be one of the channel's
    trains (so the envelope, R-PULSE-02/03, R-SPGU-01 and the summary see what runs)."""
    sources, problem = source_plan_of(ctx)
    if problem is not None:
        yield block(f"the kind's source plan does not validate ({problem})", source=env.plan("program.sources"),
                    observed=None, limit="a valid source plan")
        return
    try:
        programs = spgu_programs(ctx.plan.program)
    except ValidationError as exc:
        yield block(f"the kind's SPGU programs do not validate ({exc.error_count()} problem(s))",
                    source=env.plan(f"program.{SPGU_PROGRAMS_KEY}"), observed=None, limit="valid SPGU programs")
        return
    channels = pulse_channels(ctx)
    known = {norm_channel(pc.channel) for pc in channels}
    for channel in sorted(sources.pulses):
        if norm_channel(channel) not in known:
            yield block(f"pulse trains on channel {channel}, which is not a pulse channel of the plan",
                        source=env.plan(f"program.sources.pulses.{channel}"), observed=channel,
                        limit=", ".join(str(pc.channel) for pc in channels) or None)
    for index, program in enumerate(programs):
        for channel in sorted(program.channels):
            if norm_channel(channel) not in known:
                yield block(f"SPGU program {index} drives channel {channel}, which is not a pulse channel of the plan",
                            source=env.plan(f"program.{SPGU_PROGRAMS_KEY}[{index}]"), observed=channel,
                            limit=", ".join(str(pc.channel) for pc in channels) or None)
    for pc in channels:
        if pc.entry.pulse is None:
            yield block(f"{pc.name}: a pulse role without a pulse envelope (the guard would refuse every pulse)",
                        subject=pc.role, source=env.plan(f"envelope.channels.{pc.channel}.pulse"), observed=None,
                        limit="a pulse envelope")
            continue
        trains = sources.trains(pc.channel)
        if not trains:
            yield block(f"{pc.name}: no pulse train is compiled for this channel", subject=pc.role,
                        source=env.plan("program.sources.pulses"), observed=None, limit="a pulse train")
            continue
        spgu = bool(programs) and pc.module is not None and pc.module.type == "HVSPGU"
        if spgu:
            yield from _program_problems(env, pc, programs, trains)
        for index, train in enumerate(trains):
            if not spgu:
                problems, source = _module_problems(env, pc, train)
                for found in problems:
                    yield block(f"{pc.name}, train {index}: {found.message}", subject=pc.role, source=source,
                                observed=scalar(found.observed), limit=scalar(found.limit))
            yield from _envelope_admits(env, pc, index, train)


def _program_problems(env: RuleEnv, pc: PulseChannel, programs: list[SpguProgram],
                      trains: list[PulseTrain]) -> Iterator[Finding]:
    """R-PULSE-01 for one HV-SPGU channel of a plan that stores its SPGU programs (rule docstring)."""
    key = norm_channel(pc.channel)
    once = {t.model_copy(update={"repeat": 1}) for t in trains}
    seen: set[str] = set()
    for index, program in enumerate(programs):
        own = [ch for ch in program.channels if norm_channel(ch) == key]
        if not own:
            continue
        if program.guard_train(own[0]) not in once:
            yield block(f"{pc.name}: SPGU program {index} outputs a train that is not among the channel's compiled "
                        "pulse trains", subject=pc.role, source=env.plan(f"program.{SPGU_PROGRAMS_KEY}[{index}]"),
                        observed=None, limit="program.sources.pulses")
        for found in SPGU_SPEC.program_problems(program):
            if found.message in seen:
                continue
            seen.add(found.message)
            yield block(f"{pc.name}, SPGU program {index}: {found.message}", subject=pc.role,
                        source=env.code(f"{SPEC_SYMBOL}.SPGU_SPEC"), observed=scalar(found.observed),
                        limit=scalar(found.limit))


def _module_problems(env: RuleEnv, pc: PulseChannel, train: PulseTrain) -> tuple[list[SpecProblem], str]:
    module_type = pc.module.type if pc.module is not None else None
    if module_type == "HVSPGU":
        return SPGU_SPEC.train_problems(train), env.code(f"{SPEC_SYMBOL}.SPGU_SPEC")
    if module_type == "WGFMU":
        return WGFMU_SPEC.train_problems(train), env.code(f"{SPEC_SYMBOL}.WGFMU_SPEC")
    if module_type in SMU_TYPES and pc.function == "pulse_v":
        spec = SMU_PULSE_SPECS[module_type]
        return spec.train_problems(train), env.code(f"{SPEC_SYMBOL}.SMU_PULSE_SPECS[{module_type}] ({spec.source})")
    what = module_type or "no module"
    return ([SpecProblem(f"{what} cannot apply {pc.function or 'pulse'} trains", what, "HVSPGU, SMU pulse_v or WGFMU")],
            env.code(f"{SPEC_SYMBOL}"))


def _envelope_admits(env: RuleEnv, pc: PulseChannel, index: int, train: PulseTrain) -> Iterator[Finding]:
    pulse = pc.entry.pulse
    assert pulse is not None
    v_dut = train.open_load_v(source_ohm=pc.source_ohm)
    checks = (
        ("open-load level", v_dut, v_dut <= min(pulse.max_abs_v_dut, pc.entry.max_abs_v),
         min(pulse.max_abs_v_dut, pc.entry.max_abs_v), "max_abs_v_dut"),
        ("width", train.width_s, pulse.min_width_s <= train.width_s <= pulse.max_width_s,
         f"{pulse.min_width_s:g}..{pulse.max_width_s:g}", "max_width_s"),
        ("duty", train.duty, train.duty <= pulse.max_duty, pulse.max_duty, "max_duty"),
        ("pulses per start", train.pulses, train.pulses <= pulse.max_count, pulse.max_count, "max_count"),
        ("on-time per start", train.on_time_s, train.on_time_s <= pulse.max_on_time_s, pulse.max_on_time_s,
         "max_on_time_s"),
    )
    for label, observed, inside, limit, field in checks:
        if not inside:
            yield block(f"{pc.name}, train {index}: {label} {observed:g} is outside the compiled pulse envelope "
                        f"({limit}); the guard would refuse it", subject=pc.role,
                        source=env.plan(f"envelope.channels.{pc.channel}.pulse.{field}"), observed=observed,
                        limit=scalar(limit))


# -- R-PULSE-02 ------------------------------------------------------------------------------------------------------


def channel_pads(ctx: RuleContext, pc: PulseChannel) -> list[tuple[str, DutTerminal | None]]:
    """The DUT pads a pulse channel reaches (``common.node_pads``: its role's terminal and every co-wired pad), the
    role's own terminal first."""
    own, limits = dut_terminal(ctx, pc.role)
    return [(own, limits), *((t, x) for t, x in node_pads(ctx, node(pc.channel)) if t != own)]


@rule("R-PULSE-02", {"plan"})
def pulse_dut_envelope(ctx: RuleContext, env: RuleEnv) -> Iterator[Finding]:
    """Every DUT pad a pulse channel reaches (its role's terminal and the pads co-wired with it, ``models/pads.py``)
    declares a ``pulse`` envelope (missing -> block: a human adds it, never invented); the open-load level at the DUT,
    the width, the duty and the pulses over the whole plan outside any of them need confirmation (``dut_envelope``).
    A missing DUT profile or terminal is R-DUT-01's block."""
    dut = ctx.dut
    if dut is None:
        return
    sources, _ = source_plan_of(ctx)
    for pc in pulse_channels(ctx):
        for terminal, limits in channel_pads(ctx, pc):
            if limits is None:
                continue
            if limits.pulse is None:
                yield block(f"{terminal} ({pc.name}): DUT {dut.name} declares no pulse envelope for this terminal; "
                            "a human adds one (never invent it)", subject=terminal,
                            source=env.dut(dut.name, f"terminals.{terminal}.pulse"), observed=None,
                            limit="a pulse envelope")
                continue
            pulse = pc.entry.pulse
            if pulse is None:
                continue
            trains = sources.trains(pc.channel)
            count = total_pulses(trains) if trains else pulse.max_count
            allowed = limits.pulse
            for label, unit, value, limit, field in (
                ("pulse level at the DUT", " V", pulse.max_abs_v_dut, allowed.max_abs_v, "max_abs_v"),
                ("pulse width", " s", pulse.max_width_s, allowed.max_width_s, "max_width_s"),
                ("duty", "", pulse.max_duty, allowed.max_duty, "max_duty"),
                ("pulses per run", "", count, allowed.max_count, "max_count"),
            ):
                if value > limit:
                    yield confirm("dut_envelope", f"{terminal} ({pc.name}): {label} {value:g}{unit} is outside DUT "
                                  f"{dut.name}'s pulse envelope {limit:g}{unit}", subject=terminal,
                                  source=env.dut(dut.name, f"terminals.{terminal}.pulse.{field}"), observed=value,
                                  limit=limit)


# -- R-PULSE-03 ------------------------------------------------------------------------------------------------------


@rule("R-PULSE-03", {"plan"})
def pulse_soft_bands(ctx: RuleContext, env: RuleEnv) -> Iterator[Finding]:
    """Above a ``policy.pulse`` soft band needs confirmation (``soft_pulse``): the open-load level at the DUT
    (``soft_abs_v``), the pulses over the whole plan (``soft_count``), the total pulse time over the programmed
    width (``soft_on_time_s``; ``PulseTrain.on_time_s``, an upper bound of the time at the full level) and the duty
    cycle (``max_duty``). So does a train whose base level is at least as large as its pulse level
    (``PulseTrain.holds_base``): it holds the larger level between pulses, which width, duty and on-time do not
    count."""
    soft = ctx.policy.pulse
    sources, _ = source_plan_of(ctx)
    for pc in pulse_channels(ctx):
        for index, train in enumerate(sources.trains(pc.channel)):
            if train.holds_base:
                yield confirm("soft_pulse", f"{pc.name}, train {index}: the base level {train.base_v:g} V is at "
                              f"least as large as the pulse level {train.peak_v:g} V, so the larger level is held "
                              f"between pulses (about {1 - train.duty:.3g} of the time)", subject=pc.role,
                              source=_train_src(env, pc.channel, index, "base_v"), observed=train.base_v,
                              limit=f"|base| < |peak| {abs(train.peak_v):g} V")
        pulse = pc.entry.pulse
        if pulse is None:
            continue
        trains = sources.trains(pc.channel)
        count = total_pulses(trains) if trains else pulse.max_count
        on_time = total_on_time_s(trains) if trains else pulse.max_on_time_s
        for label, unit, value, limit, field in (
            ("pulse level at the DUT", " V", pulse.max_abs_v_dut, soft.soft_abs_v, "soft_abs_v"),
            ("pulses per run", "", count, soft.soft_count, "soft_count"),
            ("pulse time (programmed width)", " s", on_time, soft.soft_on_time_s, "soft_on_time_s"),
            ("duty", "", pulse.max_duty, soft.max_duty, "max_duty"),
        ):
            if value > limit:
                yield confirm("soft_pulse", f"{pc.name}: {label} {value:g}{unit} is above the soft band "
                              f"{limit:g}{unit}", subject=pc.role, source=env.policy(f"pulse.{field}"),
                              observed=value, limit=limit)


# -- R-SPGU-01 -------------------------------------------------------------------------------------------------------


@rule("R-SPGU-01", {"plan"})
def spgu_load_and_short_circuit(ctx: RuleContext, env: RuleEnv) -> Iterator[Finding]:
    """For every HV-SPGU channel: each train sets ``SER`` to the recipe's ``load_ohm``; the open-load voltage at
    the DUT ``max |V| (SER + 50) / SER`` stays within the module's 40 V, the hard |V| limit and the DUT terminal's
    pulse ``max_abs_v``; a ``high_z`` terminal needs ``SER`` >= 1 kOhm; the short-circuit current ``V_open / (50 +
    min_series_ohm)`` (0 Ohm unless the terminal is ``resistive``) stays within the hard compliance limit unless the
    terminal is ``high_z``. The short-circuit bound of every channel is recorded as an info finding (``limit`` None
    = an accepted ``high_z`` residual), which the plan summary shows. A channel on the PGU input of a 16440A selector
    (``selector_feeding``) also keeps the peak-to-peak short current ``V_pp / (50 + 3.4 + series)`` within the
    input's 0.4 A peak-to-peak rating, whatever the terminal's impedance (a high_z residual included); ``V_pp`` is
    the channel's open-load swing (``_open_swing_v``), so a train that crosses 0 V counts both polarities; a short
    the hard-limit check already blocks gets no second block."""
    sources, _ = source_plan_of(ctx)
    hard_v, hard_v_source = hard_limit_v(ctx, env)
    hard_a, hard_a_source = hard_limit_a(ctx, env)
    for pc in pulse_channels(ctx):
        if pc.module is None or pc.module.type != "HVSPGU":
            continue
        trains = sources.trains(pc.channel)
        if not trains:
            continue
        for index, train in enumerate(trains):
            if train.load_ohm is None:
                yield block(f"{pc.name}, train {index}: no SER load (recipe load_ohm); the SPGU would level to its "
                            "initial 50 Ohm and put 2x the set voltage on a high-impedance DUT", subject=pc.role,
                            source=_train_src(env, pc.channel, index, "load_ohm"), observed=None, limit="load_ohm")
        v_open = max(SPGU_SPEC.open_load_v(t.max_abs_set_v, t.load_ohm) for t in trains)
        pads = channel_pads(ctx, pc)
        terminal, limits = _weakest_pad(pads)
        dut_name = ctx.dut.name if ctx.dut is not None else ""
        spec_source = env.code(f"{SPEC_SYMBOL}.SPGU_SPEC.max_open_v (UG p76 (2-36))")
        for limit, source, what in ((SPGU_SPEC.max_open_v, spec_source, "the HV-SPGU's open-load maximum"),
                                    (hard_v, hard_v_source, "the hard |V| limit")):
            if v_open > limit:
                yield block(f"{pc.name}: open-load {v_open:g} V at the DUT exceeds {what} {limit:g} V",
                            subject=pc.role, source=source, observed=v_open, limit=limit)
        for pad, pad_limits in pads:
            if pad_limits is not None and pad_limits.pulse is not None and v_open > pad_limits.pulse.max_abs_v:
                yield block(f"{pc.name}: open-load {v_open:g} V exceeds terminal {pad}'s pulse limit "
                            f"{pad_limits.pulse.max_abs_v:g} V (SER divider: |V| (SER + 50) / SER)", subject=pad,
                            source=env.dut(dut_name, f"terminals.{pad}.pulse.max_abs_v"), observed=v_open,
                            limit=pad_limits.pulse.max_abs_v)
        impedance = limits.impedance if limits is not None else "unknown"
        min_load = min(t.load_ohm if t.load_ohm is not None else SPGU_SPEC.initial_load_ohm for t in trains)
        high_z = next((pad for pad, x in pads if x is not None and x.impedance == "high_z"), None)
        if high_z is not None and min_load < SPGU_SPEC.high_z_min_load_ohm:
            yield block(f"{pc.name}: terminal {high_z} is high_z but SER is {min_load:g} Ohm; an open load would "
                        f"see up to {SPGU_SPEC.open_load_v(1.0, min_load):g}x the set level (use load_ohm >= "
                        f"{SPGU_SPEC.high_z_min_load_ohm:g} Ohm)", subject=pc.role,
                        source=env.code(f"{SPEC_SYMBOL}.SPGU_SPEC.high_z_min_load_ohm"), observed=min_load,
                        limit=SPGU_SPEC.high_z_min_load_ohm)
        series = (limits.min_series_ohm or 0.0) if limits is not None and impedance == "resistive" else 0.0
        isc = short_circuit_current(v_open, source_ohm=SPGU_SPEC.output_ohm, series_ohm=series)
        selector = selector_feeding(ctx, pc.channel)
        if selector is not None and (impedance == "high_z" or isc <= hard_a):  # else the hard limit blocks it already
            v_pp = _open_swing_v(ctx, pc.channel, trains)
            isel = short_circuit_current(v_pp, source_ohm=SPGU_SPEC.output_ohm,
                                         series_ohm=SELECTOR_PGU_RESIDUAL_OHM + series)
            if isel > SELECTOR_PGU_MAX_A:
                yield block(f"{pc.name}: a short at terminal {terminal} would swing {isel:g} A peak to peak = "
                            f"{v_pp:g} V open-load swing / (50 + {SELECTOR_PGU_RESIDUAL_OHM:g} + {series:g}) Ohm "
                            f"through the PGU input of selector {selector}, above its {SELECTOR_PGU_MAX_A:g} A "
                            f"peak-to-peak rating (SEL p27 (21); SPGU output 50 Ohm, UG p76 (2-36); PGU path "
                            f"{SELECTOR_PGU_RESIDUAL_OHM:g} Ohm, SEL p29 (23)); lower the SPGU levels or their "
                            "span", subject=pc.role, source=env.code(SELECTOR_PGU_SYMBOL), observed=isel,
                            limit=SELECTOR_PGU_MAX_A)
        if impedance == "high_z":
            yield info(f"{pc.name}: a short at terminal {terminal} would draw up to {isc:g} A; accepted residual "
                       "(the terminal is declared high_z)", subject=pc.role,
                       source=env.dut(dut_name, f"terminals.{terminal}.impedance"), observed=isc, limit=None)
        elif isc > hard_a:
            yield block(f"{pc.name}: a short behind {series:g} Ohm at terminal {terminal} ({impedance}) would draw "
                        f"{isc:g} A = {v_open:g} V / (50 + {series:g}) Ohm, above {hard_a:g} A; a human declares the "
                        "terminal's min_series_ohm or high_z", subject=pc.role, source=hard_a_source, observed=isc,
                        limit=hard_a)
        else:
            yield info(f"{pc.name}: a short at terminal {terminal} would draw at most {isc:g} A", subject=pc.role,
                       source=hard_a_source, observed=isc, limit=hard_a)


def _open_swing_v(ctx: RuleContext, channel: int, trains: list[PulseTrain]) -> float:
    """Peak-to-peak open-load swing of an HV-SPGU channel: the largest minus the smallest signed open-load level
    (``V (SER + 50) / SER``) over every base and pulse level of its trains and of its stored SPGU programs, 0 V
    included (the output starts and ends there). The programs count because a three-level or ALWG channel's guard
    train keeps only its level of largest magnitude; programs that do not validate add nothing (R-PULSE-01 blocks
    them)."""
    levels = [0.0]

    def add(volts: float, load_ohm: float | None) -> None:
        levels.append(math.copysign(SPGU_SPEC.open_load_v(volts, load_ohm), volts))

    for train in trains:
        for volts in (train.base_v, *train.pulse_levels):
            add(volts, train.load_ohm)
    try:
        programs = spgu_programs(ctx.plan.program)
    except ValidationError:
        programs = []
    key = norm_channel(channel)
    for program in programs:
        for ch in program.channels:
            if norm_channel(ch) == key:
                guard = program.guard_train(ch)
                for volts in (guard.base_v, guard.peak_v, *program.away_levels(ch)):
                    add(volts, guard.load_ohm)
    return max(levels) - min(levels)


def selector_feeding(ctx: RuleContext, channel: int) -> str | None:
    """The id of the first 16440A selector (not declared absent) whose PGU input is cabled to ``channel``, else
    ``None``. A channel on a selector input is cabled there only, so every pad it reaches is behind the selector."""
    want = node(channel)
    for switch in ctx.station.switches:
        if switch.kind != "selector_16440a" or switch.present is False:
            continue
        for port in switch.ports.values():
            pgu = port.inputs.get("pgu")
            if pgu is not None and node(pgu) == want:
                return switch.id
    return None


def _weakest_pad(pads: list[tuple[str, DutTerminal | None]]) -> tuple[str, DutTerminal | None]:
    """The pad whose declaration gives the largest short-circuit current: an undescribed one or ``unknown`` (a short)
    first, then the ``resistive`` pad with the smallest ``min_series_ohm``; ``high_z`` only when every pad is."""
    def rank(item: tuple[str, DutTerminal | None]) -> tuple[int, float]:
        limits = item[1]
        if limits is None or limits.impedance == "unknown":
            return 0, 0.0
        if limits.impedance == "resistive":
            return 1, limits.min_series_ohm or 0.0
        return 2, 0.0
    return min(pads, key=rank)


# -- R-WG-01 ---------------------------------------------------------------------------------------------------------


def _wgfmu_roles(ctx: RuleContext) -> list[tuple[str, BoundChannel | None]]:
    return [(name, ctx.plan.binding.roles.get(name)) for name, spec in sorted(ctx.recipe.roles.items())
            if spec.function == "wgfmu"]


@rule("R-WG-01", {"plan", "pre_execute"})
def wgfmu_access(ctx: RuleContext, env: RuleEnv) -> Iterator[Finding]:
    """WGFMU roles reach the DUT through their RSU (pin-map target ``RSU<ch>.OUT``, state ``wgfmu``); on visa the
    instrument library is loadable (64-bit ``wgfmu.dll``, ``DllProbe.loadable``); the bound channels are among the
    library's ``WGFMU_getChannelIds``. The live parts are required before execution and checked at validation when a
    snapshot carries them: every visa snapshot carries the DLL probe, the pre-execute snapshot of a plan with WGFMU
    roles also the channel ids (``Transaction.snapshot(wgfmu=True)``). A plan that uses the library without WGFMU
    roles (``SourcePlan.library``: the WGFMU self-test and self-calibration) needs the same loadable library and,
    before execution, a library that lists at least one WGFMU channel."""
    roles = _wgfmu_roles(ctx)
    sources, problem = source_plan_of(ctx)
    library_only = not roles and problem is None and sources.library
    if not roles and not library_only:
        return
    pin_map = ctx.plan.binding.pin_map
    for name, bound in roles:
        if bound is None:
            continue
        via = bound.via
        switch = ctx.station.switch(via.switch) if via is not None else None
        if via is None or switch is None or switch.kind != "rsu" or via.state != "wgfmu":
            yield block(f"role {name}: a WGFMU channel reaches the DUT only through its RSU (pin map target "
                        "RSU<channel>.OUT)", subject=name, source=env.pin_map(pin_map, f"terminals.{bound.terminal}"),
                        observed=str(via) if via is not None else bound.channel, limit="an RSU route to wgfmu")
    pre = env.phase == "pre_execute"
    live = ctx.live
    if live is None:
        if pre:
            yield block("no live snapshot: the WGFMU library and channels cannot be checked",
                        source=env.live("snapshot"), observed=None, limit="a live snapshot")
        return
    if ctx.backend == "visa":
        probe = live.wgfmu_library
        if probe is None:
            if pre:
                yield block("the WGFMU instrument library was not probed", source=env.live("wgfmu_library"),
                            observed=None, limit="a loadable x64 library")
        elif not probe.loadable:
            hint = ("a 32-bit wgfmu.dll cannot load into 64-bit Python: install the WGFMU instrument library "
                    ">= A.03.00" if probe.machine == "x86" else probe.message or "see b1500 doctor")
            yield block(f"WGFMU library {probe.path or '(not found)'} is not loadable: {hint}",
                        source=env.live("wgfmu_library"), observed=probe.machine or probe.path,
                        limit="a loadable x64 library")
    channels = live.wgfmu_channels
    if channels is None:
        if pre:
            yield block("the WGFMU channel ids were not read from the instrument library",
                        source=env.live("wgfmu_channels"),
                        observed=None, limit="the bound channels")
        return
    if library_only and not channels:
        yield block("the WGFMU instrument library lists no WGFMU channel: no B1530A answers on this mainframe",
                    source=env.live("wgfmu_channels"), observed=0, limit="at least one channel")
    available = {norm_channel(c) for c in channels}
    for name, bound in roles:
        if bound is not None and bound.channel is not None and norm_channel(bound.channel) not in available:
            yield block(f"role {name}: WGFMU channel {bound.channel} is not among the library's channels",
                        subject=name, source=env.live("wgfmu_channels"), observed=bound.channel,
                        limit=", ".join(str(c) for c in sorted(channels)) or None)


# -- R-WG-02 ---------------------------------------------------------------------------------------------------------


@rule("R-WG-02", {"plan"})
def wgfmu_waveform_limits(ctx: RuleContext, env: RuleEnv) -> Iterator[Finding]:
    """The WGFMU waveform program lies inside the module and the plan: every WGFMU role's channel has a setup and a
    waveform envelope and the program drives no other channel; mode and ranges fit (PG: 3 V/5 V ranges, current
    measurement only in Fast IV/DC; errors 3302/3303); at most 2,048 vectors per pattern (3307) and 512 sequences per
    channel (3305), no empty pattern (3306), sequence counts 1..1,099,511,627,776 (3309); vector times 10 ns ..
    10995.11627775 s on the 10 ns grid (3311); every level inside the channel's force range (3310) and envelope;
    measure events inside their pattern on the grid with interval 10 ns..1.34217728 s (3312), average 0 or 10 ns..
    0.020971512 s (3315) and not above the interval (3316); range events only with Fast IV current measurement,
    outside averaging windows and, three or more in a pattern, more than 2 us apart (WG p128 (4-58)), never on a
    pattern a sequence repeats (the range at a repeat's start is undocumented; WG p128 (4-58)); no two events of one
    type overlap on a pattern (a measure event spans ``t`` to its end, a range event 10 ns; the later overwrites the
    earlier, WG p138 (4-68) Table 4-4) and adjacent measure events that change the averaging start at least 100 ns
    apart (run-time error 3051, WG p126 (4-56)); stored values per channel within about 4,000,000 per execution (WG
    p125 (4-55)) and ``policy.run_limits.max_points.wgfmu`` over the whole run (``SourcePlan.run_points``: a catalog
    run in several executions counts each execution); the program within the channel's ``WaveformLimits`` (vectors,
    values, time, 10 ns grid); DC levels (``dc_spot``) inside the channel's force range in DC mode and its envelope
    (WG p89 (4-19)); every nominal pulse train of a WGFMU channel at least the minimum pulse width of the channel's
    mode (PG 100 ns, Fast IV 300 ns; WG p16 (1-4)), which the 10 ns vector grid alone would let through."""
    sources, problem = source_plan_of(ctx)
    if problem is not None:
        return  # R-PULSE-01 reports an invalid source plan
    roles = {norm_channel(b.channel): (name, b.channel) for name, b in _wgfmu_roles(ctx)
             if b is not None and b.channel is not None}
    program = sources.waveform
    if not roles and program is None:
        return
    src = env.plan("program.sources.waveform")
    if program is None:
        yield block("WGFMU roles but no waveform program", source=src, observed=None, limit="a waveform program")
        return
    yield from _wg_channels(ctx, env, program, roles)
    spec_src = env.code(f"{SPEC_SYMBOL}.WGFMU_SPEC")
    yield from _wg_setups(program, spec_src)
    yield from _wg_patterns(ctx, env, program, spec_src)
    yield from _wg_sequences(program, spec_src)
    yield from _wg_events(program, spec_src)
    yield from _wg_dc(ctx, env, program, spec_src)
    yield from _wg_points_and_envelope(ctx, env, sources, spec_src)
    yield from _wg_pulse_widths(program, sources.pulses, env.code(f"{SPEC_SYMBOL}.WGFMU_SPEC.min_pulse_width_s "
                                                                  "(WG p16 (1-4))"))


def _wg_pulse_widths(program: WaveformProgram, pulses: dict[int, list[PulseTrain]],
                     source: str) -> Iterator[Finding]:
    """Nominal pulse trains of the program's channels against the minimum pulse width of each channel's mode."""
    setups = {norm_channel(ch): setup for ch, setup in program.channels.items()}
    for ch, trains in sorted(pulses.items()):
        setup = setups.get(norm_channel(ch))
        minimum = WGFMU_SPEC.min_pulse_width_s.get(setup.mode) if setup is not None else None
        if minimum is None:
            continue
        short = sorted(t.width_s for t in trains if t.width_s < minimum * (1 - 1e-9))
        if short:
            yield block(f"channel {ch}: pulse width {short[0]:g} s is below the {minimum:g} s minimum of "
                        f"{setup.mode} mode (WG p16 (1-4))", source=source, observed=short[0], limit=minimum)


def _wg_channels(ctx: RuleContext, env: RuleEnv, program: WaveformProgram,
                 roles: dict[int, tuple[str, int]]) -> Iterator[Finding]:
    programmed = {norm_channel(ch) for ch in program.channels}
    limits = {norm_channel(ch) for ch in ctx.plan.envelope.waveform}
    for key, (name, ch) in sorted(roles.items()):
        if key not in programmed:
            yield block(f"role {name} (channel {ch}) has no setup in the waveform program", subject=name,
                        source=env.plan("program.sources.waveform.channels"), observed=ch, limit="a channel setup")
        if key not in limits:
            yield block(f"role {name} (channel {ch}) has no waveform envelope (the guard would refuse every vector)",
                        subject=name, source=env.plan("envelope.waveform"), observed=ch, limit="waveform limits")
    for ch in sorted(program.channels):
        if norm_channel(ch) not in roles:
            yield block(f"the waveform program drives channel {ch}, which no WGFMU role of the plan binds",
                        source=env.plan("program.sources.waveform.channels"), observed=ch,
                        limit=", ".join(str(c) for c in sorted(c for _, c in roles.values())) or None)


def _wg_setups(program: WaveformProgram, source: str) -> Iterator[Finding]:
    spec = WGFMU_SPEC
    for ch, setup in sorted(program.channels.items()):
        if setup.mode == "pg" and setup.force_range not in spec.pg_force_ranges:
            yield block(f"channel {ch}: the {setup.force_range} range is not available in PG mode (error 3302)",
                        source=source, observed=setup.force_range, limit=", ".join(sorted(spec.pg_force_ranges)))
        if setup.measure == "current":
            if setup.mode not in spec.current_modes:
                yield block(f"channel {ch}: current measurement needs Fast IV or DC mode, not {setup.mode} "
                            "(error 3303)", source=source, observed=setup.mode, limit="fastiv, dc")
            if setup.current_range is None:
                yield block(f"channel {ch}: current measurement without a current range", source=source,
                            observed=None, limit=", ".join(spec.current_ranges))


def _wg_patterns(ctx: RuleContext, env: RuleEnv, program: WaveformProgram, source: str) -> Iterator[Finding]:
    spec = WGFMU_SPEC
    low, high = spec.vector_dt_s
    for name, pattern in program.patterns.items():
        count = len(pattern.vectors)
        if count > spec.max_vectors:
            yield block(f"pattern {name}: {count} vectors exceed {spec.max_vectors} (error 3307)", source=source,
                        observed=count, limit=spec.max_vectors)
        bad = [i for i, (dt, _) in enumerate(pattern.vectors) if not (low <= dt <= high and on_grid(dt, spec.grid_s))]
        if bad:
            first = pattern.vectors[bad[0]][0]
            yield block(f"pattern {name}: {len(bad)} of {count} vector times are not {low:g}..{high:g} s on the 10 ns "
                        f"grid (first: vector {bad[0]}, {first:g} s; error 3311)", source=source, observed=first,
                        limit=spec.grid_s)
    for ch in sorted(program.sequences):
        setup = program.channels[ch]
        bottom, top = spec.range_bounds(setup.mode, setup.force_range)
        levels = program.levels(ch)
        outside = [v for v in levels if not bottom <= v <= top]
        if outside:
            yield block(f"channel {ch}: level {outside[0]:g} V is outside the {setup.force_range} range "
                        f"{bottom:g}..{top:g} V in {setup.mode} mode ({len(outside)} levels; error 3310)",
                        source=source, observed=outside[0], limit=f"{bottom:g}..{top:g}")
        entry = channel_envelope(ctx, ch)
        peak = max((abs(v) for v in levels), default=0.0)
        if entry is not None and peak > entry.max_abs_v:
            yield block(f"channel {ch}: waveform level {peak:g} V exceeds the channel envelope {entry.max_abs_v:g} V "
                        "(the guard would refuse it)", subject=entry.role,
                        source=env.plan(f"envelope.channels.{ch}.max_abs_v"), observed=peak, limit=entry.max_abs_v)


def _wg_dc(ctx: RuleContext, env: RuleEnv, program: WaveformProgram, source: str) -> Iterator[Finding]:
    """DC-mode levels (``WaveformProgram.dc``): inside the channel's force range and its channel envelope."""
    for ch, levels in sorted(program.dc.items()):
        setup = program.channels[ch]
        bottom, top = WGFMU_SPEC.range_bounds("dc", setup.force_range)
        outside = [v for v in levels if not bottom <= v <= top]
        if outside:
            yield block(f"channel {ch}: DC level {outside[0]:g} V is outside the {setup.force_range} range "
                        f"{bottom:g}..{top:g} V ({len(outside)} levels)", source=source, observed=outside[0],
                        limit=f"{bottom:g}..{top:g}")
        entry = channel_envelope(ctx, ch)
        peak = max(abs(v) for v in levels)
        if entry is not None and peak > entry.max_abs_v:
            yield block(f"channel {ch}: DC level {peak:g} V exceeds the channel envelope {entry.max_abs_v:g} V (the "
                        "guard would refuse it)", subject=entry.role,
                        source=env.plan(f"envelope.channels.{ch}.max_abs_v"), observed=peak, limit=entry.max_abs_v)


def _wg_sequences(program: WaveformProgram, source: str) -> Iterator[Finding]:
    spec = WGFMU_SPEC
    low, high = spec.sequence_count
    for ch, items in sorted(program.sequences.items()):
        if len(items) > spec.max_sequences:
            yield block(f"channel {ch}: {len(items)} sequences exceed {spec.max_sequences} (error 3305)",
                        source=source, observed=len(items), limit=spec.max_sequences)
        for name, count in items:
            if not low <= round(count) <= high:
                yield block(f"channel {ch}: sequence count {count:g} of pattern {name} is outside 1..{high:g} "
                            "(error 3309)", source=source, observed=count, limit=f"1..{high:g}")
            if not program.patterns[name].vectors:
                yield block(f"channel {ch}: pattern {name} has no vectors (error 3306)", source=source,
                            observed=name, limit="at least one vector")


def _wg_events(program: WaveformProgram, source: str) -> Iterator[Finding]:
    spec = WGFMU_SPEC
    for event in program.events:
        duration = program.patterns[event.pattern].duration_s
        label = f"event {event.event} on pattern {event.pattern}"
        if not on_grid(event.t, spec.grid_s):
            yield block(f"{label}: time {event.t:g} s is not on the 10 ns grid", source=source, observed=event.t,
                        limit=spec.grid_s)
        if isinstance(event, MeasureEvent):
            yield from _measure_event(event, label, duration, source)
        else:
            yield from _range_event(program, event, label, duration, source)
    for name in program.patterns:
        times = sorted(e.t for e in program.range_events(name))
        if len(times) >= 3:
            close = [b - a for a, b in itertools.pairwise(times) if b - a <= spec.range_event_spacing_s]
            if close:
                yield block(f"pattern {name}: {len(times)} range events with adjacent ones {close[0]:g} s apart; "
                            "three or more need more than 2 us between them (WG p128 (4-58))", source=source,
                            observed=close[0], limit=spec.range_event_spacing_s)
        yield from _overlaps(program, name, source)
        yield from _averaging_changes(program, name, source)
    yield from _repeated_ranges(program, source)


def _ticks(seconds: float) -> int:
    """``seconds`` on the 10 ns grid (the library rounds to the nearest grid value, WG p126 (4-56))."""
    return math.floor(seconds / WGFMU_SPEC.grid_s + 0.5)


def _overlaps(program: WaveformProgram, name: str, source: str) -> Iterator[Finding]:
    """Events of one type on pattern ``name`` that overlap: a measure event spans ``t`` to its end (``end_s``), a
    range event 10 ns; the library keeps the later one only (WG p138 (4-68) Table 4-4, severe warning), so the run
    stores fewer values than the plan counts."""
    spans: list[tuple[str, int, int, str]] = [("measure", _ticks(e.t), _ticks(e.end_s), e.event)
                                              for e in program.measure_events(name)]
    spans += [("range", _ticks(e.t), _ticks(e.t) + 1, e.event) for e in program.range_events(name)]
    for kind in ("measure", "range"):
        own = sorted((s for s in spans if s[0] == kind), key=lambda s: s[1])
        for index, (_, start, end, event) in enumerate(own):
            for _, later_start, _, later in own[index + 1:]:
                if later_start >= end:
                    break
                yield block(f"pattern {name}: {kind} events {event} and {later} overlap ({event} lasts "
                            f"{start * WGFMU_SPEC.grid_s:g}..{end * WGFMU_SPEC.grid_s:g} s, {later} starts at "
                            f"{later_start * WGFMU_SPEC.grid_s:g} s); the library keeps only the later one (WG p138 "
                            "(4-68) Table 4-4)", source=source, observed=later_start * WGFMU_SPEC.grid_s,
                            limit=f">= {end * WGFMU_SPEC.grid_s:g}")


def _averaging_changes(program: WaveformProgram, name: str, source: str) -> Iterator[Finding]:
    """Adjacent measure events of pattern ``name`` (by start time) that change the averaging less than 100 ns apart:
    a run-time error (3051) after the waveform has started (WG p126 (4-56) NOTE)."""
    spacing = _ticks(WGFMU_SPEC.averaging_event_spacing_s)
    events = sorted(program.measure_events(name), key=lambda e: _ticks(e.t))
    for a, b in itertools.pairwise(events):
        gap = _ticks(b.t) - _ticks(a.t)
        if _ticks(a.average) != _ticks(b.average) and gap < spacing:
            yield block(f"pattern {name}: measure events {a.event} and {b.event} change the averaging "
                        f"({a.average:g} s -> {b.average:g} s) {gap * WGFMU_SPEC.grid_s:g} s apart; adjacent events "
                        "that change it start at least 100 ns apart (WG p126 (4-56); run-time error 3051)",
                        source=source, observed=gap * WGFMU_SPEC.grid_s,
                        limit=WGFMU_SPEC.averaging_event_spacing_s)


def _repeated_ranges(program: WaveformProgram, source: str) -> Iterator[Finding]:
    """A pattern with range events that a sequence repeats: in which range a repeat starts is not documented (WG
    p128 (4-58) defines the change at its time only), so the values of the later repeats could carry the wrong range
    and full scale."""
    for ch, items in sorted(program.sequences.items()):
        for name in dict.fromkeys(n for n, count in items if round(count) > 1 and program.range_events(n)):
            yield block(f"channel {ch}: pattern {name} has range events and a sequence repeats it; the range a repeat "
                        "starts in is not documented (WG p128 (4-58)): give each range-changing pattern count 1",
                        source=source, observed=name, limit="count 1")


def _measure_event(event: MeasureEvent, label: str, duration: float, source: str) -> Iterator[Finding]:
    spec = WGFMU_SPEC
    low, high = spec.interval_s
    if not (low <= event.interval <= high and on_grid(event.interval, spec.grid_s)):
        yield block(f"{label}: interval {event.interval:g} s is not {low:g}..{high:g} s on the 10 ns grid "
                    "(error 3312)", source=source, observed=event.interval, limit=f"{low:g}..{high:g}")
    a_low, a_high = spec.average_s
    if event.average != 0 and not (a_low <= event.average <= a_high and on_grid(event.average, spec.grid_s)):
        yield block(f"{label}: average {event.average:g} s is neither 0 nor {a_low:g}..{a_high:g} s on the 10 ns grid "
                    "(error 3315)", source=source, observed=event.average, limit=f"0 or {a_low:g}..{a_high:g}")
    if event.average > event.interval:
        yield block(f"{label}: average {event.average:g} s exceeds the interval {event.interval:g} s (error 3316)",
                    source=source, observed=event.average, limit=event.interval)
    if event.end_s > duration + _TOL:
        yield block(f"{label}: ends at {event.end_s:g} s, after its pattern's {duration:g} s", source=source,
                    observed=event.end_s, limit=duration)


def _range_event(program: WaveformProgram, event: RangeEvent, label: str, duration: float,
                 source: str) -> Iterator[Finding]:
    if event.t > duration + _TOL:
        yield block(f"{label}: time {event.t:g} s lies after its pattern's {duration:g} s", source=source,
                    observed=event.t, limit=duration)
    for ch, items in sorted(program.sequences.items()):
        if any(name == event.pattern for name, _ in items):
            setup = program.channels[ch]
            if setup.mode != "fastiv" or setup.measure != "current":
                yield block(f"{label}: range events need Fast IV current measurement; channel {ch} is "
                            f"{setup.mode}/{setup.measure} (WG p128 (4-58))", source=source,
                            observed=f"{setup.mode}/{setup.measure}", limit="fastiv/current")
    for measure in program.measure_events(event.pattern):
        if measure.average <= 0 or not measure.t <= event.t < measure.end_s:
            continue
        k = math.floor((event.t - measure.t) / measure.interval + 1e-9)
        start = measure.t + k * measure.interval
        if k < measure.points and start - _TOL <= event.t < start + measure.average - _TOL:
            yield block(f"{label}: at {event.t:g} s it falls inside an averaging window of event {measure.event} "
                        "(range events must lie outside averaging; WG p128 (4-58))", source=source,
                        observed=event.t, limit=f"outside {start:g}..{start + measure.average:g} s")


def _wg_points(ctx: RuleContext, env: RuleEnv, sources: SourcePlan, ch: int, spec_source: str) -> Iterator[Finding]:
    """Stored values of channel ``ch``: about 4,000,000 per execution (the module's memory; a catalog's total bounds
    every execution) and the policy's limit over the whole run (``SourcePlan.run_points``)."""
    spec = WGFMU_SPEC
    assert sources.waveform is not None
    policy_points = ctx.policy.run_limits.max_points.wgfmu
    policy_source = env.policy("run_limits.max_points.wgfmu")
    points, per_run = sources.waveform.points(ch), sources.run_points(ch)
    if per_run == points:  # the program runs as a whole: one limit, the stricter
        limit, where = (policy_points, policy_source) if policy_points <= spec.max_points else (spec.max_points,
                                                                                            spec_source)
        if points > limit:
            yield block(f"channel {ch}: {points} stored values exceed {limit} per channel (read back in chunks or "
                        "reduce points/RAW data)", source=where, observed=points, limit=limit)
        return
    if points > spec.max_points:
        yield block(f"channel {ch}: {points} stored values exceed {spec.max_points} per channel in one execution "
                    "(reduce points/RAW data)", source=spec_source, observed=points, limit=spec.max_points)
    if per_run > policy_points:
        yield block(f"channel {ch}: {per_run} stored values exceed {policy_points} per channel over the run (every "
                    "execution's values count; fewer reads, points or RAW data)", source=policy_source,
                    observed=per_run, limit=policy_points)


def _wg_points_and_envelope(ctx: RuleContext, env: RuleEnv, sources: SourcePlan,
                            spec_source: str) -> Iterator[Finding]:
    spec = WGFMU_SPEC
    program = sources.waveform
    assert program is not None
    waveform = {norm_channel(ch): limits for ch, limits in ctx.plan.envelope.waveform.items()}
    for ch in sorted(program.sequences):
        points = program.points(ch)
        yield from _wg_points(ctx, env, sources, ch, spec_source)
        limits = waveform.get(norm_channel(ch))
        if limits is None:
            continue
        where = env.plan(f"envelope.waveform.{ch}")
        vectors = max((len(program.patterns[n].vectors) for n in program.channel_patterns(ch)), default=0)
        total = program.sequence_time_s(ch)
        for label, value, limit in (("vectors per pattern", vectors, limits.max_vectors),
                                    ("stored values", points, limits.max_points),
                                    ("output time (s)", total, limits.total_time_s)):
            if value > limit + (_TOL if isinstance(limit, float) else 0):
                yield block(f"channel {ch}: {label} {value:g} exceed the compiled waveform envelope {limit:g} (the "
                            "guard would refuse it)", source=where, observed=value, limit=limit)
        if not math.isclose(limits.grid_s, spec.grid_s, rel_tol=1e-12):
            yield block(f"channel {ch}: the waveform envelope's grid {limits.grid_s:g} s is not the WGFMU's 10 ns",
                        source=where, observed=limits.grid_s, limit=spec.grid_s)
