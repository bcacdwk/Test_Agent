"""Role resolution of kind ``smu_pulsed``: what each role of a pulsed recipe asks for, the measurement mode the roles
select and the timing they share.

Pulse roles (``pulse_v``): ``base`` (default 0), one of ``peak`` (a pulsed bias), ``values`` (peaks of a host list, one
trigger each; one role per recipe) or ``start``/``stop``/``points`` (a pulsed sweep; ``points`` 1 = a pulsed bias)
with ``mode`` and ``scale`` (log only in MM 28, PG error 226), ``icomp`` (R-COMP-01), ``width`` and ``period``
(required on the first pulse role), ``hold``, ``meas_time`` (``AIT 2,3``, default ``default_meas_time``), ``average``
(MM 27/28 ``MCPT``). Further pulse roles share the first one's timing (one width, no delay, PG Table 4-27, PDF 462).

Mode (PG Table 4-28, PDF 471): two or more declared pulse or measuring roles make a multi-channel pulsed measurement,
MM 28 when anything sweeps, else MM 27; otherwise MM 4 (the pulse role sweeps), MM 5 (a ``sweep_v``/``sweep_i``
staircase with a pulsed bias) or MM 3. The primary sweep's ``points``, ``mode``, ``scale`` hold for every sweeping
role.
"""

from __future__ import annotations

from typing import Literal

from b1500_test_agent.catalog.kinds._smu_common import BIAS_FUNCTIONS, SWEEP_FUNCTIONS, SYNC_FUNCTIONS, require_same
from b1500_test_agent.catalog.schema import CompileError, choice, finite_number, integer, setting_value
from b1500_test_agent.driver import flex
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.common import StrictModel
from b1500_test_agent.models.recipe import Recipe, RoleSpec

PULSE_FUNCTION = "pulse_v"
PULSED_FUNCTIONS = frozenset({PULSE_FUNCTION, *SWEEP_FUNCTIONS, *SYNC_FUNCTIONS, *BIAS_FUNCTIONS, "ground",
                              "measure_only"})
"""Role functions kind ``smu_pulsed`` executes."""

STEP_SETTINGS = ("points", "mode", "scale")
"""Sweep-step settings of the primary sweep; other sweeping roles repeat them only with the same values."""

MAX_HOST_VALUES = 1001
"""Most values of a host list of pulse levels (R-RUN-01 bounds the points and duration on top)."""

MAX_MEAS_TIME_S = 0.02
"""Longest default measurement time (``AIT 2,3`` range 2 us to 20 ms, PDF 359)."""


class PulseRole(StrictModel):
    """A resolved pulse role: base, the peak(s) or sweep, compliance."""

    name: str
    base: float
    peak: float | None = None
    values: list[float] | None = None
    start: float | None = None
    stop: float | None = None
    icomp: float

    @property
    def sweeping(self) -> bool:
        return self.start is not None

    def levels(self) -> list[float]:
        """Every level the role outputs (base first)."""
        tops = self.values if self.values is not None else (
            [self.peak] if self.peak is not None else [self.start, self.stop])
        return [self.base, *(float(v) for v in tops if v is not None)]


class Timing(StrictModel):
    """The shared pulse timing (first pulse role)."""

    width: float
    period: float
    hold: float = 0.0
    meas_time: float
    average: int = 1


class Steps(StrictModel):
    """Sweep steps of the primary sweep."""

    points: int = 1
    double: bool = False
    scale: Literal["linear", "log"] = "linear"


def default_meas_time(width: float) -> float:
    """The pulsed ADC's default measurement time: half the pulse width, at most 20 ms, on the 2 us grid."""
    meas = min(width * 0.5, MAX_MEAS_TIME_S)
    return max(flex.PULSE_WIDTH_GRID_S, round(meas / flex.PULSE_WIDTH_GRID_S) * flex.PULSE_WIDTH_GRID_S)


def check_roles(kind_id: str, recipe: Recipe) -> tuple[list[str], list[str], list[str]]:
    """Pulse, sweep and synchronous role names (recipe order) after the role-function checks."""
    pulses = [n for n, r in recipe.roles.items() if r.function == PULSE_FUNCTION]
    sweeps = [n for n, r in recipe.roles.items() if r.function in SWEEP_FUNCTIONS]
    syncs = [n for n, r in recipe.roles.items() if r.function in SYNC_FUNCTIONS]
    if not pulses:
        raise CompileError(f"{kind_id} needs a pulse_v role; recipe {recipe.id} has none")
    other = sorted(f"{n} ({r.function})" for n, r in recipe.roles.items() if r.function not in PULSED_FUNCTIONS)
    if other:
        raise CompileError(f"{kind_id} cannot execute role(s) {', '.join(other)}; it supports "
                           f"{', '.join(sorted(PULSED_FUNCTIONS))} (DC host steps: smu_stepped)")
    if len(pulses) + len(sweeps) > flex.MCP_MAX_SOURCE:
        raise CompileError(f"{kind_id}: {len(pulses) + len(sweeps)} pulse and sweep roles exceed the "
                           f"{flex.MCP_MAX_SOURCE} sources of a multi-channel pulsed sweep (PG p465 (4-147))")
    if len(syncs) > 1:
        raise CompileError(f"{kind_id}: at most one synchronous role, recipe {recipe.id} has {syncs}")
    for name in pulses:
        role = recipe.roles[name]
        if role.measure and len(role.measure) > 1:
            raise CompileError(f"role {name} measures {role.measure}; one quantity per channel")
    return pulses, sweeps, syncs


def is_multi(recipe: Recipe, pulses: list[str]) -> bool:
    """Multi-channel pulsed (MM 27/28): two or more pulse roles or two or more measuring roles are declared."""
    measuring = [n for n, r in recipe.roles.items() if r.measure]
    return len(pulses) >= 2 or len(measuring) >= 2


def pulse_role(name: str, role: RoleSpec, params: dict[str, Quantity]) -> PulseRole:
    """The levels of pulse role ``name`` (module docstring)."""
    base = finite_number(setting_value(role, "base", params, 0.0), f"{name}.base")
    icomp = finite_number(setting_value(role, "icomp", params), f"{name}.icomp")
    forms = [key for key in ("peak", "values", "start") if key in role.settings]
    if len(forms) != 1 or ("start" in role.settings) != ("stop" in role.settings):
        raise CompileError(f"{name}: give exactly one of peak, values or start/stop/points")
    if "peak" in role.settings:
        return PulseRole(name=name, base=base, peak=finite_number(setting_value(role, "peak", params), f"{name}.peak"),
                         icomp=icomp)
    if "values" in role.settings:
        listed = setting_value(role, "values", params)
        if not isinstance(listed, list) or not listed:
            raise CompileError(f"{name}.values must be a non-empty list of pulse levels, got {listed!r}")
        if len(listed) > MAX_HOST_VALUES:
            raise CompileError(f"{name}: {len(listed)} pulse levels exceed {MAX_HOST_VALUES}")
        return PulseRole(name=name, base=base,
                         values=[finite_number(v, f"{name}.values[{i}]") for i, v in enumerate(listed)], icomp=icomp)
    start = finite_number(setting_value(role, "start", params), f"{name}.start")
    stop = finite_number(setting_value(role, "stop", params), f"{name}.stop")
    points = integer(setting_value(role, "points", params, 1), f"{name}.points", 1)
    if points == 1:
        return PulseRole(name=name, base=base, peak=start, icomp=icomp)
    return PulseRole(name=name, base=base, start=start, stop=stop, icomp=icomp)


def timing(primary: str, roles: dict[str, RoleSpec], pulse_names: list[str], params: dict[str, Quantity]) -> Timing:
    """The first pulse role's timing; the others may repeat it only with the same values."""
    role = roles[primary]
    width = finite_number(setting_value(role, "width", params), f"{primary}.width")
    period = finite_number(setting_value(role, "period", params), f"{primary}.period")
    hold = finite_number(setting_value(role, "hold", params, 0.0), f"{primary}.hold")
    meas = finite_number(setting_value(role, "meas_time", params, default_meas_time(width)), f"{primary}.meas_time")
    average = integer(setting_value(role, "average", params, 1), f"{primary}.average", 1)
    if meas > width:
        raise CompileError(f"{primary}.meas_time {meas:g} s must fit inside the pulse width {width:g} s (the "
                           "measurement ends with the pulse)")
    own = {"period": period, "hold": hold, "meas_time": meas, "average": average, "width": width}
    require_same([n for n in pulse_names if n != primary], roles, params, own,
                 f"every pulse role shares the timing of {primary} (HR/MP/HPSMU pulse together, one width, PG p462 "
                 "(4-144)); remove the setting or use the same value")
    return Timing(width=width, period=period, hold=hold, meas_time=meas, average=average)


def steps(primary: str, roles: dict[str, RoleSpec], sweeping: list[str], params: dict[str, Quantity]) -> Steps:
    """The primary sweep's steps; other sweeping roles may repeat them only with the same values."""
    role = roles[primary]
    points = integer(setting_value(role, "points", params), f"{primary}.points", 1)
    mode = choice(setting_value(role, "mode", params, "single"), ("single", "double"), f"{primary}.mode")
    scale = choice(setting_value(role, "scale", params, "linear"), ("linear", "log"), f"{primary}.scale")
    require_same([n for n in sweeping if n != primary], roles, params,
                 {key: setting_value(role, key, params) for key in STEP_SETTINGS},
                 f"every sweep source follows the steps of {primary}; remove the setting")
    return Steps(points=points, double=mode == "double", scale=scale)  # type: ignore[arg-type]
