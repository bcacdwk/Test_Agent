"""Recipe schema: parameters, roles, quality criteria, default analyses and the recipe.

A recipe is registry source YAML under ``recipes/``; the registry computes ``sha256`` at load. Role ``settings``
values may reference parameters as ``$name`` (no other expression language). A ``file`` parameter names a CSV under
``recipes/waveforms/`` (library) or ``work/waveforms/`` (ad-hoc, always confirmed as ``adhoc_recipe``); the planner
records its sha256 in the plan.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Annotated, Any, Final, Literal

from pydantic import Field, JsonValue, model_validator

from b1500_test_agent.models.analysis import Identifier, Provenance, TrustPolicy, Unit
from b1500_test_agent.models.common import ConfirmReason, Sha256Hex, StrictModel, ValidationStatus
from b1500_test_agent.models.routing import SwitchInput
from b1500_test_agent.models.station import SMU_TYPES, ModuleType, StationProfile, cmu_side, scuu_side, switch_target

RecipeId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")]
"""Dotted recipe id, e.g. ``mosfet.idvg``, ``generic.smu_staircase``, ``system.self_test``."""

PARAM_REF = re.compile(r"^\$([a-z][a-z0-9_]{0,63})$")
"""A role-setting value that references a recipe parameter, e.g. ``$vg_start``."""

RoleFunction = Literal[
    "sweep_v", "bias_v", "step_v", "ground", "measure_only",
    "sweep_i", "bias_i", "step_i", "sync_v", "sync_i", "pulse_v", "pgu", "wgfmu", "cmu_high", "cmu_low",
]  # fmt: skip
"""What a recipe role does on its channel: SMU sweep, bias or host-stepped list of V or I, 0 V reference,
measurement only, synchronous sweep (``WSV``/``WSI``), SMU pulse; HV-SPGU output; WGFMU channel; MFCMU High/Low."""

SMU_FUNCTIONS: Final[frozenset[str]] = frozenset({
    "sweep_v", "bias_v", "step_v", "ground", "measure_only", "sweep_i", "bias_i", "step_i", "sync_v", "sync_i",
    "pulse_v",
})  # fmt: skip
"""Role functions served by an SMU."""

FUNCTION_INPUT: Final[dict[str, SwitchInput]] = {
    **{f: "smu" for f in sorted(SMU_FUNCTIONS)}, "pgu": "pgu", "wgfmu": "wgfmu", "cmu_high": "cmu", "cmu_low": "cmu",
}  # fmt: skip
"""The instrument resource behind each role function: the switch input a role needs through a switch."""

FUNCTION_MODULE_TYPES: Final[dict[str, frozenset[str]]] = {
    **{f: SMU_TYPES for f in sorted(SMU_FUNCTIONS)}, "pgu": frozenset({"HVSPGU"}), "wgfmu": frozenset({"WGFMU"}),
    "cmu_high": frozenset({"MFCMU"}), "cmu_low": frozenset({"MFCMU"}),
}  # fmt: skip
"""Module types that can serve each role function (``RoleSpec.module_types`` must be a subset)."""

CMU_SIDES: Final[dict[str, Literal["H", "L"]]] = {"cmu_high": "H", "cmu_low": "L"}
"""MFCMU side of each MFCMU role function (pin-map target ``<channel>H`` / ``<channel>L``)."""

RoleBinding = Literal["terminal", "cmu_side"]
"""How a recipe role finds its pin-map terminal: ``terminal`` = the terminal of the same name (every DUT role);
``cmu_side`` = the terminal wired to the role's MFCMU side, whatever its name (correction recipes run with the C-V
pin map they correct, R-CORR-01)."""


def target_cmu_side(target: object, station: StationProfile | None = None) -> Literal["H", "L"] | None:
    """The MFCMU side a pin-map target reaches: ``H``/``L`` for ``"7H"``/``"7L"`` or, with the station profile, an
    SCUU output (output 1 is CMUH, output 2 CMUL, PG p520 (4-202)); else ``None``."""
    side = cmu_side(target)
    if side is not None:
        return side[1]
    ref = switch_target(target)
    switch = station.switch(ref[0]) if ref is not None and station is not None else None
    port = switch.ports.get(ref[1]) if switch is not None and ref is not None and switch.kind == "scuu" else None
    cmu = port.inputs.get("cmu") if port is not None else None
    return scuu_side(cmu, port.index) if cmu is not None and port is not None else None


def side_terminals(function: str, terminals: Mapping[str, object],
                   station: StationProfile | None = None) -> list[str]:
    """The pin-map terminals (sorted) wired to the MFCMU side of role ``function``; ``[]`` for a non-MFCMU role."""
    side = CMU_SIDES.get(function)
    if side is None:
        return []
    return sorted(name for name, target in terminals.items() if target_cmu_side(target, station) == side)


COMPLIANCE_FREE_FUNCTIONS: Final[frozenset[str]] = frozenset({"pgu", "wgfmu"})
"""Sources without a compliance (50 Ohm outputs): no current limit in their envelope; R-PULSE-*/R-SPGU-01/R-WG-*
bound them instead."""

RecipeFamily = Literal["smu", "cmu", "spgu", "wgfmu", "nvm", "reliability", "system"]
"""Recipe family = card folder; ``list_recipes`` filters by it."""

FILE_PARAM_DIRS: Final[dict[str, Literal["library", "work"]]] = {
    "recipes/waveforms/": "library", "work/waveforms/": "work",
}  # fmt: skip
"""Allowed homes of a ``file`` parameter's CSV: the committed library and the agent's ad-hoc folder."""

FILE_PARAM_MAX_BYTES: Final = 1_048_576
"""Largest ``file`` parameter CSV (1 MiB)."""

_FILE_SEGMENT = r"[A-Za-z0-9_-][A-Za-z0-9_.-]*"
FILE_PARAM_PATTERN = re.compile(rf"^(recipes|work)/waveforms/({_FILE_SEGMENT}/)*{_FILE_SEGMENT}\.csv$")
"""A ``file`` parameter value: ``{recipes,work}/waveforms/[<dir>/]<name>.csv`` (POSIX, no ``..``, not absolute)."""


def file_param_origin(value: object) -> Literal["library", "work"] | None:
    """``library`` or ``work`` for a well-formed ``file`` parameter value, else ``None``."""
    if not isinstance(value, str) or not FILE_PARAM_PATTERN.match(value):
        return None
    return next(origin for prefix, origin in FILE_PARAM_DIRS.items() if value.startswith(prefix))


def _is_real(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


class ParamSpec(StrictModel):
    """One recipe parameter. ``range`` is the hard recipe envelope (R-PARAM-01); ``recommended`` an example window,
    not a device recommendation; ``default`` ``None`` = required. A ``file`` default names a library CSV only."""

    type: Literal["float", "int", "bool", "enum", "float_list", "file"] = "float"
    unit: Unit | None = None
    default: Any = None
    recommended: tuple[float, float] | None = None
    range: tuple[float, float] | None = None
    choices: list[str] | None = None
    doc: str = ""

    @model_validator(mode="after")
    def _consistent(self) -> ParamSpec:
        numeric = self.type in ("float", "int", "float_list")
        for name, window in (("range", self.range), ("recommended", self.recommended)):
            if window is not None:
                if not numeric:
                    raise ValueError(f"A {self.type} parameter takes no {name}.")
                if window[0] > window[1]:
                    raise ValueError(f"{name} must be [low, high].")
        if (
            self.recommended is not None
            and self.range is not None
            and not (self.range[0] <= self.recommended[0] and self.recommended[1] <= self.range[1])
        ):
            raise ValueError("recommended must lie inside range.")
        if self.unit is not None and not numeric:
            raise ValueError(f"A {self.type} parameter has no unit.")
        if (self.choices is not None) != (self.type == "enum"):
            raise ValueError("choices are required for enum parameters and allowed only there.")
        if self.choices is not None and (not self.choices or len(set(self.choices)) != len(self.choices)):
            raise ValueError("choices must be a non-empty list without duplicates.")
        if self.default is not None:
            self._check_default()
        return self

    def _check_default(self) -> None:
        value = self.default
        if self.type == "bool":
            ok = isinstance(value, bool)
        elif self.type == "enum":
            ok = isinstance(value, str) and value in (self.choices or [])
        elif self.type == "int":
            ok = isinstance(value, int) and not isinstance(value, bool)
        elif self.type == "float":
            ok = _is_real(value)
        elif self.type == "file":
            ok = file_param_origin(value) == "library"
        else:
            ok = isinstance(value, list) and all(_is_real(v) for v in value)
        if not ok:
            expected = "a recipes/waveforms/<name>.csv path" if self.type == "file" else f"type {self.type}"
            raise ValueError(f"default {value!r} does not match {expected}.")
        if self.range is not None:
            values = value if isinstance(value, list) else [value]
            if any(not self.range[0] <= v <= self.range[1] for v in values):
                raise ValueError(f"default {value!r} lies outside range {list(self.range)}.")


class RoleSpec(StrictModel):
    """One DUT role of a recipe (``gate``, ``drain`` ...), bound to a pin-map terminal (``RoleBinding``).

    ``module_types`` must fit the function (``FUNCTION_MODULE_TYPES``); R-PIN-01 refuses the GNDU for anything but a
    plain ``ground`` role.
    """

    function: RoleFunction
    measure: list[Literal["I", "V"]] = Field(default_factory=list)
    module_types: list[ModuleType] = Field(default_factory=list)
    allow_gndu: bool = False
    optional: bool = False
    low_current: bool = False
    kelvin: bool = False
    """The role forces and senses on separate lines (4-wire). A 16440A selector's SMU path carries Force only (Sense
    open, PG p154 (2-66)), so a Kelvin role never reaches its terminal through a selector (R-ROUTE-01)."""
    settings: dict[str, str | float] = Field(default_factory=dict)
    bind: RoleBinding = "terminal"
    """``cmu_side``: the role drives the MFCMU path the pin map lands (correction recipes); R-DUT-01 needs no DUT
    profile for it (the probes are lifted, shorted or on a standard)."""
    terminal: Identifier | None = None
    """The pin-map terminal of a second role on one pad (e.g. ``gate_read: {terminal: gate}`` beside an HV-SPGU
    pulse through a selector; each role gets the route to its own resource). That terminal's DUT envelope bounds
    both roles; R-PIN-01 still allows one role per channel."""

    @model_validator(mode="after")
    def _consistent(self) -> RoleSpec:
        if len(set(self.measure)) != len(self.measure):
            raise ValueError("measure lists a quantity twice.")
        if self.bind == "cmu_side" and self.function not in CMU_SIDES:
            raise ValueError(f"only MFCMU roles (cmu_high, cmu_low) can bind by cmu_side, not {self.function}.")
        if self.terminal is not None and self.bind != "terminal":
            raise ValueError("terminal names the pin-map terminal of a bind: terminal role; a cmu_side role finds its "
                             "terminal by its MFCMU side.")
        if self.kelvin and self.function not in SMU_FUNCTIONS:
            raise ValueError(f"only SMU roles can be Kelvin roles, not {self.function}.")
        fitting = FUNCTION_MODULE_TYPES[self.function]
        wrong = sorted(set(self.module_types) - fitting)
        if wrong:
            raise ValueError(f"a {self.function} role cannot use {wrong}; module types: {sorted(fitting)}.")
        for key, value in self.settings.items():
            if isinstance(value, str) and value.startswith("$") and not PARAM_REF.match(value):
                raise ValueError(f"settings.{key}: {value!r} is not a valid $parameter reference.")
        return self

    def pin_terminal(self, name: str, terminals: Mapping[str, object],
                     station: StationProfile | None = None) -> str | None:
        """The pin-map terminal role ``name`` binds to (first one on its MFCMU side for ``cmu_side``), else ``None``."""
        if self.bind == "cmu_side":
            found = side_terminals(self.function, terminals, station)
            return found[0] if found else None
        own = self.terminal or name
        return own if own in terminals else None

    @property
    def resource(self) -> SwitchInput:
        """The instrument resource behind the role (``smu``, ``pgu``, ``wgfmu`` or ``cmu``)."""
        return FUNCTION_INPUT[self.function]

    def param_refs(self) -> set[str]:
        """Names of the recipe parameters referenced by ``$name`` in ``settings``."""
        refs = set()
        for value in self.settings.values():
            match = PARAM_REF.match(value) if isinstance(value, str) else None
            if match:
                refs.add(match.group(1))
        return refs


class QualityCriteria(TrustPolicy):
    """Recipe ``quality`` block: status-letter classes and the tolerated ``limited`` share in a fit window."""

    max_limited_fraction_in_fit: float = Field(default=0.05, ge=0, le=1)


class AnalysisSpec(StrictModel):
    """A default analysis run after acquisition, e.g. ``{method: vth_linear_extrapolation, options: {...}}``."""

    method: Identifier
    options: dict[str, JsonValue] = Field(default_factory=dict)


class Recipe(StrictModel):
    """A recipe; every executable action, self-test and self-calibration included, is one."""

    id: RecipeId
    version: int = Field(ge=1)
    title: str = Field(min_length=1)
    family: RecipeFamily
    kind: Identifier
    status: ValidationStatus
    card: str | None
    device_types: list[Identifier]
    roles: dict[Identifier, RoleSpec]
    params: dict[Identifier, ParamSpec]
    quality: QualityCriteria
    analysis_defaults: list[AnalysisSpec] = Field(default_factory=list)
    always_confirm: list[ConfirmReason] = Field(default_factory=list)
    provenance: Provenance
    sha256: Sha256Hex

    @model_validator(mode="after")
    def _references_resolve(self) -> Recipe:
        for role_name, role in self.roles.items():
            missing = sorted(role.param_refs() - set(self.params))
            if missing:
                raise ValueError(f"roles.{role_name}.settings reference undeclared parameters {missing}.")
        if len(set(self.always_confirm)) != len(self.always_confirm):
            raise ValueError("always_confirm lists a reason twice.")
        return self


class RecipeSummary(StrictModel):
    """One ``list_recipes`` index entry."""

    id: RecipeId
    title: str
    family: RecipeFamily
    kind: Identifier
    status: ValidationStatus
    card: str | None
    device_types: list[Identifier] = Field(default_factory=list)
