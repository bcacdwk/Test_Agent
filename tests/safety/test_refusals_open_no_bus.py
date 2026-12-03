"""Blocked and unconfirmed plans open neither bus, for every recipe of the registry (WP11.3; blueprint v2 8.1
``safety/``, 2.6).

Each recipe runs the request of its visa-loop case (``tests/support/visa_cases.py``) on backend visa with spies on both
buses: the visa-loop resource manager counts every VISA session opened and locked (FLEX), the fake ``wgfmu.dll``
records every C call and every library load (WGFMU). Every plan must need a human confirmation whatever the recipe's
status, so the service plans from a copy of ``recipes/`` in which every recipe also lists ``always_confirm:
destructive`` (``FORCED``) and is otherwise unchanged: a recipe promoted to ``hw_validated`` (no ``first_hw_run``
any more, rule R-REC-01) keeps its unconfirmed-plan case. The reasons its own status gives (``first_hw_run`` until it
is promoted) are still expected. After the per-family preparation the suite's own run test does (recorded selector
wiring, SCUU, load standard; the MFCMU corrections a C-V plan needs, which do use the bus), the refusals must not
touch either bus again:

- the unconfirmed plan: ``run_plan`` without a summary answers ``needs_confirmation`` and ``run_confirmed_plan``
  with a summary that is not the plan's own is refused (``summary_mismatch``);
- with the fault latch set: validation answers ``blocked`` (R-FAULT-01); that plan is refused with or without its
  summary, and so is the earlier plan even with its exact summary (the human's consent does not outrank the latch).

Zero VISA opens and locks, zero library loads and C calls, no run folder.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.config import load_yaml
from b1500_test_agent.models.run import RunSummary
from b1500_test_agent.session.fault import FaultLatch
from b1500_test_agent.transport.audit import NullAuditSink
from tests.support.fake_visa import LoopBus, LoopWgfmuLibrary
from tests.support.visa_cases import case_of, correct, prepare, registry
from tests.support.visa_world import REPO_ROOT, make_visa_world, status_reasons

REGISTRY = registry()
RECIPES = sorted(rid for rid in REGISTRY.ids() if REGISTRY.runnable(rid, "visa"))
FORCED = "destructive"
"""The ``always_confirm`` reason every recipe of the test's copy lists: R-ALWAYS-01 asks for it on every backend and
for every status, so no promotion removes the confirmation this test needs."""


@pytest.fixture(scope="module")
def always_confirming(tmp_path_factory: pytest.TempPathFactory) -> RecipeRegistry:
    """A copy of ``recipes/`` (waveform library included) in which every recipe's ``always_confirm`` also lists
    ``FORCED``; nothing else differs from the committed recipe, status included."""
    root = tmp_path_factory.mktemp("always_confirming") / "recipes"
    shutil.copytree(REPO_ROOT / "recipes", root)
    for recipe_id in REGISTRY.ids():
        path = root / REGISTRY.entry(recipe_id).path.relative_to(REPO_ROOT / "recipes")
        data = load_yaml(path.read_bytes())
        data["always_confirm"] = [*(r for r in data.get("always_confirm", []) if r != FORCED), FORCED]
        path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    forced = RecipeRegistry.load(root, repo_root=REPO_ROOT)
    assert forced.problems() == [] and forced.ids() == REGISTRY.ids()
    for recipe_id in REGISTRY.ids():
        recipe, committed = forced.get(recipe_id), REGISTRY.get(recipe_id)
        assert recipe.always_confirm == [*(r for r in committed.always_confirm if r != FORCED), FORCED]
        same = {"always_confirm", "sha256"}
        assert recipe.model_dump(exclude=same) == committed.model_dump(exclude=same), recipe_id
    return forced


def io_marker(bus: LoopBus, calls: list[str], data: Path) -> tuple[int, ...]:
    """(VISA opens, locks, lock refusals, library loads, C calls, run folders): unchanged = no bus touched."""
    runs = data / "runs"
    folders = len([p for p in runs.glob("*/*/*/*") if p.is_dir()]) if runs.exists() else 0
    stats = bus.stats
    return stats.opens, stats.locks, stats.lock_refusals, stats.wgfmu_loads, len(calls), folders


def refused(result: RunSummary, status: str, code: str, outcome: str = "refused") -> None:
    assert not result.ok and result.run_id is None, result.message
    assert (result.status, result.error_code, result.outcome) == (status, code, outcome), result.message


@pytest.mark.parametrize("recipe_id", RECIPES)
def test_blocked_and_unconfirmed_plans_open_neither_bus(recipe_id: str, tmp_path: Path,
                                                        monkeypatch: pytest.MonkeyPatch,
                                                        always_confirming: RecipeRegistry) -> None:
    calls: list[str] = []
    original = LoopWgfmuLibrary.dispatch

    def dispatch(self: LoopWgfmuLibrary, name: str, args: tuple[Any, ...]) -> int:
        calls.append(name)
        return original(self, name, args)

    monkeypatch.setattr(LoopWgfmuLibrary, "dispatch", dispatch)
    recipe = REGISTRY.get(recipe_id)
    case = case_of(recipe_id).case
    world = make_visa_world(tmp_path)
    try:
        prepare(world, recipe, case)
        bus = world.bus(case["scenario"])
        service = world.service(bus, registry=always_confirming)
        correct(service, recipe, case)
        before = io_marker(bus, calls, world.data)

        validation = service.validate_plan(recipe_id=recipe_id, **case["request"])
        assert validation.ok and validation.plan_id is not None and validation.summary is not None
        assert validation.tier == "needs_confirmation", validation.message
        assert {FORCED, *status_reasons(recipe_id)} <= set(validation.confirm_reasons), validation.message
        refused(service.run_plan(validation.plan_id), "needs_confirmation", "confirmation_required",
                "confirmation_required")
        refused(service.run_confirmed_plan(validation.plan_id, summary="go ahead"), "refused", "summary_mismatch")
        assert io_marker(bus, calls, world.data) == before, "an unconfirmed plan touched a bus"

        FaultLatch(world.state_dir, audit=NullAuditSink(), backend="visa").set("safety matrix latch", None)
        blocked = service.validate_plan(recipe_id=recipe_id, **case["request"])
        assert blocked.tier == "blocked" and blocked.plan_id is not None, blocked.message
        assert "R-FAULT-01" in blocked.message, blocked.message
        refused(service.run_plan(blocked.plan_id), "blocked", "blocked_by_rules")
        refused(service.run_confirmed_plan(blocked.plan_id, summary=blocked.summary or ""), "blocked",
                "blocked_by_rules")
        refused(service.run_confirmed_plan(validation.plan_id, summary=validation.summary), "blocked",
                "blocked_by_rules")
        assert io_marker(bus, calls, world.data) == before, "a blocked plan touched a bus"
    finally:
        world.close()
