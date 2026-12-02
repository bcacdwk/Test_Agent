"""Helpers the SMU kinds share (``smu_staircase``, ``smu_spot``, ``smu_sampling``, ``smu_search``, ``smu_pulsed`` and
its ``pulsed_roles``, ``smu_qscv``): the ADC presets a recipe selects, the envelope and the drive of a sourcing role,
the limited auto ranging of the current-measuring roles and the one data block of a single-read acquisition.

Imports no kind module (the kinds import this one), so any kind module can be imported first.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Literal

from b1500_test_agent.catalog.kinds.ranging import RangeSetting, limited_range
from b1500_test_agent.catalog.schema import CompileError, RawAcquisition
from b1500_test_agent.driver.b1500 import RawBlock
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.measurement import Integration
from b1500_test_agent.models.plan import ChannelBinding, ChannelEnvelope
from b1500_test_agent.models.recipe import Recipe, RoleFunction

if TYPE_CHECKING:
    from b1500_test_agent.catalog.kinds.smu_staircase import MeasureColumn

Source = Literal["V", "I"]
"""What an SMU role forces: a voltage (``V``) or a current (``I``)."""

INTEGRATION_PARAM = "integration"
"""Recipe parameter that selects the ADC preset (enum ``short``/``medium``/``long``)."""

DEFAULT_PRESET = "medium"

INTEGRATION_PRESETS: dict[str, Integration] = {
    "short": Integration(adc="high_speed", mode="auto", n=1),
    "medium": Integration(adc="high_speed", mode="plc", n=1),
    "long": Integration(adc="high_speed", mode="plc", n=16),
}
"""ADC presets (``AAD``/``AIT``, PG PDF 351, 356-359): high-speed ADC, auto N=1 (fastest, noisiest); 1 power-line
cycle; 16 power-line cycles. The high-speed ADC exists on every SMU type, so presets never depend on the module."""


def adc_preset(params: Mapping[str, Quantity]) -> Integration:
    """The ADC preset the recipe parameter ``integration`` names (``DEFAULT_PRESET`` when the plan gives none).

    Raises:
        CompileError: If the value is not a preset name.
    """
    preset = params.get(INTEGRATION_PARAM)
    name = DEFAULT_PRESET if preset is None else preset.value
    if not isinstance(name, str) or name not in INTEGRATION_PRESETS:
        raise CompileError(f"{INTEGRATION_PARAM} must be one of {sorted(INTEGRATION_PRESETS)}, got {name!r}")
    return INTEGRATION_PRESETS[name]


def source_envelope(role: str, function: RoleFunction | str, source: Source, levels: list[float],
                    comp: float) -> ChannelEnvelope:
    """The envelope of a sourcing role: a voltage source bounds |V| by its levels and |I| by its compliance (and shows
    its first/last level); a current source bounds |I| by its levels and |V| by its compliance (and shows its
    first/last level)."""
    peak = max(abs(v) for v in levels)
    if source == "V":
        return ChannelEnvelope(role=role, max_abs_v=peak, max_abs_i=abs(comp), function=function,  # type: ignore[arg-type]
                               v_start=levels[0], v_stop=levels[-1])
    return ChannelEnvelope(role=role, max_abs_v=abs(comp), max_abs_i=peak, function=function,  # type: ignore[arg-type]
                           i_start=levels[0], i_stop=levels[-1])


def source_drive(source: Source, levels: list[float], comp: float) -> float:
    """The most current a sourcing role can push into the DUT: its current compliance (voltage source) or its largest
    forced current (current source); a grounded SMU returns at most the sum."""
    return abs(comp) if source == "V" else max(abs(v) for v in levels)


def current_ranges(recipe: Recipe, params: dict[str, Quantity], binding: ChannelBinding,
                   measure: list[MeasureColumn]) -> list[RangeSetting]:
    """``RI`` limited auto ranging of the current-measuring roles with ``irange``/``asu_1pa`` (``ranging.py``).

    Raises:
        CompileError: If a role sets a current range but does not measure I.
    """
    measures_i = {m.role for m in measure if m.quantity == "I"}
    found: list[RangeSetting] = []
    for name, role in recipe.roles.items():
        bound = binding.roles.get(name)
        if bound is None or bound.channel is None:
            continue
        ranged = limited_range(name, role, params, bound)
        if ranged is None:
            continue
        if name not in measures_i:
            raise CompileError(f"role {name} sets a current measurement range but does not measure I")
        found.append(ranged)
    return found


def single_block(raw: RawAcquisition, kind_id: str) -> RawBlock:
    """The data block of a kind that reads one block (its ``to_table``).

    Raises:
        ValueError: If the acquisition holds another number of blocks.
    """
    if len(raw.blocks) != 1:
        raise ValueError(f"{kind_id} expects one data block, got {len(raw.blocks)}")
    return raw.blocks[0]
