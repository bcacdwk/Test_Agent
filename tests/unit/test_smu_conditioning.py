"""The settings every run first sets to their initial values (``apply_settings``, ``settings_commands``)."""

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
