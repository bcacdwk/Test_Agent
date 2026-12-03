"""Helpers the SMU kinds share (``smu_staircase``, ``smu_spot``, ``smu_sampling``, ``smu_search``, ``smu_pulsed`` and
its ``pulsed_roles``, ``smu_qscv``): the ADC presets a recipe selects, the envelope and the drive of a sourcing role,
the limited auto ranging of the current-measuring roles and the one data block of a single-read acquisition.

Imports no kind module (the kinds import this one), so any kind module can be imported first.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import TYPE_CHECKING, ClassVar, Literal

from b1500_test_agent.catalog.kinds.ranging import RangeSetting, limited_range
from b1500_test_agent.catalog.schema import CompileError, RawAcquisition
from b1500_test_agent.driver import flex
from b1500_test_agent.driver.b1500 import RawBlock
from b1500_test_agent.errors import B1500Error
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.common import ErrorCode, StrictModel
from b1500_test_agent.models.measurement import Channel, Integration
from b1500_test_agent.models.plan import ChannelBinding, ChannelEnvelope, PlanRecord
from b1500_test_agent.models.recipe import Recipe, RoleFunction
from b1500_test_agent.models.station import InstrumentError
from b1500_test_agent.rules.builtin import COMPLIANCE_SETTING, VOLTAGE_COMPLIANCE_SETTING, interlock_errors

if TYPE_CHECKING:
    from b1500_test_agent.session.transaction import Transaction

Source = Literal["V", "I"]
"""What an SMU role forces: a voltage (``V``) or a current (``I``)."""

SWEEP_FUNCTIONS: dict[str, Source] = {"sweep_v": "V", "sweep_i": "I"}
"""Sweep role functions and what they force (``WV``/``WI``; further sweep roles: ``WNX``)."""

SYNC_FUNCTIONS: dict[str, Source] = {"sync_v": "V", "sync_i": "I"}
"""Synchronous sweep role functions (``WSV``/``WSI``, MM 2)."""

BIAS_FUNCTIONS: dict[str, Source] = {"bias_v": "V", "bias_i": "I"}
"""Constant bias role functions (``DV``/``DI``)."""

COMP_SETTINGS: dict[Source, str] = {"V": COMPLIANCE_SETTING, "I": VOLTAGE_COMPLIANCE_SETTING}
"""Compliance setting of a source role: ``icomp`` (A) for a voltage source, ``vcomp`` (V) for a current source."""

LEVEL_SETTINGS: dict[Source, str] = {"V": "v", "I": "i"}
"""Level setting of a bias role: ``v`` (V) for ``bias_v``, ``i`` (A) for ``bias_i``."""

ESTIMATE_LINE_HZ = 50.0
"""Line frequency assumed for estimates (50 Hz gives the longer PLC, so the estimate is conservative)."""

ESTIMATE_HS_SAMPLES_PER_PLC = 128
"""High-speed ADC samples per power-line cycle assumed for estimates (same convention as the simulator)."""

ESTIMATE_HR_AUTO_S = 2.5e-3
ESTIMATE_HR_MANUAL_S = 80e-6
SETUP_OVERHEAD_S = 1.0
"""Fixed allowance for setup commands and the data transfer in the duration estimate."""

READ_TIMEOUT_MARGIN_S = 10.0

RANGING_ALLOWANCE_S = 1.0 / ESTIMATE_LINE_HZ
"""Read-timeout allowance per reading whose time the estimate cannot know (``unknown_time_channels``), on top of
``2 x estimate + 10 s``: the estimate counts integration time only, while range changes of an auto or limited-auto
ranged channel add an overhead that "depends on the measurement condition, and cannot be specified" (EX p363 (4-69);
auto ranging makes measurements take longer, EX p572 (10-6)) and the high-speed ADC in auto mode averages an
"initial averaging" the instrument sets (PG p358 (4-40)). Neither manual gives a number, so this is a host-side
margin, not an instrument figure: one power-line cycle at the estimate's line frequency per such reading. It only
delays the detection of a hung measurement (the estimate, the summary and the run mode do not use it).
TODO(verify)[L2.A3, L4.A4]: set it from the measured sweep time against the estimate (auto vs fixed ranging, short
and medium integration, 101 and 1001 points)."""


class AcquisitionError(B1500Error):
    """The instrument reported an error during setup (``ERRX?`` not empty before ``XE``); nothing was triggered."""

    code: ClassVar[ErrorCode] = "instrument_error"

    def __init__(self, message: str, errors: list[InstrumentError]) -> None:
        self.errors = list(errors)
        super().__init__(message)


class MeasureColumn(StrictModel):
    """One measured channel: its role and quantity (in ``MM`` order = data order of each step)."""

    channel: Channel
    role: str
    quantity: Literal["I", "V"]


class BiasOutput(StrictModel):
    """A constant DC output held during the sweep (bias, grounded SMU or measure-only SMU): ``source`` ``V``
    (``DV`` at ``level`` volts, compliance ``comp`` in A) or ``I`` (``DI`` at ``level`` amperes, compliance ``comp``
    in V)."""

    role: str
    channel: Channel
    source: Source = "V"
    level: float
    comp: float

    @property
    def column(self) -> str:
        """Its source column, ``<role>_V`` or ``<role>_I``."""
        return f"{self.role}_{self.source}"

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


def norm_channel(channel: int) -> int:
    """Canonical channel number: slot ``n`` (1-10) is ``n*100+1``."""
    return channel * 100 + 1 if channel <= 10 else channel


def measurement_time_s(integration: Integration) -> float:
    """Estimated time of one measurement with ``integration`` (PG Table 4-21 conventions; estimate only)."""
    plc = 1.0 / ESTIMATE_LINE_HZ
    if integration.mode == "plc":
        return integration.n * plc
    if integration.adc == "high_resolution":
        return integration.n * (ESTIMATE_HR_AUTO_S if integration.mode == "auto" else ESTIMATE_HR_MANUAL_S)
    return integration.n * plc / ESTIMATE_HS_SAMPLES_PER_PLC


def unknown_time_channels(integration: Integration, measured: Sequence[int], fixed: Collection[int] = ()) -> int:
    """How many of the ``measured`` channels take a time the estimate cannot know (``RANGING_ALLOWANCE_S``): all of
    them with the high-speed ADC in auto mode, else those not on a fixed measurement range (``fixed``: channels
    with one; auto and limited-auto ranging change ranges while they measure)."""
    if integration.adc == "high_speed" and integration.mode == "auto":
        return len(measured)
    pinned = {norm_channel(ch) for ch in fixed}
    return sum(1 for ch in measured if norm_channel(ch) not in pinned)


def read_timeout_s(duration_s: float, unknown_readings: int = 0) -> float:
    """Timeout of a measurement read: ``2 x estimate + 10 s`` (blueprint 7) plus ``RANGING_ALLOWANCE_S`` per reading
    whose time the estimate cannot know (``unknown_readings``: steps x ``unknown_time_channels``)."""
    return round(2.0 * duration_s + READ_TIMEOUT_MARGIN_S + unknown_readings * RANGING_ALLOWANCE_S, 6)


def drain_or_raise(tx: Transaction, stage: str) -> None:
    """Drain ``ERRX?``; an interlock error (202/203) or any other error aborts before anything is triggered."""
    errors = tx.driver.errors(drain=True)
    if not errors:
        return
    listed = ", ".join(f"{e.code} {e.message}".strip() for e in errors)
    if interlock_errors(errors):
        raise AcquisitionError(f"interlock refused the setup after {stage} ({listed}); aborted", errors)
    raise AcquisitionError(f"instrument reported errors after {stage} ({listed}); aborted before XE", errors)


def apply_plan_settings(tx: Transaction, plan: PlanRecord) -> None:
    """The first step of every kind's ``acquire``: the plan's ``settings`` (the settings that outlive a transaction:
    an earlier run, EasyEXPERT or a lab script may have changed them) to their initial values
    (``B1500Driver.apply_settings``; their writes head the plan's FLEX preview), then the ``ERRX?`` gate. Nothing for
    a plan without settings (no SMU and no MFCMU)."""
    if plan.settings is None:
        return
    tx.driver.apply_settings(plan.settings)
    drain_or_raise(tx, "setting the mainframe's persistent settings")
    tx.mark("persistent settings at their initial values")


def force_bias(tx: Transaction, bias: BiasOutput) -> None:
    """``DV`` or ``DI`` of one constant output through the guarded driver."""
    if bias.source == "V":
        tx.driver.force_v(bias.channel, bias.level, icomp=bias.comp)
    else:
        tx.driver.force_i(bias.channel, bias.level, vcomp=bias.comp)


def bias_command(bias: BiasOutput) -> str:
    """The FLEX text ``force_bias`` writes (for the preview)."""
    build = flex.dv if bias.source == "V" else flex.di
    return build(bias.channel, 0, bias.level, bias.comp)


def source_values(start: float, stop: float, points: int, scale: str, double: bool) -> list[float]:
    """Staircase output values: linear steps, or log steps ``start·(stop/start)^(k/(n-1))``, single or double (there
    and back); a log source with ``start`` = ``stop`` stays constant."""
    if points == 1:
        forward = [start]
    elif scale == "linear":
        forward = [start + (stop - start) * i / (points - 1) for i in range(points)]
    else:
        forward = [start * (stop / start) ** (i / (points - 1)) for i in range(points)]
    return forward + forward[::-1] if double else forward
