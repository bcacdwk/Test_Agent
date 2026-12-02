"""Steps 1-3 of ``Executor.run`` (``catalog/executor.py`` describes them), before any instrument I/O: load the stored
plan and check that it is neither expired nor stale, re-run its plan-phase rules (never the stored tier) and match a
confirmed summary against the fresh one. A refusal is a ``_Refusal``; a plan that passed is a ``_Checked``.

The consent binds a plan through its summary alone: ``run_confirmed_plan`` must echo the summary the server computes
afresh from the stored plan, and that line states what makes plans differ (``rules/tiers.py``: levels with their
signs, points and duration, pulses, compliance, channels), so a plan that differs from the one the human approved in
what reaches the DUT is refused (``summary_mismatch``) even with the approved text. The echo is not single-use: the
same plan may run again on it (a die batch), and the harness asks the human to approve every such call.

``RunAdmission`` is a mixin of ``Executor``. File reads only: nothing here talks to the instrument.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from b1500_test_agent.catalog.files import FileRoots, changed_param_files
from b1500_test_agent.catalog.kinds.base import MeasurementKind
from b1500_test_agent.catalog.planner import (
    PlanError,
    PlanExpiredError,
    Planner,
    PlanStaleError,
    PlanStore,
    config_hashes,
)
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.config import ConfigBundle, SessionConfig
from b1500_test_agent.models.common import ErrorCode, ResultStatus
from b1500_test_agent.models.plan import PlanRecord, RuleFinding, RulesReport
from b1500_test_agent.models.recipe import Recipe
from b1500_test_agent.models.run import RunOutcome
from b1500_test_agent.rules import RulesEngine, with_rules
from b1500_test_agent.rules.builtin.cmu import correction_next_steps
from b1500_test_agent.rules.builtin.core import fault_next_steps
from b1500_test_agent.session import Session


@dataclass
class _Refusal(Exception):
    """A refusal before any instrument I/O (steps 1-3)."""

    status: ResultStatus
    error_code: ErrorCode
    outcome: RunOutcome
    message: str
    next_steps: list[str] = field(default_factory=list)
    summary: str | None = None


@dataclass
class _Checked:
    """Result of steps 1-3: the plan with fresh plan-phase rules, its recipe and kind."""

    plan: PlanRecord
    recipe: Recipe
    kind: MeasurementKind
    report: RulesReport
    registry: RecipeRegistry
    """The registry the checks used; the run's pre-execute rules use it too (one recipe-tree hash per check)."""


def _flags(findings: list[RuleFinding], severity: str) -> str:
    return "; ".join(f"{f.rule_id} {f.message}" for f in findings if f.severity == severity)


class RunAdmission:
    """Steps 1-3 of ``Executor.run`` (see the module docstring); the executor provides ``registry``, ``session``,
    ``_planner``, ``_engine``, ``_fault_state`` and its clock."""

    _clock: Callable[[], datetime]
    registry: Callable[..., RecipeRegistry]
    session: Callable[[SessionConfig], Session]
    _planner: Callable[..., Planner]
    _engine: Callable[[ConfigBundle], RulesEngine]
    _fault_state: Callable[[Session], tuple[Any, bool]]

    def _load_checked(self, plan_id: str, bundle: ConfigBundle, registry: RecipeRegistry | None = None,
                      ) -> tuple[PlanRecord, Recipe, MeasurementKind | None]:
        """Step 1: load, expiry, staleness (file reads only) against ``registry`` (default: the current one)."""
        plan = PlanStore(bundle.paths.state_dir).load(plan_id)
        now = self._clock()
        ttl_end = plan.created_at + timedelta(hours=bundle.policy.plans.ttl_h)
        if now >= min(plan.expires_at, ttl_end):
            raise PlanExpiredError(f"plan {plan_id} expired at {min(plan.expires_at, ttl_end).isoformat()}; "
                                   "validate the request again")
        registry = registry if registry is not None else self.registry(bundle)
        if plan.backend != bundle.backend:
            raise PlanStaleError(f"plan {plan_id} was validated for backend {plan.backend}, the configured backend "
                                 f"is {bundle.backend}; validate again")
        if plan.recipe_id not in registry.ids():
            raise PlanStaleError(f"recipe {plan.recipe_id} of plan {plan_id} is no longer registered")
        recipe = registry.get(plan.recipe_id)
        if (recipe.version, recipe.sha256) != (plan.recipe_version, plan.recipe_sha):
            raise PlanStaleError(f"recipe {recipe.id} changed since plan {plan_id} was validated (version "
                                 f"{plan.recipe_version} -> {recipe.version}); validate again")
        current = config_hashes(bundle, plan.request.pin_map, plan.request.dut_profile)
        if current != plan.hashes:
            changed = sorted(k for k in set(current) | set(plan.hashes) if current.get(k) != plan.hashes.get(k))
            raise PlanStaleError(f"config changed since plan {plan_id} was validated ({', '.join(changed)}); "
                                 "validate again")
        files = changed_param_files(plan.files, FileRoots.of(registry.root, bundle.paths.work_dir))
        if files:
            names = ", ".join(f"{name} ({plan.files[name].path})" for name in files)
            raise PlanStaleError(f"file parameter(s) {names} changed since plan {plan_id} was validated; validate "
                                 "again")
        return plan, recipe, registry.kinds.get(recipe.kind)

    def _fresh(self, plan: PlanRecord, bundle: ConfigBundle,
               registry: RecipeRegistry | None = None) -> tuple[PlanRecord, RulesReport]:
        """Step 3: the plan-phase rules again (never the stored tier), with the current fault/inflight state."""
        session = self.session(bundle)
        fault, unrecovered = self._fault_state(session)
        ctx = self._planner(bundle, registry).context(plan, bundle, fault=fault, inflight_unrecovered=unrecovered)
        report = self._engine(bundle).evaluate(ctx, "plan")
        return with_rules(plan, report), report

    def _check(self, plan_id: str, bundle: ConfigBundle, confirmed_summary: str | None) -> _Checked:
        """Steps 1-3 (zero transport I/O) against one registry (each ``registry()`` hashes every recipe file to see a
        change); raises ``_Refusal``. A confirmed summary must equal the fresh summary exactly (surrounding
        whitespace aside): the echo is the consent binding (module docstring)."""
        registry = self.registry(bundle)
        try:
            plan, recipe, kind = self._load_checked(plan_id, bundle, registry)
        except PlanError as exc:
            next_steps = ["validate the request again with validate_plan"]
            raise _Refusal("refused", exc.code, "refused", str(exc), next_steps) from None
        fresh, report = self._fresh(plan, bundle, registry)
        if report.tier == "blocked" or kind is None:  # R-REC-01 blocks a kind with no code path on the backend
            first = fault_next_steps(report.findings) or [("explain the blocking rules and offer an in-envelope "
                                                           "alternative; only a human edits config/local/")]
            raise _Refusal("blocked", "blocked_by_rules", "refused",
                           f"plan {plan_id} is blocked: {_flags(report.findings, 'block')}",
                           [*first, *correction_next_steps(report.findings)], summary=fresh.summary)
        if confirmed_summary is None:
            if report.tier == "needs_confirmation":
                raise _Refusal("needs_confirmation", "confirmation_required", "confirmation_required",
                               f"plan {plan_id} needs a human confirmation ({', '.join(report.confirm_reasons)})",
                               [("show the summary verbatim with the risks and stop; after the human's own consent "
                                "call run_confirmed_plan with the exact summary")], summary=fresh.summary)
        elif confirmed_summary.strip() != fresh.summary:
            raise _Refusal("refused", "summary_mismatch", "refused",
                           "the confirmed summary differs from the current plan summary",
                           ["show the current summary to the human and ask again"], summary=fresh.summary)
        return _Checked(plan=fresh, recipe=recipe, kind=kind, report=report, registry=registry)
