"""The test cards of skill ``b1500-test`` (blueprint v1 6.3-6.4, 8.2; v2 6.1, 6.3).

``b1500 dev lint-skills`` (``test_lint_skills.py``) checks frontmatter, family folders, sections, budgets, links,
the card-recipe graph, modules/routes/stage, parameter tables, the generated index and that each example plan
validates on its simulator scenario. These tests derive the card set from the card files and check what the
acceptance scenarios and the bring-up rely on beyond that: every card in its family folder, recipe and card pointing
at each other, the v2 frontmatter (stage, manual citations, the routes of the SPGU, SCUU and RSU cards), the example
plans of S1 (Vth on ``nmos_basic``) and S10 (memory window on ``fefet_basic``), the generated index rows, debug ids
that are runbooks, a simulator validation record per card plus the hardware record path and stage, no simulator
scenario named in the expected-result section, and no reserved-slot folder or row (WP11.2 deleted them).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.devtools.skills.cards import lowest_status
from b1500_test_agent.devtools.skills.citations import CANONICAL
from b1500_test_agent.devtools.skills.common import CARD_SECTIONS, CARDLESS_RECIPES, STAGES, CardFrontmatter
from b1500_test_agent.devtools.skills.markdown import MarkdownDoc, parse_markdown

ROOT = Path(__file__).resolve().parents[2]
SKILL_DIR = ROOT / ".agents" / "skills" / "b1500-test"
CARDS = sorted(p.relative_to(SKILL_DIR / "cards").with_suffix("").as_posix()
               for p in (SKILL_DIR / "cards").glob("*/*.md"))
"""Every card, ``<family>/<name>`` (the files; the lint's ``card_layout`` keeps them in family folders)."""
ROUTES = {"spgu/selector-check": ["selector_16440a:smu", "selector_16440a:pgu", "selector_16440a:pgu_open"],
          "spgu/spgu-pulse-train": ["selector_16440a:pgu"], "spgu/charge-pumping": ["selector_16440a:pgu"],
          "cmu/cmu-correction": ["scuu:cmu"], "cmu/moscap-cv": ["scuu:cmu"], "cmu/mosfet-split-cv": ["scuu:cmu"],
          "nvm/fefet-pulse-write-read": ["selector_16440a:pgu", "selector_16440a:smu", "rsu:wgfmu"],  # +WP10.6
          "cmu/moscap-cf-ct": ["scuu:cmu"],  # WP8.4
          "nvm/fecap-pund": ["rsu:wgfmu"],  # WP10.6
          "wgfmu/wgfmu-pulsed-iv": ["rsu:wgfmu"], "wgfmu/wgfmu-custom-waveform": ["rsu:wgfmu"],
          "nvm/fefet-switching-kinetics": ["selector_16440a:pgu", "selector_16440a:smu"],  # WP9.5
          "nvm/fefet-endurance-retention": ["selector_16440a:pgu", "selector_16440a:smu"],
          "cmu/moscap-dit": ["scuu:smu", "scuu:cmu"],  # WP8.5
          "wgfmu/wgfmu-rtn-noise": ["rsu:wgfmu"],  # WP10.5
          "reliability/bti-stress-measure": ["rsu:wgfmu"]}  # WP10.7: the fast BTI's RSU path
"""Cards whose recipes set switch routes (WP9.2, WP9.3; WP8.3: the MFCMU recipes through an SCUU when the pin map says
so; WP9.4: program/read through the selector; WP10.4: the RSU path of the WGFMU; WP8.5: QSCV through the SCUU's SMU
path); every other card's recipes route nothing ("Routes: none")."""
RUNBOOKS = {p.stem for p in (ROOT / ".agents" / "skills" / "b1500-debug" / "runbooks").glob("*.md")}
RUN_ID = re.compile(r"\bS\d{8}T\d{6}Z-[0-9a-f]{4}\b")
SCENARIOS = sorted(p.stem for p in (ROOT / "config" / "sim" / "scenarios").glob("*.yaml"))


@pytest.fixture(scope="module")
def registry() -> RecipeRegistry:
    return RecipeRegistry.load(ROOT / "recipes", repo_root=ROOT)


def _card(card: str) -> MarkdownDoc:
    return parse_markdown(SKILL_DIR / "cards" / f"{card}.md", f"cards/{card}.md")


def _front(card: str) -> CardFrontmatter:
    return CardFrontmatter.model_validate(_card(card).front)


def _section(doc: MarkdownDoc, number: int) -> str:
    span = doc.section(f"{number}. {CARD_SECTIONS[number - 1]}")
    assert span is not None
    return "\n".join(doc.lines[span[0]:span[1] - 1])


def _example(doc: MarkdownDoc) -> dict:
    block = re.search(r"```yaml\n(.*?)```", _section(doc, 4), flags=re.DOTALL)
    assert block is not None
    return yaml.safe_load(block.group(1))


def test_cards_live_in_family_folders_beside_only_the_index_and_the_template() -> None:
    assert CARDS and all(card.split("/")[0] == _front(card).family for card in CARDS)
    assert not (SKILL_DIR / "cards" / "reserved").exists()
    assert sorted(p.name for p in (SKILL_DIR / "cards").glob("*.md")) == ["README.md", "_TEMPLATE.md"]
    assert set(ROUTES) <= set(CARDS)  # every routed card exists


@pytest.mark.parametrize("card", CARDS)
def test_card_and_recipe_point_at_each_other(card: str, registry: RecipeRegistry) -> None:
    front = _front(card)
    for recipe in front.recipes:
        assert registry.get(recipe).card == f".agents/skills/b1500-test/cards/{card}.md"
        assert registry.get(recipe).family == front.family == card.split("/")[0]
    carded = {r for r in registry.ids() if registry.get(r).card == f".agents/skills/b1500-test/cards/{card}.md"}
    assert carded == set(front.recipes)  # the recipes pointing at the card are exactly the ones it lists
    assert set(front.debug) <= RUNBOOKS


@pytest.mark.parametrize("card", CARDS)
def test_card_frontmatter_v2(card: str) -> None:
    front = _front(card)
    assert front.bringup_stage in STAGES and set(front.recipe_stages.values()) <= set(STAGES)
    assert front.manual and all(CANONICAL.fullmatch(entry) for entry in front.manual)
    assert front.routes == ROUTES.get(card, [])  # the SPGU cards (WP9.2, WP9.3) and the SCUU path (WP8.3) route
    assert front.intent


@pytest.mark.parametrize("card", CARDS)
def test_card_has_sim_and_hw_validation_records_and_no_scenario_in_expected_shape(card: str) -> None:
    doc, front = _card(card), _front(card)
    record = _section(doc, 10)
    sim_rows = [line for line in record.splitlines() if line.startswith("| sim |")]
    assert sim_rows and all(RUN_ID.search(line) for line in sim_rows)
    assert _example(doc)["sim_scenario"] in sim_rows[0]
    assert f"| hw | pending (bring-up stage {front.bringup_stage}) |" in record
    for recipe in front.recipes:
        assert f"`validation/hw/{recipe}.yaml`" in record
    assert ("Routes per phase:" if front.routes else "Routes: none") in _section(doc, 2)
    expected = _section(doc, 8)
    assert [s for s in SCENARIOS if s in expected] == []  # typical ranges, never simulator truth


def test_m3_scenarios_find_their_example_plans(registry: RecipeRegistry) -> None:
    s1 = _example(_card("smu/mosfet-idvg"))
    assert (s1["pin_map"], s1["dut_profile"], s1["sim_scenario"]) == ("mosfet-4t", "nmos-generic", "nmos_basic")
    assert registry.get("mosfet.idvg").analysis_defaults[0].method == "vth_linear_extrapolation"
    s10 = _example(_card("nvm/fefet-dual-sweep-mw"))
    assert s10["sim_scenario"] == "fefet_basic"
    assert registry.get("fefet.dual_sweep_mw").analysis_defaults[0].method == "memory_window"
    assert "vth_fwd" in _section(_card("nvm/fefet-dual-sweep-mw"), 7)
    contact = _example(_card("smu/contact-resistor-check"))  # S7: contact check on any landing
    assert (contact["pin_map"], contact["dut_profile"]) == ("resistor-2t", "resistor-generic")


def test_generated_index_has_a_row_per_card_and_recipe(registry: RecipeRegistry) -> None:
    text = (SKILL_DIR / "cards" / "README.md").read_text(encoding="utf-8")
    for card in CARDS:
        front = _front(card)
        row = next(line for line in text.splitlines() if f"]({card}.md)" in line)
        family = card.split("/")[0]
        assert row.startswith(f"| {family} |") and all(f"`{r}`" in row for r in front.recipes)
        others = "; ".join(f"`{r}`: {s}" for r, s in front.recipe_stages.items())
        stage = front.bringup_stage + (f" ({others})" if others else "")
        assert row.endswith(f"| {stage} |")
        # the status cell lists the recipes' own statuses (an analysis-only card: its own); the card's status is the
        # lowest of them (lint card_status)
        statuses = row.split(" | ")[4].split(", ")
        assert set(statuses) == ({registry.get(r).status for r in front.recipes} or {front.status})
        assert front.status == lowest_status(statuses)
    for recipe in CARDLESS_RECIPES:
        assert f"| `{recipe}` |" in text and "no card by design" in text
    assert "reserved" not in text  # WP11.2: no reserved row or link is left
    assert {registry.get(r).status for r in registry.ids()} <= {"draft", "sim_validated", "hw_validated"}
