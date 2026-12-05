"""``b1500 bringup record | capture`` on backend-visa evidence (the fake VISA loop): a provisional criterion's miss is
left to the reviewer, each run's ``software_version`` is copied, the stage record lists the steps the human deferred
and never counts them (an owner-accepted exception marked, every one listed in the L10 record), ``--recipe stage``
drafts L1's stage record from zero-check runs whose recipe has checks of its own, and a probe record's output switch
answer becomes an ``lrn0`` fixture (PG p447 (4-129))."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from b1500_test_agent.bringup import records as bringup_records
from b1500_test_agent.bringup.ledger import append_entry
from b1500_test_agent.models.validation import (
    EXCEPTIONS_DIR,
    LEDGER_DIR,
    STAGE_FILES_DIR,
    HumanWords,
    LedgerEntry,
    RecordMeasurement,
    StageCheck,
    StepEvidence,
)
from b1500_test_agent.service import B1500Admin, B1500Service
from b1500_test_agent.service import evidence as evidence_reader
from tests.support.ledger import with_bringup_files
from tests.support.visa_world import MEASUREMENT_CASES, VisaWorld, make_visa_world, run_case

CONTACT = next(c for c in MEASUREMENT_CASES if c["recipe_id"] == "basic.contact_resistor")
ZERO = next(c for c in MEASUREMENT_CASES if c["recipe_id"] == "system.zero_check")
FLOOR_CHECKS = ("floor_smu3", "floor_smu4", "floor_smu5", "floor_smu6")
OUTPUT_SWITCH_QUERY = "*LRN? 0"
"""PG p447 (4-129): type 0 answers ``CN[chnum[,chnum ...]]`` or ``CL``."""


@pytest.fixture
def visa(tmp_path: Path) -> Iterator[VisaWorld]:
    w = make_visa_world(tmp_path)
    with_bringup_files(w.root)
    yield w
    w.close()


def _contact_run(service: B1500Service) -> str:
    result = run_case(service, CONTACT)
    assert result.ok and result.run_id is not None and result.run_id.startswith("H"), result.message
    return result.run_id


def _resistance(world: VisaWorld, run_id: str) -> float:
    payload = json.loads(next((world.run_dir(run_id) / "analysis").glob("resistance-*.json")).read_text("utf-8"))
    return next(r["value"] for r in payload["results"] if r["quantity"] == "resistance")


def _make_provisional(world: VisaWorld, check_id: str) -> None:
    """Mark one check of the copied L2 stage file provisional, as the stage files spell it."""
    path = world.root.joinpath(*STAGE_FILES_DIR, "l2-resistors.md")
    lines = path.read_text(encoding="utf-8").split("\n")
    index = next(i for i, line in enumerate(lines) if line.startswith(f"  - {{id: {check_id},"))
    assert lines[index].endswith("'}") and "provisional" not in lines[index]
    lines[index] = lines[index][:-2] + " (provisional)'}"
    path.write_text("\n".join(lines), encoding="utf-8")


def test_a_provisional_miss_leaves_the_result_to_the_reviewer_and_runs_carry_their_version(visa: VisaWorld) -> None:
    service = visa.service(visa.bus(CONTACT["scenario"]))
    run_id = _contact_run(service)
    measured = _resistance(visa, run_id)
    missed = [f"r_dmm={measured * 1.05}"]  # 5 % off a +-1 % criterion
    hard = bringup_records.record(service, "L2", [run_id], references=missed)
    assert hard.ok and hard.record is not None and hard.record.result == "fail"
    assert not any("provisional" in note for note in hard.notes)

    manifest = json.loads((visa.run_dir(run_id) / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["software_version"]
    assert hard.record.evidence[0].software_version == manifest["software_version"]  # copied, never recomputed

    _make_provisional(visa, "r_dmm")
    soft = bringup_records.record(service, "L2", [run_id], references=missed)
    assert soft.ok and soft.record is not None, soft.message
    assert soft.record.result == "" and "result undecided" in soft.message
    by_check = {m.check: m for m in soft.record.measurements if m.check}
    assert by_check["r_dmm"].passed is False  # the miss stays recorded as a miss
    assert any(note.startswith("provisional criteria missed: r_dmm") and "the owner decides" in note
               for note in soft.notes), soft.notes
    kept = bringup_records.record(service, "L2", [run_id], references=[f"r_dmm={measured}"])
    assert kept.ok and kept.record is not None and kept.record.result == "pass"  # a provisional pass still passes
    assert not any("provisional" in note for note in kept.notes)


def _check(check_id: str, text: str) -> StageCheck:
    return StageCheck(id=check_id, quantity="resistance", reference="DMM", tolerance={"rel": 0.01}, text=text)


def test_only_provisional_misses_are_softened() -> None:
    checks = [_check("hard", "+-1 %"), _check("soft", "+-1 % (provisional)")]

    def measured(hard: bool | None, soft: bool | None) -> list[RecordMeasurement]:
        return [RecordMeasurement(check="hard", quantity="resistance", passed=hard),
                RecordMeasurement(check="soft", quantity="resistance", passed=soft)]

    result = bringup_records._result  # the record's verdict rule itself
    assert result(measured(True, True), checks) == "pass"
    assert result(measured(True, False), checks) == ""
    assert result(measured(False, False), checks) == "fail"  # a hard miss fails whatever the provisional one did
    assert result(measured(True, None), checks) == ""
    assert bringup_records.provisional_misses(measured(False, False), checks) == ["soft"]
    assert bringup_records.provisional_misses(measured(False, True), checks) == []


def _defer(world: VisaWorld, step: str) -> None:
    """A deferral entry as ``bringup done STEP --defer`` writes it (verdict ``deferred``, nothing verified)."""
    append_entry(world.state_dir / LEDGER_DIR / "ledger-visa.jsonl", lambda seq: LedgerEntry(
        seq=seq, step=step, ts=datetime.now(UTC), backend="visa", actor="human", verify="deferral",
        verdict="deferred", reason="deferred by Owner: not verified",
        evidence=StepEvidence(human=HumanWords(quote="no second resistor in the lab today", by="Owner"))))


def test_the_stage_record_lists_deferred_steps_and_never_counts_them(visa: VisaWorld) -> None:
    service = visa.service(visa.bus(CONTACT["scenario"]))
    _defer(visa, "L2.A3")
    draft = bringup_records.record(service, "L2", [])
    assert draft.ok and draft.record is not None, draft.message
    embedded = {s.step: s.verdict for s in draft.record.steps}
    assert embedded.get("L2.A3") == "deferred"
    remark = next(n for n in draft.notes if n.startswith("steps of L2 the human deferred"))
    assert remark.endswith(": L2.A3") and "never counted as passed" in remark and "unsigned" in remark
    assert remark in draft.record.notes  # the reviewed record keeps it
    missing = next(n for n in draft.notes if n.startswith("steps of L2 not passed yet"))
    assert "L2.A3" not in missing  # named once, as deferred


def _write_exception(world: VisaWorld, step: str, **fields: str) -> None:
    """An exception file as the owner writes it, under the test world's own tree."""
    folder = world.root.joinpath(*EXCEPTIONS_DIR)
    folder.mkdir(parents=True, exist_ok=True)
    data = {"step": step, "reason": "no second resistor on this station", "accepted_by": "Owner",
            "accepted_on": "2026-12-04", **fields}
    (folder / f"{step}.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")


def test_the_deferred_note_marks_an_owner_accepted_exception(visa: VisaWorld) -> None:
    service = visa.service(visa.bus(CONTACT["scenario"]))
    _defer(visa, "L2.A3")
    _defer(visa, "L2.A4")
    _write_exception(visa, "L2.A3")
    _write_exception(visa, "L2.A5")  # never deferred: not counted
    draft = bringup_records.record(service, "L2", [])
    assert draft.ok and draft.record is not None, draft.message
    remark = next(n for n in draft.notes if n.startswith("steps of L2 the human deferred"))
    assert ("L2.A3 (owner-accepted exception, validation/hw/exceptions/L2.A3.yaml: no second resistor on this "
            "station; accepted by Owner on 2026-12-04)") in remark
    assert remark.endswith(", L2.A4") and "never counted as passed" in remark and "signed with exceptions" in remark
    assert remark in draft.record.notes
    assert any(n.startswith("validation/hw/exceptions/L2.A5.yaml: ") and n.endswith("(not counted)")
               for n in draft.notes), draft.notes
    assert not any("L2.A5" in n for n in draft.record.notes)  # a file that does not count stays out of the record
    recipe = bringup_records.record(service, "L2", [_contact_run(service)])
    assert recipe.ok and recipe.record is not None and recipe.record.recipe_id == "basic.contact_resistor"
    assert not any("owner-accepted" in n for n in recipe.record.notes)  # a recipe record lists no steps


def test_the_l10_stage_record_lists_every_accepted_exception(visa: VisaWorld) -> None:
    service = visa.service(visa.bus(CONTACT["scenario"]))
    none = bringup_records.record(service, "L10", [])
    assert none.ok and none.record is not None, none.message
    assert "owner-accepted exceptions: none" in none.record.notes
    _defer(visa, "L2.A3")
    _defer(visa, "L3.A2")
    _write_exception(visa, "L2.A3")
    _write_exception(visa, "L3.A2", reason="no zener diode in the kit", accepted_by="Lab Lead",
                     accepted_on="2026-12-05")
    draft = bringup_records.record(service, "L10", [])
    assert draft.ok and draft.record is not None, draft.message
    listed = [n for n in draft.record.notes if n.startswith("owner-accepted exception")]
    assert listed == [
        ("owner-accepted exception L2.A3 (never passed; its stage is signed with exceptions): "
         "validation/hw/exceptions/L2.A3.yaml: no second resistor on this station; accepted by Owner on 2026-12-04"),
        ("owner-accepted exception L3.A2 (never passed; its stage is signed with exceptions): "
         "validation/hw/exceptions/L3.A2.yaml: no zener diode in the kit; accepted by Lab Lead on 2026-12-05")]
    assert all(n in draft.notes for n in listed)


def _floor_checks_on_the_zero_check(world: VisaWorld) -> None:
    """The copied L1 stage file with its floor checks keyed on ``system.zero_check`` (a recipe record of its own)."""
    path = world.root.joinpath(*STAGE_FILES_DIR, "l1-smu-zero.md")
    text = path.read_text(encoding="utf-8")
    for check in FLOOR_CHECKS:
        old = f"  - {{id: {check}, quantity:"
        assert text.count(old) == 1
        text = text.replace(old, f"  - {{id: {check}, recipe: system.zero_check, quantity:")
    path.write_text(text, encoding="utf-8")


def test_recipe_stage_drafts_the_l1_stage_record_from_zero_check_runs(visa: VisaWorld) -> None:
    _floor_checks_on_the_zero_check(visa)
    service = visa.service(visa.bus(ZERO["scenario"]))
    result = run_case(service, ZERO)
    assert result.ok and result.run_id is not None and result.run_id.startswith("H"), result.message
    chosen = bringup_records.record(service, "L1", [result.run_id])  # one recipe with checks: its record
    assert chosen.ok and chosen.record is not None and chosen.record.key == "system.zero_check"
    assert {m.check for m in chosen.record.measurements if m.check} == set(FLOOR_CHECKS)

    stage = bringup_records.record(service, "L1", [result.run_id], recipe_id=bringup_records.STAGE_RECORD)
    assert stage.ok and stage.record is not None, stage.message
    assert stage.record.recipe_id is None and stage.record.key == "stage-l1"
    assert stage.path is not None and "L1-stage-" in stage.path
    assert stage.record.recipe_sha256 is None and stage.record.runs == [result.run_id]
    checks = {m.check: m for m in stage.record.measurements if m.check}
    assert checks["cleanup_lop"].passed is True and checks["idle_lop"].observed
    assert not set(FLOOR_CHECKS) & set(checks)  # the floors are the recipe record's checks now
    assert stage.record.result == "pass"


def test_a_probe_records_output_switch_answer_becomes_an_lrn0_fixture(visa: VisaWorld) -> None:
    service = visa.service(visa.bus("lab_station"))
    report = B1500Admin(service).probe()
    assert report.ok and report.record is not None, report.message
    path = visa.root / report.record
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["transcript"] += [{"cmd": OUTPUT_SWITCH_QUERY, "resp": "CN1,2\r\n"},
                          {"cmd": f" {OUTPUT_SWITCH_QUERY} ", "resp": "CL\r\n"}]
    path.write_text(json.dumps(raw), encoding="utf-8")

    capture = bringup_records.capture(service, ["probe"])
    assert capture.ok, capture.message
    written = [w for w in capture.written if w.kind == "lrn0"]
    bodies = {}
    for item in written:
        assert item.parsed and item.command == OUTPUT_SWITCH_QUERY
        lines = (visa.root / item.path).read_text(encoding="utf-8").splitlines()
        header = dict(line[2:].split(": ", 1) for line in lines[:-1] if line.startswith("# "))
        assert "PDF 447 (printed 4-129" in header["source"] and header["kind"] == "lrn0"
        bodies[lines[-1]] = json.loads(header["expect"])
    assert bodies.get("CN1,2") == {"answer": "CN1,2", "form": "channels_on", "channels": [1, 2]}
    assert bodies.get("CL") == {"answer": "CL", "form": "all_off", "channels": []}
    assert all(w.kind != "lrn" or w.command != OUTPUT_SWITCH_QUERY for w in capture.written)  # lrn stays type 31


def _kind(command: str) -> str | None:
    """The fixture kind the evidence reader gives an answer ``CL`` to ``command`` (``None``: no kind)."""
    exchange = evidence_reader.parse_exchange(command, "CL\r\n")
    return None if exchange is None else exchange.kind


def test_only_the_type_0_learn_query_is_the_output_switch_query() -> None:
    assert _kind(OUTPUT_SWITCH_QUERY) == "lrn0" and _kind(" *lrn?  0 ") == "lrn0"
    assert _kind("*LRN? 31") != "lrn0" and _kind("*LRN? 00x") != "lrn0"
    assert _kind("LOP? 0") != "lrn0" and _kind("*LRN?") != "lrn0"
