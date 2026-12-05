"""Cleanup step 2 on the hardware path (``SPP`` if an SPGU is installed and ``SPST?`` != 0; verify ``SPST?`` =
0): order, the inventory decision, the retry with a second ``SPP``, the latch when the output never stops, and what the
transaction knows about the inventory."""

from __future__ import annotations

from pathlib import Path

import pytest

from b1500_test_agent.driver.b1500 import B1500Driver
from b1500_test_agent.driver.discovery import parse_unt
from b1500_test_agent.models.station import Settings
from b1500_test_agent.session import Session
from b1500_test_agent.session.cleanup import run_cleanup, spgu_installed
from b1500_test_agent.transport.audit import MemoryAuditSink
from b1500_test_agent.transport.base import TransportTimeout
from tests.unit.driver_helpers import LOP_OFF, NO_ERROR, UNT_NO_SPGU, HwSpy, Recorder

pytestmark = pytest.mark.spgu

UNT_LAB = ";".join(["B1525A,0", "B1530A,0", "B1517A,0", "B1517A,0", "B1511B,0", "B1511B,0", "B1520A,0"]
                   + ["0,0"] * 3)
"""``UNT?`` of the lab mainframe: HV-SPGU in slot 1."""


SETTINGS_ANSWERS = {"*LRN? 30": "FL0", "*LRN? 53": "SSR3,0;SSR4,0;SSR5,0;SSR6,0", "*LRN? 54": "RM3,1;RM4,1;RM5,1;RM6,1",
                    "*LRN? 56": "AIT0,0,1;AIT1,0,6;AIT2,2,1;AZ0", "*LRN? 57": "WAT1,1,0;WAT2,1,0;WAT3,1,0",
                    "*LRN? 60": "TSC0"}
"""The ``*LRN?`` answers of the pre-execute snapshot's settings read-back (``flex.PERSISTENT_LRN_TYPES``)."""


LRN0_OFF = "CL"
"""``*LRN? 0`` with no output switch ON (PG p447 (4-129)): what the instrument answers after the cleanup's ``CL``."""


def lab_spy(spst: list[str] | str, *, lrn0: str | list[str | Exception] = LRN0_OFF, lop: str = LOP_OFF,
            **kwargs: object) -> HwSpy:
    return HwSpy(answers={"ERRX?": NO_ERROR, "LOP?": lop, "UNT?": UNT_LAB, "SPST?": spst, "*STB?": "0",
                          "*LRN? 0": lrn0, "*IDN?": "Agilent Technologies,B1500A,0,A.06.02.2023.0401",
                          **SETTINGS_ANSWERS}, **kwargs)


def steps(report) -> list[tuple[int, str, bool]]:
    return [(s.attempt, s.step, s.ok) for s in report.steps]


def test_an_active_output_is_stopped_before_dz_and_verified_after() -> None:
    spy = lab_spy(["1", "0"])
    report = run_cleanup(B1500Driver(spy), always_abort=True, emit=Recorder()).report
    assert spy.sent == ["AB", "UNT?", "SPST?", "SPP", "DZ", "CL", "ERRX?", "LOP?", "SPST?", "*LRN? 0"]
    assert report.verified == "lop" and "SPST? 0" in report.steps[-1].detail
    assert steps(report)[:3] == [(1, "abort", True), (1, "spgu_stop", True), (1, "zero", True)]
    assert report.steps[1].detail == "SPST? 1: SPP sent"


def test_an_inactive_output_gets_no_spp() -> None:
    spy = lab_spy("0")
    report = run_cleanup(B1500Driver(spy), always_abort=False, emit=Recorder(), spgu=True).report
    assert spy.sent == ["SPST?", "DZ", "CL", "ERRX?", "LOP?", "SPST?", "*LRN? 0"] and report.verified == "lop"


def test_without_an_spgu_nothing_is_asked() -> None:
    spy = HwSpy(answers={"ERRX?": NO_ERROR, "LOP?": LOP_OFF, "UNT?": UNT_NO_SPGU, "*LRN? 0": LRN0_OFF})
    report = run_cleanup(B1500Driver(spy), always_abort=False, emit=Recorder()).report
    assert spy.sent == ["UNT?", "DZ", "CL", "ERRX?", "LOP?", "*LRN? 0"]
    assert "spgu_stop" not in [s.step for s in report.steps]
    known = HwSpy(answers={"ERRX?": NO_ERROR, "LOP?": LOP_OFF, "*LRN? 0": LRN0_OFF})
    run_cleanup(B1500Driver(known), always_abort=False, emit=Recorder(), spgu=False)
    assert known.sent == ["DZ", "CL", "ERRX?", "LOP?", "*LRN? 0"]


def test_an_output_that_stops_only_on_the_second_spp_is_verified_by_the_retry() -> None:
    spy = lab_spy(["1", "1", "1", "0"])  # step 1, verify 1, step 2 (retry), verify 2
    report = run_cleanup(B1500Driver(spy), always_abort=False, emit=Recorder(), spgu=True).report
    assert report.verified == "lop"
    assert steps(report) == [
        (1, "spgu_stop", True), (1, "zero", True), (1, "disconnect", True), (1, "drain_errors", True),
        (1, "verify", False), (2, "device_clear", True), (2, "spgu_stop", True), (2, "zero", True),
        (2, "disconnect", True), (2, "drain_errors", True), (2, "verify", True)]
    assert spy.sent.count("SPP") == 2 and "still active" in report.steps[4].detail


def test_an_output_that_never_stops_is_unverified() -> None:
    spy = lab_spy("1")
    report = run_cleanup(B1500Driver(spy), always_abort=False, emit=Recorder(), spgu=True).report
    assert report.verified == "unverified" and spy.sent.count("SPP") == 2
    assert [s.step for s in report.steps if not s.ok] == ["verify", "verify"]


def test_unreadable_state_and_inventory_still_send_spp() -> None:
    spy = HwSpy(answers={"ERRX?": NO_ERROR, "LOP?": LOP_OFF, "UNT?": "garbage", "SPST?": ["x", "0", "0", "0"],
                         "*LRN? 0": LRN0_OFF})
    report = run_cleanup(B1500Driver(spy), always_abort=False, emit=Recorder()).report
    assert spy.sent[:3] == ["UNT?", "SPST?", "SPP"]  # unreadable inventory counts as an SPGU; SPP sent anyway
    assert (1, "spgu_stop", False) in steps(report) and report.verified == "lop"  # the retry verified


def test_spgu_installed_reads_the_inventory() -> None:
    assert spgu_installed(parse_unt(UNT_LAB)) is True
    assert spgu_installed(parse_unt(UNT_NO_SPGU)) is False
    assert spgu_installed(None) is None


def test_a_transaction_uses_the_inventory_it_already_read(tmp_path: Path) -> None:
    spy = lab_spy("0")
    session = Session(Settings(), lambda: spy, MemoryAuditSink(), state_dir=tmp_path)
    with session.transaction(intent="x", envelope=None, run=None) as tx:
        tx.snapshot()  # reads UNT? (the executor's pre-execute snapshot)
    after = spy.sent[spy.sent.index("LOP?") + 1:]
    assert "UNT?" not in after and after[:2] == ["SPST?", "DZ"] and after[-2:] == ["SPST?", "*LRN? 0"]
    spy.sent.clear()
    with session.transaction(intent="y", envelope=None, run=None):
        pass  # the session's last snapshot names the SPGU: no UNT? either
    assert "UNT?" not in spy.sent and spy.sent[1] == "SPST?"


# -- the output switches of *LRN? 0 (PG p447 (4-129)) -----------------------------------------------------------------


@pytest.mark.parametrize("answer", ["CN101", "CN 3,201", "CN102,701"])
def test_a_recognized_answer_with_an_smu_or_spgu_channel_on_is_unverified(answer: str) -> None:
    spy = lab_spy("0", lrn0=answer)
    report = run_cleanup(B1500Driver(spy), always_abort=False, emit=Recorder(), spgu=True).report
    assert report.verified == "unverified"
    failed = [s for s in report.steps if not s.ok]
    assert [s.step for s in failed] == ["verify", "verify"]  # the retry reads the same answer
    assert all(s.detail == f"output switch on per *LRN? 0: {answer}" for s in failed)
    assert spy.sent.count("*LRN? 0") == 2 and "UNT?" in spy.sent  # the inventory names each channel's module


@pytest.mark.parametrize(("answer", "detail"), [("CL", "*LRN? 0 CL"),
                                                ("CN201,202,701", "*LRN? 0 CN201,202,701 (WGFMU/MFCMU channels only)")])
def test_a_recognized_answer_without_an_smu_or_spgu_channel_leaves_the_verdict_to_lop_and_spst(
        answer: str, detail: str) -> None:
    report = run_cleanup(B1500Driver(lab_spy("0", lrn0=answer)), always_abort=False, emit=Recorder(), spgu=True).report
    assert report.verified == "lop" and report.steps[-1].detail == f"all slots report 00; SPST? 0; {detail}"


UNRECOGNIZED_LRN0 = ["OUTPUTS 101 ON", "CN"]
"""``*LRN? 0`` answers outside the documented forms; a bare ``CN`` names no channel, so it is no sure none-ON answer
(only ``CL`` is, PG p447 (4-129))."""


@pytest.mark.parametrize("answer", UNRECOGNIZED_LRN0)
def test_an_unrecognized_answer_is_quoted_as_info_and_enforces_nothing(answer: str) -> None:
    events = Recorder()
    report = run_cleanup(B1500Driver(lab_spy("0", lrn0=answer)), always_abort=False, emit=events,
                         spgu=True).report
    assert report.verified == "lop" and [s.step for s in report.steps if not s.ok] == []
    detail = report.steps[-1].detail
    assert f"INFO: *LRN? 0 answer '{answer}' not in a documented form" in detail and "SPST? 0" in detail
    audited = [d for ev, d, _ in events.events if ev == "cleanup_step" and d and d["step"] == "verify"]
    assert audited and "INFO: *LRN? 0" in str(audited[0]["detail"])  # recorded in the audit with the step


@pytest.mark.parametrize("answer", ["garbage", "CN"])
def test_an_unrecognized_answer_never_overrides_lop(answer: str) -> None:
    spy = lab_spy("0", lrn0=answer, lop="LOP01," + ",".join(["00"] * 9))
    report = run_cleanup(B1500Driver(spy), always_abort=False, emit=Recorder(), spgu=True).report
    assert report.verified == "unverified" and "outputs on" in report.steps[-1].detail


def test_a_transport_error_on_the_query_fails_the_verify_step() -> None:
    spy = lab_spy("0", lrn0=[TransportTimeout("no answer"), TransportTimeout("no answer")])
    report = run_cleanup(B1500Driver(spy), always_abort=False, emit=Recorder(), spgu=True).report
    assert report.verified == "unverified"
    assert [s.detail for s in report.steps if not s.ok] == ["TransportTimeout: no answer"] * 2
