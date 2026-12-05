"""Shared constants and helpers of the built-in rules: role-function classes, envelope, channel, module, DUT-pad and
source-plan lookup, the current a channel can drive, hard limits and parameter checks."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import ValidationError

from b1500_test_agent.driver.modules import module_spec
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.pads import GNDU, Node, node, pad_nodes
from b1500_test_agent.models.plan import ChannelEnvelope
from b1500_test_agent.models.policy import HARD_CEILING_A, HARD_CEILING_V, DutTerminal
from b1500_test_agent.models.recipe import ParamSpec, RoleSpec, file_param_origin
from b1500_test_agent.models.routing import Route
from b1500_test_agent.models.sources import SourcePlan, source_plan
from b1500_test_agent.models.station import SMU_TYPES, ModuleSlot
from b1500_test_agent.rules.engine import RuleContext, RuleEnv

SOURCING_FUNCTIONS = frozenset({"sweep_v", "bias_v", "step_v", "sync_v", "pulse_v"})
"""Role functions that force a voltage and need an explicit current compliance (R-COMP-01)."""

CURRENT_SOURCING_FUNCTIONS = frozenset({"sweep_i", "bias_i", "step_i", "sync_i"})
"""Role functions that force a current and need an explicit voltage compliance (R-COMP-01); their envelope's
``max_abs_i`` is the forced current and ``max_abs_v`` the compliance."""

COMPLIANCE_SETTING = "icomp"
"""Role-settings key of a voltage-forcing role's current compliance."""

VOLTAGE_COMPLIANCE_SETTING = "vcomp"
"""Role-settings key of a current-forcing role's voltage compliance."""

MEASURE_RANGE_SETTING = "irange"
"""Role-settings key with the full scale (A) of a role's fixed or limited-auto current measurement range."""

ASU_1PA_SETTING = "asu_1pa"
"""Role-settings key (a bool): limited auto ranging down to the 1 pA range (``RI ch,8``), which needs an ASU."""

ASU_1PA_FULL_SCALE_A = 1e-12
"""Full scale of the ASU's 1 pA range (PG Table 4-3, PDF 337)."""

AUTO_RANGE = "auto"
"""The ``irange`` enum token of full auto ranging: the same as no ``irange`` at all."""

CURRENT_RANGE_TOKENS: dict[str, float] = {
    "1pa": 1e-12, "10pa": 1e-11, "100pa": 1e-10, "1na": 1e-9, "10na": 1e-8, "100na": 1e-7, "1ua": 1e-6,
    "10ua": 1e-5, "100ua": 1e-4, "1ma": 1e-3, "10ma": 1e-2, "100ma": 0.1, "1a": 1.0,
}  # fmt: skip
"""The ``irange`` enum tokens of the SMU current measurement ranges and their full scales in A: the 1 pA (ASU) to 1 A
ranges of the HR, MP and HP SMUs, codes 8-20 (PG p337 (4-19) Table 4-3). Which of them a channel has, and whether
it needs an ASU, R-ASU-01 judges."""

PULSE_FUNCTIONS = frozenset({"pulse_v", "pgu"})
"""Role functions that apply pulse trains; a WGFMU channel is a pulse channel when it carries a pulse envelope."""

CMU_SOURCE_FUNCTION = "cmu_high"
"""The MFCMU role that applies the AC signal and DC bias (the High side); ``cmu_low`` is its virtual-ground side."""

INTERLOCK_ERRORS: dict[int, str] = {
    202: "Interlock circuit must be closed.",
    203: "Cannot enable channel.",
}
"""``ERRX?`` codes of the interlock refusing a high-voltage state (Programming Guide Ed. 15, PDF 577, printed 5-5);
R-IL-01 checks them besides status-byte bit 3, which latches an event and is cleared by a serial poll."""

OPPOSITE_POLARITY_FRACTION = 0.12
"""An SMU's current compliance for the polarity opposite to its output voltage is larger by 2.5 % to 12 % of the range
value of the lowest range that covers the compliance (EX p354 (4-60)); R-DUT-01 counts the worst case. At 0 V the
polarity is positive (PG p396 (4-78) "DV"), so a terminal held at 0 V that sinks current is in the opposite polarity.
The margin of a real unit has not been measured; the manual's upper end stands until it is: TODO(verify)[L2.A12]
(``opposite_compliance``: an SMU at +V through 100 kOhm into an SMU at 0 V whose compliance is below the drive)."""

CEILING_V_SYMBOL = "b1500_test_agent.models.policy.HARD_CEILING_V"
CEILING_A_SYMBOL = "b1500_test_agent.models.policy.HARD_CEILING_A"


# -- Helpers ---------------------------------------------------------------------------------------------------------


def norm_channel(channel: int) -> int:
    """PG Table 4-1: channel ``n`` (1-10) and ``n*100+1`` address the same subchannel."""
    return channel * 100 + 1 if channel <= 10 else channel


def envelope_items(ctx: RuleContext) -> list[tuple[int, ChannelEnvelope]]:
    return sorted(ctx.plan.envelope.channels.items())


def channel_envelope(ctx: RuleContext, channel: int) -> ChannelEnvelope | None:
    return next((e for ch, e in ctx.plan.envelope.channels.items() if norm_channel(ch) == norm_channel(channel)), None)


def who(env_entry: ChannelEnvelope, channel: int) -> str:
    return f"{env_entry.role} (channel {channel})"


def module_index(ctx: RuleContext, module: ModuleSlot) -> int:
    return ctx.station.modules.index(module)


def role_function(ctx: RuleContext, role: str, entry: ChannelEnvelope | None = None) -> str | None:
    """The role's function from the recipe (else the envelope entry's)."""
    spec = ctx.recipe.roles.get(role)
    if spec is not None:
        return spec.function
    return entry.function if entry is not None else None


def dut_terminal(ctx: RuleContext, role: str) -> tuple[str, DutTerminal | None]:
    """The DUT terminal a role drives and its envelope in the DUT profile (``None`` when not described)."""
    bound = ctx.plan.binding.roles.get(role)
    terminal = bound.terminal if bound is not None else role
    if ctx.dut is None:
        return terminal, None
    return terminal, ctx.dut.terminals.get(terminal)


def plan_pads(ctx: RuleContext) -> dict[Node, list[str]]:
    """Node -> the DUT pads on it under this plan (``models/pads.py``): the pin map's pads, through the routes the plan
    applies, and every bound role's own terminal at its node; sorted terminal names."""
    found: dict[Node, set[str]] = {}
    if ctx.pin_map is not None:
        routes = [item.route for item in plan_routes(ctx)]
        for terminal, nodes in pad_nodes(ctx.pin_map, ctx.station, routes).items():
            for item in nodes:
                found.setdefault(item, set()).add(terminal)
    for bound in ctx.plan.binding.roles.values():
        where = GNDU if bound.gndu else None if bound.channel is None else node(bound.channel, bound.cmu_side or "")
        if where is not None:
            found.setdefault(where, set()).add(bound.terminal)
    return {item: sorted(terminals) for item, terminals in found.items()}


@dataclass(frozen=True)
class NodeDrive:
    """What one envelope channel can put on one node: the worst |V| and |I| (``None``: a source without compliance,
    which the pulse and waveform rules bound) and the words that say how the current bound was found."""

    node: Node
    channel: int
    entry: ChannelEnvelope
    max_abs_v: float
    max_abs_i: float | None
    current: str


def node_drives(ctx: RuleContext) -> list[NodeDrive]:
    """Every node the plan's envelope channels drive, in channel order: an MFCMU channel its High side (|DC| + the
    AC peak, the nominal AC current) and its Low side (the bridge's virtual ground at 0 V, EX p319 (4-25), carrying the
    same current); any other channel its own node with ``current_bound``."""
    drives: list[NodeDrive] = []
    for channel, entry in envelope_items(ctx):
        module = ctx.station.module_for_channel(channel)
        if role_function(ctx, entry.role, entry) == "cmu_high" or (module is not None and module.type == "MFCMU"):
            label = f"nominal AC current {entry.max_abs_i:g} A" if entry.max_abs_i is not None else ""
            drives.append(NodeDrive(node(channel, "H"), channel, entry, entry.max_abs_v, entry.max_abs_i, label))
            drives.append(NodeDrive(node(channel, "L"), channel, entry, 0.0, entry.max_abs_i, label))
            continue
        current, label = current_bound(ctx, entry, module)
        drives.append(NodeDrive(node(channel), channel, entry, entry.max_abs_v, current, label))
    return drives


def current_bound(ctx: RuleContext, entry: ChannelEnvelope, module: ModuleSlot | None) -> tuple[float | None, str]:
    """``(worst |I|, how)`` one channel can drive: ``None`` for a source without compliance; a forced current itself;
    for a voltage-forcing SMU its compliance plus ``OPPOSITE_POLARITY_FRACTION`` of the lowest range that covers it
    (pulse-only ranges count for a ``pulse_v`` role only, a DC role never uses them; ASU ranges never, which gives the
    smallest compliances the larger margin); any other module its booked current."""
    value = entry.max_abs_i
    if value is None:
        return None, ""
    function = role_function(ctx, entry.role, entry)
    if function in CURRENT_SOURCING_FUNCTIONS:
        return value, f"forced |I| {value:g} A"
    if module is None or module.type not in SMU_TYPES:
        return value, f"|Icomp| {value:g} A"
    ranges = [r.full_scale for r in module_spec(module.model).i_ranges
              if not r.requires_asu and (function == "pulse_v" or not r.pulse_only)
              and r.full_scale >= value * (1 - 1e-9)]
    full_scale = min(ranges) if ranges else value
    bound = value + OPPOSITE_POLARITY_FRACTION * full_scale
    return bound, (f"|Icomp| {value:g} A + {OPPOSITE_POLARITY_FRACTION * 100:g} % of the {full_scale:g} A range "
                   "(opposite polarity, EX p354 (4-60))")


def node_pads(ctx: RuleContext, item: Node) -> list[tuple[str, DutTerminal | None]]:
    """The DUT pads on ``item`` under this plan with their envelopes (``None`` when the DUT profile does not describe
    one, or there is no DUT profile), sorted by terminal name."""
    terminals = plan_pads(ctx).get(item, [])
    return [(t, ctx.dut.terminals.get(t) if ctx.dut is not None else None) for t in terminals]


def hard_limit_v(ctx: RuleContext, env: RuleEnv) -> tuple[float, str]:
    """``(limit, source)`` of the |V| hard limit: the policy value, never above the code ceiling."""
    value = ctx.policy.hard_limits.max_abs_voltage_v
    if value <= HARD_CEILING_V:
        return value, env.policy("hard_limits.max_abs_voltage_v")
    return HARD_CEILING_V, env.code(CEILING_V_SYMBOL)


def hard_limit_a(ctx: RuleContext, env: RuleEnv) -> tuple[float, str]:
    """``(limit, source)`` of the |I| hard limit: the policy value, never above the code ceiling."""
    value = ctx.policy.hard_limits.max_abs_compliance_a
    if value <= HARD_CEILING_A:
        return value, env.policy("hard_limits.max_abs_compliance_a")
    return HARD_CEILING_A, env.code(CEILING_A_SYMBOL)


def source_plan_of(ctx: RuleContext) -> tuple[SourcePlan, str | None]:
    """The plan's ``SourcePlan`` (``plan.program["sources"]``) and why it does not validate (``None`` = it does;
    an invalid one comes back empty)."""
    try:
        return source_plan(ctx.plan.program), None
    except ValidationError as exc:
        first = exc.errors()[0] if exc.errors() else {"msg": str(exc), "loc": ()}
        where = ".".join(str(p) for p in first.get("loc", ()))
        return SourcePlan(), f"{where}: {first['msg']}" if where else str(first["msg"])


@dataclass(frozen=True)
class PlanRoute:
    """One switch route of the plan and where the plan names it (``envelope.routes``, a phase or a role binding)."""

    route: Route
    where: str


def plan_routes(ctx: RuleContext) -> list[PlanRoute]:
    """Every switch route the plan names: the allowed routes, the routes of every phase, the roles' ``via``."""
    found = [PlanRoute(r, "envelope.routes") for r in sorted(ctx.plan.envelope.routes, key=Route.sort_key)]
    for phase, routes in sorted(ctx.plan.routes_by_phase.items()):
        found.extend(PlanRoute(r, f"routes_by_phase.{phase}[{i}]") for i, r in enumerate(routes))
    for role, bound in sorted(ctx.plan.binding.roles.items()):
        if bound.via is not None:
            found.append(PlanRoute(bound.via, f"binding.roles.{role}.via"))
    return found


def is_real(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def range_text(spec: ParamSpec) -> str:
    assert spec.range is not None
    return f"{spec.range[0]:g}..{spec.range[1]:g}"


def param_problem(spec: ParamSpec, value: object) -> tuple[str, str, object, object] | None:
    """``(problem, spec field, observed, limit)`` when ``value`` does not match ``spec``, else ``None``."""
    if spec.type == "bool":
        return None if isinstance(value, bool) else ("is not a bool", "type", repr(value), "bool")
    if spec.type == "enum":
        choices = spec.choices or []
        if isinstance(value, str) and value in choices:
            return None
        return "is not one of the choices", "choices", repr(value), ", ".join(choices)
    if spec.type == "file":
        if file_param_origin(value) is not None:
            return None
        if isinstance(value, str) and "\\" in value:  # a Windows spelling: the plan names files with / only
            return ("uses \\ separators; name the CSV with / (as on every OS)", "type", repr(value),
                    "recipes/waveforms/<name>.csv or work/waveforms/<name>.csv")
        return ("is not a CSV path under recipes/waveforms/ or work/waveforms/", "type", repr(value),
                "recipes/waveforms/<name>.csv or work/waveforms/<name>.csv")
    if spec.type == "int":
        if not (isinstance(value, int) and not isinstance(value, bool)):
            return "is not an integer", "type", repr(value), "int"
        values: list[float] = [value]
    elif spec.type == "float":
        if not is_real(value):
            return "is not a finite number", "type", repr(value), "float"
        values = [value]  # type: ignore[list-item]
    else:
        if not (isinstance(value, list) and value and all(is_real(v) for v in value)):
            return "is not a non-empty list of finite numbers", "type", repr(value), "float_list"
        values = list(value)
    if spec.range is not None:
        low, high = spec.range
        outside = [v for v in values if not low <= v <= high]
        if outside:
            return "lies outside the recipe range", "range", outside[0], range_text(spec)
    return None


def setting_value(role: RoleSpec, key: str, params: Mapping[str, Quantity]) -> object:
    """A role setting with ``$param`` references resolved (``None`` when absent or unresolvable)."""
    raw = role.settings.get(key)
    if isinstance(raw, str) and raw.startswith("$"):
        quantity = params.get(raw[1:])
        return None if quantity is None else quantity.value
    return raw


def scalar(value: object) -> str | int | float | bool | None:
    if value is None or isinstance(value, str | bool | int | float):
        return value  # type: ignore[return-value]
    return repr(value)


def measure_range_a(role: RoleSpec, params: Mapping[str, Quantity]) -> object:
    """The current measurement range a role asks for (full scale in A): ``irange`` when given, else the 1 pA range
    when ``asu_1pa`` is true, else ``None`` (auto); unchecked (R-ASU-01 judges it). An ``irange`` enum token maps to
    its full scale (``CURRENT_RANGE_TOKENS``); ``auto`` counts as no ``irange``; any other text is returned as given,
    so R-ASU-01 blocks it."""
    explicit = setting_value(role, MEASURE_RANGE_SETTING, params)
    if isinstance(explicit, str):
        explicit = None if explicit == AUTO_RANGE else CURRENT_RANGE_TOKENS.get(explicit, explicit)
    if explicit is not None:
        return explicit
    asu = setting_value(role, ASU_1PA_SETTING, params)
    if asu is None or asu is False:
        return None
    return ASU_1PA_FULL_SCALE_A if asu is True else asu
