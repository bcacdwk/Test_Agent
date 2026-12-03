"""The bring-up rehearsal of S0-L2 on the visa-loop (v2.1 plan §4.4; WP21.7): the walker of
``tests/support/rehearsal.py`` on backend visa, so every step is verified as on the lab PC.

The deployment, the session start, S0, L0, L1 and L2 in the order ``b1500 bringup next`` names them, each batch it
shows recorded in one ``done`` call (78 steps in 34 calls, one verified entry per step; a run step after its landing's
call): real
``VisaTransport`` runs (``H...``, cleanup verified with ``LOP?`` behind the positive control), the probes of the
visa-loop, the station proposal adopted by the scripted human (``config.adopt``, the function behind the human-only
CLI command), the pin map and DUT proposals and adoptions, draft records (``bringup record``) and fixtures
(``bringup capture``) checked by ``bringup done``, the human's review of each finished stage into ``validation/hw/``,
the drills (the abort file at a checkpoint, as ``b1500 shutdown`` in a second window writes it). Then ``bringup check``
of each stage has no gap, ``bringup status`` says ``signed`` for S0-L2, and everything was written inside the test's
temporary folders: the repository's ``work/``, ``validation/``, ``tests/fixtures/hw/``, ``config/local/`` and ``data/``
are untouched. Marker ``rehearsal``.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from b1500_test_agent.bringup import station as bringup_station
from b1500_test_agent.bringup import steps as bringup_steps
from b1500_test_agent.bringup.ledger import ledger_path, load_stage, read_ledger
from b1500_test_agent.models.validation import STAGE_FILES_DIR, STEPS_FILE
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
    """The visa world with the committed stage files and ``steps.yaml``."""
    shutil.copytree(REPO_ROOT.joinpath(*STAGE_FILES_DIR), world.root.joinpath(*STAGE_FILES_DIR))
    shutil.copy2(REPO_ROOT.joinpath(*STEPS_FILE), world.root.joinpath(*STEPS_FILE))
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
    assert walked == expected and len(walked) == 12 + 4 + 15 + 14 + 13 + 20
    calls = [[e.step for e in result.entries] for result in rehearsal.recorded]  # WP21.14: the batches of `next`
    assert len(calls) == 34 and [step for call in calls for step in call] == walked  # 78 steps in 34 `done` calls
    assert ["L1.P2"] in calls and ["L1.A3"] in calls  # a run step never shares the call of its landing
    s0 = [s.id for s in STEPS.stages["S0"] if not s.is_review]
    assert calls[:5] == [[s.id for s in STEPS.deployment], [s.id for s in STEPS.session_start], s0[:12],
                         ["S0.A5", "S0.A6"], ["S0.R"]]  # a record step starts its batch: drafted after the rest
    stage_draft = rehearsal.drafts[("S0", None)].record
    assert stage_draft is not None and [s.step for s in stage_draft.steps] == s0[:12]
    kinds = {s.id: s.verify for s in STEPS.all()}
    assert all(kinds[s] != "run" for call in calls for s in call[:-1])  # a run step ends its batch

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
    moved = [n.split(":")[0] for n in bringup_steps.check(service).notes if "moved to validation/hw/" in n]
    assert moved == ["S0.A5"] + ["L2.A11"] * 4  # the drafts of the record steps, reviewed and moved by the human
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
                        "validation/hw/system.self_cal.yaml", "validation/hw/system.self_test.yaml"]
    assert all((lab.root / r).is_file() for r in reviewed)
    assert snapshot(REPO_ROOT) == before
