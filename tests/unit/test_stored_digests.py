"""Digests of stored files are taken over what is stored, never over a dump of the code's current schema
(``models/validation.py`` ledger hashes, ``bringup_ledger``, ``catalog/planner.py`` plan store).

- ``ledger_entry_sha256`` hashes the JSON object of a ledger line as stored, with a fixed encoding (known answer: the
  same value as before the hash followed the stored line, so existing ledgers keep their chain); a model is refused;
- the writer appends only a line that verifies as written; the reader splits the file at ``\\n`` only;
- a stored plan verifies against its file's JSON object: a field added to ``PlanRecord`` (and models in it) with a
  default leaves a stored plan loadable under the same id, while a changed value, a key added by hand (even the new
  field with its default) or a defaulted key removed is still ``unknown_plan``; a new plan's identity is unchanged.

The walk-based cases (a simulator ledger with runs and probe records under extended schemas, tampering, quoted line
separators) are ``tests/integration/test_bringup_ledger_schema.py``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, Field, create_model

from b1500_test_agent.bringup import ledger as bringup_ledger
from b1500_test_agent.bringup.ledger import append_entry, ledger_lines, make_entry, read_ledger
from b1500_test_agent.catalog import planner
from b1500_test_agent.catalog.planner import Planner, PlanStore, UnknownPlanError, plan_hash_of
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.models.plan import CompiledEnvelope, Estimate, PlanRecord, PlanRequest
from b1500_test_agent.models.validation import (
    GENESIS_SHA256,
    HumanWords,
    LedgerEntry,
    StepEvidence,
    ledger_entry_sha256,
)
from tests.unit.helpers import REPO_ROOT
from tests.unit.rules_factory import T0, bundle, dut, engine, pin_map

NOTE = "notes_for_humans"
"""The field every extended schema adds, with a default."""
KNOWN_SHA256 = "007c5bcc1a351e2aae0fb657d9df9b74265c9b020d6f89b3cb21f52735762dfb"
"""``ledger_entry_sha256`` of ``sample_entry()``: the encoding every existing ledger was written with."""


def _extend(model: type[BaseModel], **fields: Any) -> Any:
    """``model`` with the defaulted field ``NOTE`` added (and ``fields`` overridden): same name, same validators."""
    return create_model(model.__name__, __base__=model, **{NOTE: (str, "")}, **fields)


def sample_entry(seq: int = 1, prev: str = GENESIS_SHA256) -> LedgerEntry:
    return make_entry(seq, prev, step="D1", ts=datetime(2026, 12, 1, 9, 30, 12, tzinfo=UTC), backend="sim",
                      actor="human", verify="confirm", verdict="pass", reason="the human's words (Owner)",
                      evidence=StepEvidence(observe={"note": "grün ok"},
                                            human=HumanWords(quote="done – the shield box closed", by="Owner")))


def _line(entry: LedgerEntry) -> str:
    return json.dumps(entry.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))


# -- the ledger hash ---------------------------------------------------------------------------------------------------


def test_the_ledger_hash_covers_the_stored_object_with_a_fixed_encoding() -> None:
    entry = sample_entry()
    stored = json.loads(_line(entry))
    assert entry.sha256 == KNOWN_SHA256 == ledger_entry_sha256(stored)
    # Key order, whitespace and the sha256 key itself do not count: the object does.
    reordered = dict(reversed(list({**stored, "sha256": "f" * 64}.items())))
    assert ledger_entry_sha256(reordered) == KNOWN_SHA256
    assert ledger_entry_sha256(json.loads(json.dumps(stored, indent=3, ensure_ascii=True))) == KNOWN_SHA256
    # Every value counts, also one the model would read the same: another timestamp form, a key added or removed.
    variants = [{**stored, "reason": "the human's words"}, {**stored, "ts": "2026-12-01T09:30:12+00:00"},
                {**stored, NOTE: ""}, {k: v for k, v in stored.items() if k != "station"},
                {**stored, "evidence": {**stored["evidence"], "facts": ["x"]}}]
    for variant in variants:
        assert ledger_entry_sha256(variant) != KNOWN_SHA256, variant
    with pytest.raises(TypeError, match="stored JSON object"):
        ledger_entry_sha256(entry)  # type: ignore[arg-type]


def test_a_line_written_before_a_schema_change_reads_after_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "ledger-sim.jsonl"
    first = append_entry(path, sample_entry)
    second = append_entry(path, lambda seq, prev: sample_entry(seq, prev))
    evidence = _extend(StepEvidence)
    extended = _extend(LedgerEntry, evidence=(evidence, Field(default_factory=evidence)))
    monkeypatch.setattr(bringup_ledger, "LedgerEntry", extended)
    ledger = read_ledger(path)
    assert ledger.problems == [] and [e.sha256 for e in ledger.entries] == [first.sha256, second.sha256]
    assert all(isinstance(e, extended) and e.model_dump(mode="json") != json.loads(line)
               for e, line in zip(ledger.entries, ledger_lines(path.read_text(encoding="utf-8")), strict=True))
    third = append_entry(path, lambda seq, prev: make_entry(seq, prev, step="D4", ts=T0, backend="sim",
                                                            actor="human", verify="confirm", verdict="pass"))
    last = json.loads(ledger_lines(path.read_text(encoding="utf-8"))[-1])
    assert third.prev_sha256 == second.sha256 and last[NOTE] == "" and last["evidence"][NOTE] == ""
    assert read_ledger(path).problems == []


def test_the_writer_appends_only_a_line_that_verifies_as_written(tmp_path: Path) -> None:
    path = tmp_path / "ledger-sim.jsonl"
    append_entry(path, sample_entry)
    written = path.read_bytes()
    forged: Callable[[int, str], LedgerEntry] = lambda seq, prev: sample_entry(seq, prev).model_copy(
        update={"reason": "changed after hashing"})
    with pytest.raises(ValueError, match="does not verify as written"):
        append_entry(path, forged)
    assert path.read_bytes() == written and read_ledger(path).problems == []


def test_ledger_lines_end_at_newline_only() -> None:
    text = '{"a":"x\u2028y"}\n{"b":"z\x85\u2029"}\n'
    assert ledger_lines(text) == ['{"a":"x\u2028y"}', '{"b":"z\x85\u2029"}'] and len(text.splitlines()) == 5
    assert ledger_lines("") == [] and ledger_lines('{"a":1}') == ['{"a":1}']
    assert ledger_lines('{"a":1}\n\n') == ['{"a":1}', ""]  # an empty line stays a line (and is no entry)


# -- the plan store ----------------------------------------------------------------------------------------------------

REGISTRY = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)


def make_plan(**request: Any) -> PlanRecord:
    cfg = bundle(pin_maps=[pin_map()], duts=[dut()])
    req = PlanRequest.model_validate({"recipe_id": "mosfet.idvg", "pin_map": "mosfet-4t",
                                      "dut_profile": "nmos-generic", **request})
    return Planner(REGISTRY, clock=lambda: T0).plan(req, cfg, engine(cfg))


def _edited(text: str, edit: Callable[[dict[str, Any]], None]) -> str:
    data = json.loads(text)
    edit(data)
    return json.dumps(data, ensure_ascii=False, indent=1) + "\n"


def test_a_stored_plan_verifies_after_a_defaulted_schema_field(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = PlanStore(tmp_path)
    plan = make_plan(label="die 7")
    path = store.save(plan)
    stored = path.read_text(encoding="utf-8")
    # A new plan's identity is unchanged: its stored object hashes like the plan as built.
    assert plan_hash_of(json.loads(stored)) == plan_hash_of(plan) == plan.plan_hash
    extended = _extend(PlanRecord, request=(_extend(PlanRequest), ...), envelope=(_extend(CompiledEnvelope), ...),
                       estimate=(_extend(Estimate), ...))
    monkeypatch.setattr(planner, "PlanRecord", extended)
    loaded = store.load(plan.plan_id)
    assert isinstance(loaded, extended) and getattr(loaded.estimate, NOTE) == "" and getattr(loaded.request, NOTE) == ""
    assert (loaded.plan_id, loaded.plan_hash) == (plan.plan_id, plan.plan_hash)
    assert loaded.model_dump(mode="json") != json.loads(stored)
    relabelled = _edited(stored, lambda d: d["request"].update(label="die 8"))  # the label is outside the hash
    path.write_text(relabelled, encoding="utf-8")
    assert store.load(plan.plan_id).request.label == "die 8"
    edits: dict[str, Callable[[dict[str, Any]], None]] = {
        "a value": lambda d: d["resolved_params"]["vd"].update(value=0.5),
        "the new field added by hand with its default": lambda d: d.update({NOTE: ""}),
        "a nested field added by hand with its default": lambda d: d["estimate"].update({NOTE: ""}),
        "a defaulted key removed": lambda d: d.pop("mode"),
        "a number in another form (1 -> 1.0)": lambda d: d.update(recipe_version=float(d["recipe_version"])),
    }
    for edit in edits.values():
        path.write_text(_edited(stored, edit), encoding="utf-8")
        with pytest.raises(UnknownPlanError, match="does not match its hash"):
            store.load(plan.plan_id)
    path.write_text(stored, encoding="utf-8")
    assert store.load(plan.plan_id).plan_hash == plan.plan_hash
