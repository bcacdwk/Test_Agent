"""The bring-up rehearsal on the simulator (``tests/support/rehearsal.py``, marker ``rehearsal``): the whole step
sequence D1 through L10 recorded ``pass`` with real ``S...`` runs and the refusals of every record and capture step,
the failure routing of a latched fault, the resume a day later (owed end steps, start steps, reconfirm), and the end
of the sequence with an owner-accepted exception (counted as done, named, never plainly signed)."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest
import yaml

from b1500_test_agent.bringup import station as bringup_station
from b1500_test_agent.bringup import steps as bringup_steps
from b1500_test_agent.bringup.ledger import append_entry, effective_kind, ledger_path, load_stage, read_ledger
from b1500_test_agent.bringup.verify import StepArgs
from b1500_test_agent.models.validation import (
    EXCEPTIONS_DIR,
    STAGES,
    VALIDATION_DIR,
    LedgerEntry,
    StepSpec,
    ValidationRecord,
)
from b1500_test_agent.service import B1500Admin
from tests.support.ledger import with_bringup_files
from tests.support.rehearsal import OWNER, STEPS, SimRehearsal, _stuck_cleanup
from tests.support.world import World

pytestmark = pytest.mark.rehearsal


@pytest.fixture
def rehearsal(world: World) -> SimRehearsal:
    with_bringup_files(world.root)
    return SimRehearsal(world)


def rehearsable(specs: list) -> list[str]:
    return [s.id for s in specs if effective_kind(s, "sim") is not None and not s.is_review]


def files_under(root: Path, *parts: str) -> list[str]:
    folder = root.joinpath(*parts)
    return sorted(p.relative_to(root).as_posix() for p in folder.rglob("*") if p.is_file()) if folder.is_dir() else []


# -- the whole sequence ------------------------------------------------------------------------------------------------


def test_the_whole_sequence_is_rehearsed_on_the_simulator(rehearsal: SimRehearsal, world: World) -> None:
    walked = rehearsal.walk()
    stages = [s for specs in STEPS.stages.values() for s in rehearsable(specs)]
    assert walked == [*rehearsable(STEPS.deployment), *rehearsable(STEPS.session_start), *stages]
    assert len(walked) == 182 and len(stages) == 171
    assert [r.entry.step for r in rehearsal.recorded if r.entry is not None] == walked  # one `done` call per step
    # the session ends: E1 (safe_shutdown, station clean) and E3 (no ledger gap); E2, E4, E5 are lab only
    assert rehearsal.walk() == []  # nothing left but the end steps (no review awaits on the simulator)
    ended = [rehearsal.step(step) for step in ("E1", "E3")]
    assert [r.entry.verify for r in ended if r.entry is not None] == ["station", "ledger"]
    fresh = bringup_steps.next_step(rehearsal.service)
    assert fresh.step is not None and fresh.step.id == "R1"

    entries = read_ledger(ledger_path(rehearsal.service.config.get())).entries
    assert [e.step for e in entries] == [*walked, "E1", "E3"]
    assert {e.verdict for e in entries} == {"pass"} and {e.backend for e in entries} == {"sim"}
    runs = [r.ref for e in entries for r in e.evidence.runs]
    assert runs and all(r.startswith("S") for r in runs)
    run_steps = [s for s in walked if (spec := STEPS.get(s)) is not None and effective_kind(spec, "sim") == "run"]
    assert len(run_steps) == 58 and all(rehearsal.runs[s] for s in run_steps)
    outcomes = {s: [rehearsal.facts[r][1] for r in rehearsal.runs[s]] for s in ("L1.A6", "L9.A3", "L9.A5")}
    assert outcomes == {"L1.A6": ["cancelled"], "L9.A3": ["cancelled"], "L9.A5": ["aborted"]}
    for step in ("L9.A8", "L9.A10"):  # the SPGU and WGFMU drills: a cancelled and a killed run besides the measurement
        assert {"cancelled", "aborted"} <= {rehearsal.facts[r][1] for r in rehearsal.runs[step]}, step
    recipes = {rehearsal.facts[r][0] for r in runs}
    required = {r for s in run_steps if (spec := STEPS.get(s)) is not None for r in spec.required_recipes}
    assert required <= recipes
    refused = [line.split(":")[0] for line in rehearsal.refusals]
    refusal_steps = [s for s in walked if (spec := STEPS.get(s)) is not None and spec.rehearsal == "refusal"]
    assert refused == refusal_steps and len(refused) == 12
    assert all("simulator" in line or "backend sim" in line for line in rehearsal.refusals), rehearsal.refusals

    checked = bringup_steps.check(rehearsal.service, all_stages=True)
    assert checked.ok and checked.scope == "all" and checked.gaps == [], [g.reason for g in checked.gaps]
    assert checked.entries == len(entries)
    status = bringup_station.bringup_status(rehearsal.service)
    assert {s.stage: s.state for s in status.stages} == dict.fromkeys(STAGES, "rehearsed")
    assert all(s.steps_done == s.steps_total for s in status.stages)
    for parts in (("work", "bringup", "records"), ("work", "bringup", "fixtures"), ("validation",)):
        assert files_under(world.root, *parts) == []


# -- failure routing ---------------------------------------------------------------------------------------------------


def test_a_failed_step_stays_next_with_its_runbook_until_the_human_cleared_the_fault(
        rehearsal: SimRehearsal) -> None:
    rehearsal.walk(until="L1.A4")
    service = rehearsal.service
    rehearsal.land("lab_station", ("lab_station_stuck", _stuck_cleanup))
    plan = service.validate_plan(recipe_id="system.zero_check", params={}, pin_map="open-smus",
                                 dut_profile="open-circuit")
    assert plan.plan_id is not None and plan.tier == "ok", plan.message
    stuck = service.run_plan(plan.plan_id)
    assert stuck.run_id is not None and stuck.cleanup_verified == "unverified", stuck.message
    failed = bringup_steps.done(service, "L1.A4", rehearsal.args(STEPS.get("L1.A4"), runs=(stuck.run_id,)))  # type: ignore[arg-type]
    assert failed.recorded and not failed.ok and failed.entry is not None and failed.entry.verdict == "fail"
    assert "cleanup verified 'unverified', fault latched True" in failed.entry.reason
    assert failed.next_steps[0].startswith('stop: safe_shutdown("L1.A4 failed: ')
    assert "load skill b1500-debug (runbooks cleanup-failed-fault, current-too-high)" in failed.next_steps[1]
    assert "cleared after a verified safe shutdown, by you or the human" in failed.next_steps[2]
    assert "`uv run b1500 fault clear --by NAME --reason TEXT`" in failed.next_steps[2]
    stays = bringup_steps.next_step(service)
    assert stays.step is not None and (stays.step.id, stays.step.state) == ("L1.A4", "failed")
    assert stays.step.on_fail == ["cleanup-failed-fault", "current-too-high"]
    assert stays.step.last_reason == failed.entry.reason and stays.message.startswith("SIMULATED stays on the failed")
    blocked = service.validate_plan(recipe_id="system.zero_check", params={}, pin_map="open-smus",
                                    dut_profile="open-circuit")
    assert blocked.tier == "blocked" and "R-FAULT-01" in blocked.message
    # the human: the stuck writes fixed (a clean landing), then the fault cleared after a verified shutdown
    rehearsal.land("lab_station")
    cleared = B1500Admin(service).fault_clear(by=OWNER)
    assert cleared.ok and cleared.cleared, cleared.message
    retried = rehearsal.step("L1.A4")
    assert retried.entry is not None and retried.entry.verdict == "pass"
    assert retried.next is not None and retried.next.id == "L1.A5"
    entries = read_ledger(ledger_path(service.config.get())).entries
    assert [(e.step, e.verdict) for e in entries[-2:]] == [("L1.A4", "fail"), ("L1.A4", "pass")]
    assert bringup_steps.check(service).ok  # the failed entry stays in the chain; the latest one passes


# -- resume after a break ----------------------------------------------------------------------------------------------


def test_a_new_process_a_day_later_starts_a_session_and_asks_to_confirm_again(rehearsal: SimRehearsal,
                                                                              world: World) -> None:
    rehearsal.walk(until="L1.A4")
    world.clock.offset += timedelta(days=1)
    rehearsal.new_process()
    service = rehearsal.service
    shown = bringup_steps.next_step(service)
    assert shown.step is not None and (shown.step.id, shown.step.state) == ("E1", "owed")
    assert shown.owed == ["E1", "E3"]
    assert any("a new session: the end steps the last session owes, then the start steps" in n for n in shown.notes)
    owed = bringup_steps.check(service)
    assert not owed.ok and [(g.step, g.owed) for g in owed.gaps] == [("E1", True), ("E3", True)]
    refused = bringup_steps.done(service, "L1.A4", StepArgs(runs=()))
    assert refused.status == "refused" and "this session starts with R1, R2, R3, R4" in refused.message
    assert rehearsal.walk(until="L1.P1") == ["E1", "E3", "R1", "R2", "R3", "R4"]
    assert bringup_steps.check(service).ok  # the owed end steps recorded: no gap
    again = bringup_steps.next_step(service)
    assert again.step is not None and (again.step.id, again.step.state) == ("L1.P1", "reconfirm")
    assert again.reconfirm == ["L1.P1"] and again.message.startswith("SIMULATED confirm again after the break L1.P1")
    rehearsal.step("L1.P1")
    following = bringup_steps.next_step(service)
    assert following.step is not None and following.step.id == "L1.A4" and following.reconfirm == []
    rehearsal.step("L1.A4")
    entries = read_ledger(ledger_path(service.config.get())).entries
    assert [e.step for e in entries[-8:]] == ["E1", "E3", "R1", "R2", "R3", "R4", "L1.P1", "L1.A4"]
    assert entries[-8].ts - entries[-9].ts > timedelta(hours=23)



# -- an owner-accepted exception at the end ----------------------------------------------------------------------------


def test_status_counts_an_accepted_exception_as_done_and_names_it_at_the_end(rehearsal: SimRehearsal,
                                                                            world: World) -> None:
    service = rehearsal.service
    path = ledger_path(service.config.get())

    def passed(*specs: StepSpec) -> None:
        for spec in specs:
            kind = effective_kind(spec, "sim")
            if kind is not None and not spec.is_review:
                append_entry(path, lambda seq, spec=spec, kind=kind: LedgerEntry(
                    seq=seq, step=spec.id, ts=service.executor.now(), backend="sim", actor="agent", verify=kind,
                    verdict="pass", reason="test"))

    stages = list(STEPS.stages)
    passed(*STEPS.deployment, *STEPS.session_start, *(s for st in stages[:stages.index("L2")]
                                                       for s in STEPS.stages[st]))
    passed(*(s for s in STEPS.stages["L2"] if s.id != "L2.A3"))
    deferred = bringup_steps.done(service, "L2.A3", StepArgs(human="no 1 Ohm standard", by=OWNER, defer=True),
                                  doctor=list)
    assert deferred.recorded, deferred.message
    passed(*(s for st in stages[stages.index("L2") + 1:] for s in STEPS.stages[st]))
    status = bringup_station.bringup_status(service)
    assert status.next_stage == "L2" and status.message.startswith("SIMULATED next stage L2:")
    assert [n for n in status.notes if n.startswith("deferred: ")] == [
        ("deferred: L2: L2.A3 (the human's deferral, not verified: each keeps its stage unsigned until it passes; a "
         "later fail blocks again)")]

    exceptions = world.root.joinpath(*EXCEPTIONS_DIR)
    exceptions.mkdir(parents=True)
    (exceptions / "L2.A3.yaml").write_text("step: L2.A3\nreason: no 1 Ohm standard on this station\n"
                                           "accepted_by: Owner\naccepted_on: 2026-12-04\n", encoding="utf-8")
    rehearsed = bringup_station.bringup_status(service)
    assert rehearsed.next_stage is None and {s.state for s in rehearsed.stages} == {"rehearsed"}
    assert rehearsed.message == ("SIMULATED every bring-up stage is rehearsed (a rehearsal signs nothing); "
                                 "owner-accepted exceptions: L2.A3")
    deferred_notes = [n for n in rehearsed.notes if n.startswith("deferred: ")]  # the accepted step is not unsigned
    assert len(deferred_notes) == 1 and deferred_notes[0].startswith("deferred: L2: L2.A3 (owner-accepted exception)")
    assert "each keeps its stage unsigned" not in deferred_notes[0]

    folder = world.root.joinpath(*VALIDATION_DIR)  # every record reviewed (the test's own tree)
    for stage in stages:
        front = load_stage(world.root, stage)[1]
        assert front is not None
        for key in front.record_keys():
            record = ValidationRecord(stage=stage, recipe_id=key, recipe_version=1 if key else None,
                                      recipe_sha256="0" * 64 if key else None,
                                      runs=["H20261203T093012Z-1a2b"] if key else [], result="pass",
                                      reviewer="Owner", reviewed_on=date(2026, 12, 4))
            (folder / record.file_name()).write_text(yaml.safe_dump(record.model_dump(mode="json")), encoding="utf-8")
    signed = bringup_station.bringup_status(service)
    states = {s.stage: s.state for s in signed.stages}
    assert states == {**dict.fromkeys(STAGES, "signed"), "L2": "signed_with_exceptions"}
    assert [(s.stage, s.exceptions) for s in signed.stages if s.exceptions] == [("L2", ["L2.A3"])]
    assert signed.next_stage is None and signed.message == (
        "SIMULATED every bring-up stage is signed or signed with exceptions; owner-accepted exceptions: L2.A3")
    assert any(n.startswith("owner-accepted exceptions (never passed; ") and "L2.A3 accepted by Owner on 2026-12-04"
               in n for n in signed.notes)
