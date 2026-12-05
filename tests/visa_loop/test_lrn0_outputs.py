"""The output switches of ``*LRN? 0`` (PG p447 (4-129)) on backend visa through the real
``VisaTransport``: the cleanup's hardware verification and the selector check's precondition act only on the
documented answer forms (``CL``, ``CN`` with a channel list). An SMU or SPGU channel listed as ON makes the cleanup
unverified (and latches) or refuses the selector check (no latch); ``CL`` verifies; an answer in no documented form is
quoted as INFO and ``LOP?``/``SPST?`` decide. The instrument's answer is replaced on the wire (``LoopBus.quirks``)
because the simulated outputs really are off after the cleanup's ``CL``."""

from __future__ import annotations

from pathlib import Path

import pytest

from b1500_test_agent.session.fault import CleanupUnverified
from tests.support.fake_visa import LoopBus
from tests.support.spgu import fefet_on_spgu
from tests.support.visa_world import ROUTE_CASES, VisaWorld, run_case, visa_harness

pytestmark = pytest.mark.spgu

LRN0 = "*LRN? 0"


def answer_lrn0(monkeypatch: pytest.MonkeyPatch, bus: LoopBus, *answers: str) -> list[str]:
    """Answer the next ``len(answers)`` ``*LRN? 0`` queries with ``answers`` (the simulator's own answer after them);
    returns the simulator answers that were replaced."""
    original = bus.quirks
    pending = list(answers)
    replaced: list[str] = []

    def quirks(message: str) -> str:
        log = bus.instrument.command_log
        if pending and log and log[-1].command == LRN0:
            body = message.rstrip("\r\n")
            replaced.append(body)
            return pending.pop(0) + message[len(body):]
        return original(message)

    monkeypatch.setattr(bus, "quirks", quirks)
    return replaced


def spgu_bus(tmp_path: Path) -> LoopBus:
    """The lab mainframe: HV-SPGU in slot 1 (channels 101, 102), WGFMU 2, HRSMU 3-4, MPSMU 5-6, MFCMU 7."""
    return LoopBus(tmp_path / "bus", fefet_on_spgu())


def empty_transaction(tmp_path: Path, bus: LoopBus) -> tuple[object, object, BaseException | None]:
    """A transaction that sources nothing; returns it, the harness and what its exit raised."""
    h = visa_harness(tmp_path / "state", bus)
    tx = h.session.transaction(intent="visa lrn0", envelope=None, run=None)
    raised: BaseException | None = None
    try:
        with tx:
            pass
    except BaseException as exc:  # noqa: BLE001 - asserted by the tests
        raised = exc
    assert not h.session.bus_open and bus.lock_is_free()
    return tx, h, raised


def verify_details(tx: object) -> list[tuple[int, bool, str]]:
    return [(s.attempt, s.ok, s.detail) for s in tx.cleanup.steps if s.step == "verify"]  # type: ignore[attr-defined]


def test_an_spgu_channel_listed_on_makes_the_cleanup_unverified_and_latches(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bus = spgu_bus(tmp_path)
    replaced = answer_lrn0(monkeypatch, bus, "CN101", "CN101")  # both attempts: the switch stays ON
    tx, h, raised = empty_transaction(tmp_path, bus)
    assert isinstance(raised, CleanupUnverified)
    assert replaced == ["CL", "CL"]  # the simulated outputs are off: only the switch list says otherwise
    assert tx.cleanup.verified == "unverified" and tx.cleanup.latched_fault  # type: ignore[attr-defined]
    assert verify_details(tx) == [(1, False, "output switch on per *LRN? 0: CN101"),
                                  (2, False, "output switch on per *LRN? 0: CN101")]
    ok = [r.command for r in bus.instrument.command_log if r.outcome == "ok"]
    assert ok[-4:] == ["ERRX?", "LOP?", "SPST?", LRN0]  # read after LOP? 00 and SPST? 0 passed
    record = h.session.fault_latch.get()  # type: ignore[attr-defined]
    assert record is not None


def test_wgfmu_and_cmu_channels_listed_on_are_not_judged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bus = spgu_bus(tmp_path)
    answer = "CN201,202,701"  # WGFMU slot 2, MFCMU slot 7 (the lab layout)
    answer_lrn0(monkeypatch, bus, answer)
    tx, _, raised = empty_transaction(tmp_path, bus)
    assert raised is None and tx.cleanup.verified == "lop"  # type: ignore[attr-defined]
    assert verify_details(tx)[-1][2].endswith(f"{LRN0} {answer} (WGFMU/MFCMU channels only)")


def test_cl_verifies_the_cleanup(tmp_path: Path) -> None:
    bus = spgu_bus(tmp_path)
    tx, h, raised = empty_transaction(tmp_path, bus)
    assert raised is None and tx.cleanup.verified == "lop"  # type: ignore[attr-defined]
    assert verify_details(tx) == [(1, True, f"all slots report 00; SPST? 0; {LRN0} CL")]
    assert h.session.fault_latch.get() is None  # type: ignore[attr-defined]
    ok = [r.command for r in bus.instrument.command_log if r.outcome == "ok"]
    assert ok[-6:] == ["DZ", "CL", "ERRX?", "LOP?", "SPST?", LRN0]


def test_an_unknown_answer_passes_on_lop_and_spst_with_an_info_note(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bus = spgu_bus(tmp_path)
    answer_lrn0(monkeypatch, bus, "OUTPUT 101 ON")
    tx, h, raised = empty_transaction(tmp_path, bus)
    assert raised is None and tx.cleanup.verified == "lop"  # type: ignore[attr-defined]
    [(attempt, ok, detail)] = verify_details(tx)
    assert attempt == 1 and ok and detail.startswith("all slots report 00; SPST? 0; ")
    assert "INFO: *LRN? 0 answer 'OUTPUT 101 ON' not in a documented form (PG p447 (4-129)): not enforced" in detail
    assert h.session.fault_latch.get() is None  # type: ignore[attr-defined]


def test_a_bare_cn_is_not_read_as_all_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``CL`` is the documented none-ON answer, so a bare ``CN`` proves nothing: INFO, and ``LOP?``/``SPST?`` decide."""
    bus = spgu_bus(tmp_path)
    answer_lrn0(monkeypatch, bus, "CN")
    tx, h, raised = empty_transaction(tmp_path, bus)
    assert raised is None and tx.cleanup.verified == "lop"  # type: ignore[attr-defined]
    [(attempt, ok, detail)] = verify_details(tx)
    assert attempt == 1 and ok and detail.startswith("all slots report 00; SPST? 0; ")
    assert "INFO: *LRN? 0 answer 'CN' not in a documented form (PG p447 (4-129)): not enforced" in detail
    assert h.session.fault_latch.get() is None  # type: ignore[attr-defined]


SELECTOR = ROUTE_CASES[0]


@pytest.mark.parametrize("answer", ["CN101", "CN3"], ids=["spgu", "smu"])
def test_the_selector_check_refuses_on_a_recognized_smu_or_spgu_switch_on_without_a_latch(
        answer: str, world: VisaWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    bus = world.bus(SELECTOR["scenario"])
    replaced = answer_lrn0(monkeypatch, bus, answer)  # the precondition's query; the cleanup reads the real CL
    service = world.service(bus)
    result = run_case(service, SELECTOR)
    assert replaced == ["CL"] and not result.ok
    assert f"route-only check refused: output switch on per {LRN0}: {answer}" in result.message
    assert result.cleanup_verified == "lop"  # the cleanup itself verified: nothing latched
    sent = [r.command for r in bus.instrument.command_log if r.outcome == "ok"]
    assert "ERSSP 0,1" not in sent  # refused before the first route
    assert service.station_status().fault is None


def test_the_selector_check_falls_back_to_lop_and_spst_on_an_unknown_answer(
        world: VisaWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    bus = world.bus(SELECTOR["scenario"])
    answer_lrn0(monkeypatch, bus, "SWITCHES?")
    service = world.service(bus)
    result = run_case(service, SELECTOR)
    assert result.ok and result.cleanup_verified == "lop", result.message
    events = world.run_events(result.run_id or "")
    labels = [str(e.data.get("label")) for e in events if e.ev == "checkpoint" and e.data]
    assert any(label.startswith("INFO: *LRN? 0 answer 'SWITCHES?' not in a documented form") for label in labels)
    assert "outputs off before the selector check" in labels
