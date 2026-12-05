"""Bring-up steps, the step ledger and ``next | done | check`` on the simulator: the committed sequence, refusals that
write nothing, the walk through deployment, session start, S0, L0 and L1's first runs, failures, a damaged ledger,
``check`` scopes, ``bringup status``, every verifier on simulator evidence, the human's deferral of a stage step, the
records an optional recipe without a run does not need, the failure routes of an active run and of doctor, and the
owner-accepted exceptions (a stage signed with exceptions, files that are not counted, the records they no longer
need, ``check``, ``next`` and the review step honouring them)."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from b1500_test_agent.adapters.cli.bringup import status_lines
from b1500_test_agent.bringup import ledger as bringup_ledger
from b1500_test_agent.bringup import station as bringup_station
from b1500_test_agent.bringup import steps as bringup_steps
from b1500_test_agent.bringup.ledger import effective_kind, read_ledger, stage_items
from b1500_test_agent.bringup.verify import ACTIVE_RUN_ROUTE, VERIFIERS, Ctx, Refused, StepArgs, run_problems
from b1500_test_agent.catalog.running import ActiveRun
from b1500_test_agent.models.run import FaultRecord
from b1500_test_agent.models.validation import (
    EXCEPTIONS_DIR,
    STAGE_FILES_DIR,
    STAGES,
    VALIDATION_DIR,
    LedgerEntry,
    RecordStep,
    StepSpec,
    ValidationRecord,
)
from b1500_test_agent.service import B1500Admin, B1500Service
from b1500_test_agent.service import evidence as evidence_reader
from tests.support.ledger import with_bringup_files
from tests.support.step_walk import STEPS, done, record, rehearsable, walk_deployment_and_start, walk_l0, walk_s0
from tests.support.visa_world import VisaWorld, make_visa_world
from tests.support.world import REPO_ROOT, World


@pytest.fixture
def steps_world(world: World) -> World:
    with_bringup_files(world.root)
    return world


def ledger_file(world: World) -> Path:
    return world.state_dir / "bringup" / "ledger-sim.jsonl"


def confirmed_run(service: B1500Service, recipe_id: str, pin_map: str, dut: str, **params: Any) -> str:
    plan = service.validate_plan(recipe_id=recipe_id, params=params or None, pin_map=pin_map, dut_profile=dut)
    assert plan.plan_id is not None and plan.tier in ("ok", "needs_confirmation"), plan.message
    if plan.tier == "ok":
        result = service.run_plan(plan.plan_id)
    else:
        assert plan.summary is not None
        result = service.run_confirmed_plan(plan.plan_id, plan.summary)
    assert result.ok and result.run_id is not None and result.run_id.startswith("S"), result.message
    return result.run_id


def contact_run(service: B1500Service) -> str:
    return confirmed_run(service, "basic.contact_resistor", "resistor-2t", "resistor-generic", v_start=0, v_stop=0)


# -- the committed sequence -------------------------------------------------------------------------------------------


def test_the_committed_sequence_covers_every_numbered_stage_item_once() -> None:
    assert (len(STEPS.deployment), len(STEPS.session_start), len(STEPS.session_end)) == (12, 4, 5)
    assert [s.id for s in STEPS.deployment] == [f"D{n}" for n in range(1, 13)]
    assert list(STEPS.stages) == list(STAGES)
    items = 0
    pending: list[str] = []
    for stage, specs in STEPS.stages.items():
        text = REPO_ROOT.joinpath(*STAGE_FILES_DIR, f"{STAGES[stage][0]}.md").read_text(encoding="utf-8")
        numbered = set(stage_items(text))
        items += len(numbered)
        named = [s.id.split(".", 1)[1] for s in specs if not s.is_review and s.text is None]
        assert sorted(named) == sorted(numbered) and len(named) == len(set(named)), stage
        own = [s for s in specs if s.text is not None]  # steps added before their stage text: their own text
        assert not {s.id.split(".", 1)[1] for s in own} & numbered, stage
        for spec in own:  # a new step takes the next number of its kind: no existing id changes
            kind, number = spec.id.split(".", 1)[1][0], int(spec.id.split(".", 1)[1][1:])
            assert number == 1 + max(int(i[1:]) for i in numbered if i[0] == kind), spec.id
        pending += [s.id for s in own]
        assert specs[-1].id == f"{stage}.R" and specs[-1].verify == "review"
    physical = sum(s.id.split(".")[1].startswith("P") for specs in STEPS.stages.values() for s in specs)
    assert items == 179 and physical == 67 and pending == []
    assert sum(len(v) for v in STEPS.stages.values()) == 191


def test_every_stage_check_is_fed_and_every_step_can_be_recorded_its_way() -> None:
    for stage, specs in STEPS.stages.items():
        front = bringup_ledger.load_stage(REPO_ROOT, stage)[1]
        assert front is not None
        fed = {check for spec in specs for check in spec.feeds}
        assert {c.id for c in front.checks} <= fed, stage
    for spec in STEPS.all():
        for backend in ("sim", "visa"):
            kind = effective_kind(spec, backend)  # type: ignore[arg-type]
            if kind is not None:
                assert kind in VERIFIERS
                line = bringup_steps.done_line(spec, kind)
                assert line.startswith(f"uv run b1500 bringup done {spec.id}")
                assert ("--human" in line) == (spec.who == "human" or kind == "confirm")


# -- next and refusals ------------------------------------------------------------------------------------------------


def test_next_on_an_empty_simulator_ledger_is_d1_and_writes_nothing(steps_world: World) -> None:
    result = bringup_steps.next_step(steps_world.service())
    assert result.ok and result.simulated and result.step is not None and result.step.id == "D1"
    assert result.message.startswith("SIMULATED next step D1 (D, human, verify confirm): Git for Windows")
    assert result.step.done == 'uv run b1500 bringup done D1 --human "<the human\'s own words>" --by <NAME>'
    assert result.progress["D"] == "0/7" and result.progress["S0"] == "0/14" and result.progress["E"] == "0/2"
    assert result.ledger == "data/state/bringup/ledger-sim.jsonl" or result.ledger.endswith("ledger-sim.jsonl")
    assert any("never signs a hardware stage" in note for note in result.notes)
    assert not ledger_file(steps_world).exists()


def test_refusals_write_nothing(steps_world: World) -> None:
    service = steps_world.service()
    cases = [
        ("D99", {}, "unknown step 'D99'"),
        ("D1", {"human": None, "by": None}, "records the human's own words"),
        ("D1", {"by": None}, "records the human's own words"),
        ("D2", {}, "not rehearsed on the simulator"),
        ("S0.A1", {}, "session 0 (deployment) is not complete: D1"),
        ("R1", {}, "session 0 (deployment) is not complete"),
    ]
    for step_id, extra, message in cases:
        result = done(service, step_id, **extra)
        assert not result.ok and result.status == "refused" and not result.recorded, result.message
        assert message in result.message, (step_id, result.message)
    without_doctor = bringup_steps.done(service, "D7", StepArgs(), doctor=None)
    assert without_doctor.status == "refused" and "runs `uv run b1500 doctor`" in without_doctor.message
    assert not ledger_file(steps_world).exists()
    calls = [e.data for e in steps_world.audit_events() if e.ev == "tool_call" and e.data
             and e.data.get("tool") == "bringup_done"]
    assert len(calls) == len(cases) + 1 and all(c["status"] == "refused" for c in calls)


def test_the_walk_moves_through_the_sequence(steps_world: World) -> None:
    service = steps_world.service()
    first = record(service, "D1")
    assert first.entry is not None and first.entry.seq == 1
    assert first.entry.actor == "agent" and first.entry.verify == "confirm" and first.entry.backend == "sim"
    assert first.entry.evidence.human is not None and first.entry.evidence.human.quote == "done"
    assert first.next is not None and first.next.id == "D4"  # D2, D3 are lab only (skip on the simulator)
    walk = rehearsable(STEPS.deployment)[1:]
    for step_id in walk:
        record(service, step_id)
    after_deployment = bringup_steps.next_step(service)
    assert after_deployment.step is not None and after_deployment.step.id == "R1"
    refused = done(service, "S0.A1")
    assert refused.status == "refused" and "this session starts with R1, R2, R3, R4" in refused.message
    for step_id in rehearsable(STEPS.session_start):
        record(service, step_id)
    following = bringup_steps.next_step(service)
    assert following.step is not None and following.step.id == "S0.A1"
    assert following.step.text.startswith("`uv run b1500 bringup status`: confirm that S0 is next")
    assert "--observe next_stage=<VALUE>" in following.step.done
    entries = read_ledger(ledger_file(steps_world)).entries
    assert [e.seq for e in entries] == list(range(1, len(entries) + 1))


def test_a_failure_is_recorded_and_next_stays_on_it(steps_world: World) -> None:
    service = steps_world.service()
    for step_id in rehearsable(STEPS.deployment)[:3]:  # D1, D4, D6
        record(service, step_id)
    failing = done(service, "D7", doctor=[("config", "FAIL", "broken"), ("python", "PASS", "")])
    assert failing.recorded and not failing.ok and failing.status == "error" and failing.entry is not None
    assert failing.entry.verdict == "fail" and "doctor: FAIL config" in failing.entry.reason
    assert failing.next_steps[0].startswith("stop: quote the doctor's FAIL and WARN lines (doctor: FAIL config)")
    assert bringup_steps.UPDATE_ROUTE in failing.next_steps
    assert not any("safe_shutdown(" in step or "b1500 fault clear" in step for step in failing.next_steps)
    stays = bringup_steps.next_step(service)
    assert stays.step is not None and stays.step.id == "D7" and stays.step.state == "failed"
    assert stays.step.last_reason is not None and "FAIL config" in stays.step.last_reason
    assert stays.message.startswith("SIMULATED stays on the failed step D7")
    again = record(service, "D7")
    assert again.next is not None and again.next.id == "D8"


def test_must_pass_lines_take_info_on_the_simulator_only_pass(steps_world: World) -> None:
    service = steps_world.service()
    for step_id in rehearsable(STEPS.deployment):
        record(service, step_id)
    warned = done(service, "R1", doctor=[("harness versions", "WARN", "run update")])
    assert warned.entry is not None and warned.entry.verdict == "fail"
    assert "must PASS: harness versions WARN" in warned.entry.reason
    record(service, "R1", doctor=[("harness versions", "INFO", "no harness CLI on PATH")])


def test_s0_and_l0_rehearsed_with_probe_and_proposal_files(steps_world: World) -> None:
    service = steps_world.service()
    walk_deployment_and_start(service)
    walk_s0(service)
    status = bringup_station.bringup_status(service)
    s0 = next(s for s in status.stages if s.stage == "S0")
    assert (s0.state, s0.steps_done, s0.steps_total) == ("rehearsed", 14, 14)
    assert status.next_stage == "L0" and status.next_step == "L0.P1"
    assert status.message.startswith("SIMULATED next stage L0:") and "(open, steps 0/10)" in status.message
    walk_l0(service)
    entries = {e.step: e for e in read_ledger(ledger_file(steps_world)).entries}
    assert entries["L0.A2"].evidence.probe is not None and entries["L0.A2"].verify == "probe"
    assert entries["L0.A4"].evidence.drafts[0].ref.endswith("work/bringup/station.proposed.yaml")
    assert entries["L0.A7"].verify == "refusal" and "simulator refuses" in entries["L0.A7"].reason
    assert entries["L0.P2"].verify == "confirm"  # config adoption: the human's done on the simulator
    checked = bringup_steps.check(service, "L0")
    assert checked.ok and checked.scope == "L0", [g.reason for g in checked.gaps]
    every = bringup_steps.check(service, all_stages=True)
    assert not every.ok and {g.step for g in every.gaps} >= {"L1.A1", "L10.A5"}
    assert "L0.R" not in {g.step for g in every.gaps}  # review steps are lab only
    l0 = next(s for s in bringup_station.bringup_status(service).stages if s.stage == "L0")
    assert l0.state == "rehearsed" and l0.records[0].state == "missing"


def test_runs_of_l1(steps_world: World) -> None:
    service = steps_world.service()
    walk_deployment_and_start(service)
    walk_s0(service)
    walk_l0(service)
    for step_id in ("L1.A1", "L1.A2", "L1.P1", "L1.P2"):
        record(service, step_id)
    self_test = confirmed_run(service, "system.self_test", "open-smus", "open-circuit")
    self_cal = confirmed_run(service, "system.self_cal", "open-smus", "open-circuit")
    missing = done(service, "L1.A3", runs=(self_test,))
    assert missing.entry is not None and missing.entry.verdict == "fail"
    assert "no run of system.self_cal among the runs given" in missing.entry.reason
    passed = record(service, "L1.A3", runs=(self_test, self_cal))
    assert passed.entry is not None and [r.ref for r in passed.entry.evidence.runs] == [self_test, self_cal]
    assert passed.next is not None and passed.next.id == "L1.A4"


def test_a_damaged_ledger_line_stops_check_next_and_done(steps_world: World) -> None:
    service = steps_world.service()
    record(service, "D1")
    record(service, "D4")
    assert bringup_steps.check(service).ok
    path = ledger_file(steps_world)
    lines = path.read_text(encoding="utf-8").splitlines()
    path.write_text(lines[0][:-5] + "\n" + lines[1] + "\n", encoding="utf-8")  # the first line cut short
    damaged = bringup_steps.check(service)
    assert not damaged.ok and damaged.gaps[0].step == "-"
    assert damaged.gaps[0].reason.startswith("damaged: line 1 is not a ledger entry (JSONDecodeError)")
    blocked = done(service, "D6")
    assert blocked.status == "refused" and "is damaged" in blocked.message and not blocked.recorded
    shown = bringup_steps.next_step(service)
    assert not shown.ok and shown.status == "error" and "is damaged" in shown.message


def test_a_latched_fault_fails_the_station_step(steps_world: World) -> None:
    service = steps_world.service()
    for step_id in rehearsable(STEPS.deployment):
        record(service, step_id)
    record(service, "R1")
    steps_world.state_dir.mkdir(parents=True, exist_ok=True)
    fault = FaultRecord(reason="test fault", run_id=None, set_at=datetime.now(UTC))
    (steps_world.state_dir / "fault.json").write_text(fault.model_dump_json(), encoding="utf-8")
    result = done(service, "R2")
    assert result.entry is not None and result.entry.verdict == "fail"
    assert "fault latched: test fault" in result.entry.reason
    assert any("station: fault latched" in fact for fact in result.entry.evidence.facts)


# -- verifiers on simulator evidence ----------------------------------------------------------------------------------


def ctx_for(service: B1500Service, spec: StepSpec, args: StepArgs) -> Ctx:
    bundle = service.config.get()
    return Ctx(service, bundle, STEPS, spec, spec.verify, args)


def spec(**fields: Any) -> StepSpec:
    values: dict[str, Any] = {"id": "L2.A3", "who": "agent", "verify": "run", "rehearsal": "run_sim"}
    values.update(fields)
    return StepSpec.model_validate(values)


def test_run_verifier_on_simulator_runs(steps_world: World) -> None:
    service = steps_world.service()
    run_id = contact_run(service)
    good = spec(recipes=["basic.contact_resistor"])
    verdict, reason = VERIFIERS["run"](ctx_for(service, good, StepArgs(runs=(run_id,))))
    assert verdict == "pass" and run_id in reason
    other = spec(recipes=["mosfet.idvg"])
    verdict, reason = VERIFIERS["run"](ctx_for(service, other, StepArgs(runs=(run_id,))))
    assert verdict == "fail" and "is a run of basic.contact_resistor; L2.A3 takes mosfet.idvg" in reason
    assert "no run of mosfet.idvg" in reason
    drill = spec(recipes=["basic.contact_resistor"], outcomes=["aborted", "cancelled"])
    verdict, reason = VERIFIERS["run"](ctx_for(service, drill, StepArgs(runs=(run_id,))))
    assert verdict == "fail" and "L2.A3 needs aborted or cancelled" in reason
    for runs, message in [((), "give the runs"), (("S1",), "not run ids"),
                          (("S20261201T093012Z-1a2b",), "run S20261201T093012Z-1a2b")]:
        with pytest.raises(Refused, match=message):
            VERIFIERS["run"](ctx_for(service, good, StepArgs(runs=runs)))
    bundle = service.config.get()
    assert run_problems(evidence_reader.run_facts(bundle, run_id), good, "visa") == [
        f"run {run_id} ran on backend sim: the visa ledger takes hardware runs (H...) only"]
    run_dir = next(p for p in steps_world.runs_dir.rglob(run_id) if p.is_dir())
    (run_dir / "data.csv").write_text("step\n0\n", encoding="utf-8")
    verdict, reason = VERIFIERS["run"](ctx_for(service, good, StepArgs(runs=(run_id,))))
    assert verdict == "fail" and "files changed since the run (data.csv)" in reason


def test_probe_proposal_and_capture_refusal_verifiers(steps_world: World) -> None:
    service = steps_world.service()
    probe_spec = spec(id="L0.A2", verify="probe")
    with pytest.raises(Refused, match="no probe record"):
        VERIFIERS["probe"](ctx_for(service, probe_spec, StepArgs(probe="latest")))
    assert B1500Admin(service).probe().ok
    verdict, reason = VERIFIERS["probe"](ctx_for(service, probe_spec, StepArgs(probe="latest")))
    assert verdict == "pass" and "no FAIL" in reason
    proposal = bringup_station.propose_station(service)
    assert proposal.path is not None
    station = spec(id="L0.A4", verify="proposal", config=["station"])
    verdict, _ = VERIFIERS["proposal"](ctx_for(service, station, StepArgs(drafts=(proposal.path,))))
    assert verdict == "pass"
    pin_map = spec(id="L1.A2", verify="proposal", config=["pinmap", "dut"])
    verdict, reason = VERIFIERS["proposal"](ctx_for(service, pin_map, StepArgs(drafts=(proposal.path,))))
    assert verdict == "fail" and "not a pinmap" in reason and "no pinmap, dut proposal among the files" in reason
    outside = steps_world.root / "config" / "pinmaps" / "open-smus.example.yaml"
    with pytest.raises(Refused, match="a proposal file lies under"):
        VERIFIERS["proposal"](ctx_for(service, pin_map, StepArgs(drafts=(str(outside),))))
    work = steps_world.root / "work" / "bringup"
    shutil.copy2(outside, work / "open-smus.yaml")
    shutil.copy2(steps_world.root / "config" / "duts" / "open-circuit.example.yaml", work / "open-circuit.yaml")
    verdict, reason = VERIFIERS["proposal"](ctx_for(service, pin_map, StepArgs(
        drafts=("work/bringup/open-smus.yaml", "work/bringup/open-circuit.yaml"))))
    assert verdict == "pass" and "dut, pinmap" in reason
    run_id = contact_run(service)
    capture = spec(id="L1.A8", verify="capture", rehearsal="refusal", recipes=["basic.contact_resistor"])
    verdict, reason = VERIFIERS["refusal"](ctx_for(service, capture, StepArgs(runs=(run_id,))))
    assert verdict == "pass" and "refuses" in reason


def test_hw_suite_verifier_reads_the_junit_file(steps_world: World) -> None:
    service = steps_world.service()
    suite = spec(id="E2", who="human", verify="hw_suite", rehearsal="skip", text="hardware suite")
    work = steps_world.root / "work" / "bringup"
    work.mkdir(parents=True, exist_ok=True)
    cases = {
        "pass.xml": (('<testcase name="test_stage_records[L1]"/><testcase name="test_stage_records[L2]">'
                      '<skipped message="no record of stage L2 yet"/></testcase>'), "pass"),
        "fail.xml": ('<testcase name="test_stage_records[L1]"><failure message="boom"/></testcase>', "1 failed"),
        "gate.xml": (('<testcase name="test_probe"><skipped message="hardware test: B1500_HW is unset, not 1"/>'
                      '</testcase>'), "skipped by the gate"),
        "empty.xml": ("", "lists no test"),
    }
    for name, (body, expected) in cases.items():
        (work / name).write_text(f'<?xml version="1.0"?><testsuites><testsuite name="pytest">{body}</testsuite>'
                                 "</testsuites>", encoding="utf-8")
        verdict, reason = VERIFIERS["hw_suite"](ctx_for(service, suite, StepArgs(drafts=(f"work/bringup/{name}",))))
        assert (verdict == "pass") == (expected == "pass") and (expected == "pass" or expected in reason), reason
    (work / "broken.xml").write_text("<testsuites>", encoding="utf-8")
    verdict, reason = VERIFIERS["hw_suite"](ctx_for(service, suite, StepArgs(drafts=("work/bringup/broken.xml",))))
    assert verdict == "fail" and "not a JUnit XML file" in reason
    with pytest.raises(Refused, match="JUnit file"):
        VERIFIERS["hw_suite"](ctx_for(service, suite, StepArgs()))


def test_review_verifier_needs_every_record_of_the_stage(steps_world: World) -> None:
    service = steps_world.service()
    review = spec(id="S0.R", who="human", verify="review", rehearsal="skip")
    verdict, reason = VERIFIERS["review"](ctx_for(service, review, StepArgs()))
    assert verdict == "fail" and "validation/hw/stage-s0.yaml missing" in reason


def test_status_and_record_steps_without_a_ledger(steps_world: World) -> None:
    service = steps_world.service()
    status = bringup_station.bringup_status(service)
    assert status.next_step == "D1" and status.ledger is None
    l1 = next(s for s in status.stages if s.stage == "L1")
    assert (l1.state, l1.steps_done, l1.steps_total) == ("open", 0, 12)
    steps, missing = bringup_steps.record_steps(service, service.config.get(), "L1")
    assert steps == [] and missing[:2] == ["L1.A1", "L1.A2"] and "L1.A8" in missing and "L1.R" not in missing


def test_status_without_steps_yaml_is_refused(world: World) -> None:
    shutil.copytree(REPO_ROOT.joinpath(*STAGE_FILES_DIR), world.root.joinpath(*STAGE_FILES_DIR))
    status = bringup_station.bringup_status(world.service())
    assert status.status == "refused" and "steps.yaml is missing" in status.message


# -- deferral, optional records, active runs and doctor routes --------------------------------------------------------

DRILLS = {"L9.A2", "L9.A3", "L9.A5", "L9.A8", "L9.A10"}


def passed_through(world: World, service: B1500Service, *stages: str, skip: tuple[str, ...] = ()) -> None:
    """Synthetic passing entries, now, for the deployment, the session start and every rehearsed step of ``stages``
    (review steps and ``skip`` left out): the ledger of a session that reached the next stage."""
    now = service.executor.now()
    specs = [*STEPS.deployment, *STEPS.session_start, *(s for stage in stages for s in STEPS.stages[stage])]
    for each in specs:
        kind = effective_kind(each, "sim")
        if kind is None or each.is_review or each.id in skip:
            continue
        bringup_ledger.append_entry(ledger_file(world), lambda seq, each=each, kind=kind: LedgerEntry(
            seq=seq, step=each.id, ts=now, backend="sim", actor="agent", verify=kind, verdict="pass", reason="test"))


def defer(service: B1500Service, step_id: str, **extra: Any) -> Any:
    values: dict[str, Any] = {"human": "no load standard in the lab today", "by": "Owner", "defer": True}
    values.update(extra)
    return bringup_steps.done(service, step_id, StepArgs(**values), doctor=list)


def test_the_drill_steps_are_derived_from_their_outcomes() -> None:
    eligible = [s for stage in ("L2", "L3", "L4", "L5", "L6", "L7", "L8", "L9") for s in STEPS.stages[stage]]
    drills = {s.id for s in eligible if bringup_ledger.defer_problem(s, STEPS) is not None and not s.is_review}
    assert drills == DRILLS
    assert all("cancel or kill drill" in (bringup_ledger.defer_problem(STEPS.get(s), STEPS) or "") for s in DRILLS)
    assert bringup_ledger.defer_problem(STEPS.get("L6.A2"), STEPS) is None  # type: ignore[arg-type]
    for stage in ("L2", "L6", "L9"):
        review = STEPS.get(f"{stage}.R")
        assert review is not None
        assert bringup_ledger.defer_problem(review, STEPS) == f"{stage}.R is the review step of {stage}: it is never " \
            "deferred"


def test_a_deferral_is_refused_outside_its_steps_and_writes_nothing(steps_world: World) -> None:
    service = steps_world.service()
    passed_through(steps_world, service, "S0", "L0", "L1")
    record(service, "L2.A1")
    before = len(read_ledger(ledger_file(steps_world)).entries)
    cases = [
        ("S0.A1", {}, "only a stage step of L2..L9 can be deferred (S0.A1 is a step of S0"),
        ("L0.A1", {}, "is a step of L0"),
        ("L1.A3", {}, "is a step of L1"),
        ("L10.A1", {}, "is a step of L10"),
        ("D1", {}, "is a step of group D"),
        ("R1", {}, "is a step of group R"),
        ("E1", {}, "is a step of group E"),
        ("L2.R", {}, "L2.R is not rehearsed on the simulator"),  # the review predicate: the test above
        ("L9.A3", {}, "L9.A3 is a cancel or kill drill"),
        ("L9.A8", {}, "L9.A8 is a cancel or kill drill"),
        ("L2.A2", {"runs": ("S20261201T093012Z-1a2b",)}, "--defer takes only the human's words"),
        ("L2.A2", {"observe": ("x=1",)}, "--defer takes only the human's words"),
        ("L2.A2", {"human": None}, "--defer records the human's own decision and reason"),
        ("L2.A2", {"by": " "}, "--defer records the human's own decision and reason"),
        ("L2.A2", {"waive": True}, "--defer and --waive exclude each other"),
        ("L2.A1", {}, "L2.A1 already passed: a deferral never replaces a pass"),
        ("L3.A1", {}, "stage L2 is not complete (L2.A2"),
    ]
    for step_id, extra, message in cases:
        result = defer(service, step_id, **extra)
        assert result.status == "refused" and not result.recorded, (step_id, result.message)
        assert message in result.message, (step_id, result.message)
    assert len(read_ledger(ledger_file(steps_world)).entries) == before


def test_a_deferred_step_lets_the_next_stage_proceed_and_keeps_its_stage_unsigned(steps_world: World) -> None:
    service = steps_world.service()
    passed_through(steps_world, service, "S0", "L0", "L1", "L2", skip=("L2.A3",))
    blocked = done(service, "L3.A1")
    assert blocked.status == "refused" and "stage L2 is not complete (L2.A3)" in blocked.message
    deferred = defer(service, "L2.A3")
    assert deferred.ok and deferred.recorded and deferred.entry is not None, deferred.message
    entry = deferred.entry
    assert (entry.verdict, entry.verify, entry.actor) == ("deferred", "deferral", "human_via_agent")
    assert entry.reason == "deferred by Owner: not verified" and entry.evidence.human is not None
    assert entry.evidence.human.quote == "no load standard in the lab today" and not entry.evidence.runs
    assert "stage L2 stays unsigned until L2.A3 passes" in deferred.message
    assert deferred.next is not None and deferred.next.id == "L3.A1"
    shown = bringup_steps.next_step(service)
    assert shown.step is not None and shown.step.id == "L3.A1" and shown.awaiting_review == []
    assert any(n.startswith("deferred: L2: L2.A3 (the human's deferral") for n in shown.notes), shown.notes
    record(service, "L3.A1")  # L(n+1) proceeds
    status = bringup_station.bringup_status(service)
    l2 = next(s for s in status.stages if s.stage == "L2")
    assert l2.state == "in_progress" and l2.steps_done == l2.steps_total - 1  # never rehearsed (signed on hardware)
    assert any(n.startswith("deferred: L2: L2.A3") for n in status.notes), status.notes
    assert shown.progress["L2"] == bringup_steps.next_step(service).progress["L2"]
    stage = bringup_steps.check(service, "L2")
    assert not stage.ok and [(g.step, g.reason) for g in stage.gaps] == [
        ("L2.A3", "deferred by Owner: not verified (its stage stays unsigned until it passes)")]
    every = bringup_steps.check(service, all_stages=True)
    assert "L2.A3" in {g.step for g in every.gaps} and any(n.startswith("deferred: L2: L2.A3") for n in every.notes)
    _steps, missing = bringup_steps.record_steps(service, service.config.get(), "L2")
    assert "L2.A3" in missing  # the records never count it
    again = defer(service, "L2.A3")  # the human may restate a deferral; it stays not passed
    assert again.recorded and again.entry is not None and again.entry.verdict == "deferred"


def test_a_failed_retry_blocks_again_and_a_later_pass_clears(steps_world: World) -> None:
    service = steps_world.service()
    passed_through(steps_world, service, "S0", "L0", "L1", "L2", skip=("L2.A3",))
    assert defer(service, "L2.A3").recorded
    record(service, "L3.A1")
    stale = contact_run(service)
    run_dir = next(p for p in steps_world.runs_dir.rglob(stale) if p.is_dir())
    (run_dir / "data.csv").write_text("step\n0\n", encoding="utf-8")
    failed = done(service, "L2.A3", runs=(stale,))
    assert failed.recorded and failed.entry is not None and failed.entry.verdict == "fail"
    blocked = done(service, "L3.P1")
    assert blocked.status == "refused" and "stage L2 is not complete (L2.A3)" in blocked.message
    shown = bringup_steps.next_step(service)
    assert shown.step is not None and (shown.step.id, shown.step.state) == ("L2.A3", "failed")
    assert not any(n.startswith("deferred:") for n in shown.notes)
    record(service, "L2.A3", runs=(contact_run(service),))
    record(service, "L3.P1")
    assert bringup_steps.check(service, "L2").ok
    l2 = next(s for s in bringup_station.bringup_status(service).stages if s.stage == "L2")
    assert l2.state == "rehearsed" and l2.steps_done == l2.steps_total


def test_the_session_end_check_passes_with_a_deferred_step(steps_world: World) -> None:
    service = steps_world.service()
    passed_through(steps_world, service, "S0", "L0", "L1", "L2", skip=("L2.A3",))
    assert defer(service, "L2.A3").recorded
    record(service, "E1")
    ended = record(service, "E3")
    assert ended.entry is not None and ended.entry.reason == "`uv run b1500 bringup check`: no gap"
    assert any(n.startswith("deferred: L2: L2.A3") for n in bringup_steps.check(service).notes)


def test_a_recipe_optional_in_its_stage_without_a_run_needs_no_record(steps_world: World) -> None:
    front = bringup_ledger.load_stage(REPO_ROOT, "L6")[1]
    assert front is not None
    specs = STEPS.stages["L6"]
    optional = {"cmu.correction_load", "fecap.cv_butterfly"}
    assert optional <= set(front.record_keys())
    none_ran = bringup_ledger.needed_record_keys(front, specs, lambda _recipe: False)
    assert set(front.record_keys()) - set(none_ran) == optional  # cmu.phase_compensation is required in L6.A2
    assert bringup_ledger.needed_record_keys(front, specs, lambda _recipe: True) == front.record_keys()
    l9 = bringup_ledger.load_stage(REPO_ROOT, "L9")[1]
    assert l9 is not None
    assert set(l9.record_keys()) - set(bringup_ledger.needed_record_keys(l9, STEPS.stages["L9"], lambda _r: False)) \
        == {"igzo.bias_stress"}
    service = steps_world.service()
    run_id = contact_run(service)
    ran = bringup_steps.run_lookup(service, service.config.get())
    assert ran("basic.contact_resistor") and not ran("cmu.correction_load")
    assert run_id
    review = STEPS.get("L6.R")
    assert review is not None
    verdict, reason = VERIFIERS["review"](Ctx(service, service.config.get(), STEPS, review, "review", StepArgs()))
    assert verdict == "fail" and "validation/hw/cmu.phase_compensation.yaml missing" in reason
    assert "cmu.correction_load" not in reason and "fecap.cv_butterfly" not in reason
    status = bringup_station.bringup_status(service)
    l6 = next(s for s in status.stages if s.stage == "L6")
    assert not optional & {r.recipe_id for r in l6.records}
    assert any(n.startswith("L6: no record needed for cmu.correction_load, fecap.cv_butterfly") for n in status.notes)
    shown = bringup_steps.view(review, "review", "open", steps_world.root, "visa",
                               ran=lambda _recipe: False)
    assert "cmu.correction_load" not in shown.text and "cmu.phase_compensation" in shown.text


def _active_run(service: B1500Service, monkeypatch: pytest.MonkeyPatch) -> str:
    run_id = "S20261201T093012Z-1a2b"
    active = ActiveRun(run_id=run_id, plan_id=None, recipe_id="reliability.bti_sms", mode="async", adapter="mcp",
                       pid=4242, started_at=service.executor.now(), progress=None)
    monkeypatch.setattr(service.executor, "active_run", lambda _bundle, **_kw: active)
    return run_id


def test_a_station_step_failed_only_by_an_active_run_waits_for_it(steps_world: World,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    service = steps_world.service()
    for step_id in rehearsable(STEPS.deployment):
        record(service, step_id)
    record(service, "R1")
    run_id = _active_run(service, monkeypatch)
    result = done(service, "R2")
    assert result.entry is not None and result.entry.verdict == "fail"
    assert result.entry.reason == f"a run is active: run {run_id} still running (no fault)"
    assert result.next_steps[0].startswith(ACTIVE_RUN_ROUTE) and len(result.next_steps) == 2
    assert not any("safe_shutdown" in step for step in result.next_steps)
    shown = bringup_steps.next_step(service)
    assert shown.step is not None and (shown.step.id, shown.step.state) == ("R2", "failed")
    assert shown.next_steps[0].startswith(ACTIVE_RUN_ROUTE) and shown.message.startswith(
        f"SIMULATED {ACTIVE_RUN_ROUTE}; then: stays on the failed step R2")
    steps_world.state_dir.mkdir(parents=True, exist_ok=True)  # a latched fault besides the run: the stop route
    fault = FaultRecord(reason="test fault", run_id=None, set_at=datetime.now(UTC))
    (steps_world.state_dir / "fault.json").write_text(fault.model_dump_json(), encoding="utf-8")
    faulted = done(service, "R2")
    assert faulted.entry is not None and faulted.entry.reason.startswith("fault latched: test fault; run ")
    assert faulted.next_steps[0].startswith('stop: safe_shutdown("R2 failed')


def test_next_names_the_active_run_before_an_owed_end_step(steps_world: World,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    service = steps_world.service()
    passed_through(steps_world, service, "S0")
    steps_world.clock.offset += timedelta(hours=13)
    quiet = bringup_steps.next_step(service)
    assert quiet.step is not None and (quiet.step.id, quiet.step.state) == ("E1", "owed")
    assert not quiet.next_steps[0].startswith(ACTIVE_RUN_ROUTE)
    _active_run(service, monkeypatch)
    busy = bringup_steps.next_step(service)
    assert busy.step is not None and busy.step.id == "E1"
    assert busy.message.startswith(f"SIMULATED {ACTIVE_RUN_ROUTE}; then: the session of ")
    assert busy.next_steps[0] == ACTIVE_RUN_ROUTE


def test_a_doctor_failure_names_the_doctors_fix_and_no_instrument_stop(steps_world: World) -> None:
    service = steps_world.service()
    for step_id in rehearsable(STEPS.deployment):
        record(service, step_id)
    failed = done(service, "R1", doctor=[("harness versions", "WARN", "2.1.336, validated 2.1.333")])
    assert failed.entry is not None and failed.entry.verdict == "fail"
    assert failed.next_steps[0].startswith(
        "stop: quote the doctor's FAIL and WARN lines (doctor: must PASS: harness versions WARN)")
    assert "no safe_shutdown, no physical check, no fault clear" in failed.next_steps[0]
    assert bringup_steps.HARNESS_ROUTE in failed.next_steps and bringup_steps.UPDATE_ROUTE not in failed.next_steps
    assert "`uv run b1500 dev harness qualify`" in bringup_steps.HARNESS_ROUTE
    assert not any("safe_shutdown(" in step or "b1500 fault clear" in step for step in failed.next_steps)
    assert failed.next_steps[-1].startswith("then record R1 again")
    shown = bringup_steps.next_step(service)
    assert bringup_steps.HARNESS_ROUTE in shown.next_steps
    r1 = STEPS.get("R1")
    assert r1 is not None
    both = bringup_steps.abort_steps(r1, "doctor", "doctor: FAIL config; must PASS: harness versions WARN")
    assert bringup_steps.HARNESS_ROUTE in both and f"the other lines: {bringup_steps.UPDATE_ROUTE}" in both
    assert bringup_steps.UPDATE_ROUTE.startswith("run `uv run b1500 update` first (`--with-fault` only to pull a fix")


# -- owner-accepted exceptions ----------------------------------------------------------------------------------------

L2_RECIPES = ("basic.contact_resistor", "generic.smu_multi_sweep", "generic.smu_spot", "resistor.kelvin_4w")


def write_exception(root: Path, step: str, *, name: str | None = None, **fields: Any) -> Path:
    """An exception file as the owner writes it, under the test's own tree."""
    data: dict[str, Any] = {"step": step, "reason": "no 1 Ohm standard on this station", "accepted_by": "Owner",
                            "accepted_on": "2026-12-04", **fields}
    folder = root.joinpath(*EXCEPTIONS_DIR)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (name or f"{step}.yaml")
    path.write_text(yaml.safe_dump({k: v for k, v in data.items() if v is not None}), encoding="utf-8")
    return path


def write_reviewed_l2(root: Path) -> None:
    """Reviewed records of every recipe L2 needs, the deferred L2.A3 listed as deferred (a hardware record's form)."""
    folder = root.joinpath(*VALIDATION_DIR)
    folder.mkdir(parents=True, exist_ok=True)
    listed = [RecordStep(step="L2.A3", verify="deferral", verdict="deferred", ts=datetime(2026, 12, 3, tzinfo=UTC),
                         actor="human_via_agent", evidence="the human's words (Owner)")]
    for number, recipe_id in enumerate(L2_RECIPES):
        record_ = ValidationRecord(stage="L2", recipe_id=recipe_id, recipe_version=1, recipe_sha256="0" * 64,
                                   runs=[f"H20261203T09301{number}Z-1a2b"], result="pass", reviewer="Owner",
                                   reviewed_on=date(2026, 12, 4), steps=listed)
        (folder / record_.file_name()).write_text(yaml.safe_dump(record_.model_dump(mode="json"), sort_keys=False),
                                                  encoding="utf-8")


def deferred_l2(world: World) -> B1500Service:
    """The simulator ledger through L2 with L2.A3 deferred by the human."""
    service = world.service()
    passed_through(world, service, "S0", "L0", "L1", "L2", skip=("L2.A3",))
    assert defer(service, "L2.A3").recorded
    return service


def test_an_accepted_exception_signs_its_stage_with_exceptions_and_status_moves_on(steps_world: World) -> None:
    service = deferred_l2(steps_world)
    write_reviewed_l2(steps_world.root)
    before = bringup_station.bringup_status(service)
    l2 = next(s for s in before.stages if s.stage == "L2")
    assert (l2.state, l2.exceptions, before.next_stage) == ("review", [], "L2")
    write_exception(steps_world.root, "L2.A3")
    status = bringup_station.bringup_status(service)
    assert status.ok and status.next_stage == "L3" and status.message.startswith("SIMULATED next stage L3:")
    l2 = next(s for s in status.stages if s.stage == "L2")
    assert (l2.state, l2.exceptions) == ("signed_with_exceptions", ["L2.A3"])
    assert l2.steps_done == l2.steps_total - 1  # the accepted step never counts as passed
    assert {r.state for r in l2.records} == {"reviewed"} and len(l2.records) == len(L2_RECIPES)
    assert ("owner-accepted exceptions (never passed; their stage counts as done, never plain signed): L2.A3 accepted "
            "by Owner on 2026-12-04 (no 1 Ohm standard on this station)") in status.notes
    assert not any("(not counted)" in n for n in status.notes), status.notes
    lines = status_lines(status)
    assert any(line.startswith("   L2   signed_with_exceptions steps ") for line in lines), lines
    assert "        exceptions (owner-accepted, never passed): L2.A3" in lines
    assert any(line.startswith("-> L3 ") for line in lines)


def test_invalid_exception_files_are_listed_and_never_counted(steps_world: World) -> None:
    service = deferred_l2(steps_world)
    write_reviewed_l2(steps_world.root)
    root = steps_world.root
    write_exception(root, "L2.A1")  # passed
    write_exception(root, "L2.R")  # the review step
    write_exception(root, "L9.A3")  # a cancel drill
    write_exception(root, "L3.A2")  # never deferred
    write_exception(root, "L2.A3", name="L2.A4.yaml")  # named after another step
    write_exception(root, "L2.A5", accepted_by=None)  # a field missing
    write_exception(root, "L2.A6", accepted_by="  ")  # a blank name
    write_exception(root, "L2.A3", name="L2.A3.yml")  # not <step>.yaml
    status = bringup_station.bringup_status(service)
    l2 = next(s for s in status.stages if s.stage == "L2")
    assert (l2.state, l2.exceptions, status.next_stage) == ("review", [], "L2")
    shown = "validation/hw/exceptions"
    expected = {
        f"{shown}/L2.A1.yaml: L2.A1 has passed since: the exception is moot (not counted)",
        f"{shown}/L2.R.yaml: L2.R is the review step of L2: it is never deferred (not counted)",
        (f"{shown}/L3.A2.yaml: L3.A2 is not deferred (its latest ledger entry is missing and no reviewed record "
         "lists it as deferred): only a deferred step can be accepted (not counted)"),
        f"{shown}/L2.A4.yaml: the exception of L2.A3 is named L2.A3.yaml (not counted)",
        f"{shown}/L2.A3.yml: an exception file is <step>.yaml (not counted)",
    }
    assert expected <= set(status.notes), status.notes
    assert any(n.startswith(f"{shown}/L9.A3.yaml: L9.A3 is a cancel or kill drill") and n.endswith("(not counted)")
               for n in status.notes)
    for name in ("L2.A5.yaml", "L2.A6.yaml"):
        assert any(n.startswith(f"{shown}/{name}: not an accepted exception (step, reason, accepted_by, "
                                "accepted_on): ") for n in status.notes), name
    assert not any(n.startswith("owner-accepted exceptions") for n in status.notes)
    # an accepted step that passes later: the file is moot and the stage is plainly signed
    later = bringup_ledger.read_ledger(ledger_file(steps_world)).entries
    found = bringup_ledger.accepted_exceptions(root, STEPS, later)
    assert found == {}
    for path in root.joinpath(*EXCEPTIONS_DIR).iterdir():
        path.unlink()
    write_exception(root, "L2.A3")
    assert set(bringup_ledger.accepted_exceptions(root, STEPS, later)) == {"L2.A3"}
    bringup_ledger.append_entry(ledger_file(steps_world), lambda seq: LedgerEntry(
        seq=seq, step="L2.A3", ts=service.executor.now(), backend="sim", actor="agent", verify="run", verdict="pass",
        reason="test"))
    notes: list[str] = []
    passed = bringup_ledger.read_ledger(ledger_file(steps_world)).entries
    assert bringup_ledger.accepted_exceptions(root, STEPS, passed, notes) == {}
    assert notes == [f"{shown}/L2.A3.yaml: L2.A3 has passed since: the exception is moot (not counted)"]
    l2 = next(s for s in bringup_station.bringup_status(service).stages if s.stage == "L2")
    assert (l2.state, l2.exceptions, l2.steps_done) == ("signed", [], l2.steps_total)


def test_a_reviewed_record_listing_the_deferral_keeps_the_exception_without_the_ledger_entry(steps_world: World
                                                                                              ) -> None:
    root = steps_world.root
    write_exception(root, "L2.A3")
    assert bringup_ledger.accepted_exceptions(root, STEPS, []) == {}
    write_reviewed_l2(root)  # a lost ledger: the reviewed record lists L2.A3 as deferred
    found = bringup_ledger.accepted_exceptions(root, STEPS, [])
    assert list(found) == ["L2.A3"] and found["L2.A3"].accepted_by == "Owner"
    assert found["L2.A3"].accepted_on == date(2026, 12, 4)


def test_an_accepted_step_closes_the_review_and_the_strict_stage_check_but_never_passes() -> None:
    now = datetime(2026, 12, 4, 9, tzinfo=UTC)
    specs = [s for s in STEPS.stages["L2"] if effective_kind(s, "visa") is not None and not s.is_review]
    entries = [LedgerEntry(seq=n, step=s.id, ts=now, backend="visa", actor="agent", verify="confirm",
                           verdict="deferred" if s.id == "L2.A3" else "pass", reason="test")
               for n, s in enumerate(specs, 1)]
    a3 = STEPS.get("L2.A3")
    assert a3 is not None
    plain = bringup_ledger.State(STEPS, "visa", entries, now)
    assert [s.id for s in plain.stage_open("L2", strict=True)] == ["L2.A3"] and plain.awaiting_review() == []
    accepted = bringup_ledger.State(STEPS, "visa", entries, now, excepted=frozenset({"L2.A3"}))
    assert accepted.stage_open("L2", strict=True) == [] and accepted.awaiting_review() == ["L2.R"]
    assert accepted.accepted(a3) and accepted.cleared(a3) and not accepted.passed(a3)
    assert accepted.progress()["L2"] == plain.progress()["L2"]  # never counted as passed
    lost = bringup_ledger.State(STEPS, "visa", [e for e in entries if e.step != "L2.A3"], now,
                                excepted=frozenset({"L2.A3"}))  # accepted on a reviewed record: no ledger entry
    assert lost.cleared(a3) and lost.stage_open("L2") == [] and lost.awaiting_review() == ["L2.R"]


def test_a_recipe_record_is_dropped_only_when_every_step_that_needs_it_is_accepted() -> None:
    l5 = bringup_ledger.load_stage(REPO_ROOT, "L5")[1]
    l6 = bringup_ledger.load_stage(REPO_ROOT, "L6")[1]
    assert l5 is not None and l6 is not None
    l5_specs, l6_specs = STEPS.stages["L5"], STEPS.stages["L6"]

    def none_ran(_recipe: str) -> bool:
        return False

    sampling = "mosfet.id_t_sampling"  # run by L5.A3 and listed by the record step L5.A9
    assert sampling in bringup_ledger.needed_record_keys(l5, l5_specs, none_ran, {"L5.A3"})
    assert sampling not in bringup_ledger.needed_record_keys(l5, l5_specs, none_ran, {"L5.A3", "L5.A9"})
    assert sampling in bringup_ledger.needed_record_keys(l5, l5_specs, lambda _r: True, {"L5.A3", "L5.A9"})
    dropped = set(l5.record_keys()) - set(bringup_ledger.needed_record_keys(l5, l5_specs, none_ran, {"L5.A3", "L5.A9"}))
    assert dropped == {sampling}  # mosfet.idvg_pulsed and the others are still needed by L5.A2 and the rest
    phase = "cmu.phase_compensation"  # required in L6.A2 only, optional in L6.A4..A7
    assert phase in bringup_ledger.needed_record_keys(l6, l6_specs, none_ran)
    assert phase not in bringup_ledger.needed_record_keys(l6, l6_specs, none_ran, {"L6.A2"})
    assert "cmu.correction_open" in bringup_ledger.needed_record_keys(l6, l6_specs, none_ran, {"L6.A2"})  # L6.A8


def test_status_needs_no_record_of_a_recipe_only_accepted_steps_need(steps_world: World) -> None:
    service = steps_world.service()
    passed_through(steps_world, service, "S0", "L0", "L1", "L2", skip=("L2.A7", "L2.A8"))
    assert defer(service, "L2.A7").recorded and defer(service, "L2.A8").recorded
    write_exception(steps_world.root, "L2.A7")
    one = bringup_station.bringup_status(service)
    assert "resistor.kelvin_4w" in {r.recipe_id for r in next(s for s in one.stages if s.stage == "L2").records}
    write_exception(steps_world.root, "L2.A8")  # resistor.kelvin_4w: run by L2.A7 and L2.A8 only, no run
    both = bringup_station.bringup_status(service)
    l2 = next(s for s in both.stages if s.stage == "L2")
    assert "resistor.kelvin_4w" not in {r.recipe_id for r in l2.records} and l2.exceptions == ["L2.A7", "L2.A8"]
    assert ("L2: no record needed for resistor.kelvin_4w (only steps the owner accepted as exceptions need it, no run "
            "on this backend)") in both.notes


def write_reviewed(root: Path, stage: str, keys: list[str | None]) -> None:
    """Reviewed records of ``keys`` (``None``: the stage record) of ``stage`` in the test's own tree."""
    folder = root.joinpath(*VALIDATION_DIR)
    folder.mkdir(parents=True, exist_ok=True)
    for number, key in enumerate(keys):
        record_ = ValidationRecord(stage=stage, recipe_id=key, recipe_version=1 if key else None,
                                   recipe_sha256="0" * 64 if key else None,
                                   runs=[f"H20261203T09301{number}Z-1a2b"] if key else [], result="pass",
                                   reviewer="Owner", reviewed_on=date(2026, 12, 4))
        (folder / record_.file_name()).write_text(yaml.safe_dump(record_.model_dump(mode="json")), encoding="utf-8")


def review_l2(service: B1500Service, world: World) -> tuple[str, str]:
    review = STEPS.get("L2.R")
    assert review is not None
    entries = read_ledger(ledger_file(world)).entries
    return VERIFIERS["review"](Ctx(service, service.config.get(), STEPS, review, "review", StepArgs(),
                                   entries=entries))


def test_check_next_and_the_review_honour_an_accepted_exception(steps_world: World) -> None:
    service = steps_world.service()
    root = steps_world.root
    passed_through(steps_world, service, "S0", "L0", "L1", "L2", skip=("L2.A7", "L2.A8"))
    assert defer(service, "L2.A7").recorded and defer(service, "L2.A8").recorded
    before = bringup_steps.check(service, "L2")
    assert not before.ok and [g.step for g in before.gaps] == ["L2.A7", "L2.A8"]
    front = bringup_ledger.load_stage(root, "L2")[1]
    assert front is not None
    write_reviewed(root, "L2", [k for k in front.record_keys() if k != "resistor.kelvin_4w"])
    verdict, reason = review_l2(service, steps_world)
    assert verdict == "fail" and reason == "validation/hw/resistor.kelvin_4w.yaml missing"

    write_exception(root, "L2.A7")
    write_exception(root, "L2.A8")
    checked = bringup_steps.check(service, "L2")
    assert checked.ok and checked.gaps == [], checked.gaps
    assert ("owner-accepted exceptions, no gap (never passed; the human's files in validation/hw/exceptions/): "
            "L2.A7, L2.A8") in checked.notes
    deferred = next(n for n in checked.notes if n.startswith("deferred: "))
    assert deferred.startswith("deferred: L2: L2.A7 (owner-accepted exception), L2.A8 (owner-accepted exception) ")
    assert "closes its stage's review and never counts as passed" in deferred
    assert not {"L2.A7", "L2.A8"} & {g.step for g in bringup_steps.check(service, all_stages=True).gaps}
    assert checked.progress["L2"] == before.progress["L2"]  # never counted as passed
    shown = bringup_steps.next_step(service)
    assert shown.step is not None and shown.step.id == "L3.A1"
    assert any(n.startswith("deferred: L2: L2.A7 (owner-accepted exception)") for n in shown.notes), shown.notes
    verdict, reason = review_l2(service, steps_world)
    assert verdict == "pass", reason
    assert reason.endswith("; no record needed for resistor.kelvin_4w (only owner-accepted exceptions need it, no "
                           "run)")
    review = STEPS.get("L2.R")
    assert review is not None
    text = bringup_steps.view(review, "review", "open", root, "visa", ran=lambda _recipe: False,
                              excepted=frozenset({"L2.A7", "L2.A8"})).text
    assert "resistor.kelvin_4w" not in text and "basic.contact_resistor" in text
    _steps, missing = bringup_steps.record_steps(service, service.config.get(), "L2")
    assert {"L2.A7", "L2.A8"} <= set(missing)  # the records never count an accepted step as passed


def test_an_invalid_exception_file_changes_nothing_in_check_next_or_the_review(steps_world: World) -> None:
    service = steps_world.service()
    root = steps_world.root
    passed_through(steps_world, service, "S0", "L0", "L1", "L2", skip=("L2.A7", "L2.A8"))
    assert defer(service, "L2.A7").recorded and defer(service, "L2.A8").recorded
    front = bringup_ledger.load_stage(root, "L2")[1]
    assert front is not None
    write_reviewed(root, "L2", [k for k in front.record_keys() if k != "resistor.kelvin_4w"])
    before = bringup_steps.check(service, "L2")
    shown_before = bringup_steps.next_step(service)
    review_before = review_l2(service, steps_world)
    write_exception(root, "L2.A7", accepted_by=None)  # a field missing
    write_exception(root, "L2.A7", name="L2.A8.yaml")  # named after another step
    write_exception(root, "L3.A2")  # never deferred
    checked = bringup_steps.check(service, "L2")
    assert (checked.ok, checked.gaps) == (before.ok, before.gaps) and len(checked.gaps) == 2
    unlisted = [n for n in checked.notes if n.endswith("(not counted)")]
    assert len(unlisted) == 3 and all(n.startswith("validation/hw/exceptions/") for n in unlisted), unlisted
    assert [n for n in checked.notes if n not in unlisted] == before.notes
    assert not any("owner-accepted" in n for n in checked.notes)
    shown = bringup_steps.next_step(service)
    assert (shown.step, shown.awaiting_review) == (shown_before.step, shown_before.awaiting_review)
    assert [n for n in shown.notes if n not in unlisted] == shown_before.notes
    assert sorted(n for n in shown.notes if n in unlisted) == sorted(unlisted)  # next lists them too
    assert review_l2(service, steps_world) == review_before and review_before[0] == "fail"


@pytest.fixture
def lab(tmp_path: Path) -> Iterator[VisaWorld]:
    world = make_visa_world(tmp_path)
    with_bringup_files(world.root)
    yield world
    world.close()


def test_on_the_hardware_ledger_an_accepted_exception_opens_the_review(lab: VisaWorld) -> None:
    service = lab.service(lab.bus("lab_station"))
    path = bringup_ledger.ledger_path(service.config.get())
    now = service.executor.now()
    specs = [*STEPS.deployment, *STEPS.session_start, *(s for stage in ("S0", "L0", "L1", "L2")
                                                        for s in STEPS.stages[stage])]
    for each in specs:
        if each.is_review:
            continue
        verdict = "deferred" if each.id == "L2.A3" else "pass"
        kind = "deferral" if verdict == "deferred" else each.verify
        bringup_ledger.append_entry(path, lambda seq, each=each, kind=kind, verdict=verdict: LedgerEntry(
            seq=seq, step=each.id, ts=now, backend="visa", actor="agent", verify=kind, verdict=verdict,
            reason="test"))
    plain = bringup_steps.next_step(service)
    assert plain.step is not None and plain.step.id == "L3.A1" and "L2.R" not in plain.awaiting_review
    assert "L2.A3" in {g.step for g in bringup_steps.check(service, "L2").gaps}
    write_exception(lab.root, "L2.A3")
    accepted = bringup_steps.next_step(service)
    assert accepted.step is not None and accepted.step.id == "L3.A1" and "L2.R" in accepted.awaiting_review
    gaps = {g.step for g in bringup_steps.check(service, "L2").gaps}
    assert "L2.A3" not in gaps and "L2.R" in gaps  # the review step itself is still to do
