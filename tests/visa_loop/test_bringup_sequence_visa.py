"""The bring-up rehearsal of S0-L2 on the visa-loop (marker ``rehearsal``): every step verified as on the lab PC
(``H...`` runs, adopted configuration, drafts, fixtures, the human's reviews), every stage ``signed``, and nothing
written outside the test's temporary folders."""

from __future__ import annotations

from pathlib import Path

import pytest

from b1500_test_agent.bringup import station as bringup_station
from b1500_test_agent.bringup import steps as bringup_steps
from b1500_test_agent.bringup.ledger import ledger_path, load_stage, read_ledger
from tests.support.ledger import with_bringup_files
from tests.support.rehearsal import STEPS, VisaRehearsal
from tests.support.visa_world import REPO_ROOT, VisaWorld

pytestmark = pytest.mark.rehearsal

GUARDED = ("work", "validation", "tests/fixtures/hw", "config/local", "data")
"""Repository folders the walk must never write (it writes only the test's temporary world)."""


def snapshot(root: Path) -> dict[str, int]:
    """``path -> mtime_ns`` of every file under the guarded repository folders."""
    found: dict[str, int] = {}
    for rel in GUARDED:
        folder = root / rel
        if folder.is_dir():
            found.update({p.relative_to(root).as_posix(): p.stat().st_mtime_ns for p in folder.rglob("*")
                          if p.is_file()})
    return found


@pytest.fixture
def lab(world: VisaWorld) -> VisaWorld:
    with_bringup_files(world.root)
    return world


def test_s0_to_l2_on_the_visa_loop_signs_every_stage_inside_the_temporary_world(lab: VisaWorld,
                                                                                tmp_path: Path) -> None:
    before = snapshot(REPO_ROOT)
    rehearsal = VisaRehearsal(lab)
    walked = rehearsal.walk(until="L3.A1")
    stages = ("S0", "L0", "L1", "L2")
    expected = [s.id for s in STEPS.deployment] + [s.id for s in STEPS.session_start]
    for stage in stages:  # the review step of a finished stage comes before the next stage's first step
        expected += [s.id for s in STEPS.stages[stage] if not s.is_review] + [f"{stage}.R"]
    assert walked == expected and len(walked) == 12 + 4 + 15 + 13 + 13 + 20
    assert [r.entry.step for r in rehearsal.recorded if r.entry is not None] == walked  # one `done` call per step
    s0 = [s.id for s in STEPS.stages["S0"] if not s.is_review]
    stage_draft = rehearsal.drafts[("S0", None)].record  # drafted at S0.A5: it lists the steps before it
    assert stage_draft is not None and [s.step for s in stage_draft.steps] == s0[:12]

    service = rehearsal.service
    path = ledger_path(service.config.get())
    assert path.name == "ledger-visa.jsonl" and path.is_relative_to(tmp_path)
    entries = read_ledger(path).entries
    assert [e.step for e in entries] == walked and {e.verdict for e in entries} == {"pass"}
    assert {e.backend for e in entries} == {"visa"}
    runs = [r.ref for e in entries for r in e.evidence.runs]
    assert runs and all(r.startswith("H") for r in runs)
    assert rehearsal.facts[rehearsal.runs["L1.A6"][0]][1] == "cancelled"
    fixtures = [f.ref for e in entries for f in e.evidence.fixtures]
    assert len(fixtures) == 1 + 1 + 2 and all(f.startswith("work/bringup/fixtures/") for f in fixtures)
    adopted = [d.ref for e in entries if e.verify == "config" for d in e.evidence.drafts]
    assert adopted[0] == "work/bringup/station.proposed.yaml" and "work/bringup/open-smus.yaml" in adopted
    for stage in stages:
        checked = bringup_steps.check(service, stage)
        assert checked.ok and checked.scope == stage, [g.reason for g in checked.gaps]
    status = bringup_station.bringup_status(service)
    states = {s.stage: s.state for s in status.stages}
    assert [states[s] for s in stages] == ["signed"] * 4 and states["L3"] != "signed"
    assert status.next_stage == "L3"
    reviewed = sorted(rehearsal.reviewed)
    fronts = [(stage, load_stage(lab.root, stage)[1]) for stage in stages]
    keys = [(stage, key) for stage, front in fronts if front is not None for key in front.record_keys()]
    assert reviewed == sorted(f"validation/hw/{key or 'stage-' + stage.lower()}.yaml" for stage, key in keys)
    assert reviewed == ["validation/hw/basic.contact_resistor.yaml", "validation/hw/generic.smu_multi_sweep.yaml",
                        "validation/hw/generic.smu_spot.yaml", "validation/hw/resistor.kelvin_4w.yaml",
                        "validation/hw/stage-l0.yaml", "validation/hw/stage-l1.yaml", "validation/hw/stage-s0.yaml",
                        "validation/hw/system.self_cal.yaml", "validation/hw/system.self_test.yaml",
                        "validation/hw/system.zero_check.yaml"]
    assert all((lab.root / r).is_file() for r in reviewed)
    assert snapshot(REPO_ROOT) == before
