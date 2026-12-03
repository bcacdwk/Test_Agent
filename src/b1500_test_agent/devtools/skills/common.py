"""Shared pieces of the skill lint: layout names, the frontmatter and example-plan schemas, the report models, the
per-run ``Lint`` context (problems, notes, parsed-document cache) and the repository file walker. The bring-up stage
list, stage frontmatter and record keys live in ``models/validation.py`` (shared with ``b1500 bringup``)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from fnmatch import fnmatch
from pathlib import Path
from typing import Annotated, Any, Final, Literal, get_args

from pydantic import Field, JsonValue, ValidationError, model_validator

from b1500_test_agent.devtools.skills.markdown import MarkdownDoc, parse_markdown
from b1500_test_agent.models.analysis import Identifier
from b1500_test_agent.models.common import ConfigName, StrictModel
from b1500_test_agent.models.recipe import RecipeFamily, RecipeId
from b1500_test_agent.models.validation import (  # noqa: F401 - re-exported for the lint and its tests
    RECORD_KEYS,
    STAGES,
    StageFrontmatter,
    StageId,
)

ENTRY_SKILL = "b1500-test"
DEBUG_SKILL = "b1500-debug"
BRINGUP_SKILL = "b1500-bringup"
CARDS_DIR = "cards"
KNOWLEDGE_DIR = "knowledge"
RUNBOOKS_DIR = "runbooks"
STAGES_DIR = "stages"
RECORDS_DIR = "records"
README = "README.md"
TEMPLATE = "_TEMPLATE.md"
RECORD_TEMPLATE = "_TEMPLATE.yaml"
MAX_NAME_CHARS = 64
MAX_DESCRIPTION_CHARS = 300

FAMILIES: Final[tuple[str, ...]] = get_args(RecipeFamily)
"""Card family folders under ``cards/`` (= ``Recipe.family``), in index order."""
CARDLESS_RECIPES: Final[dict[str, str]] = {
    "generic.smu_staircase": "ad-hoc fallback of the entry skill: used only when no card fits and the human asked "
                             "for it",
}
"""Runnable recipes that deliberately have no card, with the reason; every other recipe needs one."""
STAGE_SECTIONS: tuple[str, ...] = (
    "Preconditions", "Physical steps (human)", "Agent steps", "Expected values", "Abort criteria", "Record",
)
"""The six H2 sections of a bring-up stage file, numbered ``## 1. ...`` to ``## 6. ...``."""
CARD_SECTIONS: tuple[str, ...] = (
    "Purpose and applicable devices", "Wiring, pin map, modules", "Pre-run checklist", "Recipe and parameters",
    "Limits and confirmation", "Quality criteria", "Analysis method", "Expected result shape",
    "Common failures → debug", "Validation record",
)
"""The ten H2 sections of a test card, numbered ``## 1. ...`` to ``## 10. ...``."""

ProblemCode = Literal[
    "skill_layout", "generated_marker", "frontmatter", "budget", "link", "anchor", "card_sections", "card_recipe",
    "recipe_card", "card_knowledge", "card_debug", "analysis_method", "card_status", "param_table", "param_range",
    "example_plan", "card_confirmation", "citation", "card_layout", "card_stage", "stage", "command", "case",
    "steps", "todo_verify", "todo_owner", "todo_marker",
]

NonEmptyStr = Annotated[str, Field(min_length=1)]
KebabId = Annotated[str, Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=MAX_NAME_CHARS)]
KnowledgeRef = Annotated[str, Field(pattern=r"^knowledge/[^#\s]+\.md#[^#\s]+$")]
"""A card ``knowledge`` entry: skill-relative Markdown file + ``#`` + heading id."""


class SkillFrontmatter(StrictModel):
    """``SKILL.md`` frontmatter; nothing else is allowed (``allowed-tools`` would pre-approve tools, ``hooks`` add
    hooks)."""

    name: KebabId
    description: Annotated[str, Field(min_length=1, max_length=MAX_DESCRIPTION_CHARS)]
    license: str | None = None
    metadata: dict[str, str] | None = None


class CardFrontmatter(StrictModel):
    """Test-card frontmatter. ``family`` = the card's folder; ``intent`` = keywords of the generated index;
    ``bringup_stage`` validates the recipes (``recipe_stages``: a recipe another stage validates); ``manual`` holds
    canonical citations; ``analysis`` names registered methods, and a card without ``recipes`` is analysis-only (its
    section 4 lists the methods' options, its example plan is a measurement they apply to)."""

    id: KebabId
    title: NonEmptyStr
    family: RecipeFamily
    intent: Annotated[list[NonEmptyStr], Field(min_length=1, max_length=12)]
    recipes: list[RecipeId]
    analysis: list[Identifier] = Field(default_factory=list)
    bringup_stage: StageId
    recipe_stages: dict[RecipeId, StageId] = Field(default_factory=dict)
    status: Literal["draft", "sim_validated", "hw_validated"]
    confirmation: Literal["never", "conditional", "always"]
    knowledge: list[KnowledgeRef]
    manual: list[NonEmptyStr]
    sources: Annotated[list[NonEmptyStr], Field(min_length=1)]

    @model_validator(mode="after")
    def _unique(self) -> CardFrontmatter:
        for name in ("intent", "recipes", "analysis", "manual"):
            values = getattr(self, name)
            if len(set(values)) != len(values):
                raise ValueError(f"{name} lists an entry twice")
        if not self.recipes and not self.analysis:
            raise ValueError("recipes is empty: a card lists its recipes (or, analysis only, its analysis methods)")
        stray = sorted(set(self.recipe_stages) - set(self.recipes))
        if stray:
            raise ValueError(f"recipe_stages names recipes the card does not list: {stray}")
        if any(stage == self.bringup_stage for stage in self.recipe_stages.values()):
            raise ValueError("recipe_stages repeats the card's bringup_stage (list only the recipes of other stages)")
        return self

    def stage_of(self, recipe_id: str) -> str:
        return self.recipe_stages.get(recipe_id, self.bringup_stage)

    @property
    def stages(self) -> list[str]:
        """``bringup_stage`` first, then the other stages of ``recipe_stages``."""
        return list(dict.fromkeys([self.bringup_stage, *self.recipe_stages.values()]))


class KnowledgeFrontmatter(StrictModel):
    """Knowledge-file frontmatter; ``reviewed`` only by a human, with a review date."""

    domain: NonEmptyStr
    maturity: Literal["seed", "draft", "reviewed"]
    sources: Annotated[list[NonEmptyStr], Field(min_length=1)]
    last_reviewed: date | None

    @model_validator(mode="after")
    def _reviewed_has_date(self) -> KnowledgeFrontmatter:
        if self.maturity == "reviewed" and self.last_reviewed is None:
            raise ValueError("maturity reviewed needs last_reviewed (the date a human reviewed the file)")
        return self


class ExamplePlan(StrictModel):
    """The example plan of a card: the one fenced YAML block in section 4."""

    recipe_id: RecipeId
    params: dict[str, JsonValue] = Field(default_factory=dict)
    pin_map: ConfigName
    dut_profile: ConfigName | None = None
    sim_scenario: ConfigName
    label: str | None = None


class LintProblem(StrictModel):
    """One problem: ``file`` is root-relative (POSIX), ``line`` 1-based when known."""

    code: ProblemCode
    file: str
    line: int | None = None
    message: str


class ExamplePlanCheck(StrictModel):
    """Outcome of one card's example plan on the simulator."""

    card: str
    recipe_id: str
    sim_scenario: str
    status: str
    tier: str | None = None
    plan_id: str | None = None


class AlwaysLoadedBudget(StrictModel):
    """Tokens of the always-loaded text."""

    method: str
    warning: str | None = None
    limit: int
    total: int
    parts: dict[str, int]


class LintReport(StrictModel):
    """All findings of one lint run; ``ok`` iff ``problems`` is empty."""

    ok: bool
    root: str
    skills: list[str] = Field(default_factory=list)
    cards: list[str] = Field(default_factory=list)
    knowledge: list[str] = Field(default_factory=list)
    runbooks: list[str] = Field(default_factory=list)
    stages: list[str] = Field(default_factory=list)
    cases: int = 0
    example_plans: list[ExamplePlanCheck] = Field(default_factory=list)
    always_loaded: AlwaysLoadedBudget | None = None
    notes: list[str] = Field(default_factory=list)
    problems: list[LintProblem] = Field(default_factory=list)


@dataclass
class Card:
    doc: MarkdownDoc
    front: CardFrontmatter
    example: ExamplePlan | None = None
    example_line: int | None = None


class Lint:
    """State of one lint run."""

    def __init__(self, root: Path, recipes_dir: Path, config_dir: Path) -> None:
        self.root = root
        self.recipes_dir = recipes_dir
        self.config_dir = config_dir
        self.problems: list[LintProblem] = []
        self.notes: list[str] = []
        self.docs: dict[Path, MarkdownDoc] = {}

    def add(self, code: ProblemCode, file: str | Path, message: str, line: int | None = None) -> None:
        rel = file if isinstance(file, str) else self.rel(file)
        self.problems.append(LintProblem(code=code, file=rel, line=line, message=message))

    def rel(self, path: Path) -> str:
        try:
            return path.relative_to(self.root).as_posix()
        except ValueError:
            return path.as_posix()

    def doc(self, path: Path) -> MarkdownDoc | None:
        """The parsed Markdown file at ``path`` (cached); ``None`` (with a problem) when unreadable."""
        if path not in self.docs:
            try:
                self.docs[path] = parse_markdown(path, self.rel(path))
            except UnicodeDecodeError as exc:
                self.add("skill_layout", path, f"not UTF-8 ({exc.reason} at byte {exc.start})")
                return None
            except OSError as exc:
                self.add("skill_layout", path, f"cannot read: {exc}")
                return None
        return self.docs[path]


def repo_files(root: Path, globs: Iterable[str], exclude: Iterable[str] = ()) -> list[Path]:
    """Regular files (no symlinks) under ``root`` that match a root-relative glob of ``globs`` and no ``fnmatch``
    pattern of ``exclude`` on their root-relative POSIX path, sorted."""
    skip = tuple(exclude)
    found = {path for pattern in globs for path in root.glob(pattern)}
    return sorted(p for p in found if p.is_file() and not p.is_symlink()
                  and not any(fnmatch(p.relative_to(root).as_posix(), pattern) for pattern in skip))


def validation_messages(exc: ValidationError, prefix: str = "") -> list[str]:
    messages = []
    for error in exc.errors():
        loc = ".".join(str(part) for part in error["loc"]) or "frontmatter"
        message = error["msg"]
        if error["type"] == "string_too_long" and isinstance(error.get("input"), str):
            message += f" (has {len(error['input'])})"
        messages.append(f"{prefix}{loc}: {message}")
    return messages


def model_front(lint: Lint, doc: MarkdownDoc, model: type[StrictModel], what: str) -> Any:
    """``doc``'s frontmatter validated as ``model`` (``None``, with ``frontmatter`` problems, when it is not)."""
    if not doc.has_front:
        lint.add("frontmatter", doc.path, f"a {what} starts with YAML frontmatter", 1)
        return None
    if doc.front_error:
        lint.add("frontmatter", doc.path, doc.front_error, 1)
        return None
    if not isinstance(doc.front, dict):
        lint.add("frontmatter", doc.path, "frontmatter must be a mapping", 1)
        return None
    try:
        return model.model_validate(doc.front)
    except ValidationError as exc:
        for message in validation_messages(exc):
            lint.add("frontmatter", doc.path, message, 1)
        return None
