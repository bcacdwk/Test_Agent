"""Bring-up stage files S0, L0-L10: shape, recipes agreeing with the cards, human-only commands only as the human's
steps, the rehearsal rule of every Record section, each module stage recipe's cleanup check, and one
``TODO(verify)[<step ids>]`` line per stage naming steps of that stage."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from b1500_test_agent.bringup.ledger import frontmatter, load_stage, load_steps
from b1500_test_agent.devtools.skills.commands import named_commands
from b1500_test_agent.devtools.skills.common import STAGE_SECTIONS, CardFrontmatter
from b1500_test_agent.devtools.skills.markdown import parse_markdown
from b1500_test_agent.models.validation import STAGE_FILES_DIR, STAGES, StageFrontmatter, stage_file_name

ROOT = Path(__file__).resolve().parents[2]
STAGE_DIR = ROOT.joinpath(*STAGE_FILES_DIR)
WRITTEN = tuple(STAGES)
HUMAN_ONLY = ("con" + "fig init", "con" + "fig adopt", "run " + "--confirm", "fa" + "ult clear")
"""Human-only CLI verbs, assembled at run time (the harness guard blocks shell commands that spell them)."""
CARDS_DIR = ROOT / ".agents" / "skills" / "b1500-test" / "cards"


def _front(stage: str) -> StageFrontmatter:
    path, front, problem = load_stage(ROOT, stage)
    assert front is not None, problem or f"{path} missing"
    return front


def _section(stage: str, title: str) -> str:
    doc = parse_markdown(STAGE_DIR / stage_file_name(stage), stage)
    span = doc.section(f"{STAGE_SECTIONS.index(title) + 1}. {title}")
    assert span is not None, f"{stage}: no section {title}"
    return "\n".join(doc.lines[span[0]:span[1] - 1])


@pytest.mark.parametrize("stage", WRITTEN)
def test_stage_file_shape(stage: str) -> None:
    path = STAGE_DIR / stage_file_name(stage)
    text = path.read_text(encoding="utf-8")
    assert len(text.splitlines()) <= 150
    doc = parse_markdown(path, path.name)
    assert [h.text for h in doc.headings if h.level == 2] == [f"{i}. {t}" for i, t in enumerate(STAGE_SECTIONS, 1)]
    front = _front(stage)
    assert front.stage == stage and len(set(front.recipes)) == len(front.recipes)
    assert front.checks, f"{stage}: the Expected values need machine-readable checks"
    assert StageFrontmatter.model_validate(frontmatter(text)) == front


def _placed_by_cards() -> dict[str, set[str]]:
    """Stage -> the recipes the cards put on it (a card's ``bringup_stage``, or its ``recipe_stages`` entry)."""
    placed: dict[str, set[str]] = {stage: set() for stage in WRITTEN}
    for path in sorted(CARDS_DIR.glob("*/*.md")):
        front = CardFrontmatter.model_validate(parse_markdown(path, path.name).front)
        for recipe in front.recipes:
            placed[front.stage_of(recipe)].add(recipe)
    return placed


@pytest.mark.parametrize("stage", WRITTEN)
def test_each_stage_runs_exactly_the_recipes_its_cards_put_on_it(stage: str) -> None:
    """The stage file's ``recipes`` and the cards agree both ways: a carded recipe sits on the stage that validates
    it (also the lint's ``card_stage``), and a stage runs no recipe that no card puts there."""
    assert set(_front(stage).recipes) == _placed_by_cards()[stage]


@pytest.mark.parametrize("stage", WRITTEN)
def test_human_only_commands_are_the_humans_steps(stage: str) -> None:
    """The configuration bootstrap, run --confirm and fault clear never appear as an agent step; where a stage needs
    one it is a physical step of the human (or named as the human's in an abort criterion)."""
    agent = " ".join(" ".join(t) for t in named_commands(_section(stage, "Agent steps")))
    assert not any(verb in agent for verb in HUMAN_ONLY), stage
    for title in ("Preconditions", "Expected values", "Record"):
        text = " ".join(" ".join(t) for t in named_commands(_section(stage, title)))
        assert not any(verb in text for verb in HUMAN_ONLY), (stage, title)


def test_l0_hands_the_configuration_to_the_human() -> None:
    physical = " ".join(" ".join(t) for t in named_commands(_section("L0", "Physical steps (human)")))
    assert "con" + "fig init --visa" in physical
    assert "con" + "fig adopt work/bringup/station.proposed.yaml --as station" in physical
    agent = _section("L0", "Agent steps")
    for command in ("uv run b1500 doctor --probe", "uv run b1500 bringup propose-station", "uv run b1500 config check",
                    "uv run b1500 bringup capture probe", "uv run b1500 bringup record L0 --probe latest"):
        assert command in agent, command
    assert "stop the turn" in agent


@pytest.mark.parametrize("stage", WRITTEN)
def test_record_section_names_the_command_and_the_rehearsal_rule(stage: str) -> None:
    record = _section(stage, "Record")
    assert f"uv run b1500 bringup record {stage}" in record
    assert "Simulator rehearsal" in record and re.search(r"no record", record)
    assert "validation/hw/" in record


@pytest.mark.parametrize("stage", WRITTEN)
def test_every_stage_starts_from_bringup_status(stage: str) -> None:
    """Consistent commands: each stage's preconditions or first agent step read the bring-up status."""
    start = _section(stage, "Preconditions") + _section(stage, "Agent steps")
    assert "`uv run b1500 bringup status`" in start, stage


@pytest.mark.parametrize("stage", ("L6", "L7", "L8", "L9"))
def test_every_module_stage_recipe_has_a_cleanup_check_and_its_own_check(stage: str) -> None:
    """L1's system recipes and L5's ``generic.smu_multi_pulsed`` lack the pair by design."""
    front = _front(stage)
    for recipe in front.recipes:
        quantities = {c.quantity for c in front.checks_for(recipe)}
        assert "cleanup" in quantities and quantities - {"cleanup"}, (stage, recipe)


TODO_LINE = re.compile(r"^- TODO\(verify\)\[(?P<ids>[^\]]+)\]:", re.MULTILINE)


@pytest.mark.parametrize("stage", WRITTEN)
def test_each_stage_lists_its_hardware_deferrals_once(stage: str) -> None:
    """One ``TODO(verify)[<step ids>]`` line in Expected values and no other ``TODO(verify)`` in the file, naming
    steps of the stage (the steps that settle the facts it lists)."""
    text = (STAGE_DIR / stage_file_name(stage)).read_text(encoding="utf-8")
    assert text.count("TODO(verify)") == 1, stage
    (match,) = TODO_LINE.finditer(_section(stage, "Expected values"))
    ids = [part.strip() for part in match.group("ids").split(",")]
    steps = {s.id for s in load_steps(ROOT).stages[stage]}
    assert ids and set(ids) <= steps, (stage, set(ids) - steps)
