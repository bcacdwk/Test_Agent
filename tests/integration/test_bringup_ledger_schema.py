"""The step ledger and the evidence it pins follow what is stored, never the code's schema (``models/validation.py``,
ledger hashes; ``bringup_ledger.read_ledger``; ``bringup_verify``).

After the first hardware session the lab ledger ``ledger-visa.jsonl`` and the runs and probe records it pins are
hardware evidence: ``b1500 bringup done`` appends to it, ``check`` re-verifies it, the reviewed records embed its
entries' sha256. Hence, on a simulator ledger walked through the deployment, a session start, S0, L0 (probe records,
a proposal) and L1 up to two runs:

- a field added with a default to ``LedgerEntry`` and to the models inside it (evidence, evidence items, the human's
  words) leaves the ledger readable and its chain intact, ``check`` clean, ``done`` appending to it and the step
  lists of drafted records unchanged (a hash of the model's dump called every line damaged);
- a field added with a default to ``RunManifest`` (and the plan and cleanup report in it) or to ``ProbeReport`` (and
  its lines) leaves every pinned run and probe record valid (a digest of the model's dump called them changed);
- with every such schema change in place, a hand edit still shows: a changed value, a timestamp written in another
  form, a key added by hand (even the new field with its default) or a defaulted key removed breaks the chain; an
  edited manifest (a value, or only its formatting) or probe record is changed evidence;
- a quoted human message with U+2028, U+2029 or U+0085 (characters JSON leaves unescaped) reads back: the ledger is
  split at ``\\n`` only (``str.splitlines`` cut the line and called the ledger damaged).
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, Field, create_model

from b1500_test_agent.analysis import dataset
from b1500_test_agent.bringup import ledger as bringup_ledger
from b1500_test_agent.bringup import station as bringup_station
from b1500_test_agent.bringup import steps as bringup_steps
from b1500_test_agent.bringup import verify as bringup_verify
from b1500_test_agent.bringup.ledger import effective_kind, ledger_path, load_steps, read_ledger
from b1500_test_agent.bringup.verify import StepArgs
from b1500_test_agent.models.bringup import ProbeCheck, ProbeReport
from b1500_test_agent.models.plan import PlanRecord
from b1500_test_agent.models.run import CleanupReport, RunManifest
from b1500_test_agent.models.validation import (
    STAGE_FILES_DIR,
    STEPS_FILE,
    EvidenceItem,
    HumanWords,
    LedgerCheck,
    LedgerEntry,
    StepDone,
    StepEvidence,
)
from b1500_test_agent.service import B1500Admin, B1500Service
from b1500_test_agent.service import evidence as evidence_reader
from tests.integration.helpers import REPO_ROOT, World

STEPS = load_steps(REPO_ROOT)
DOCTOR_OK = [("python", "PASS", "3.12"), ("harness files", "PASS", "wired"),
             ("harness versions", "PASS", "= validated")]
HUMAN = {"human": "done", "by": "Owner"}
NOTE = "notes_for_humans"
"""The field every extended schema adds, with a default."""
RUNS = ("system.self_test", "system.self_cal")


# -- the world and the walk --------------------------------------------------------------------------------------------


@pytest.fixture
def steps_world(world: World) -> World:
    """The world with the committed stage files and ``steps.yaml`` (the step modules read them from the root)."""
    shutil.copytree(REPO_ROOT.joinpath(*STAGE_FILES_DIR), world.root.joinpath(*STAGE_FILES_DIR))
    shutil.copy2(REPO_ROOT.joinpath(*STEPS_FILE), world.root.joinpath(*STEPS_FILE))
    return world


def _done(service: B1500Service, step_id: str, **extra: Any) -> StepDone:
    spec = STEPS.get(step_id)
    assert spec is not None
    kind = effective_kind(spec, "sim")
    values: dict[str, Any] = {}
    if spec.who == "human" or kind == "confirm":
        values.update(HUMAN)
    if kind == spec.verify:
        values["observe"] = tuple(f"{key}=seen" for key in spec.keys)
    values.update(extra)
    return bringup_steps.done(service, step_id, StepArgs(**values), doctor=lambda: DOCTOR_OK)


def _record(service: B1500Service, step_id: str, **extra: Any) -> StepDone:
    result = _done(service, step_id, **extra)
    assert result.ok and result.recorded and result.entry is not None, result.message
    assert result.entry.verdict == "pass" and result.entry.step == step_id
    return result


def _run(service: B1500Service, recipe_id: str) -> str:
    plan = service.validate_plan(recipe_id=recipe_id, pin_map="open-smus", dut_profile="open-circuit")
    assert plan.plan_id is not None and plan.tier in ("ok", "needs_confirmation"), plan.message
    result = (service.run_plan(plan.plan_id) if plan.tier == "ok"
              else service.run_confirmed_plan(plan.plan_id, plan.summary or ""))
    assert result.ok and result.run_id is not None, result.message
    return result.run_id


def walk(service: B1500Service) -> tuple[str, ...]:
    """Deployment, session start, S0, L0 (a probe record per probe step, the station proposal) and L1 up to L1.A3
    (two simulator runs): a ledger that pins confirmations, doctor lines, probe records, a draft and runs."""
    admin = B1500Admin(service)
    for spec in [*STEPS.deployment, *STEPS.session_start, *STEPS.stages["S0"], *STEPS.stages["L0"]]:
        kind = effective_kind(spec, "sim")
        if kind is None:
            continue
        extra: dict[str, Any] = {}
        if kind == "probe":
            assert admin.probe().ok
            extra["probe"] = "latest"
        elif kind == "proposal":
            proposal = bringup_station.propose_station(service)
            assert proposal.ok and proposal.path is not None, proposal.message
            extra["drafts"] = (proposal.path,)
        _record(service, spec.id, **extra)
    for step_id in ("L1.A1", "L1.A2", "L1.P1", "L1.P2"):
        _record(service, step_id)
    runs = tuple(_run(service, recipe_id) for recipe_id in RUNS)
    _record(service, "L1.A3", runs=runs)
    return runs


def _clean(check: LedgerCheck) -> None:
    assert check.ok and check.gaps == [], [g.reason for g in check.gaps]


def _evidence(service: B1500Service) -> tuple[list[str], list[str]]:
    """The probe record refs and the run ids the ledger pins."""
    entries = read_ledger(ledger_path(service.config.get())).entries
    probes = [e.evidence.probe.ref for e in entries if e.evidence.probe is not None]
    runs = [item.ref for e in entries for item in e.evidence.runs]
    return probes, runs


# -- the extended schemas (what a later code change looks like to stored files) ---------------------------------------


def _extend(model: type[BaseModel], **fields: Any) -> Any:
    """``model`` with the defaulted field ``NOTE`` added (and ``fields`` overridden): same name, same validators."""
    return create_model(model.__name__, __base__=model, **{NOTE: (str, "")}, **fields)


def extend_ledger(monkeypatch: pytest.MonkeyPatch) -> type[LedgerEntry]:
    """``LedgerEntry`` with one defaulted field more on the entry, its evidence, the evidence items and the human's
    words, patched where the bring-up code reads and builds them."""
    item, words = _extend(EvidenceItem), _extend(HumanWords)
    evidence = _extend(StepEvidence, runs=(list[item], Field(default_factory=list)), probe=(item | None, None),
                       drafts=(list[item], Field(default_factory=list)),
                       fixtures=(list[item], Field(default_factory=list)),
                       config=(list[item], Field(default_factory=list)), human=(words | None, None))
    entry: type[LedgerEntry] = _extend(LedgerEntry, evidence=(evidence, Field(default_factory=evidence)))
    monkeypatch.setattr(bringup_ledger, "LedgerEntry", entry)
    monkeypatch.setattr(bringup_steps, "StepEvidence", evidence)
    monkeypatch.setattr(bringup_steps, "HumanWords", words)
    monkeypatch.setattr(bringup_verify, "EvidenceItem", item)
    return entry


def extend_manifest(monkeypatch: pytest.MonkeyPatch) -> type[RunManifest]:
    """``RunManifest`` with one defaulted field more on the manifest, its plan and its cleanup report, patched where
    archived manifests are read."""
    manifest: type[RunManifest] = _extend(RunManifest, plan=(_extend(PlanRecord), ...),
                                          cleanup=(_extend(CleanupReport) | None, None))
    monkeypatch.setattr(dataset, "RunManifest", manifest)
    return manifest


def extend_probe(monkeypatch: pytest.MonkeyPatch) -> type[ProbeReport]:
    """``ProbeReport`` with one defaulted field more on the report (the result envelope) and on its lines, patched
    where probe records are read."""
    report: type[ProbeReport] = _extend(ProbeReport, checks=(list[_extend(ProbeCheck)], Field(default_factory=list)))
    monkeypatch.setattr(evidence_reader, "ProbeReport", report)
    return report


# -- a schema change leaves the ledger and its evidence valid ----------------------------------------------------------


def test_a_defaulted_ledger_field_leaves_the_ledger_its_chain_and_the_record_steps_valid(
        steps_world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    service = steps_world.service()
    walk(service)
    bundle = service.config.get()
    path = ledger_path(bundle)
    written = path.read_bytes()
    before = read_ledger(path)
    assert before.problems == [] and len(before.entries) > 40
    _clean(bringup_steps.check(service))
    steps_before = {stage: bringup_steps.record_steps(service, bundle, stage)[0] for stage in ("S0", "L0", "L1")}
    extended = extend_ledger(monkeypatch)
    after = read_ledger(path)
    assert after.problems == [], after.problems
    assert [e.sha256 for e in after.entries] == [e.sha256 for e in before.entries]
    stored = [json.loads(line) for line in path.read_text(encoding="utf-8").split("\n") if line]
    for entry, line in zip(after.entries, stored, strict=True):
        # The extended schema is the one in use, and it changes the model and its dump for every entry.
        assert isinstance(entry, extended) and getattr(entry, NOTE) == "" and getattr(entry.evidence, NOTE) == ""
        assert entry.model_dump(mode="json") != line
    assert any(getattr(e.evidence.probe, NOTE, None) == "" for e in after.entries)
    assert any(e.evidence.runs and getattr(e.evidence.runs[0], NOTE) == "" for e in after.entries)
    _clean(bringup_steps.check(service))
    shown = bringup_steps.next_step(service)
    assert shown.ok and shown.step is not None and shown.step.id == "L1.A4", shown.message
    assert {stage: bringup_steps.record_steps(service, bundle, stage)[0] for stage in steps_before} == steps_before
    appended = _record(service, "E1")  # the session end: recorded under the extended schema
    assert appended.entry is not None and appended.entry.prev_sha256 == before.entries[-1].sha256
    assert path.read_bytes().startswith(written)
    last = json.loads(path.read_text(encoding="utf-8").split("\n")[-2])
    assert last[NOTE] == "" and last["evidence"][NOTE] == "" and last["sha256"] == appended.entry.sha256
    final = read_ledger(path)
    assert final.problems == [] and len(final.entries) == len(before.entries) + 1
    _clean(bringup_steps.check(service))


def _extended_manifests(monkeypatch: pytest.MonkeyPatch, world: World, bundle: Any, runs: tuple[str, ...]) -> None:
    manifest = extend_manifest(monkeypatch)
    for run_id in runs:
        facts = evidence_reader.run_facts(bundle, run_id)
        stored = json.loads((world.root / facts.folder / "manifest.json").read_text(encoding="utf-8"))
        assert isinstance(facts.manifest, manifest) and getattr(facts.manifest.plan, NOTE) == ""
        assert facts.manifest.cleanup is not None and getattr(facts.manifest.cleanup, NOTE) == ""
        assert facts.manifest.model_dump(mode="json") != stored


def _extended_probes(monkeypatch: pytest.MonkeyPatch, world: World, bundle: Any, probes: list[str]) -> None:
    report = extend_probe(monkeypatch)
    for ref in probes:
        facts = evidence_reader.probe_facts(bundle, ref)
        stored = json.loads((world.root / ref).read_text(encoding="utf-8"))
        assert isinstance(facts.report, report) and all(getattr(c, NOTE) == "" for c in facts.report.checks)
        assert facts.report.model_dump(mode="json") != stored


@pytest.mark.parametrize("first", ["manifest", "probe"])
def test_a_defaulted_manifest_or_probe_field_leaves_the_pinned_evidence_valid(
        first: str, steps_world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each schema change on its own (``first``), then both: every pinned run and probe record still verifies."""
    service = steps_world.service()
    runs = walk(service)
    bundle = service.config.get()
    probes, pinned = _evidence(service)
    assert len(probes) >= 3 and pinned == list(runs)
    clean = bringup_steps.check(service)
    _clean(clean)
    changes = [lambda: _extended_manifests(monkeypatch, steps_world, bundle, runs),
               lambda: _extended_probes(monkeypatch, steps_world, bundle, probes)]
    for change in changes if first == "manifest" else changes[::-1]:
        change()
        after = bringup_steps.check(service)
        _clean(after)
        assert after.verified == clean.verified


# -- tamper detection is as strong as before (or stronger) -------------------------------------------------------------


def _ledger_problem(path: Path, original: str, edit: Callable[[str], str]) -> str:
    """The first problem ``read_ledger`` reports after ``edit`` changed the stored text (restored afterwards)."""
    edited = edit(original)
    assert edited != original
    path.write_text(edited, encoding="utf-8", newline="\n")
    try:
        problems = read_ledger(path).problems
    finally:
        path.write_text(original, encoding="utf-8", newline="\n")
    assert problems, "the edit went unnoticed"
    return problems[0]


def _first(text: str, step: str, old: str, new: str) -> str:
    """``text`` with ``old`` replaced by ``new`` in the line of ``step`` (exactly one occurrence there)."""
    lines = text.split("\n")
    index = next(i for i, line in enumerate(lines) if f'"step":"{step}"' in line)
    assert lines[index].count(old) == 1, (step, old)
    lines[index] = lines[index].replace(old, new)
    return "\n".join(lines)


def test_with_every_schema_extended_a_hand_edit_still_shows(steps_world: World,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    service = steps_world.service()
    runs = walk(service)
    bundle = service.config.get()
    extend_ledger(monkeypatch)
    extend_manifest(monkeypatch)
    extend_probe(monkeypatch)
    _clean(bringup_steps.check(service))
    path = ledger_path(bundle)
    original = path.read_text(encoding="utf-8")
    d1 = next(json.loads(line) for line in original.split("\n") if '"step":"D1"' in line)
    edits: dict[str, Callable[[str], str]] = {
        "a value": lambda t: _first(t, "D1", '"quote":"done"', '"quote":"done by me"'),
        "the timestamp in another form": lambda t: _first(t, "D1", f'"ts":"{d1["ts"]}"',
                                                          f'"ts":"{d1["ts"].replace("Z", "+00:00")}"'),
        "the new field added by hand with its default": lambda t: _first(t, "D1", '{"seq":1,',
                                                                         f'{{"seq":1,"{NOTE}":"",'),
        "a defaulted key removed": lambda t: _first(t, "D1", ',"fixtures":[]', ""),
    }
    assert d1["ts"].endswith("Z") and d1["evidence"]["fixtures"] == []
    for name, edit in edits.items():
        problem = _ledger_problem(path, original, edit)
        assert problem == "line 1 (D1): its content does not match its sha256 (edited by hand?)", (name, problem)
    damaged = _first(original, "D1", '"quote":"done"', '"quote":"done by me"')
    path.write_text(damaged, encoding="utf-8", newline="\n")
    tampered = bringup_steps.check(service)
    assert not tampered.ok and tampered.gaps[0].step == "-"
    assert "line 1 (D1): its content does not match its sha256" in tampered.gaps[0].reason
    refused = _done(service, "L1.A4")
    assert refused.status == "refused" and not refused.recorded and "is damaged" in refused.message
    path.write_text(original, encoding="utf-8", newline="\n")
    _clean(bringup_steps.check(service))
    # The evidence: an edited manifest (a value, or only its formatting) and an edited probe record show.
    manifest_file = steps_world.root / evidence_reader.run_facts(bundle, runs[0]).folder / "manifest.json"
    kept = manifest_file.read_bytes()
    data = json.loads(kept)
    for changed in (json.dumps({**data, "message": "edited"}, ensure_ascii=False, indent=1) + "\n",
                    json.dumps(data, ensure_ascii=False, indent=2) + "\n"):
        assert changed.encode("utf-8") != kept
        manifest_file.write_text(changed, encoding="utf-8", newline="\n")
        gaps = bringup_steps.check(service).gaps
        assert [g.step for g in gaps] == ["L1.A3"], gaps
        assert gaps[0].reason == f"run {runs[0]}: its manifest changed since the entry"
        manifest_file.write_bytes(kept)
    _clean(bringup_steps.check(service))
    probe_ref = _evidence(service)[0][0]
    probe_file = steps_world.root / probe_ref
    kept = probe_file.read_bytes()
    probe_file.write_text(json.dumps({**json.loads(kept), "message": "edited"}, ensure_ascii=False, indent=1) + "\n",
                          encoding="utf-8", newline="\n")
    gaps = bringup_steps.check(service).gaps
    assert gaps and all(g.reason == f"probe record {probe_ref} missing or changed since the entry" for g in gaps)
    probe_file.write_bytes(kept)
    _clean(bringup_steps.check(service))


# -- the ledger is read as written ------------------------------------------------------------------------------------


def test_a_quote_with_unicode_line_separators_reads_back(steps_world: World) -> None:
    service = steps_world.service()
    quote = "done\u2028the shield box closed\u2029and the interlock checked\x85ok"
    first = _record(service, "D1", human=quote)
    path = ledger_path(service.config.get())
    assert path.read_text(encoding="utf-8").count("\n") == 1  # one line, the separators kept inside its string
    ledger = read_ledger(path)
    assert ledger.problems == [] and len(ledger.entries) == 1
    assert ledger.entries[0].evidence.human is not None and ledger.entries[0].evidence.human.quote == quote
    assert first.entry is not None and ledger.entries[0].sha256 == first.entry.sha256
    shown = bringup_steps.next_step(service)
    assert shown.ok and shown.step is not None and shown.step.id == "D4", shown.message
    _record(service, "D4")
    assert len(read_ledger(path).entries) == 2
    _clean(bringup_steps.check(service))
