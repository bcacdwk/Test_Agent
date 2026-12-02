"""``b1500 bringup status | capture | record`` on backend visa (blueprint v2 7.1, 7.2, 7.4; WP6.3).

The runs are real ``VisaTransport`` runs over the visa-loop resource manager (run ids ``H…``, backend visa), so the
record and capture paths see exactly what the lab PC will see; the drafts go to the temporary world's
``work/bringup/``. Reviewed records are simulated by copying a draft into the temporary world's ``validation/hw/``
(never the repository's). The AC "``bringup record`` refuses ``S…`` runs" is
``test_record_refuses_simulator_runs_before_reading_anything`` (plus the CLI test on backend sim in
``tests/adapters/test_cli_bringup.py``).
"""

from __future__ import annotations

import json
import shutil
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from b1500_test_agent.bringup import records as bringup_records
from b1500_test_agent.bringup import station as bringup_station
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.models.sim import WgfmuErrorFault
from b1500_test_agent.models.validation import STAGE_FILES_DIR, ValidationRecord
from b1500_test_agent.service import B1500Admin, B1500Service
from tests.unit.flex_fixtures import load_fixture
from tests.visa_loop.helpers import CORRECTION_CASES, MEASUREMENT_CASES, REPO_ROOT, VisaWorld, run_case
from tests.visa_loop.test_cv_visa import scuu_station

CONTACT = next(c for c in MEASUREMENT_CASES if c["recipe_id"] == "basic.contact_resistor")
MULTI = next(c for c in MEASUREMENT_CASES if c["recipe_id"] == "generic.smu_multi_sweep")  # L2 too (WP7.2)
SPOT = next(c for c in MEASUREMENT_CASES if c["recipe_id"] == "generic.smu_spot")  # L2 too (WP7.1)
ZERO = next(c for c in MEASUREMENT_CASES if c["recipe_id"] == "system.zero_check")
SIM_RUN = "S20261118T092102Z-2de7"
QSCV = {"recipe_id": "moscap.qscv", "scenario": "moscap_dit",
        "request": {"params": {}, "pin_map": "moscap-scuu", "dut_profile": "moscap-generic"}}
"""Stage L6 agent step 6 on the SCUU landing (the card example, as ``tests/visa_loop/test_qscv_visa.CASE``)."""
DC_SPOT = {"recipe_id": "wgfmu.dc_spot", "scenario": "resistor_100k",
           "request": {"params": {}, "pin_map": "resistor-wgfmu", "dut_profile": "resistor-generic"}}
"""Stage L8 agent step 3 (the card params; as ``tests/visa_loop/test_bringup_l8_records.L8_CASES``)."""


@pytest.fixture
def stages(world: VisaWorld) -> VisaWorld:
    """The world with the committed stage files (bring-up reads them from the repository root)."""
    shutil.copytree(REPO_ROOT.joinpath(*STAGE_FILES_DIR), world.root.joinpath(*STAGE_FILES_DIR))
    return world


def _hardware_run(world: VisaWorld, service: B1500Service) -> str:
    result = run_case(service, CONTACT)
    assert result.ok and result.run_id is not None and result.run_id.startswith("H"), result.message
    return result.run_id


def _resistance(world: VisaWorld, run_id: str) -> float:
    payload = json.loads(next((world.run_dir(run_id) / "analysis").glob("resistance-*.json")).read_text("utf-8"))
    return next(r["value"] for r in payload["results"] if r["quantity"] == "resistance")


def test_record_drafts_a_recipe_record_from_hardware_runs(stages: VisaWorld) -> None:
    world = stages
    service = world.service(world.bus(CONTACT["scenario"]))
    run_id = _hardware_run(world, service)
    measured = _resistance(world, run_id)
    draft = bringup_records.record(service, "L2", [run_id], references=[f"r_dmm@{run_id}={measured * 1.005}"],
                                   operator="owner", dut_instance="R100k-A")
    assert draft.ok and not draft.simulated and draft.path is not None, draft.message
    assert draft.path.startswith("work/bringup/records/L2-basic.contact_resistor-") and ":" not in draft.path
    text = (world.root / draft.path).read_text(encoding="utf-8")
    assert text.startswith("# DRAFT hardware validation record")
    record = ValidationRecord.model_validate(yaml.safe_load(text))
    assert record == draft.record
    entry = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT).entry("basic.contact_resistor")
    recipe = entry.recipe
    assert (record.recipe_id, record.recipe_version, record.recipe_sha256) == (
        "basic.contact_resistor", recipe.version, entry.definition_sha256)
    assert record.runs == [run_id] and record.backend == "visa" and record.reviewer == "" and not record.reviewed
    assert record.evidence[0].recipe_file_sha256 == recipe.sha256 and record.evidence[0].cleanup == "lop"
    assert record.station.idn.startswith("Keysight Technologies,B1500A") and record.dut.instance == "R100k-A"
    by_check = {m.check: m for m in record.measurements if m.check}
    assert by_check["r_dmm"].value == measured and by_check["r_dmm"].passed is True
    assert by_check["r_dmm"].tolerance == "+-1 % vs DMM" and by_check["r_dmm"].unit == "Ohm"
    assert by_check["cleanup"].passed is True and by_check["linearity"].passed is None
    assert record.result == "pass" and record.operator == "owner"
    assert any(m.quantity.startswith("noise_") for m in record.measurements if m.check is None)
    assert any("validation/hw/basic.contact_resistor.yaml" in step for step in draft.next_steps)

    failing = bringup_records.record(service, "L2", [run_id], references=[f"r_dmm={measured * 1.05}"])
    assert failing.ok and failing.record is not None and failing.record.result == "fail"


def test_status_follows_drafts_and_reviewed_records(stages: VisaWorld) -> None:
    world = stages
    service = world.service(world.bus(CONTACT["scenario"]))
    status = bringup_station.bringup_status(service)
    assert status.ok and not status.simulated and status.next_stage == "S0"
    states = {s.stage: s.state for s in status.stages}
    assert set(states.values()) == {"open"} and len(states) == 12  # every stage has its file (L8: WP10.8)
    run_id = _hardware_run(world, service)
    draft = bringup_records.record(service, "L2", [run_id], references=[f"r_dmm={_resistance(world, run_id)}"])
    assert draft.ok and draft.record is not None
    l2 = next(s for s in bringup_station.bringup_status(service).stages if s.stage == "L2")
    # L2 signs off four recipe records: contact check, multi-channel sweep (WP7.2), spot and four-wire (WP7.1)
    assert [r.recipe_id for r in l2.records] == ["basic.contact_resistor", "generic.smu_multi_sweep",
                                                 "generic.smu_spot", "resistor.kelvin_4w"]
    assert l2.state == "in_progress" and l2.records[0].state == "draft" and l2.records[0].path == draft.path
    assert [r.state for r in l2.records[1:]] == ["missing", "missing", "missing"]
    multi = run_case(service, MULTI)  # the stage's second recipe record (generic.smu_multi_sweep)
    assert multi.ok and multi.run_id is not None and multi.run_id.startswith("H"), multi.message
    analysis = service.analyze_run(multi.run_id, "resistance", {"x": "a_V", "y": "a_I"})  # stage L2 agent step 5
    assert analysis.ok, analysis.message
    multi_draft = bringup_records.record(service, "L2", [multi.run_id], references=["multi_r=1e5"])
    assert multi_draft.ok and multi_draft.record is not None, multi_draft.message
    spot = run_case(service, SPOT)  # the third (generic.smu_spot; default analysis resistance)
    assert spot.ok and spot.run_id is not None and spot.run_id.startswith("H"), spot.message
    spot_draft = bringup_records.record(service, "L2", [spot.run_id], references=["r_spot=1e5"])
    assert spot_draft.ok and spot_draft.record is not None, spot_draft.message
    assert spot_draft.record.recipe_id == "generic.smu_spot" and spot_draft.record.result == "pass"
    l2 = next(s for s in bringup_station.bringup_status(service).stages if s.stage == "L2")
    assert l2.state == "in_progress" and [r.state for r in l2.records] == ["draft", "draft", "draft", "missing"]
    (world.root / "validation" / "hw").mkdir(parents=True)
    for item in (draft.record, multi_draft.record, spot_draft.record):
        reviewed = item.model_copy(update={"reviewer": "owner", "reviewed_on": date(2026, 12, 2)})
        target = world.root / "validation" / "hw" / reviewed.file_name()
        target.write_text(yaml.safe_dump(reviewed.model_dump(mode="json"), sort_keys=False), encoding="utf-8")
    after = bringup_station.bringup_status(service)
    l2 = next(s for s in after.stages if s.stage == "L2")
    assert after.reviewed == ["validation/hw/basic.contact_resistor.yaml", "validation/hw/generic.smu_multi_sweep.yaml",
                              "validation/hw/generic.smu_spot.yaml"]
    assert [r.state for r in l2.records] == ["reviewed", "reviewed", "reviewed", "missing"]
    assert l2.state == "in_progress"  # signed only when the four-wire record is reviewed too
    assert after.next_stage == "S0"  # the stages before L2 are still open
    (world.root / "validation" / "hw" / "stage-s0.yaml").write_text("stage: S0\nreviewer: x\n", encoding="utf-8")
    noted = bringup_station.bringup_status(service)
    assert any("stage-s0.yaml" in note for note in noted.notes)


def test_record_refuses_simulator_runs_before_reading_anything(stages: VisaWorld) -> None:
    world = stages
    service = world.service(world.bus(CONTACT["scenario"]))
    run_id = _hardware_run(world, service)
    result = bringup_records.record(service, "L2", [run_id, SIM_RUN])
    assert not result.ok and result.status == "refused" and result.error_code == "invalid_input"
    assert SIM_RUN in result.message and "simulator run" in result.message and result.record is None
    assert not (world.root / "work" / "bringup" / "records").exists()
    calls = [e.data for e in world.daily_events() if e.ev == "tool_call" and e.data and
             e.data.get("tool") == "bringup_record"]
    assert calls and calls[-1]["status"] == "refused"


@pytest.mark.parametrize("damage, message", [
    ("missing", "not found"),
    ("data", "files changed since the run (data.csv)"),
    ("backend", "does not validate as a run manifest"),
    ("recipe", "changed since run"),
])  # fmt: skip
def test_record_refuses_runs_that_are_not_trustworthy_hardware_evidence(stages: VisaWorld, tmp_path: Path,
                                                                         damage: str, message: str) -> None:
    world = stages
    service = world.service(world.bus(CONTACT["scenario"]))
    run_id = _hardware_run(world, service)
    folder = world.run_dir(run_id)
    if damage == "missing":
        run_id = run_id[:-4] + "ffff"
    elif damage == "data":
        (folder / "data.csv").write_text("step\n0\n", encoding="utf-8")
    elif damage == "backend":
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        manifest.update(backend="sim", simulated=True)
        (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    else:  # a definition value changed (a comment, status, provenance or card edit leaves the definition digest)
        recipes = tmp_path / "recipes"
        shutil.copytree(REPO_ROOT / "recipes", recipes)
        path = recipes / "basic" / "contact_resistor.yaml"
        text = path.read_text(encoding="utf-8")
        assert text.count("\ntitle: ") == 1
        path.write_text(text.replace("\ntitle: ", "\ntitle: edited after the run, "), encoding="utf-8")
        service = world.service(world.bus(CONTACT["scenario"]),
                                registry=RecipeRegistry.load(recipes, repo_root=REPO_ROOT))
    result = bringup_records.record(service, "L2", [run_id])
    assert not result.ok and result.status == "refused" and message in result.message, result.message
    assert not (world.root / "work" / "bringup" / "records").exists()


def test_record_rules_for_recipe_and_stage_records(stages: VisaWorld) -> None:
    world = stages
    service = world.service(world.bus(CONTACT["scenario"]))
    run_id = _hardware_run(world, service)
    assert "does not run mosfet.idvg" in bringup_records.record(service, "L2", [run_id],
                                                                recipe_id="mosfet.idvg").message
    assert "no check(s) ['vth']" in bringup_records.record(service, "L2", [run_id], references=["vth=0.4"]).message
    assert "not CHECK=VALUE" in bringup_records.record(service, "L2", [run_id], references=["r_dmm"]).message
    assert "unknown stage" in bringup_records.record(service, "L11", [run_id]).message
    world.root.joinpath(*STAGE_FILES_DIR, "l8-wgfmu.md").unlink()  # a missing stage file (all exist since WP10.8)
    assert "has no stage file" in bringup_records.record(service, "L8", [run_id]).message
    l8 = next(s for s in bringup_station.bringup_status(service).stages if s.stage == "L8")
    assert l8.state == "no_stage_file" and l8.records == []
    assert "does not run basic.contact_resistor" in bringup_records.record(service, "L1", [run_id],
                                                                           recipe_id="basic.contact_resistor").message


def test_l1_stage_and_recipe_records_from_a_zero_check_run(stages: VisaWorld) -> None:
    """WP7.1: L1 runs ``system.zero_check``; its hardware run drafts the stage record (cleanup, one floor per SMU)
    and, asked for, the recipe record of ``system.zero_check``."""
    world = stages
    zero = world.service(world.bus(ZERO["scenario"]))
    result = run_case(zero, ZERO)
    assert result.ok and result.run_id is not None and result.run_id.startswith("H"), result.message
    stage = bringup_records.record(zero, "L1", [result.run_id])  # the zero-check runs of L1 form the stage record
    assert stage.ok and stage.record is not None and stage.record.recipe_id is None
    assert stage.record.key == "stage-l1" and stage.path is not None and "L1-stage-" in stage.path
    checks = {m.check: m for m in stage.record.measurements if m.check}
    assert checks["cleanup_lop"].passed is True
    floors = {slot: checks[f"floor_smu{slot}"] for slot in (3, 4, 5, 6)}
    assert all(m.value is not None and m.method.startswith("zero_floor") for m in floors.values())
    assert floors[3].value < 1e-12 and floors[5].value < 1e-10  # HRSMU / MPSMU sanity bounds of the stage
    assert checks["shutdown_drill"].observed == "not measured in the given runs"
    # v2.1 (WP21.6): facts that lived only in the audit or the manifest are record fields now
    assert checks["idle_lop"].observed and all(code.split(": ")[1] == "00"
                                               for code in checks["idle_lop"].observed.split(", "))
    assert checks["bus_overhead"].value is not None and checks["bus_overhead"].unit == "s"
    assert stage.record.result == "pass"  # the judged check (cleanup) passed; observations are the reviewer's
    recipe = bringup_records.record(zero, "L1", [result.run_id], recipe_id="system.zero_check")
    assert recipe.ok and recipe.record is not None and recipe.record.key == "system.zero_check"
    assert {m.quantity for m in recipe.record.measurements} >= {"smu3_floor", "smu6_floor"}


def test_probe_record_and_capture_on_hardware(stages: VisaWorld) -> None:
    world = stages
    bus = world.bus("lab_station")
    service = world.service(bus)
    report = B1500Admin(service).probe()
    assert report.ok and report.record is not None
    record = bringup_records.record(service, "L0", probe="latest", operator="owner")
    assert record.ok and record.record is not None and record.record.probe == report.record
    checks = {m.check: m for m in record.record.measurements if m.check}
    assert checks["identity"].passed is True and checks["identity"].observed.startswith("PASS: ")
    assert checks["inventory"].passed is True and record.record.runs == [] and record.record.result == "pass"

    capture = bringup_records.capture(service, ["probe"])
    assert capture.ok and capture.folder == "work/bringup/fixtures", capture.message
    kinds = {item.kind for item in capture.written}
    assert {"idn", "unt", "errx", "stb", "lop", "lrn", "ermod", "spst", "corrst", "adj"} <= kinds
    assert {"lrn90", "wgfmu_version"} <= kinds  # v2.1: the phase compensation mode, the wgfmu.dll file version
    for item in capture.written:
        fixture = load_fixture(world.root / item.path)  # the tests/fixtures/flex convention holds
        assert "hardware capture of probe record" in fixture.source and item.parsed
        if fixture.kind == "idn":  # the lab's IDN answers serial 0 already: nothing to anonymize
            assert fixture.body == "Agilent Technologies,B1500A,0,A.06.02.2023.0401" and not fixture.notes


def test_capture_of_a_hardware_run_writes_data_and_query_fixtures(stages: VisaWorld) -> None:
    world = stages
    service = world.service(world.bus(CONTACT["scenario"]))
    run_id = _hardware_run(world, service)
    capture = bringup_records.capture(service, [run_id])
    assert capture.ok and all("empty answer" in s for s in capture.skipped), capture.message  # *LRN? 62/81, no ASU
    data = [item for item in capture.written if item.kind == "fmt1"]
    assert len(data) == 1 and data[0].path == f"work/bringup/fixtures/{run_id}/fmt1_01.txt"
    fixture = load_fixture(world.root / data[0].path)
    assert fixture.terminator == "crlf" and len(fixture.points) == 42  # 21 steps x (I, source V)
    assert fixture.command.startswith("FMT 1,1; ") and fixture.command.endswith("XE")
    assert fixture.body == (world.run_dir(run_id) / "raw" / "block-000.txt").read_text("latin-1").rstrip("\r\n")
    errx = [item for item in capture.written if item.kind == "errx"]
    assert len(errx) == 1  # identical answers are written once
    (idn,) = [load_fixture(world.root / item.path) for item in capture.written if item.kind == "idn"]
    assert any(e.resp and "SIM0000001" in e.resp for e in world.run_events(run_id))
    assert idn.body.split(",")[2] == "0" and idn.expect["serial"] == "0" and "SIM0000001" not in idn.body
    assert any("anonymized" in note for note in idn.notes)
    refused = bringup_records.capture(service, [SIM_RUN])
    assert not refused.ok and refused.status == "refused" and "simulator" in refused.message


# -- v2.1 (WP21.6): the fixture kinds of plan §4.6 from visa-loop runs ----------------------------------------------

CORRECTION_OPEN = next(c for c in CORRECTION_CASES if c["recipe_id"] == "cmu.correction_open")


def test_capture_of_a_correction_run_writes_the_switch_and_correction_kinds(stages: VisaWorld) -> None:
    """``bringup capture`` of a hardware ``cmu.correction_open`` run (L6 agent step 8): the correction read-backs
    (``CORRL?``, ``DCORR?``, ``CORRDT?``) and the phase compensation mode (``*LRN? 90``) become fixtures the flex
    convention loads, each parsed by the driver; the switch read-backs of the pre-execute snapshot (the station
    declares ASUs and an SCUU, the scenario has none: ``*LRN? 62``/``81`` answer nothing) are named as skipped; the
    record carries the ``CORR?`` time."""
    world = stages
    service = world.service(world.bus(CORRECTION_OPEN["scenario"]))
    result = run_case(service, CORRECTION_OPEN)
    assert result.ok and result.run_id is not None and result.run_id.startswith("H"), result.message
    capture = bringup_records.capture(service, [result.run_id])
    assert capture.ok, capture.message
    by_kind: dict[str, list[Any]] = {}
    for item in capture.written:
        by_kind.setdefault(item.kind, []).append(item)
    assert {"corrl", "dcorr", "corrdt", "lrn90"} <= set(by_kind), sorted(by_kind)
    # the scenario has no ASU and no SCUU: *LRN? 62 and 81 answer nothing, which no single-line fixture holds
    empty = "empty answer (a fixture needs a body line; the audit keeps it)"
    assert sorted(capture.skipped) == [f"{result.run_id}: *LRN? 62: {empty}", f"{result.run_id}: *LRN? 81: {empty}"]
    for kind in ("corrl", "dcorr", "corrdt", "lrn90"):
        for item in by_kind[kind]:
            fixture = load_fixture(world.root / item.path)
            assert item.parsed and fixture.kind == kind and "hardware capture of run" in fixture.source, item
    corrl = [load_fixture(world.root / item.path).expect for item in by_kind["corrl"]]
    assert any(isinstance(e.get("count"), int) for e in corrl), corrl  # CORRL? ch: the list length before CORRDT?
    draft = bringup_records.record(service, "L6", [result.run_id], operator="owner")
    assert draft.ok and draft.record is not None, draft.message
    corr = [m for m in draft.record.measurements if m.quantity == "corr_s"]
    assert corr and corr[0].value is not None and corr[0].unit == "s" and corr[0].method.startswith("run audit")


def test_capture_of_a_qscv_run_on_the_scuu_writes_its_path_read_back(stages: VisaWorld) -> None:
    """With the SCUU recorded present (L0 physical step 2) the QSCV run reads the SCUU path back (``*LRN? 81``,
    L6 agent step 8): a ``lrn81`` fixture with the driver's reading of the path."""
    world = stages
    world.write_local("station.yaml", scuu_station())
    service = world.service(world.bus(QSCV["scenario"]))
    result = run_case(service, QSCV)
    assert result.ok and result.run_id is not None and result.run_id.startswith("H"), result.message
    capture = bringup_records.capture(service, [result.run_id])
    assert capture.ok, capture.message
    scuu = [load_fixture(world.root / i.path) for i in capture.written if i.kind == "lrn81"]
    assert scuu and all(f.command == "*LRN? 81" and set(f.expect) == {"7"} for f in scuu), scuu
    assert {f.expect["7"] for f in scuu} <= {0, 1, 2, 3, 4}


def test_capture_of_a_failed_wgfmu_run_writes_the_library_error_string(stages: VisaWorld) -> None:
    """The WGFMU instrument library's error string of a hardware run (here a firmware error 3050 the visa-loop's
    library returns for the DC reading) becomes a ``wgfmu_error`` fixture with its return and firmware code (L8 agent
    step 11); a clean run's record carries the library's DC reading time."""
    world = stages
    bus = world.bus(DC_SPOT["scenario"])
    service = world.service(bus)
    clean = run_case(service, DC_SPOT)
    assert clean.ok and clean.run_id is not None, clean.message
    draft = bringup_records.record(service, "L8", [clean.run_id], references=["r_wgfmu=1e5"], operator="owner")
    assert draft.ok and draft.record is not None, draft.message
    assert {m.quantity for m in draft.record.measurements} >= {"wgfmu_dc_read_s", "bus_call_s"}
    bus.inject(WgfmuErrorFault(fn="dc_measure_value", code=3050))
    failed = run_case(service, DC_SPOT)
    assert not failed.ok and failed.run_id is not None and "3050" in failed.message, failed.message
    capture = bringup_records.capture(service, [failed.run_id])
    assert capture.ok, capture.message
    (error,) = [load_fixture(world.root / i.path) for i in capture.written if i.kind == "wgfmu_error"]
    assert error.command == "WGFMU_dcmeasureValue" and error.body.startswith("firmware error 3050")
    assert error.expect == {"function": "dc_measure_value", "rc": -6, "code": 3050}
    assert "B1530A" in error.source and "PDF 97" in error.source
