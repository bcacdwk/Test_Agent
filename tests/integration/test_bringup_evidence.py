"""What a bring-up step's evidence must show (probe before adoption, one run per step, params, pin map, drills), owed
end steps and reconfirm after a break, stages signed by reviewed records, the definition digest and serial of records,
probe records, who recorded a step, the step specs and the steps lint."""

from __future__ import annotations

import hashlib
import shutil
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from b1500_test_agent.adapters.cli import app
from b1500_test_agent.adapters.cli import core as cli_core
from b1500_test_agent.bringup import records as bringup_records
from b1500_test_agent.bringup import station as bringup_station
from b1500_test_agent.bringup import steps as bringup_steps
from b1500_test_agent.bringup import verify as bringup_verify
from b1500_test_agent.bringup.ledger import BREAK, ledger_path
from b1500_test_agent.bringup.verify import StepArgs
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.devtools.skills.common import Lint
from b1500_test_agent.devtools.skills.stages import check_bringup, check_steps
from b1500_test_agent.models.sim import IdnOverride
from b1500_test_agent.models.validation import STEPS_FILE, StepDone, StepSpec
from b1500_test_agent.service import B1500Admin, B1500Service
from b1500_test_agent.service import evidence as evidence_reader
from tests.support.ledger import with_bringup_files
from tests.support.rehearsal import VisaRehearsal, abort_at_checkpoint
from tests.support.step_walk import STEPS, args_for, record, rehearsable, walk_deployment_and_start, walk_l0, walk_s0
from tests.support.visa_world import MEASUREMENT_CASES, VisaWorld, make_visa_world, run_case
from tests.support.world import REPO_ROOT, World

HUMAN = {"human": "done", "by": "Owner"}
CONTACT = next(c for c in MEASUREMENT_CASES if c["recipe_id"] == "basic.contact_resistor")
LAB_B1511A = ("lab_station_b1511a", lambda data: data.update(slots=[
    {**slot, "model": "B1511A"} if slot["slot"] in (5, 6) else slot for slot in data["slots"]]))
"""The lab inventory with B1511A MPSMUs where the committed example station says B1511B."""


@pytest.fixture
def steps_world(world: World) -> World:
    with_bringup_files(world.root)
    return world


@pytest.fixture
def lab(tmp_path: Path) -> Iterator[VisaWorld]:
    visa = make_visa_world(tmp_path / "visa")
    with_bringup_files(visa.root)
    yield visa
    visa.close()


def done(service: B1500Service, step_id: str, **extra: Any) -> StepDone:
    return bringup_steps.done(service, step_id, args_for(step_id, **extra), doctor=lambda: [("python", "PASS", "")])


def finished_run(service: B1500Service, recipe_id: str, pin_map: str, dut: str, **params: Any) -> str:
    """A run of ``recipe_id`` followed to its end (asynchronous runs too)."""
    plan = service.validate_plan(recipe_id=recipe_id, params=params or None, pin_map=pin_map, dut_profile=dut)
    assert plan.plan_id is not None and plan.tier in ("ok", "needs_confirmation"), plan.message
    result = (service.run_plan(plan.plan_id) if plan.tier == "ok"
              else service.run_confirmed_plan(plan.plan_id, plan.summary or ""))
    assert result.run_id is not None, result.message
    if result.outcome == "running":
        final = service.follow_run(result.run_id, poll_s=0.02)
        assert final is not None
        result = final
    return result.run_id


def walk_to_l1_runs(service: B1500Service) -> None:
    walk_deployment_and_start(service)
    walk_s0(service)
    walk_l0(service)
    for step_id in ("L1.A1", "L1.A2", "L1.P1", "L1.P2"):
        record(service, step_id)


# -- the probe before the station is adopted ---------------------------------------------------------------------------


def test_an_inventory_fail_is_expected_before_the_adoption_and_fails_the_check_after_it(lab: VisaWorld) -> None:
    walker = VisaRehearsal(lab)
    walker.walk(until="L0.A2")
    walker.land("lab_station", LAB_B1511A)  # the instrument: B1511A where the copied example station says B1511B
    service = walker.service
    admin = B1500Admin(service)
    first = admin.probe(wgfmu_session=True)
    assert [c.name for c in first.checks if c.status == "FAIL"] == ["inventory"], first.message
    a2 = walker.done("L0.A2", walker.args(STEPS.get("L0.A2"), probe="latest"))  # type: ignore[arg-type]
    assert a2.entry is not None and a2.entry.verdict == "pass"
    assert ("inventory FAIL expected before the station is adopted (L0.A4 proposes it, L0.P2 adopts it, L0.A5 "
            "checks the inventory)") in a2.entry.reason
    assert not admin.probe().ok
    a3 = walker.done("L0.A3", walker.args(STEPS.get("L0.A3"), probe="latest"))  # type: ignore[arg-type]
    assert a3.entry is not None and a3.entry.verdict == "pass"
    assert not admin.probe().ok  # a probe of its own: L0.A3's record is the evidence of L0.A3 only
    early = bringup_steps.done(service, "L0.A5", StepArgs(probe="latest"))  # the inventory check before the adoption
    assert early.entry is not None and early.entry.verdict == "fail" and "FAIL lines inventory" in early.entry.reason
    proposal = bringup_station.propose_station(service)
    assert proposal.ok and proposal.path is not None and not proposal.matches_local
    walker.done("L0.A4", walker.args(STEPS.get("L0.A4"), drafts=(proposal.path,)))  # type: ignore[arg-type]
    walker.done("L0.P2", walker.args(STEPS.get("L0.P2"), **walker.do_config(STEPS.get("L0.P2"))))  # type: ignore[arg-type]
    assert admin.probe().ok  # the adopted station matches the instrument
    after = bringup_steps.done(service, "L0.A5", StepArgs(probe="latest"))
    assert after.entry is not None and after.entry.verdict == "pass" and "no FAIL" in after.entry.reason
    walker.land("lab_station")  # the example's B1511B again: a FAIL after the adoption is never expected
    service = walker.service
    assert not B1500Admin(service).probe().ok
    late = bringup_steps.done(service, "L0.A3", walker.args(STEPS.get("L0.A3"), probe="latest"))  # type: ignore[arg-type]
    assert late.entry is not None and late.entry.verdict == "fail" and "FAIL lines inventory" in late.entry.reason


# -- one run is the evidence of one step; params, pin map, drills --------------------------------------------------


def test_one_zero_check_run_cannot_pass_l1_a4_a5_and_a6(steps_world: World) -> None:
    service = steps_world.service()
    walk_to_l1_runs(service)
    default = finished_run(service, "system.zero_check", "open-smus", "open-circuit")
    a4 = done(service, "L1.A4", runs=(default,))
    assert a4.entry is not None and a4.entry.verdict == "pass", a4.message
    again = done(service, "L1.A5", runs=(default,))
    assert again.status == "refused" and not again.recorded
    assert f"run {default} is already the evidence of L1.A4: L1.A5 takes runs of its own" in again.message
    other = finished_run(service, "system.zero_check", "open-smus", "open-circuit")
    short = done(service, "L1.A5", runs=(other,))
    assert short.entry is not None and short.entry.verdict == "fail"
    assert f"run {other} ran with integration = 'medium'; L1.A5 needs integration = 'long'" in short.entry.reason
    assert "L1.A5 needs samples = 50" in short.entry.reason
    long = finished_run(service, "system.zero_check", "open-smus", "open-circuit", integration="long", samples=50)
    assert done(service, "L1.A5", runs=(long,)).ok
    record(service, "L1.P3")
    drill = done(service, "L1.A6", runs=(default,))
    assert drill.status == "refused" and "already the evidence of L1.A4" in drill.message
    completed = finished_run(service, "system.zero_check", "open-smus", "open-circuit")
    no_drill = done(service, "L1.A6", runs=(completed,))
    assert no_drill.entry is not None and no_drill.entry.verdict == "fail"
    assert "no run ended aborted or cancelled among the runs given (L1.A6 needs one" in no_drill.entry.reason
    with abort_at_checkpoint(steps_world.state_dir, 1):  # the human's shutdown in a second window
        cancelled = finished_run(service, "system.zero_check", "open-smus", "open-circuit", integration="long",
                                 samples=50)
    assert evidence_reader.run_facts(service.config.get(), cancelled).manifest.outcome == "cancelled"
    assert done(service, "L1.A6", runs=(cancelled,)).ok
    steps_file = steps_world.root.joinpath(*STEPS_FILE)  # a step that declares `reuse` takes another step's run
    text = steps_file.read_text(encoding="utf-8")
    marked = "{id: L1.A5, who: agent, verify: run, rehearsal: run_sim, recipes: [system.zero_check], pin_map: open-smus"
    assert text.count(marked) == 1
    steps_file.write_text(text.replace(marked, marked + ", reuse: true").replace(
        "params: {integration: long, samples: 50}, feeds: [floor_smu3", "feeds: [floor_smu3"), encoding="utf-8")
    assert done(service, "L1.A5", runs=(default,)).ok


def test_params_and_pin_map_are_checked_on_every_run_of_the_step(steps_world: World) -> None:
    service = steps_world.service()
    walk_to_l1_runs(service)
    run = finished_run(service, "system.zero_check", "open-smus", "open-circuit", samples=30)
    facts = evidence_reader.run_facts(service.config.get(), run)
    step = STEPS.get("L1.A5")
    assert step is not None
    assert bringup_verify.run_problems(facts, step.model_copy(update={"params": {"samples": 30}}), "sim") == []
    assert bringup_verify.run_problems(facts, step.model_copy(update={"params": {"samples": 30.0}}), "sim") == []
    moved = step.model_copy(update={"params": {}, "pin_map": "mosfet-4t"})
    assert bringup_verify.run_problems(facts, moved, "sim") == [
        f"run {run} ran on pin map open-smus; L1.A5 runs on mosfet-4t"]


# -- the end steps a session owes after a break ------------------------------------------------------------------------


def test_a_break_without_the_end_steps_leaves_them_owed_until_recorded_or_waived(steps_world: World) -> None:
    service = steps_world.service()
    walk_deployment_and_start(service)
    walk_s0(service)  # a session with stage work and no end steps; then a night
    steps_world.clock.offset += BREAK + timedelta(hours=1)
    shown = bringup_steps.next_step(service)
    assert shown.step is not None and (shown.step.id, shown.step.state) == ("E1", "owed")
    assert shown.owed == ["E1", "E3"] and shown.message.startswith("SIMULATED the session of ")
    waive = "or the human waives it: uv run b1500 bringup done E1 --waive"
    assert any(step.startswith(waive) for step in shown.next_steps)
    status = bringup_station.bringup_status(service)
    assert status.owed == ["E1", "E3"] and any("owed by the session of" in step for step in status.next_steps)
    checked = bringup_steps.check(service)
    assert not checked.ok and [(g.step, g.owed) for g in checked.gaps] == [("E1", True), ("E3", True)]
    assert "--waive" in checked.gaps[0].reason
    not_owed = bringup_steps.done(service, "R1", StepArgs(waive=True, **HUMAN))
    assert not_owed.status == "refused" and "only an end step an earlier session owes can be waived" in not_owed.message
    wordless = bringup_steps.done(service, "E1", StepArgs(waive=True))
    assert wordless.status == "refused" and "--human" in wordless.message
    waived = bringup_steps.done(service, "E1", StepArgs(waive=True, human="skip it, I shut it down myself",
                                                         by="Owner"))
    assert waived.ok and waived.entry is not None and waived.entry.verify == "waiver"
    assert waived.entry.reason.startswith("waived by Owner: owed by the session of")
    assert waived.next is not None and (waived.next.id, waived.next.state) == ("E3", "owed")
    e3 = done(service, "E3")  # the ledger check does not count the owed E3 it settles
    assert e3.ok and e3.next is not None and e3.next.id == "R1", e3.message
    assert bringup_steps.check(service).ok and bringup_steps.next_step(service).owed == []
    assert bringup_steps.done(service, "E1", StepArgs(waive=True, **HUMAN)).status == "refused"  # nothing owed now


def test_owed_end_steps_recorded_in_the_next_session_also_end_it(steps_world: World) -> None:
    service = steps_world.service()
    walk_deployment_and_start(service)
    walk_s0(service)
    steps_world.clock.offset += BREAK + timedelta(hours=1)
    for step_id in rehearsable(STEPS.session_start):  # the new session starts without settling the old one
        record(service, step_id)
    shown = bringup_steps.next_step(service)
    assert shown.step is not None and shown.step.id == "L0.P1" and shown.owed == ["E1", "E3"]
    assert any(note.startswith("owed: the session of") for note in shown.notes)
    assert {g.step for g in bringup_steps.check(service).gaps if g.owed} == {"E1", "E3"}
    assert done(service, "E1").ok
    ended = done(service, "E3")
    assert ended.ok and ended.next is not None and ended.next.id == "R1"  # owed settled and this session ended
    assert bringup_steps.check(service).ok


def test_no_stage_step_after_a_step_to_confirm_again(steps_world: World) -> None:
    service = steps_world.service()
    walk_to_l1_runs(service)
    run = finished_run(service, "system.zero_check", "open-smus", "open-circuit")
    steps_world.clock.offset += BREAK + timedelta(hours=1)
    for step_id in rehearsable(STEPS.session_start):
        record(service, step_id)
    refused = done(service, "L1.A4", runs=(run,))
    assert refused.status == "refused" and not refused.recorded
    assert "L1.P1 must be confirmed again after the break first" in refused.message
    assert done(service, "L1.P4").status == "refused"  # far ahead: refused too
    assert done(service, "L1.A2").ok  # a step before it may be recorded again
    record(service, "L1.P1")
    assert done(service, "L1.A4", runs=(run,)).ok


# -- stages signed by reviewed records ---------------------------------------------------------------------------------


def test_a_lost_ledger_keeps_the_stages_its_reviewed_records_sign(lab: VisaWorld) -> None:
    walker = VisaRehearsal(lab)
    walker.walk(until="L0.P1")  # S0 reviewed into validation/hw/stage-s0.yaml
    assert (lab.root / "validation" / "hw" / "stage-s0.yaml").is_file()
    ledger_path(walker.service.config.get()).unlink()  # a disk failure, a re-cloned PC
    for spec in [*STEPS.deployment, *STEPS.session_start]:
        walker.step(spec.id)
    shown = bringup_steps.next_step(walker.service)
    assert shown.step is not None and shown.step.id == "L0.P1", shown.message
    assert shown.progress["S0"] == "15/15"
    walker.step("L0.P1")
    status = {s.stage: s.state for s in bringup_station.bringup_status(walker.service).stages}
    assert status["S0"] == "signed"
    checked = bringup_steps.check(walker.service, "S0")
    assert checked.ok and any("passed by reviewed records in validation/hw/" in note for note in checked.notes)


# -- the recipe definition a run stored; the serial in records ---------------------------------------------------------


def test_a_status_only_recipe_edit_still_drafts_older_runs(lab: VisaWorld, tmp_path: Path) -> None:
    service = lab.service(lab.bus(CONTACT["scenario"]))
    result = run_case(service, CONTACT)
    assert result.run_id is not None and result.run_id.startswith("H"), result.message
    facts = evidence_reader.run_facts(service.config.get(), result.run_id)
    entry = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT).entry("basic.contact_resistor")
    assert facts.manifest.recipe_definition_sha256 == entry.definition_sha256
    recipes = tmp_path / "recipes"
    shutil.copytree(REPO_ROOT / "recipes", recipes)
    path = recipes / "basic" / "contact_resistor.yaml"
    text = path.read_text(encoding="utf-8")
    assert text.count("\nstatus: sim_validated\n") == 1
    path.write_text(text.replace("\nstatus: sim_validated\n", "\nstatus: draft\n"), encoding="utf-8")
    edited = lab.service(lab.bus(CONTACT["scenario"]), registry=RecipeRegistry.load(recipes, repo_root=REPO_ROOT))
    draft = bringup_records.record(edited, "L2", [result.run_id], operator="owner")
    assert draft.ok and draft.record is not None, draft.message
    assert draft.record.recipe_sha256 == entry.definition_sha256


def test_records_keep_the_serial_only_as_its_sha256(lab: VisaWorld) -> None:
    raw = "Keysight Technologies,B1500A,MY54321000,A.06.02.2023.0401"
    bus = lab.bus(CONTACT["scenario"], faults=[IdnOverride(idn=raw)])
    service = lab.service(bus)
    result = run_case(service, CONTACT)
    assert result.run_id is not None, result.message
    draft = bringup_records.record(service, "L2", [result.run_id], operator="owner")
    assert draft.ok and draft.record is not None and draft.path is not None, draft.message
    station = draft.record.station
    assert station.idn == "Keysight Technologies,B1500A,0,A.06.02.2023.0401"
    assert (station.model, station.firmware) == ("B1500A", "A.06.02.2023.0401")
    assert station.serial_sha256 == hashlib.sha256(b"MY54321000").hexdigest()
    assert "MY54321000" not in (lab.root / draft.path).read_text(encoding="utf-8")


# -- probe records -----------------------------------------------------------------------------------------------------


def test_latest_is_the_newest_probe_record_under_work_bringup(steps_world: World) -> None:
    service = steps_world.service()
    report = B1500Admin(service).probe()
    assert report.ok and report.record is not None
    bundle = service.config.get()
    assert evidence_reader.probe_facts(bundle, "latest").path == report.record
    folder = steps_world.root / "work" / "bringup"
    stem = Path(report.record).stem
    second = folder / f"{stem}-2.json"  # a second record of the same millisecond
    second.write_bytes((steps_world.root / report.record).read_bytes())
    (folder / "probe-notes.json").write_text("{}", encoding="utf-8")  # not a probe record name
    assert evidence_reader.probe_facts(bundle, "latest").path.endswith(second.name)
    outside = steps_world.root / "probe.json"
    outside.write_bytes(second.read_bytes())
    with pytest.raises(Exception, match="a probe record lies under work/bringup/"):
        evidence_reader.probe_facts(bundle, "probe.json")


# -- who recorded it ---------------------------------------------------------------------------------------------------


def test_an_unset_marker_without_a_terminal_is_not_the_human(steps_world: World,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in steps_world.env().items():
        monkeypatch.setenv(key, value)
    for name in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "AI_AGENT", "CODEX_SANDBOX", "CODEX_MANAGED_BY_NPM"):
        monkeypatch.delenv(name, raising=False)  # `env -u CLAUDECODE ...`: no marker left
    runner = CliRunner()  # standard input is no terminal

    def actor(step: str) -> str:
        result = runner.invoke(app, ["bringup", "done", step, "--human", "installed", "--by", "Owner", "--json"])
        assert result.exit_code == 0, result.output
        entry = StepDone.model_validate_json(result.stdout).entry
        assert entry is not None
        return entry.actor

    assert actor("D1") == "human_via_agent"
    monkeypatch.setattr(cli_core, "is_interactive", lambda: True)
    assert actor("D4") == "human"
    monkeypatch.setenv("CLAUDECODE", "1")
    assert actor("D6") == "human_via_agent"


# -- the step specs and the lint ---------------------------------------------------------------------------------------


def test_step_specs_refuse_checks_their_kind_cannot_hold() -> None:
    base = {"id": "L1.A9", "who": "agent", "verify": "run", "rehearsal": "run_sim", "recipes": ["system.zero_check"]}
    assert StepSpec.model_validate({**base, "outcomes_required": [["completed"]]}).outcomes_required == [["completed"]]
    for bad, message in (({"outcomes_required": [["aborted"]]}, "an outcome the step does not accept"),
                         ({"outcomes_required": [[]]}, "at least 1 item"),
                         ({"verify": "observation", "keys": ["x"], "params": {"samples": 3}}, "params and pin_map"),
                         ({"verify": "capture", "reuse": True}, "outcomes_required and reuse belong to verify run")):
        with pytest.raises(ValidationError, match=message):
            StepSpec.model_validate({**base, **bad})
    assert StepSpec.model_validate({**base, "text": "a step whose stage text follows"}).text  # a stage step may


def _lint_steps(skill_dir: Path) -> list[str]:
    lint = Lint(skill_dir.parent.parent.parent, REPO_ROOT / "recipes", REPO_ROOT / "config")
    registry = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)
    runbooks = sorted(p.stem for p in (REPO_ROOT / ".agents" / "skills" / "b1500-debug" / "runbooks").glob("*.md"))
    stages = check_bringup(lint, skill_dir, registry)
    check_steps(lint, skill_dir, registry, stages, runbooks)
    return [p.message for p in lint.problems if p.code == "steps"]


def test_the_lint_takes_a_stage_steps_text_from_one_place(tmp_path: Path) -> None:
    skill = tmp_path / "repo" / ".agents" / "skills" / "b1500-bringup"
    shutil.copytree(REPO_ROOT / ".agents" / "skills" / "b1500-bringup", skill)
    assert _lint_steps(skill) == []
    path = skill / "steps.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    l0 = data["stages"]["L0"]
    stage_file = skill / "stages" / "l0-probe-config.md"  # agent item 8 gone from the stage file: no text anywhere
    text = stage_file.read_text(encoding="utf-8")
    item = text[text.index("8. Lab PC only"):text.index("\n\n", text.index("8. Lab PC only"))]
    stage_file.write_text(text.replace(item + "\n", ""), encoding="utf-8")
    next(s for s in l0 if s["id"] == "L0.A1")["text"] = "a second text"
    next(s for s in data["stages"]["L1"] if s["id"] == "L1.A5")["params"]["sample_count"] = 5
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    assert _lint_steps(skill) == [
        "step L0.A8 names no numbered item of l0-probe-config.md and gives no text",
        "step L0.A1: its text is item A1 of l0-probe-config.md; drop `text` here (one place)",
        "L1.A5: params sample_count are no parameters of system.zero_check"]


def test_the_new_hardware_steps_take_their_keys() -> None:
    keys = {s.id: s.keys for s in STEPS.all()}
    assert keys["L0.A8"] == ["easyexpert_running"] and keys["L2.A12"] == ["opposite_compliance"]
    assert keys["L8.A12"] == ["wgfmu_overrange"] and keys["L0.A7"] == ["persistent_settings"]
    for step, key in (("L8.A10", "done_status"), ("L8.A10", "stdio_clean"), ("L2.A3", "sweep_time_ratio"),
                      ("L4.A4", "sweep_time_ratio"), ("L3.A6", "abort_source_status"), ("L6.A2", "mfcmu_lop_0v"),
                      ("L1.A4", "lop_two_slot"), ("L1.A6", "cleanup_attempt1_clean"), ("L9.P1", "power_plan"),
                      ("L10.P3", "shell_tool"), ("L10.P3", "codex_writes_codex"), ("L10.P3", "allow_redirect")):
        assert key in keys[step], (step, key)
    drills = {s.id: s.outcomes_required for s in STEPS.all() if s.outcomes_required}
    assert drills == {"L1.A6": [["aborted", "cancelled"]], "L9.A8": [["cancelled"], ["aborted"]],
                      "L9.A10": [["cancelled"], ["aborted"]]}
