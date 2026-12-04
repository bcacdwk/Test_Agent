"""SMU measurement-setup models in physical units, mapped onto FLEX parameters (PG Ed. 15; PDF = physical page).

They check only what the command syntax allows; module capabilities, station inventory, policy limits and the
range-code mapping belong to ``rules/`` and ``driver/``.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AfterValidator, Field, model_validator

from b1500_test_agent.models.common import StrictModel

CHANNEL_NUMBERS: frozenset[int] = frozenset(
    [*range(1, 11), *(slot * 100 + sub for slot in range(1, 11) for sub in (1, 2))]
)
"""Valid ``chnum``: slot 1-10, or subchannel 1/2 of slot 1-10 as 101, 102 ... 1001, 1002 (PG Table 4-1, PDF 334)."""


def _check_channel(value: int) -> int:
    if value not in CHANNEL_NUMBERS:
        raise ValueError(f"Channel {value} is not a B1500 channel number (1-10, 101/102 ... 1001/1002).")
    return value


Channel = Annotated[int, AfterValidator(_check_channel)]
"""A ``chnum`` from PG Table 4-1; whether the station has a module there is checked against the inventory."""

AdcType = Literal["high_speed", "high_resolution"]
"""``AAD``/``AIT`` type 0 and 1 (PG PDF 351, 356); the pulsed-measurement ADC (type 2) is not modelled."""

AdcMode = Literal["auto", "manual", "plc"]
"""``AIT`` modes 0, 1 and 2 (PG PDF 357); mode 3 (measurement time) is not modelled."""

_AIT_N_MAX: dict[tuple[str, str], int] = {
    ("high_speed", "auto"): 1023,
    ("high_speed", "manual"): 1023,
    ("high_speed", "plc"): 100,
    ("high_resolution", "auto"): 127,
    ("high_resolution", "manual"): 127,
    ("high_resolution", "plc"): 100,
}
"""Upper bound of ``AIT`` coefficient N per ADC type and mode (PG Table 4-21, PDF 358-359); the lower bound is 1."""


class Integration(StrictModel):
    """SMU ADC type and integration, as sent by ``AAD`` and ``AIT`` (PG PDF 351, 356-359).

    ``n`` is the ``AIT`` coefficient: averaging samples (high-speed ADC), integration-time factor (high-resolution:
    auto N x initial time, manual N x 80 us), or power-line cycles (``plc``). Defaults are the initial settings.
    """

    adc: AdcType = "high_speed"
    mode: AdcMode = "auto"
    n: int = Field(default=1, ge=1, le=1023)

    @model_validator(mode="after")
    def _n_within_table_4_21(self) -> Integration:
        limit = _AIT_N_MAX[(self.adc, self.mode)]
        if self.n > limit:
            raise ValueError(f"AIT N for {self.adc} ADC in {self.mode} mode must be 1 to {limit}, got {self.n}.")
        return self


class Ranging(StrictModel):
    """Measurement ranging of one SMU channel, as sent by ``RI``/``RV`` (PG Table 4-3, PDF 337; RI PDF 501, RV PDF 503).

    ``range_value`` (A for ``quantity="I"``, V for ``"V"``) is the fixed range or the lowest limited-auto range; it
    is 0 exactly when ``mode="auto"``. The driver maps it to the FLEX range code.
    """

    quantity: Literal["V", "I"] = "I"
    mode: Literal["auto", "limited_auto", "fixed"] = "auto"
    range_value: float = Field(default=0.0, ge=0)

    @model_validator(mode="after")
    def _range_matches_mode(self) -> Ranging:
        if self.mode == "auto" and self.range_value != 0:
            raise ValueError("Auto ranging takes no range_value (use 0).")
        if self.mode != "auto" and self.range_value <= 0:
            raise ValueError(f"{self.mode} ranging needs a positive range_value.")
        return self


class SweepTiming(StrictModel):
    """Staircase-sweep timing in seconds, as sent by ``WT hold,delay[,Sdelay[,Tdelay[,Mdelay]]]`` (PG PDF 564-565).

    Unset parameters are 0 on the instrument. WT is not effective for pulsed measurements.
    """

    hold_s: float = Field(default=0.0, ge=0, le=655.35)
    delay_s: float = Field(default=0.0, ge=0, le=65.535)
    step_delay_s: float = Field(default=0.0, ge=0, le=1.0)
    trigger_delay_s: float = Field(default=0.0, ge=0)
    measure_delay_s: float = Field(default=0.0, ge=0, le=65.535)

    @model_validator(mode="after")
    def _trigger_delay_within_delay(self) -> SweepTiming:
        if self.trigger_delay_s > self.delay_s:
            raise ValueError("trigger_delay_s (Tdelay) must not exceed delay_s.")
        return self
