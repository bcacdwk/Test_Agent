"""The cleanup zeroes every MFCMU the transaction drove, whatever ``LOP?`` says (review-v3 T28, R2-3).

The only ``LOP?`` code of an MFCMU is ``40`` "MFCMU applies DC bias" (Table 4-26, PG p446 (4-128)). A module whose DC
bias is 0 V while its AC level is on may therefore read ``00``; the cleanup used to send ``DCV ch,0``/``ACV ch,0`` only
to MFCMUs whose code showed the switch on, so such a module reached ``CL`` with its AC signal still on. Now the driver
zeroes every MFCMU it drove and has not initialised since (its own ``CL``, ``*RST`` or a device clear: PG p378 (4-60),
p175 (2-87)) without asking ``LOP?``. On the parent commit the repros below send no ``DCV``/``ACV`` (``00``) or an
extra ``LOP?``.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from b1500_test_agent.driver.b1500 import B1500Driver, CmuSignal
from b1500_test_agent.driver.guard import OutputGuard
from b1500_test_agent.models.plan import AcEnvelope, ChannelEnvelope, CompiledEnvelope
from b1500_test_agent.session.cleanup import run_cleanup
from b1500_test_agent.transport.sim import SimTransport
from tests.support.scenarios import load_scenario, noiseless
from tests.unit.driver_helpers import SpyTransport

pytestmark = pytest.mark.cmu

CMU = 7
ENVELOPE = CompiledEnvelope(channels={CMU: ChannelEnvelope(
    role="a", max_abs_v=2.0, max_abs_i=1e-3, function="cmu_high",
    ac=AcEnvelope(max_vrms=0.05, max_dc_v=2.0, f_min_hz=1e3, f_max_hz=1e6))})
LOP_ALL_00 = "LOP" + ",".join(["00"] * 10)
LOP_CMU_40 = "LOP00,00,00,00,00,00,40,00,00,00"
NO_ERROR = '0,"No Error."'
UNT_NO_SPGU = ";".join(["B1517A,0", "B1517A,0", "B1511B,0", "B1511B,0", "0,0", "0,0", "B1520A,0"] + ["0,0"] * 3)
"""A mainframe with an MFCMU in slot 7 and no HV-SPGU (the cleanup reads ``UNT?`` once, then skips its SPGU step)."""

AC_ONLY = CmuSignal(freq_hz=1e5, ac_vrms=0.03, dc_v=0.0)
"""The T28 case: AC level on, DC bias 0 V (the condition Table 4-26's code 40 does not name)."""


class HwSpy(SpyTransport):
    """A hardware-like spy (backend visa: the cleanup verifies with ``LOP?``)."""

    backend = "visa"

    def __init__(self, lop: str) -> None:
        super().__init__(answers={"LOP?": lop, "ERRX?": NO_ERROR, "UNT?": UNT_NO_SPGU})


def driven(spy: SpyTransport) -> B1500Driver:
    driver = B1500Driver(spy, OutputGuard(ENVELOPE))  # type: ignore[arg-type]
    driver.enable([CMU])
    driver.apply_cmu_signal(CMU, AC_ONLY)
    spy.sent.clear()
    return driver


def steps(events: list[tuple[str, dict[str, object] | None]]) -> list[tuple[str, bool, str]]:
    return [(str(d["step"]), bool(d["ok"]), str(d["detail"])) for ev, d in events if ev == "cleanup_step" and d]


def recorder() -> tuple[list[tuple[str, dict[str, object] | None]], Callable[..., None]]:
    events: list[tuple[str, dict[str, object] | None]] = []

    def emit(ev: str, data: dict[str, object] | None = None, *, error: str | None = None) -> None:
        events.append((ev, data))

    return events, emit


# -- the driver ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("lop", [LOP_ALL_00, LOP_CMU_40], ids=["reads-00", "reads-40"])
def test_a_driven_mfcmu_gets_dcv_0_and_acv_0_whatever_lop_reads(lop: str) -> None:
    spy = HwSpy(lop)
    driver = driven(spy)
    assert driver.zero_cmu() == [CMU]
    assert spy.sent == ["DCV 7,0", "ACV 7,0"]  # no LOP? asked: its answer would not decide anything
    assert driver.cmu_channels_in_use == []


def test_the_cleanup_zeroes_a_driven_mfcmu_reading_00_before_dz() -> None:
    spy = HwSpy(LOP_ALL_00)
    events, emit = recorder()
    report = run_cleanup(driven(spy), always_abort=False, emit=emit).report
    assert spy.sent == ["UNT?", "DCV 7,0", "ACV 7,0", "DZ", "CL", "ERRX?", "LOP?"]
    assert steps(events)[0] == ("zero", True, "all channels; MFCMU 7 DC 0 V, AC 0 V")
    assert report.verified == "lop"


@pytest.mark.parametrize("initialise", ["cl", "cl_all", "rst", "device_clear"])
def test_an_mfcmu_the_driver_initialised_is_not_zeroed_again(initialise: str) -> None:
    """``CL`` (of the MFCMU or of every channel), ``*RST`` and a device clear leave the MFCMU at 0 V DC bias, 0 V rms
    with the output switch off (PG p378 (4-60), p175 (2-87)): ``DCV``/``ACV`` would only raise an instrument error."""
    spy = HwSpy(LOP_CMU_40)  # LOP? is not asked either way
    driver = driven(spy)
    {"cl": lambda: driver.disconnect([CMU]), "cl_all": lambda: driver.disconnect(),
     "rst": driver.reset, "device_clear": driver.device_clear}[initialise]()
    spy.sent.clear()
    assert driver.zero_cmu() == [] and spy.sent == []


def test_cl_of_another_channel_keeps_the_mfcmu_in_the_record() -> None:
    spy = HwSpy(LOP_ALL_00)
    driver = driven(spy)
    driver.disconnect([3])
    spy.sent.clear()
    assert driver.zero_cmu() == [CMU] and spy.sent == ["DCV 7,0", "ACV 7,0"]


def test_on_the_simulator_the_ac_level_is_off_before_cl_and_no_error_is_queued() -> None:
    transport = SimTransport(noiseless(load_scenario("capacitor_100p")), state_file=None)
    transport.open()
    driver = B1500Driver(transport, OutputGuard(ENVELOPE))
    driver.enable([CMU])
    driver.apply_cmu_signal(CMU, AC_ONLY)
    report = run_cleanup(driver, always_abort=False, emit=recorder()[1]).report
    log = [r.command for r in transport.instrument.command_log]
    assert log.index("ACV 7,0") < log.index("DZ") < log.index("CL") and "LOP?" not in log[log.index("ACV 7,0"):]
    assert report.verified == "sim_state" and report.errors == []
    state = transport.instrument.outputs()[CMU]
    assert (state.voltage, state.ac_vrms, state.output_on) == (0.0, 0.0, False)
