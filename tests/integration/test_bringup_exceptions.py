"""Owner-accepted exceptions on the bring-up ledger (simulator and the fake VISA loop): a stage signed with
exceptions and ``bringup status`` moving on, files that are not counted (and say why), a reviewed record that keeps
the deferral without the ledger entry, the strict stage check and the review closed but never passed, the records
only accepted steps need, and ``check``, ``next`` and the review step honouring an accepted exception while an
invalid file changes nothing."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from b1500_test_agent.adapters.cli.bringup import status_lines
from b1500_test_agent.bringup import ledger as bringup_ledger
from b1500_test_agent.bringup import station as bringup_station
from b1500_test_agent.bringup import steps as bringup_steps
from b1500_test_agent.bringup.ledger import effective_kind, read_ledger
from b1500_test_agent.bringup.verify import VERIFIERS, Ctx, StepArgs
from b1500_test_agent.models.validation import EXCEPTIONS_DIR, LedgerEntry, RecordStep
from b1500_test_agent.service import B1500Service
from tests.support.bringup import defer, ledger_file, passed_through, write_exception, write_reviewed
from tests.support.ledger import with_bringup_files
from tests.support.step_walk import STEPS
from tests.support.visa_world import VisaWorld, make_visa_world
from tests.support.world import REPO_ROOT, World


@pytest.fixture
def steps_world(world: World) -> World:
    with_bringup_files(world.root)
    return world


L2_RECIPES = ("basic.contact_resistor", "generic.smu_multi_sweep", "generic.smu_spot", "resistor.kelvin_4w")


def write_reviewed_l2(root: Path) -> None:
    """Reviewed records of every recipe L2 needs, the deferred L2.A3 listed as deferred (a hardware record's form)."""
    write_reviewed(root, "L2", L2_RECIPES, steps=[RecordStep(
        step="L2.A3", verify="deferral", verdict="deferred", ts=datetime(2026, 12, 3, tzinfo=UTC),
        actor="human_via_agent", evidence="the human's words (Owner)")])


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
