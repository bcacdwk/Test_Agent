"""SMU conditioning (WP7.7; blueprint v2 1.2 "ranging RI/RV/RM; ADC AAD/AIT/AV/AZ; FL/SSR", 2.5 smu builders): the
driver operations ``set_filter``/``set_series_resistor`` check the channel allowlist (they change the output path),
``set_adc_zero``/``set_averaging``/``set_range_mode``/``clear_sweep_sources`` change no output, and the simulator keeps
the settings with the manual's parameter domains (``tests/sim/test_smu_conditioning.py``; golden strings:
``tests/fixtures/flex/smu/builders.yaml``, checked by ``test_driver_spot_asu.py``)."""

from __future__ import annotations

import pytest

from b1500_test_agent.driver.b1500 import B1500Driver
from b1500_test_agent.driver.guard import EnvelopeViolation, OutputGuard
from b1500_test_agent.models.plan import ChannelEnvelope, CompiledEnvelope, MainframeSettings
from tests.unit.driver_helpers import SpyTransport

pytestmark = pytest.mark.smu

ENVELOPE = CompiledEnvelope(channels={3: ChannelEnvelope(role="gate", max_abs_v=2.0, max_abs_i=1e-3),
                                      4: ChannelEnvelope(role="drain", max_abs_v=1.0, max_abs_i=1e-3)})


def _driver(*, guard: bool = True) -> tuple[B1500Driver, SpyTransport]:
    spy = SpyTransport()
    return B1500Driver(spy, OutputGuard(ENVELOPE) if guard else None), spy  # type: ignore[arg-type]


def test_filter_and_series_resistor_need_the_channel_allowlist() -> None:
    driver, spy = _driver()
    driver.set_filter(True, [3, 4])
    driver.set_series_resistor(3, True)
    assert spy.sent == ["FL 1,3,4", "SSR 3,1"]
    with pytest.raises(EnvelopeViolation, match="not in the plan allowlist"):
        driver.set_series_resistor(5, True)
    with pytest.raises(EnvelopeViolation, match="not in the plan allowlist"):
        driver.set_filter(False, [3, 5])
    with pytest.raises(ValueError, match="needs the channels"):
        driver.set_filter(True, [])
    assert spy.sent == ["FL 1,3,4", "SSR 3,1"]  # nothing refused reached the transport
    unguarded, spy2 = _driver(guard=False)
    with pytest.raises(EnvelopeViolation) as caught:
        unguarded.set_series_resistor(3, False)
    assert caught.value.reason == "no_guard" and spy2.sent == []


def test_adc_and_ranging_settings_need_no_guard() -> None:
    driver, spy = _driver(guard=False)
    driver.set_adc_zero(True)
    driver.set_averaging(-2)
    driver.set_averaging(4, 1)
    driver.set_range_mode(3, 3, 60)
    driver.clear_sweep_sources()
    assert spy.sent == ["AZ 1", "AV -2", "AV 4,1", "RM 3,3,60", "WNCC"]


# -- the settings every run sets to their initial values first --------------------------------------------------------


def test_apply_settings_writes_the_initial_values_in_order_and_needs_the_allowlist() -> None:
    """``MainframeSettings`` (``PlanRecord.settings``): ``TM 1``; with SMUs ``AZ 0``, ``PAD 0``, ``HSS 0`` (an
    HP/MP/HRSMU among them), ``WAT 1/2`` at N 1 and offset 0; ``WAT 3`` with an MFCMU; per SMU ``SSR`` (series
    resistor channels), ``RM`` mode 1; one ``FL 0`` (PG p180 (2-92) Table 2-13, p548 (4-230))."""
    settings = MainframeSettings(smu=[3, 4], series_resistor=[4], response_mode=True, cmu=True)
    expected = ["TM 1", "AZ 0", "PAD 0", "HSS 0", "WAT 1,1,0", "WAT 2,1,0", "WAT 3,1,0", "SSR 4,0", "RM 3,1",
                "RM 4,1", "FL 0,3,4"]
    assert B1500Driver.settings_commands(settings) == expected
    driver, spy = _driver()
    driver.apply_settings(settings)
    assert spy.sent == expected
    unguarded, spy2 = _driver(guard=False)
    with pytest.raises(EnvelopeViolation) as caught:
        unguarded.apply_settings(settings)
    assert caught.value.reason == "no_guard" and spy2.sent == []
    other, spy3 = _driver()
    with pytest.raises(EnvelopeViolation, match="not in the plan allowlist"):
        other.apply_settings(MainframeSettings(smu=[3, 5]))
    assert spy3.sent == []  # nothing before every SMU passed the allowlist
    assert B1500Driver.settings_commands(MainframeSettings(cmu=True)) == ["TM 1", "WAT 3,1,0"]
    assert B1500Driver.settings_commands(MainframeSettings(smu=[6])) == [
        "TM 1", "AZ 0", "PAD 0", "WAT 1,1,0", "WAT 2,1,0", "RM 6,1", "FL 0,6"]  # an MC/HC/HVSMU: no SSR, no HSS


@pytest.mark.parametrize("fields", [{}, {"series_resistor": [3]}, {"smu": [3], "series_resistor": [4]},
                                    {"cmu": True, "response_mode": True}])
def test_mainframe_settings_name_smus_of_the_plan_only(fields: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        MainframeSettings.model_validate(fields)


def test_response_mode_wait_time_parallel_and_trigger_mode_change_no_output() -> None:
    driver, spy = _driver(guard=False)
    driver.set_response_mode(True)
    driver.set_wait_time(2, 0.5, 0.001)
    driver.set_parallel(True)
    driver.set_trigger_mode(1)
    assert spy.sent == ["HSS 1", "WAT 2,0.5,0.001", "PAD 1", "TM 1"]
