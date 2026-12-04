"""The cleanup zeroes every MFCMU the driver drove and has not initialised since (its ``CL``, a device clear), whatever
``LOP?`` reads: an MFCMU at 0 V DC bias with its AC level on may read ``00`` (Table 4-26, PG p446 (4-128))."""

from __future__ import annotations

import pytest

from b1500_test_agent.driver.b1500 import B1500Driver, CmuSignal
from b1500_test_agent.driver.guard import OutputGuard
from b1500_test_agent.models.plan import AcEnvelope, ChannelEnvelope, CompiledEnvelope
from b1500_test_agent.session.cleanup import run_cleanup
from b1500_test_agent.transport.sim import SimTransport
from tests.support.scenarios import load_scenario, noiseless
from tests.unit.driver_helpers import LOP_OFF, NO_ERROR, HwSpy, Recorder

pytestmark = pytest.mark.cmu

CMU = 7
ENVELOPE = CompiledEnvelope(channels={CMU: ChannelEnvelope(
    role="a", max_abs_v=2.0, max_abs_i=1e-3, function="cmu_high",
    ac=AcEnvelope(max_vrms=0.05, max_dc_v=2.0, f_min_hz=1e3, f_max_hz=1e6))})
LOP_CMU_40 = "LOP00,00,00,00,00,00,40,00,00,00"
AC_ONLY = CmuSignal(freq_hz=1e5, ac_vrms=0.03, dc_v=0.0)
"""AC level on, DC bias 0 V (the condition Table 4-26's code 40 does not name)."""


def driven(lop: str) -> tuple[HwSpy, B1500Driver]:
    spy = HwSpy(answers={"LOP?": lop, "ERRX?": NO_ERROR})
    driver = B1500Driver(spy, OutputGuard(ENVELOPE))  # type: ignore[arg-type]
    driver.enable([CMU])
    driver.apply_cmu_signal(CMU, AC_ONLY)
    spy.sent.clear()
    return spy, driver


@pytest.mark.parametrize("lop", [LOP_OFF, LOP_CMU_40], ids=["reads-00", "reads-40"])
def test_a_driven_mfcmu_gets_dcv_0_and_acv_0_whatever_lop_reads(lop: str) -> None:
    spy, driver = driven(lop)
    assert driver.zero_cmu() == [CMU]
    assert spy.sent == ["DCV 7,0", "ACV 7,0"]  # no LOP? asked: its answer would not decide anything
    assert driver.cmu_channels_in_use == []


@pytest.mark.parametrize("initialise", ["cl", "cl_all", "device_clear"])
def test_an_mfcmu_the_driver_initialised_is_not_zeroed_again(initialise: str) -> None:
    """``CL`` (of the MFCMU or of every channel) and a device clear leave the MFCMU at 0 V DC, 0 V rms with the output
    switch off (PG p378 (4-60), p175 (2-87)): ``DCV``/``ACV`` would only raise an instrument error."""
    spy, driver = driven(LOP_CMU_40)  # LOP? is not asked either way
    {"cl": lambda: driver.disconnect([CMU]), "cl_all": lambda: driver.disconnect(),
     "device_clear": driver.device_clear}[initialise]()
    spy.sent.clear()
    assert driver.zero_cmu() == [] and spy.sent == []


def test_cl_of_another_channel_keeps_the_mfcmu_in_the_record() -> None:
    spy, driver = driven(LOP_OFF)
    driver.disconnect([3])
    spy.sent.clear()
    assert driver.zero_cmu() == [CMU] and spy.sent == ["DCV 7,0", "ACV 7,0"]


def test_on_the_simulator_the_ac_level_is_off_before_cl_and_no_error_is_queued() -> None:
    transport = SimTransport(noiseless(load_scenario("capacitor_100p")), state_file=None)
    transport.open()
    driver = B1500Driver(transport, OutputGuard(ENVELOPE))
    driver.enable([CMU])
    driver.apply_cmu_signal(CMU, AC_ONLY)
    report = run_cleanup(driver, always_abort=False, emit=Recorder()).report
    log = [r.command for r in transport.instrument.command_log]
    assert log.index("ACV 7,0") < log.index("DZ") < log.index("CL") and "LOP?" not in log[log.index("ACV 7,0"):]
    assert report.verified == "sim_state" and report.errors == []
    state = transport.instrument.outputs()[CMU]
    assert (state.voltage, state.ac_vrms, state.output_on) == (0.0, 0.0, False)
