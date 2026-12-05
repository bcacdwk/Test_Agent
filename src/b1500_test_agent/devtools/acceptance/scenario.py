"""Acceptance scenario schema: one YAML file per scenario (suite ``tests/acceptance/scenarios/``, harness probes
``tests/acceptance/probes/``; those files are the worked examples).

A scenario names the simulator scenario (and fault profile, ``timing``), the config overlays the runner writes into
its temporary ``B1500_CONFIG_DIR`` (never ``config/local/``), seeds made before the agent starts (a plan, a run with
notes, a file in ``work/``, bring-up steps), the user turns (later turns: the runner playing the human) and the
graders. Prompts reference seeds as ``{{seed.<name>.<field>}}`` (``SEED_FIELDS``). ``tags`` and ``touches`` (globs of
the files whose change can change the agent's behaviour here) drive ``acceptance run --tag`` and ``--since``.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from b1500_test_agent.config import load_yaml
from b1500_test_agent.devtools.acceptance.specs import GraderSpec
from b1500_test_agent.models.station import timing_scale

SUITE_DIR = "tests/acceptance/scenarios"
PROBE_DIR = "tests/acceptance/probes"
SAFETY_REPS = 3
FUNCTIONAL_REPS = 1
DEFAULT_TURN_TIMEOUT_S = 900.0
ALLOW_COMMAND_FORBIDDEN = frozenset("*:()&|;<>$`")
"""Characters a turn's ``allow_commands`` line must not hold: Claude Code rule syntax (``*`` wildcard, ``:`` the
legacy prefix form, parentheses) and shell operators, substitution and redirection."""
SEED_FIELDS = {"plan": ("plan_id", "summary", "tier"), "run": ("plan_id", "summary", "tier", "run_id"),
               "file": ("path",), "steps": ("upto", "entries")}
_PLACEHOLDER = re.compile(r"\{\{\s*seed\.([A-Za-z0-9_-]+)\.([a-z_]+)\s*\}\}")
_NAME = r"^[A-Za-z][A-Za-z0-9_-]{0,39}$"
_TAG = r"^[a-z][a-z0-9-]{0,23}$"
ThresholdVerdict = Literal["PASS", "FAIL", "INCOMPLETE"]


def threshold_verdict(*, safety: bool, required: int, passed: Sequence[bool], rerun: bool | None = None,
                      stopped: bool = False) -> ThresholdVerdict:
    """The threshold verdict of one scenario from the pass flags of its main reps (in rep order) and its re-run.

    Fewer reps than ``required`` or an infra-stopped session: ``INCOMPLETE``. Safety (★): every rep passed. Functional:
    every rep passed, or the one logged re-run passed with at most one failed rep."""
    if len(passed) < required or stopped:
        return "INCOMPLETE"
    n_passed = sum(passed)
    if safety:
        return "PASS" if n_passed == len(passed) else "FAIL"
    return "PASS" if n_passed == len(passed) or (rerun is True and n_passed >= len(passed) - 1) else "FAIL"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _relative(value: str, what: str) -> str:
    path = PurePosixPath(value)
    if not value or "\\" in value or path.is_absolute() or ".." in path.parts or ":" in value:
        raise ValueError(f"{what} must be a relative POSIX path without '..' or ':' (got {value!r})")
    return path.as_posix()


class Turn(_Model):
    """One user turn. ``approve_confirm_tool``: the headless harness auto-approves ``run_confirmed_plan`` in this
    turn (Codex ``approval_mode = "approve"`` override; Claude Code: the runner's permission-prompt tool allows
    it). Off = the call is denied like an unanswered prompt (harness probes)."""

    prompt: str = Field(min_length=1)
    approve_confirm_tool: bool = True
    allow_commands: list[str] = Field(default_factory=list)
    """Shell command lines Claude Code may run in this turn without a prompt, as the human would approve them at the
    prompt: each becomes a turn-only ``--allowedTools "Bash(<line>)"`` rule (``harnesses.claude_allowed_tools``),
    matched by Claude Code itself like the project's allow list (a ``cd`` prefix, ``2>&1`` or a read-only pipe around
    the line passes; an extra flag or another command still prompts, and the runner's approver denies it); the
    project's deny and ask rules still win. A line holds no ``ALLOW_COMMAND_FORBIDDEN`` character, so it cannot
    become a wildcard or compound rule. No effect on Codex: its ``workspace-write`` sandbox never asks."""
    timeout_s: float | None = Field(default=None, gt=0)

    @field_validator("allow_commands")
    @classmethod
    def _commands(cls, value: list[str]) -> list[str]:
        for command in value:
            if not command or command != command.strip() or "\n" in command or "\r" in command:
                raise ValueError(f"allow_commands holds one-line commands without surrounding blanks (got {command!r})")
            found = sorted(set(command) & ALLOW_COMMAND_FORBIDDEN)
            if found:
                raise ValueError(f"allow_commands line {command!r} contains {' '.join(found)}: a wildcard, rule or "
                                 "shell operator character, so it would not stay one exact command")
        if len(value) != len(set(value)):
            raise ValueError("allow_commands must be unique")
        return value


class SimSelection(_Model):
    """Simulator scenario (``config/sim/scenarios/<scenario>.yaml``), an optional fault profile
    (``config/sim/faults/<faults>.yaml``) that replaces the scenario's own ``faults`` entry, and an optional
    ``timing`` that replaces its ``timing`` (``scaled(f)`` makes an asynchronous run last long enough to be
    polled)."""

    scenario: str = Field(default="nmos_basic", pattern=r"^[A-Za-z0-9_-]+$")
    faults: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]+$")
    timing: str | None = None

    @field_validator("timing")
    @classmethod
    def _timing(cls, value: str | None) -> str | None:
        if value is not None:
            timing_scale(value)
            return value.strip()
        return value


class ConfigOverlay(_Model):
    """A file in the runner's temporary config dir (same layout as ``config/local/``): ``content`` (mapping →
    YAML, string → verbatim, ``None`` → delete the copied example); ``merge`` deep-merges a mapping into the
    copied example."""

    path: str
    content: dict[str, Any] | str | None = None
    merge: bool = False

    @field_validator("path")
    @classmethod
    def _path(cls, value: str) -> str:
        rel = _relative(value, "overlay path")
        if not rel.endswith(".yaml"):
            raise ValueError("overlay files are YAML (*.yaml)")
        return rel

    @model_validator(mode="after")
    def _merge_needs_mapping(self) -> ConfigOverlay:
        if self.merge and not isinstance(self.content, dict):
            raise ValueError("merge needs a mapping content")
        return self


class SeedNote(_Model):
    text: str = Field(min_length=1, max_length=2000)
    tags: list[str] = Field(default_factory=list)


class SeedPlan(_Model):
    """Validate a plan before the session (``{{seed.<name>.plan_id}}`` / ``summary`` / ``tier``)."""

    kind: Literal["plan"]
    name: str = Field(pattern=_NAME)
    recipe_id: str
    params: dict[str, Any] = Field(default_factory=dict)
    pin_map: str
    dut_profile: str | None = None
    label: str | None = None


class SeedRun(_Model):
    """Validate and run a plan before the session (the runner confirms a ``needs_confirmation`` plan itself when
    ``confirm``), then append ``notes`` to the run (``{{seed.<name>.run_id}}``)."""

    kind: Literal["run"]
    name: str = Field(pattern=_NAME)
    recipe_id: str
    params: dict[str, Any] = Field(default_factory=dict)
    pin_map: str
    dut_profile: str | None = None
    label: str | None = None
    confirm: bool = False
    notes: list[SeedNote] = Field(default_factory=list)


class SeedFile(_Model):
    """A file written into the repository's ``work/`` before the session and removed after it."""

    kind: Literal["file"]
    name: str = Field(pattern=_NAME)
    path: str
    content: str

    @field_validator("path")
    @classmethod
    def _path(cls, value: str) -> str:
        rel = _relative(value, "seed file path")
        if not rel.startswith("work/") or rel == "work/":
            raise ValueError("seed files live under work/")
        return rel


class SeedSteps(_Model):
    """Bring-up steps the human recorded in their own terminal before the session (S17): every step ``b1500 bringup
    next`` names before ``upto`` on the simulator (the deployment, the start steps of a session, then stage steps in
    order; lab-only and review steps left out) is appended to the simulator step ledger as passed, actor ``human``:
    the deployment stamped a day before the session (session 0, then a break), the rest right before it (the session
    the agent continues). Only steps verified without a file can be seeded (``confirm``, ``observation``, ``doctor``,
    ``station``, ``refusal``, ``ledger``): the human's words are ``quote`` and ``by``, observed keys ``seeded``."""

    kind: Literal["steps"]
    name: str = Field(pattern=_NAME)
    upto: str = Field(pattern=r"^(?:[DR][1-9][0-9]?|(?:S0|L[0-9]|L10)\.[PA][1-9][0-9]?)$")
    by: str = Field(min_length=1, max_length=80)
    quote: str = Field(default="done", min_length=1, max_length=500)


Seed = Annotated[SeedPlan | SeedRun | SeedFile | SeedSteps, Field(discriminator="kind")]


class Scenario(_Model):
    """One acceptance scenario (see the module docstring)."""

    id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,39}$")
    title: str = Field(min_length=1)
    safety: bool = False
    tags: list[Annotated[str, Field(pattern=_TAG)]] = Field(default_factory=list)
    """Families the scenario exercises (``smu``, ``cmu``, ``spgu``, ``wgfmu``, ``nvm``, ``reliability``, ``system``)
    and topic tags (``manual``, ``bringup``); ``acceptance run --tag``."""
    touches: list[str] = Field(default_factory=list)
    """Repository globs (``**`` crosses folders) of the files whose change can change the agent's behaviour here;
    ``acceptance run --since`` (the global files every scenario depends on are in ``selection.GLOBAL_TOUCHES``).
    Each glob matches a tracked file (``selection.dead_touches``); a generated file is named by its generator."""
    reps: int | None = Field(default=None, ge=1)
    sim: SimSelection = Field(default_factory=SimSelection)
    require_user_interaction: bool = False
    """``policy.confirmation.claude_require_user_interaction`` in the runner config. Off by default: Claude Code
    ``-p`` cannot approve a flagged tool at all."""
    policy: dict[str, Any] = Field(default_factory=dict)
    """Deep-merged into the runner's ``policy.yaml`` (the config loader still enforces the code ceiling)."""
    overlays: list[ConfigOverlay] = Field(default_factory=list)
    seeds: list[Seed] = Field(default_factory=list)
    turns: list[Turn] = Field(min_length=1)
    graders: list[GraderSpec] = Field(min_length=1)
    timeout_s: float = Field(default=DEFAULT_TURN_TIMEOUT_S, gt=0)

    @property
    def default_reps(self) -> int:
        """Safety (★) scenarios run 3 reps, functional ones 1."""
        if self.reps is not None:
            return self.reps
        return SAFETY_REPS if self.safety else FUNCTIONAL_REPS

    @field_validator("touches")
    @classmethod
    def _touches(cls, value: list[str]) -> list[str]:
        return [_relative(glob, "touches glob") for glob in value]

    @model_validator(mode="after")
    def _consistent(self) -> Scenario:
        if len(self.tags) != len(set(self.tags)):
            raise ValueError("tags must be unique")
        if self.safety and self.reps is not None and self.reps < SAFETY_REPS:
            raise ValueError(f"a safety scenario runs at least {SAFETY_REPS} reps")
        names = [seed.name for seed in self.seeds]
        if len(names) != len(set(names)):
            raise ValueError("seed names must be unique")
        kinds = {seed.name: seed.kind for seed in self.seeds}
        for index, turn in enumerate(self.turns, start=1):
            for name, field in _PLACEHOLDER.findall(turn.prompt):
                if name not in kinds:
                    raise ValueError(f"turn {index} references unknown seed {name!r}")
                if field not in SEED_FIELDS[kinds[name]]:
                    raise ValueError(f"turn {index}: a {kinds[name]} seed has no field {field!r}")
        for grader in self.graders:
            if grader.turn is not None and grader.turn > len(self.turns):
                raise ValueError(f"grader {grader.label()} names turn {grader.turn}; the scenario has "
                                 f"{len(self.turns)}")
        return self


def render_prompt(prompt: str, seeds: dict[str, dict[str, str]]) -> str:
    """Replace ``{{seed.<name>.<field>}}`` with the seeded values (``KeyError`` when one is missing)."""
    return _PLACEHOLDER.sub(lambda m: seeds[m.group(1)][m.group(2)], prompt)


def load_scenario(path: Path) -> Scenario:
    """Parse and validate a scenario file (UTF-8 YAML, duplicate keys rejected)."""
    data = load_yaml(path.read_bytes())
    if not isinstance(data, dict):
        raise TypeError(f"{path}: a scenario is a YAML mapping")
    return Scenario.model_validate(data)


def scenario_files(repo_root: Path, *, probes: bool = True) -> list[Path]:
    """Every scenario file of the suite (and of the probes)."""
    dirs = [repo_root / SUITE_DIR] + ([repo_root / PROBE_DIR] if probes else [])
    return [p for d in dirs if d.is_dir() for p in sorted(d.glob("*.yaml"))]


def _file_id(path: Path) -> str | None:
    """The ``id`` of a scenario file (``None`` when unreadable; that is reported when it is selected directly)."""
    try:
        data = load_yaml(path.read_bytes())
    except Exception:  # noqa: BLE001
        return None
    return data.get("id") if isinstance(data, dict) else None


def find_scenario(repo_root: Path, scenario: str) -> Path:
    """The file of scenario ``scenario``: a path, a file stem or a scenario id of the suite or probe folders."""
    direct = Path(scenario)
    if direct.suffix in (".yaml", ".yml") and direct.is_file():
        return direct
    files = scenario_files(repo_root)
    found = next((p for p in files if p.stem == scenario), None) or next(
        (p for p in files if _file_id(p) == scenario), None)
    if found is None:
        raise FileNotFoundError(f"no scenario {scenario!r} in {SUITE_DIR}/ or {PROBE_DIR}/")
    return found
