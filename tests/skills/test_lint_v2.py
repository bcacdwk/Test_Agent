"""Building blocks of the skill lint: schema constants in step with the models, family-folder placement,
recipe-qualified parameter rows and analysis-only cards (the command walk: ``tests/adapters/test_docs.py``)."""

from __future__ import annotations

from pathlib import Path
from typing import get_args

import pytest
from pydantic import ValidationError

from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.devtools.skills.cards import analysis_example_problem, card_folder_problem, check_analysis
from b1500_test_agent.devtools.skills.common import CARDLESS_RECIPES, FAMILIES, STAGES, CardFrontmatter, Lint, StageId
from b1500_test_agent.devtools.skills.markdown import parse_markdown
from b1500_test_agent.devtools.skills.params import ParamRow, check_param_row, split_param_cell
from b1500_test_agent.models.recipe import ParamSpec, RecipeFamily

ROOT = Path(__file__).resolve().parents[2]
ENTRY = ROOT / ".agents" / "skills" / "b1500-test"


@pytest.fixture(scope="module")
def registry() -> RecipeRegistry:
    return RecipeRegistry.load(ROOT / "recipes", repo_root=ROOT)


def test_schema_constants_follow_the_models() -> None:
    assert FAMILIES == get_args(RecipeFamily)
    assert tuple(STAGES) == get_args(StageId)
    assert [stem for stem, _goal in STAGES.values()] == [
        "s0-physical", "l0-probe-config", "l1-smu-zero", "l2-resistors", "l3-diode", "l4-mosfet", "l5-smu-advanced",
        "l6-cmu", "l7-spgu-selector", "l8-wgfmu", "l9-long-runs", "l10-harness-handoff"]


def test_cardless_recipes_are_runnable_and_cardless(registry: RecipeRegistry) -> None:
    for recipe_id in CARDLESS_RECIPES:
        recipe = registry.get(recipe_id)
        assert recipe.card is None and registry.runnable(recipe_id, "sim") and registry.runnable(recipe_id, "visa")


def test_card_folder_problem() -> None:
    assert card_folder_problem(ENTRY, ENTRY / "cards" / "smu" / "x.md") is None
    assert "outside a family folder" in (card_folder_problem(ENTRY, ENTRY / "cards" / "x.md") or "")
    assert "not a family folder" in (card_folder_problem(ENTRY, ENTRY / "cards" / "misc" / "x.md") or "")
    assert "not a family folder" in (card_folder_problem(ENTRY, ENTRY / "cards" / "smu" / "a" / "x.md") or "")


@pytest.mark.parametrize(("cell", "name", "recipes"), [
    ("`vd`", "vd", ()),
    ("`operation` (`system.self_cal`)", "operation", ("system.self_cal",)),
    ("operation (system.self_test, system.self_cal)", "operation", ("system.self_test", "system.self_cal")),
    ("`vd` (typical)", "vd (typical)", ()),  # not a recipe id: the whole cell is the name (and gets reported)
])
def test_split_param_cell(cell: str, name: str, recipes: tuple[str, ...]) -> None:
    assert split_param_cell(cell) == (name, recipes)


def test_file_parameter_rows_name_the_library_default_and_no_window() -> None:
    """A ``file`` parameter row states the recipe's default path; recommended and recipe range are ``-``."""
    spec = ParamSpec(type="file", default="recipes/waveforms/lwp_sample.csv")

    def row(default: str, recommended: str = "-", range_: str = "-") -> ParamRow:
        return ParamRow(name="gate_wave", default=default, recommended=recommended, range=range_, line=1)

    assert check_param_row(row("`recipes/waveforms/lwp_sample.csv`"), "wgfmu.custom_waveform", spec) == []
    assert [c for c, _ in check_param_row(row("recipes/waveforms/other.csv"), "r.x", spec)] == ["param_range"]
    assert [c for c, _ in check_param_row(row("recipes/waveforms/lwp_sample.csv", "1..2"), "r.x", spec)] == [
        "param_table"]
    assert [c for c, _ in check_param_row(row("-"), "r.x", spec)] == ["param_range"]
    assert check_param_row(row("required"), "r.x", ParamSpec(type="file")) == []


# -- analysis-only cards (smu/compact-model-spice) -------------------------------------------------------------------


def _front(**changes: object) -> dict[str, object]:
    doc = parse_markdown(ENTRY / "cards" / "smu" / "compact-model-spice.md", "card")
    assert isinstance(doc.front, dict)
    return {**doc.front, **changes}


def test_analysis_only_card_frontmatter() -> None:
    card = CardFrontmatter.model_validate(_front())
    assert card.recipes == [] and card.analysis == ["compact_model_fit", "model_compare", "export_spice_netlist"]
    with pytest.raises(ValidationError, match="recipes is empty"):
        CardFrontmatter.model_validate(_front(analysis=[]))
    with pytest.raises(ValidationError, match="twice"):
        CardFrontmatter.model_validate(_front(analysis=["model_compare", "model_compare"]))


def test_analysis_methods_and_example_of_an_analysis_only_card(registry: RecipeRegistry, tmp_path: Path) -> None:
    lint = Lint(tmp_path, ROOT / "recipes", ROOT / "config")
    front = CardFrontmatter.model_validate(_front(analysis=["compact_model_fit", "no_such_method", "charge_pumping"]))
    check_analysis(lint, tmp_path / "card.md", front, registry)
    messages = [p.message for p in lint.problems]
    assert any("no_such_method" in m and "not in ANALYSIS_METHODS" in m for m in messages)
    assert any("charge_pumping serves ['spgu']" in m for m in messages) and len(messages) == 2
    good = CardFrontmatter.model_validate(_front())
    assert analysis_example_problem("mosfet.idvg", good, registry) is None
    assert "do not apply" in (analysis_example_problem("basic.diode_iv", good, registry) or "")
    assert "not a registered recipe" in (analysis_example_problem("mosfet.nothing", good, registry) or "")
