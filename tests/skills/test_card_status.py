"""A card's status is the lowest status of its recipes (lint ``card_status``, ``devtools/skills/cards.py``).

Recipes are promoted to ``hw_validated`` one at a time, each on its own reviewed hardware record
(``validation/hw/README.md``), while a card often holds several recipes (``smu/mosfet-idvg``: four). The card's
``status`` is therefore the lowest status of its recipes (``draft`` < ``sim_validated`` < ``hw_validated``): a partial
promotion leaves the card where its other recipes are and lints clean, the card follows when its last recipe is
promoted, and a card that claims another status than that is a problem naming the recipes that hold it. Promotions
are made in temporary copies only, each recipe's and the card's status set explicitly (whatever the committed files
say); no hardware evidence is written to the repository.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import get_args

import pytest
import yaml

from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.devtools.skills.cards import STATUS_ORDER, card_status_problem, check_card, lowest_status
from b1500_test_agent.devtools.skills.common import CardFrontmatter, Lint, LintProblem
from b1500_test_agent.models.common import ValidationStatus

ROOT = Path(__file__).resolve().parents[2]
ENTRY = Path(".agents", "skills", "b1500-test")
CARD = "smu/mosfet-idvg"
CARD_PATH = ROOT / ENTRY / "cards" / f"{CARD}.md"
CARD_RECIPES: tuple[str, ...] = tuple(
    yaml.safe_load(CARD_PATH.read_text(encoding="utf-8").split("---\n")[1])["recipes"])
"""The card's recipes in its order (several: one promoted alone, all but the last, all)."""
RUN = "H20261201T093012Z-1a2b"
STATUS_LINE = re.compile(r"(?m)^status: \w+$")


def test_the_order_covers_every_status() -> None:
    assert STATUS_ORDER == get_args(ValidationStatus)
    assert get_args(CardFrontmatter.model_fields["status"].annotation) == STATUS_ORDER


@pytest.mark.parametrize("statuses, lowest", [
    (["hw_validated"], "hw_validated"),
    (["hw_validated", "sim_validated", "hw_validated"], "sim_validated"),
    (["sim_validated", "draft"], "draft"),
    (["hw_validated", "draft", "sim_validated"], "draft"),
])  # fmt: skip
def test_lowest_status(statuses: list[str], lowest: str) -> None:
    assert lowest_status(statuses) == lowest


def test_the_problem_names_the_recipes_that_hold_the_card() -> None:
    registry = RecipeRegistry.load(ROOT / "recipes", repo_root=ROOT)
    idvg, family, sync = (registry.get(r) for r in ("mosfet.idvg", "mosfet.idvg_family", "mosfet.idvg_sync"))
    promoted = idvg.model_copy(update={"status": "hw_validated"})
    family = family.model_copy(update={"status": "sim_validated"})
    draft = sync.model_copy(update={"status": "draft"})
    assert card_status_problem("sim_validated", [promoted, family]) is None
    assert card_status_problem("hw_validated", [promoted, family]) == (
        "status hw_validated is not the lowest status of its recipes: sim_validated (mosfet.idvg_family)")
    assert card_status_problem("sim_validated", [promoted, family, draft]) == (
        "status sim_validated is not the lowest status of its recipes: draft (mosfet.idvg_sync)")
    assert card_status_problem("hw_validated", [promoted]) is None
    assert card_status_problem("sim_validated", [promoted]) == (
        "status sim_validated is not the lowest status of its recipes: hw_validated (mosfet.idvg)")
    assert card_status_problem("draft", []) is None  # an analysis-only card has no recipe to follow


def _lint_card(tmp_path: Path, promoted: tuple[str, ...], card_status: str) -> list[LintProblem]:
    """The card checks of ``smu/mosfet-idvg`` in a temporary copy of the entry skill and ``recipes/`` where the
    ``promoted`` recipes are ``hw_validated`` (status and run, as a promotion edits them), the card's other recipes
    ``sim_validated``, and the card says ``card_status``."""
    root = tmp_path / "root"
    shutil.copytree(ROOT / ENTRY, root / ENTRY)
    shutil.copytree(ROOT / "recipes", root / "recipes")
    probe = RecipeRegistry.load(root / "recipes", repo_root=root)
    for recipe_id in CARD_RECIPES:
        path = probe.entry(recipe_id).path
        status = "hw_validated" if recipe_id in promoted else "sim_validated"
        edited, count = STATUS_LINE.subn(f"status: {status}", path.read_text(encoding="utf-8"))
        assert count == 1, recipe_id
        path.write_text(edited.replace("validation_runs: []", f"validation_runs: [{RUN}]") if status == "hw_validated"
                        else edited, encoding="utf-8")
    card = root / ENTRY / "cards" / f"{CARD}.md"
    edited, count = STATUS_LINE.subn(f"status: {card_status}", card.read_text(encoding="utf-8"))
    assert count == 1
    card.write_text(edited, encoding="utf-8")
    registry = RecipeRegistry.load(root / "recipes", repo_root=root)
    assert registry.problems() == []
    assert {r: registry.get(r).status for r in CARD_RECIPES} == {
        r: "hw_validated" if r in promoted else "sim_validated" for r in CARD_RECIPES}
    lint = Lint(root, root / "recipes", ROOT / "config")
    runbooks = {p.stem for p in (ROOT / ".agents" / "skills" / "b1500-debug" / "runbooks").glob("*.md")}
    assert check_card(lint, card, registry, root / ENTRY, runbooks, {}, None) is not None
    return lint.problems


def _holding(status: str, recipes: tuple[str, ...]) -> str:
    return f"is not the lowest status of its recipes: {status} ({', '.join(recipes)})"


@pytest.mark.parametrize("promoted, card_status, problem", [
    ((), "sim_validated", None),
    (CARD_RECIPES[:1], "sim_validated", None),  # one recipe promoted alone: the card stays (was every choice wrong)
    (CARD_RECIPES[:-1], "sim_validated", None),
    (CARD_RECIPES, "hw_validated", None),  # the last one promoted: the card follows
    (CARD_RECIPES[:1], "hw_validated", "status hw_validated " + _holding("sim_validated", CARD_RECIPES[1:])),
    (CARD_RECIPES[:-1], "hw_validated", "status hw_validated " + _holding("sim_validated", CARD_RECIPES[-1:])),
    (CARD_RECIPES, "sim_validated", "status sim_validated " + _holding("hw_validated", CARD_RECIPES)),
    ((), "draft", "status draft " + _holding("sim_validated", CARD_RECIPES)),
])  # fmt: skip
def test_a_promotion_one_recipe_at_a_time_lints_clean(tmp_path: Path, promoted: tuple[str, ...], card_status: str,
                                                      problem: str | None) -> None:
    problems = _lint_card(tmp_path, promoted, card_status)
    expected = [] if problem is None else [("card_status", f"{ENTRY.as_posix()}/cards/{CARD}.md", 1, problem)]
    assert [(p.code, p.file, p.line, p.message) for p in problems] == expected
