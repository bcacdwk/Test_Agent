"""A stored plan verifies against its file's JSON object (``catalog/planner.py``): a field added to ``PlanRecord``
with a default leaves a stored plan loadable under the same id; a changed value, a key added by hand or a defaulted key
removed is still ``unknown_plan``."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, create_model

from b1500_test_agent.catalog import planner
from b1500_test_agent.catalog.planner import Planner, PlanStore, UnknownPlanError, plan_hash_of
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.models.plan import CompiledEnvelope, Estimate, PlanRecord, PlanRequest
from tests.support.plans import T0, bundle, dut, engine, pin_map
from tests.support.repo import REPO_ROOT

NOTE = "notes_for_humans"
"""The field every extended schema adds, with a default."""


def _extend(model: type[BaseModel], **fields: Any) -> Any:
    """``model`` with the defaulted field ``NOTE`` added (and ``fields`` overridden): same name, same validators."""
    return create_model(model.__name__, __base__=model, **{NOTE: (str, "")}, **fields)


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
