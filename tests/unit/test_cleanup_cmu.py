"""Cleanup step 4 v2 on the hardware path (blueprint v2 2.6; WP8.1): ``DCV ch,0`` and ``ACV ch,0`` for the MFCMUs the
driver drove, whatever ``LOP?`` says (an MFCMU at 0 V DC bias may read ``00`` with its AC level on; review-v3 T28,
``tests/unit/test_cmu_zero_always.py``), then ``DZ``; a failure of the MFCMU part never skips ``DZ`` and fails the
step, so the sequence is retried after a device clear (which initialises the MFCMU, PG p175 (2-87)); a driver that
drove no MFCMU sends exactly the v1 sequence."""

from __future__ import annotations

import pytest

from b1500_test_agent.driver.b1500 import B1500Driver, CmuSignal
from b1500_test_agent.driver.guard import OutputGuard
from b1500_test_agent.models.plan import AcEnvelope, ChannelEnvelope, CompiledEnvelope
from b1500_test_agent.session.cleanup import run_cleanup
from tests.unit.driver_helpers import ReadTimeout, SpyTransport

pytestmark = pytest.mark.cmu

CMU = 7
ENVELOPE = CompiledEnvelope(channels={CMU: ChannelEnvelope(
    role="a", max_abs_v=2.0, max_abs_i=1e-3, function="cmu_high",
    ac=AcEnvelope(max_vrms=0.05, max_dc_v=2.0, f_min_hz=1e3, f_max_hz=1e6))})
LOP_OFF = "LOP00,00,00,00,00,00,00,00,00,00"
NO_ERROR = '0,"No Error."'
UNT_LAB = ";".join(["B1525A,0", "B1530A,0", "B1517A,0", "B1517A,0", "B1511B,0", "B1511B,0", "B1520A,0"]
                   + ["0,0"] * 3)
"""The lab mainframe (SPGU 1, MFCMU 7): the cleanup reads ``UNT?`` once and runs its SPGU step too (WP9.1)."""


class HwSpy(SpyTransport):
    backend = "visa"

    def __init__(self, *args: object, fail_writes: dict[str, list[Exception]] | None = None,
                 **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self._fixed.setdefault("UNT?", UNT_LAB)
        self._fixed.setdefault("SPST?", "0")
        self.fail_writes = fail_writes or {}

    def write(self, cmd: str) -> None:
        failures = self.fail_writes.get(cmd)
        if failures:
            self.log.append(("write-failed", cmd))
            raise failures.pop(0)
        super().write(cmd)


class Events:
    def __init__(self) -> None:
        self.steps: list[tuple[str, bool, str]] = []

    def __call__(self, ev: str, data: dict[str, object] | None = None, *, error: str | None = None) -> None:
        if ev == "cleanup_step" and data:
            self.steps.append((str(data["step"]), bool(data["ok"]), str(data["detail"])))


def driven(spy: HwSpy) -> B1500Driver:
    driver = B1500Driver(spy, OutputGuard(ENVELOPE))  # type: ignore[arg-type]
    driver.apply_cmu_signal(CMU, CmuSignal(freq_hz=1e5, ac_vrms=0.03, dc_v=1.0))
    spy.sent.clear()
    return driver


def test_the_mfcmu_is_zeroed_before_dz() -> None:
    spy = HwSpy(answers={"LOP?": LOP_OFF, "ERRX?": NO_ERROR})  # read once: the verification
    events = Events()
    report = run_cleanup(driven(spy), always_abort=False, emit=events).report
    # v2 order: SPGU stop (step 2), then the MFCMU DC/AC 0 (no LOP? first) and DZ (step 4), CL, drain, verify
    assert spy.sent == ["UNT?", "SPST?", "DCV 7,0", "ACV 7,0", "DZ", "CL", "ERRX?", "LOP?", "SPST?"]
    assert report.verified == "lop"
    assert events.steps[0][:2] == ("spgu_stop", True)
    assert events.steps[1] == ("zero", True, "all channels; MFCMU 7 DC 0 V, AC 0 V")


def test_a_failing_mfcmu_zero_still_sends_dz_and_retries() -> None:
    spy = HwSpy(answers={"LOP?": LOP_OFF, "ERRX?": NO_ERROR},
                fail_writes={"DCV 7,0": [ReadTimeout("DCV write timed out")]})
    events = Events()
    report = run_cleanup(driven(spy), always_abort=False, emit=events).report
    # attempt 1: the MFCMU part failed, DZ went out; attempt 2 after the device clear, which initialised the MFCMU
    # (PG p175 (2-87)): nothing of it left to zero, the rest repeated
    assert ("write-failed", "DCV 7,0") in spy.log
    assert spy.sent[:7] == ["UNT?", "SPST?", "DZ", "CL", "ERRX?", "LOP?", "SPST?"]
    assert spy.sent[7:] == ["SPST?", "DZ", "CL", "ERRX?", "LOP?", "SPST?"]
    assert events.steps[1][:2] == ("zero", False) and "DCV write timed out" in events.steps[1][2]
    assert ("device_clear", True) in [(s, ok) for s, ok, _ in events.steps]
    assert report.verified == "lop"


def test_without_an_mfcmu_the_cleanup_is_unchanged() -> None:
    spy = HwSpy(answers={"LOP?": LOP_OFF, "ERRX?": NO_ERROR})
    run_cleanup(B1500Driver(spy), always_abort=False, emit=Events())  # type: ignore[arg-type]
    assert spy.sent == ["UNT?", "SPST?", "DZ", "CL", "ERRX?", "LOP?", "SPST?"]  # no MFCMU step, the SPGU one
