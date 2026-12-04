"""Rule registry, rule context, finding sources and the engine.

A rule is a function registered with a stable id and its phases (``@rule("R-LIM-03", {"plan"})``) that yields
``Finding`` drafts (``block``/``confirm``/``warn``/``info``); the engine stamps each with the rule's own id, runs a
phase's rules in registration order (``rules/builtin/`` imports its modules in table order) and derives the tier: any
``block`` -> ``blocked``, else any ``confirm`` -> ``needs_confirmation``, else ``ok``. A rule that raises blocks (fail
closed). Every finding names its ``source`` (config file and key, recipe field, ``code:``, ``live:``, ``plan:`` or a
state file); thresholds come only from config, recipes and the code tables.
"""

from __future__ import annotations

import importlib
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Literal, Protocol, get_args

from pydantic import AwareDatetime, Field, model_validator

from b1500_test_agent.config import ConfigBundle
from b1500_test_agent.models.analysis import RunId, TrustPolicy
from b1500_test_agent.models.common import (
    Backend,
    ConfigReport,
    ConfirmReason,
    JsonScalar,
    StrictModel,
)
from b1500_test_agent.models.plan import PlanRecord, RuleFinding, RulesReport
from b1500_test_agent.models.policy import DutProfile, Policy
from b1500_test_agent.models.recipe import Recipe
from b1500_test_agent.models.run import FaultRecord
from b1500_test_agent.models.station import CorrectionRecord, LiveState, PinMap, StationProfile
from b1500_test_agent.models.validation import HwRecordEvidence

Phase = Literal["plan", "pre_execute"]
"""``plan``: at ``validate_plan`` and again without I/O at the start of every run; ``pre_execute``: under the
instrument lock with fresh live state."""

PHASES: Final[frozenset[str]] = frozenset(get_args(Phase))

Severity = Literal["info", "warn", "confirm", "block"]

_RULE_ID = re.compile(r"^R-[A-Z]+-\d{2}$")
BUILTIN_MODULE: Final = "b1500_test_agent.rules.builtin"


# -- Context ---------------------------------------------------------------------------------------------------------


class CalibrationState(StrictModel):
    """What R-CAL-01 records: the auto-calibration switch as read (``None`` = not read) and the newest completed
    ``system.self_cal`` run of the archive (``None`` = none)."""

    auto_calibration: bool | None = None
    last_self_calibration: AwareDatetime | None = None
    last_self_calibration_run: RunId | None = None


class CorrectionRecordSource(Protocol):
    """The MFCMU correction records of one MFCMU alias (the server-written store); rules never import the archive."""

    def __call__(self, cmu_alias: str, /) -> Sequence[CorrectionRecord]: ...


def correction_records(station: StationProfile,
                       source: CorrectionRecordSource | None) -> dict[str, list[CorrectionRecord]]:
    """``RuleContext.corrections``: the records of every MFCMU of the station by alias (``CH<n>`` without one)."""
    if source is None:
        return {}
    aliases = [m.alias or f"CH{m.channels[0]}" for m in station.modules if m.type == "MFCMU"]
    return {alias: list(source(alias)) for alias in aliases}


class RuleContext(StrictModel):
    """Everything a rule may look at, assembled by the planner.

    ``runnable``: the recipe's kind has a code path on the backend (R-REC-01). ``pin_map``/``dut``: ``None`` when the
    request names one that does not exist (R-PIN-01, R-DUT-01 block). ``live``: ``None`` without a snapshot (always at
    a run's zero-I/O re-check). ``hw_record``: the reviewed record behind ``hw_validated`` (``None`` = not looked up,
    which R-REC-01 treats as not counting).
    """

    plan: PlanRecord
    recipe: Recipe
    runnable: bool
    station: StationProfile
    policy: Policy
    pin_map: PinMap | None
    dut: DutProfile | None
    live: LiveState | None = None
    backend: Backend
    fault: FaultRecord | None = None
    inflight_unrecovered: bool = False
    calibration: CalibrationState | None = None
    recipe_source: str | None = None
    corrections: dict[str, list[CorrectionRecord]] = Field(default_factory=dict)
    hw_record: HwRecordEvidence | None = None

    @model_validator(mode="after")
    def _consistent(self) -> RuleContext:
        plan, recipe = self.plan, self.recipe
        if (plan.recipe_id, plan.recipe_version, plan.recipe_sha) != (recipe.id, recipe.version, recipe.sha256):
            raise ValueError("The recipe (id, version, sha256) differs from the plan's.")
        if plan.kind != recipe.kind:
            raise ValueError("The plan's kind differs from the recipe's.")
        if self.pin_map is not None and self.pin_map.name != plan.binding.pin_map:
            raise ValueError("pin_map is not the plan's pin map.")
        if self.dut is not None and self.dut.name != plan.request.dut_profile:
            raise ValueError("dut is not the plan's DUT profile.")
        return self


# -- Findings --------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    """A rule's result before the engine stamps it with the rule id."""

    severity: Severity
    message: str
    source: str
    subject: str | None = None
    observed: JsonScalar = None
    limit: JsonScalar = None
    reason: ConfirmReason | None = None


def block(message: str, *, source: str, subject: str | None = None, observed: JsonScalar = None,
          limit: JsonScalar = None) -> Finding:
    """A finding that makes the plan ``blocked``."""
    return Finding("block", message, source, subject, observed, limit)


def confirm(reason: ConfirmReason, message: str, *, source: str, subject: str | None = None,
            observed: JsonScalar = None, limit: JsonScalar = None) -> Finding:
    """A finding that makes the plan ``needs_confirmation`` with ``reason`` (plan phase only)."""
    return Finding("confirm", message, source, subject, observed, limit, reason)


def warn(message: str, *, source: str, subject: str | None = None, observed: JsonScalar = None,
         limit: JsonScalar = None) -> Finding:
    """A recorded warning; does not change the tier."""
    return Finding("warn", message, source, subject, observed, limit)


def info(message: str, *, source: str, subject: str | None = None, observed: JsonScalar = None,
         limit: JsonScalar = None) -> Finding:
    """A recorded fact; does not change the tier."""
    return Finding("info", message, source, subject, observed, limit)


# -- Sources ---------------------------------------------------------------------------------------------------------


class RuleEnv:
    """What a rule gets besides the context: the phase, the loaded config, ``now`` (the engine's clock; plan-phase
    ages stay relative to the plan's ``created_at``) and the source-string builders."""

    def __init__(self, config: ConfigBundle, phase: Phase, *, recipe_source: str | None = None,
                 now: datetime | None = None) -> None:
        self.config = config
        self.phase: Phase = phase
        self.now = now if now is not None else _utc_now()
        self._recipe_source = recipe_source

    def config_source(self, key: str, field: str | None = None) -> str:
        """``<resolved file path>#<field>`` of config item ``key`` (``config:<key>`` when no file was loaded)."""
        file = self.config.files.get(key)
        where = file.path if file is not None else f"config:{key}"
        return f"{where}#{field}" if field else where

    def policy(self, field: str) -> str:
        return self.config_source("policy", field)

    def station(self, field: str) -> str:
        return self.config_source("station", field)

    def settings(self, field: str) -> str:
        return self.config_source("settings", field)

    def pin_map(self, name: str, field: str | None = None) -> str:
        return self.config_source(f"pinmaps/{name}", field)

    def dut(self, name: str, field: str | None = None) -> str:
        return self.config_source(f"duts/{name}", field)

    def recipe(self, recipe: Recipe, field: str) -> str:
        """``<recipe file>#<field>``, or ``recipe:<id>@<version>#<field>`` when the file path is unknown."""
        return f"{self._recipe_source or f'recipe:{recipe.id}@{recipe.version}'}#{field}"

    def state(self, name: str) -> str:
        """Display path of a file in the state directory (``data/state/fault.json``)."""
        paths = self.config.paths
        return paths.display(paths.state_dir / name)

    def runs_index(self) -> str:
        paths = self.config.paths
        return paths.display(paths.runs_dir / "index.jsonl")

    @staticmethod
    def code(symbol: str) -> str:
        return f"code:{symbol}"

    @staticmethod
    def live(field: str) -> str:
        return f"live:{field}"

    @staticmethod
    def plan(field: str) -> str:
        return f"plan:{field}"


# -- Registry --------------------------------------------------------------------------------------------------------

RuleFn = Callable[[RuleContext, RuleEnv], Iterable[Finding]]


@dataclass(frozen=True)
class RuleSpec:
    """A registered rule: stable id, phases and the function."""

    rule_id: str
    phases: frozenset[str]
    fn: RuleFn

    @property
    def symbol(self) -> str:
        return f"{self.fn.__module__}.{self.fn.__qualname__}"


RULES: dict[str, RuleSpec] = {}
"""The built-in rules by id, in registration order; tests pass their own list as ``RulesEngine(rules=...)``."""


def rule(rule_id: str, phases: set[str]) -> Callable[[RuleFn], RuleFn]:
    """Register a rule in ``RULES``; ``ValueError`` for a malformed or duplicate id or an unknown phase."""
    if not _RULE_ID.match(rule_id):
        raise ValueError(f"rule id {rule_id!r} does not match R-<AREA>-<nn>")
    phase_set = frozenset(phases)
    if not phase_set or not phase_set <= PHASES:
        raise ValueError(f"rule {rule_id}: phases must be a non-empty subset of {sorted(PHASES)}")
    if rule_id in RULES:
        raise ValueError(f"rule {rule_id} is already registered")

    def register(fn: RuleFn) -> RuleFn:
        RULES[rule_id] = RuleSpec(rule_id, phase_set, fn)
        return fn

    return register


def registered_rules() -> tuple[RuleSpec, ...]:
    """The built-in rules in registration (table) order."""
    importlib.import_module(BUILTIN_MODULE)
    return tuple(RULES.values())


def rule_rank(rule_id: str) -> int:
    """Position of a built-in rule id in the table order; unknown ids rank after all built-in rules."""
    ids = [spec.rule_id for spec in registered_rules()]
    return ids.index(rule_id) if rule_id in ids else len(ids)


# -- Engine ----------------------------------------------------------------------------------------------------------


def _utc_now() -> datetime:
    return datetime.now(UTC)


class RulesEngine:
    """Evaluates the rules (default: the built-in ones) for one configuration; ``clock`` gives ``evaluated_at``."""

    def __init__(
        self,
        config: ConfigBundle,
        *,
        rules: Sequence[RuleSpec] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config
        self.rules: tuple[RuleSpec, ...] = tuple(rules) if rules is not None else registered_rules()
        self._clock = clock or _utc_now

    def evaluate(self, ctx: RuleContext, phase: Phase) -> RulesReport:
        """Run every rule of ``phase``; a failing rule becomes a ``block`` finding, never an exception."""
        now = self._clock()
        env = RuleEnv(self.config, phase, recipe_source=ctx.recipe_source, now=now)
        findings: list[RuleFinding] = []
        for spec in self.rules:
            if phase in spec.phases:
                findings.extend(self._run(spec, ctx, env))
        return RulesReport.from_findings(phase, findings, policy_digest=self.config.sha256("policy"), evaluated_at=now)

    def _run(self, spec: RuleSpec, ctx: RuleContext, env: RuleEnv) -> list[RuleFinding]:
        try:
            out: list[RuleFinding] = []
            for draft in spec.fn(ctx, env):
                if not isinstance(draft, Finding):
                    raise TypeError(f"rule returned {type(draft).__name__}, not Finding")
                if draft.severity == "confirm" and env.phase != "plan":
                    raise ValueError("confirm findings are plan-phase only (live-state rules block or warn)")
                out.append(
                    RuleFinding(
                        rule_id=spec.rule_id,
                        severity=draft.severity,
                        message=draft.message,
                        subject=draft.subject,
                        observed=draft.observed,
                        limit=draft.limit,
                        source=draft.source,
                        reason=draft.reason,
                    )
                )
            return out
        except Exception as exc:  # noqa: BLE001 - fail closed: a broken rule blocks, never passes silently
            return [
                RuleFinding(
                    rule_id=spec.rule_id,
                    severity="block",
                    message=f"rule {spec.rule_id} failed ({type(exc).__name__}: {exc}); blocked to fail closed",
                    source=RuleEnv.code(spec.symbol),
                )
            ]

    def quality(self, counts: Mapping[str, int], *, recipe: Recipe | None = None,
                recipe_source: str | None = None) -> list[RuleFinding]:
        """R-QUAL-* findings of per-point status counts after a run, by the recipe's ``quality`` classes when given,
        else the policy's."""
        builtin = importlib.import_module(BUILTIN_MODULE)
        env = RuleEnv(self.config, "plan", recipe_source=recipe_source)
        trust: TrustPolicy = recipe.quality if recipe is not None else self.config.policy.quality
        source = env.recipe(recipe, "quality") if recipe is not None else env.policy("quality")
        return builtin.quality_findings(counts, trust, source=source)


def config_findings(report: ConfigReport) -> list[RuleFinding]:
    """R-CFG-01 ``block`` findings of an invalid configuration, one per problem (source: its file and field)."""
    findings = []
    for problem in report.problems:
        where = problem.file or "config"
        source = f"{where}#{problem.location}" if problem.location else where
        findings.append(
            RuleFinding(rule_id="R-CFG-01", severity="block", message=problem.message, subject=problem.location,
                        source=source)
        )
    return findings
