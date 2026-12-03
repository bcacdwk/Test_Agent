"""Test cards: family folders, the ten sections, the frontmatter links (recipes, family, analysis methods, bring-up
stage, knowledge, status), the runbooks section 9 names, the section-4 parameter table and the example plan
(validated on the simulator with ``B1500Service.validate_plan``), and the recipe side of the card graph (every
recipe has a card that lists it). A card's ``status`` is the lowest status of its recipes."""

from __future__ import annotations

import os
import posixpath
import shutil
import tempfile
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Final

import yaml
from pydantic import ValidationError

from b1500_test_agent.analysis.registry import ANALYSIS_METHODS
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.config import load_yaml
from b1500_test_agent.deploy.sync_harness import SOURCE_DIR
from b1500_test_agent.devtools.skills.budgets import CARD_MAX_LINES, check_budget
from b1500_test_agent.devtools.skills.common import (
    CARD_SECTIONS,
    CARDLESS_RECIPES,
    CARDS_DIR,
    DEBUG_SKILL,
    FAMILIES,
    KNOWLEDGE_DIR,
    README,
    RUNBOOKS_DIR,
    Card,
    CardFrontmatter,
    ExamplePlan,
    ExamplePlanCheck,
    Lint,
    ProblemCode,
    StageFrontmatter,
    model_front,
    validation_messages,
)
from b1500_test_agent.devtools.skills.links import exists_exact
from b1500_test_agent.devtools.skills.markdown import MarkdownDoc, norm_title
from b1500_test_agent.devtools.skills.params import NONE_MARKERS, check_param_row, param_rows, split_row
from b1500_test_agent.models.recipe import Recipe
from b1500_test_agent.models.results import PlanValidation
from b1500_test_agent.models.routing import STATE_INPUT, SWITCH_STATES
from b1500_test_agent.paths import ENV_CONFIG_DIR, ENV_DATA_DIR, Paths
from b1500_test_agent.rules.builtin.cmu import CORRECTION_RECIPES
from b1500_test_agent.service import B1500Service

EXAMPLE_PLAN_INFO = frozenset({"yaml", "yml"})
STATUS_ORDER: Final[tuple[str, ...]] = ("draft", "sim_validated", "hw_validated")
"""Recipe and card statuses from the lowest to the highest (``models.common.ValidationStatus``)."""


def check_sections(lint: Lint, doc: MarkdownDoc, sections: tuple[str, ...] = CARD_SECTIONS, what: str = "card",
                   code: ProblemCode = "card_sections") -> None:
    """The H2 headings of ``doc`` are exactly ``## 1. <sections[0]>`` ... in order (first deviation reported)."""
    found = [h for h in doc.headings if h.level == 2]
    expected = [f"{i}. {title}" for i, title in enumerate(sections, 1)]
    for index in range(max(len(found), len(expected))):
        have = found[index] if index < len(found) else None
        want = expected[index] if index < len(expected) else None
        if have is not None and want is not None and norm_title(have.text) == norm_title(want):
            continue
        if have is None:
            message = f"missing H2 section '## {want}' (a {what} has {len(sections)} numbered sections)"
        elif want is None:
            message = f"unexpected H2 section '## {have.text}' after section {len(sections)} (use H3 inside a section)"
        else:
            message = f"H2 section {index + 1} is '## {have.text}'; expected '## {want}'"
        lint.add(code, doc.path, message, have.line if have else None)
        return


def recipe_routes(recipe: Recipe, kind: object = None) -> set[str]:
    """Routes (``<switch kind>:<state>``) a recipe can set: every non-rest state whose input is the resource behind one
    of its roles, plus ``kind.switch_routes(recipe)`` when its kind sets routes by itself."""
    resources = {role.resource for role in recipe.roles.values()}
    routes = {f"{kind}:{state}" for kind, states in SWITCH_STATES.items() for state in sorted(states)
              if state != "open" and STATE_INPUT[state] in resources}
    own = getattr(kind, "switch_routes", None)
    if callable(own):
        routes |= set(own(recipe))
    return routes


def card_folder_problem(entry_dir: Path, path: Path) -> str | None:
    """Why ``path`` is not at ``cards/<family>/<id>.md`` (``None`` when it is)."""
    rel = path.relative_to(entry_dir / CARDS_DIR)
    if len(rel.parts) == 2 and rel.parts[0] in FAMILIES:
        return None
    if len(rel.parts) == 1:
        return f"card outside a family folder: move it to {CARDS_DIR}/<family>/{path.name} ({', '.join(FAMILIES)})"
    return f"card in {CARDS_DIR}/{'/'.join(rel.parts[:-1])}/, which is not a family folder ({', '.join(FAMILIES)})"


def card_runbooks(doc: MarkdownDoc) -> Iterator[tuple[int, str]]:
    """``(line, runbook id)`` of every id in the last column (``runbook``) of the section-9 table."""
    span = doc.section(f"9. {CARD_SECTIONS[8]}")
    for number in range(span[0] + 1, span[1]) if span else ():
        line = doc.lines[number - 1]
        if not line.lstrip().startswith("|") or set(line.replace("|", "").strip()) <= set("-: "):
            continue
        cell = split_row(line)[-1].replace("`", "")
        if cell.strip().lower() != "runbook":
            yield from ((number, name.strip()) for name in cell.split(",") if name.strip() not in NONE_MARKERS)


def parse_example_plan(lint: Lint, doc: MarkdownDoc, span: tuple[int, int]) -> tuple[ExamplePlan | None, int | None]:
    blocks = [f for f in doc.fences if f.info in EXAMPLE_PLAN_INFO and span[0] < f.line < span[1]]
    if len(blocks) != 1:
        lint.add("example_plan", doc.path, f"section 4 has {len(blocks)} fenced yaml blocks; exactly one (the example "
                 "plan: recipe_id, params, pin_map, dut_profile, sim_scenario) is allowed", span[0])
        return None, None
    block = blocks[0]
    try:
        data = load_yaml(block.body.encode("utf-8"))
    except yaml.YAMLError as exc:
        lint.add("example_plan", doc.path, "example plan is not valid YAML: " + " ".join(str(exc).split()), block.line)
        return None, block.line
    try:
        return ExamplePlan.model_validate(data), block.line
    except ValidationError as exc:
        for message in validation_messages(exc, prefix="example plan "):
            lint.add("example_plan", doc.path, message, block.line)
        return None, block.line


def check_card(lint: Lint, path: Path, registry: RecipeRegistry, entry_dir: Path, runbooks: set[str],
               stages: dict[str, StageFrontmatter]) -> Card | None:
    """All checks of one card; ``stages`` = the parsed stage files by stage id."""
    doc = lint.doc(path)
    if doc is None:
        return None
    folder_problem = card_folder_problem(entry_dir, path)
    if folder_problem:
        lint.add("card_layout", path, folder_problem, 1)
    check_budget(lint, doc, CARD_MAX_LINES, "card")
    check_sections(lint, doc)
    for line, runbook in card_runbooks(doc):
        if runbook not in runbooks:
            lint.add("card_debug", path, f"section 9 names runbook {runbook!r}, which is not "
                                         f"{SOURCE_DIR}/{DEBUG_SKILL}/{RUNBOOKS_DIR}/{runbook}.md", line)
    front: CardFrontmatter | None = model_front(lint, doc, CardFrontmatter, "test card")
    if front is None:
        return None
    if front.id != path.stem:
        lint.add("frontmatter", path, f"id {front.id!r} must equal the file name {path.stem!r}", 1)
    if folder_problem is None and front.family != path.parent.name:
        lint.add("card_layout", path, f"family {front.family} differs from the card's folder "
                                      f"{CARDS_DIR}/{path.parent.name}/ (family = folder)", 1)
    rel = lint.rel(path)
    recipes: list[Recipe] = []
    for recipe_id in front.recipes:
        if recipe_id not in registry.ids():
            lint.add("card_recipe", path, f"recipes lists {recipe_id}, which is not a registered recipe", 1)
            continue
        recipe = registry.get(recipe_id)
        recipes.append(recipe)
        if recipe.card is None or posixpath.normpath(recipe.card) != rel:
            lint.add("card_recipe", path, f"recipe {recipe_id} has card {recipe.card!r}, not {rel!r} (the recipe's "
                                          "card must point back)", 1)
        if recipe.family != front.family:
            lint.add("card_recipe", path, f"recipe {recipe_id} has family {recipe.family}, the card {front.family} "
                                          "(a card holds recipes of its own family)", 1)
    problem = card_status_problem(front.status, recipes)
    if problem:
        lint.add("card_status", path, problem, 1)
    check_analysis(lint, path, front, registry)
    check_stage(lint, path, front, recipes, stages)
    for ref in front.knowledge:
        file_part, _, anchor = ref.partition("#")
        target = Path(os.path.normpath(entry_dir / file_part))
        if not target.is_relative_to(entry_dir / KNOWLEDGE_DIR) or not exists_exact(entry_dir, target) \
                or not target.is_file():
            lint.add("card_knowledge", path, f"knowledge entry {ref}: {file_part} does not exist", 1)
            continue
        target_doc = lint.doc(target)
        if target_doc is not None and anchor not in target_doc.anchors:
            lint.add("card_knowledge", path, f"knowledge entry {ref}: {file_part} has no heading id {anchor!r}", 1)
    card = Card(doc=doc, front=front)
    span = doc.section(f"4. {CARD_SECTIONS[3]}")
    if span is None:
        return card  # the section problem is already reported
    check_param_table(lint, card, recipes, span)
    card.example, card.example_line = parse_example_plan(lint, doc, span)
    if card.example is not None and front.recipes and card.example.recipe_id not in front.recipes:
        lint.add("example_plan", path, f"example plan recipe_id {card.example.recipe_id} is not one of the card's "
                                       f"recipes {front.recipes}", card.example_line)
        card.example = None
    elif card.example is not None and not front.recipes:
        problem = analysis_example_problem(card.example.recipe_id, front, registry)
        if problem:
            lint.add("example_plan", path, problem, card.example_line)
            card.example = None
    return card


def check_param_table(lint: Lint, card: Card, recipes: list[Recipe], span: tuple[int, int]) -> None:
    """Section 4's parameter rows against the card's recipe parameters (an analysis-only card: the options of its
    methods)."""
    path, front = card.doc.path, card.front
    rows, row_problems = param_rows(card.doc, span[0] + 1, span[1])
    for line, message in row_problems:
        lint.add("param_table", path, message, line)
    if not rows and not row_problems:
        lint.add("param_table", path, "section 4 has no parameter table (param | default | recommended | recipe "
                                      "range | why | effect)", span[0])
    options = {o for name in front.analysis if name in ANALYSIS_METHODS for o in ANALYSIS_METHODS[name].options}
    for row in rows:
        if not front.recipes:
            if row.name not in options:
                lint.add("param_table", path, f"option {row.name!r} is not an option of the card's analysis methods "
                                              f"{front.analysis} ({', '.join(sorted(options))})", row.line)
            continue
        unknown = [r for r in row.recipes if r not in front.recipes]
        if unknown:
            lint.add("param_table", path, f"param {row.name!r} names {unknown}, which are not recipes of the card "
                                          f"{front.recipes}", row.line)
            continue
        scope = [r for r in recipes if not row.recipes or r.id in row.recipes]
        owners = [(r.id, r.params[row.name]) for r in scope if row.name in r.params]
        if not owners and scope:
            lint.add("param_table", path, f"param {row.name!r} is not a parameter of "
                                          f"{', '.join(r.id for r in scope)}", row.line)
        for recipe_id, spec in owners:
            for code, message in check_param_row(row, recipe_id, spec):
                lint.add(code, path, message, row.line)


def method_families(name: str, registry: RecipeRegistry) -> set[str]:
    """The families of the registered recipes the analysis method ``name`` applies to."""
    method = ANALYSIS_METHODS[name]
    return {registry.get(r).family for r in registry.ids() if method.applies_to(r, registry.get(r).kind)}


def check_analysis(lint: Lint, path: Path, front: CardFrontmatter, registry: RecipeRegistry) -> None:
    """``analysis`` names methods of ``ANALYSIS_METHODS`` that apply to a recipe of the card's family."""
    for name in front.analysis:
        if name not in ANALYSIS_METHODS:
            lint.add("analysis_method", path, f"analysis lists {name!r}, which is not in ANALYSIS_METHODS", 1)
        elif front.family not in (families := method_families(name, registry)):
            lint.add("analysis_method", path, f"analysis method {name} serves {sorted(families)}, not the card "
                                              f"family {front.family}", 1)


def analysis_example_problem(recipe_id: str, front: CardFrontmatter, registry: RecipeRegistry) -> str | None:
    """Why the example plan of an analysis-only card cannot feed its methods (``None`` when it can)."""
    if recipe_id not in registry.ids():
        return f"example plan recipe_id {recipe_id} is not a registered recipe"
    recipe = registry.get(recipe_id)
    misfits = [m for m in front.analysis if m in ANALYSIS_METHODS
               and not ANALYSIS_METHODS[m].applies_to(recipe_id, recipe.kind)]
    if misfits:
        return f"the card's analysis methods {misfits} do not apply to example plan recipe {recipe_id}"
    return None


def lowest_status(statuses: Iterable[str]) -> str:
    return min(statuses, key=STATUS_ORDER.index)


def card_status_problem(status: str, recipes: list[Recipe]) -> str | None:
    """A card's ``status`` is the lowest status of its recipes (``None``: no problem, or a card without recipes)."""
    if not recipes:
        return None
    lowest = lowest_status(r.status for r in recipes)
    if status == lowest:
        return None
    holding = ", ".join(r.id for r in recipes if r.status == lowest)
    return f"status {status} is not the lowest status of its recipes: {lowest} ({holding})"


def check_stage(lint: Lint, path: Path, front: CardFrontmatter, recipes: list[Recipe],
                stages: dict[str, StageFrontmatter]) -> None:
    """Each recipe's bring-up stage file, when it exists, runs that recipe."""
    for stage_id in front.stages:
        stage = stages.get(stage_id)
        missing = [r.id for r in recipes if front.stage_of(r.id) == stage_id and r.id not in stage.recipes] \
            if stage is not None else []
        if missing:
            lint.add("card_stage", path, f"bring-up stage {stage_id} does not run {missing}: add them to the stage "
                                         "file's recipes (or name the stage that does)", 1)


def validate_examples(lint: Lint, cards: list[Card], registry: RecipeRegistry) -> list[ExamplePlanCheck]:
    """Run ``validate_plan`` for every example plan, one temporary config and data folder per simulator scenario
    (``config/local/`` is never read)."""
    pending = [c for c in cards if c.example is not None]
    if not pending:
        return []
    if not lint.config_dir.is_dir():
        for card in pending:
            lint.add("example_plan", card.doc.path, f"cannot validate the example plan: config folder "
                                                    f"{lint.rel(lint.config_dir)} not found", card.example_line)
        return []
    checks: list[ExamplePlanCheck] = []
    scenarios = sorted({c.example.sim_scenario for c in pending if c.example is not None})
    with tempfile.TemporaryDirectory(prefix="b1500-lint-", ignore_cleanup_errors=True) as tmp:
        base = Path(tmp)
        repo = base / "repo"
        source = lint.config_dir
        shutil.copytree(source, repo / "config",
                        ignore=lambda folder, names: ["local"] if Path(folder) == source else [])
        for number, scenario in enumerate(scenarios):
            override, data = base / f"override-{number}", base / f"data-{number}"
            override.mkdir()
            (override / "settings.yaml").write_text(
                yaml.safe_dump({"backend": "sim", "sim": {"scenario": scenario}}, sort_keys=False), encoding="utf-8")
            env = {ENV_CONFIG_DIR: str(override), ENV_DATA_DIR: str(data)}
            service = B1500Service(paths=Paths.from_env(env, repo_root=repo), environ=env, registry=registry)
            try:
                for card in pending:
                    plan = card.example
                    if plan is None or plan.sim_scenario != scenario:
                        continue
                    result = service.validate_plan(recipe_id=plan.recipe_id, params=dict(plan.params),
                                                   pin_map=plan.pin_map, dut_profile=plan.dut_profile,
                                                   label=plan.label)
                    checks.append(ExamplePlanCheck(card=card.front.id, recipe_id=plan.recipe_id,
                                                   sim_scenario=scenario, status=result.status, tier=result.tier,
                                                   plan_id=result.plan_id))
                    judge_example(lint, card, result)
            finally:
                service.close()
    return checks


def blocked_by_corrections_only(result: PlanValidation) -> bool:
    """True when every block finding of ``result`` is R-CORR-01 (missing MFCMU correction records)."""
    blocks = [f for f in result.findings if f.severity == "block"]
    return result.tier == "blocked" and bool(blocks) and all(f.rule_id == "R-CORR-01" for f in blocks)


def run_corrections(service: B1500Service, pin_map: str) -> bool:
    """Run the policy-required correction recipes with ``pin_map``, each confirmed with its own summary; True when
    all completed."""
    for kind in service.config.get().policy.corrections.require:
        plan = service.validate_plan(recipe_id=CORRECTION_RECIPES[kind], pin_map=pin_map)
        if plan.tier != "needs_confirmation" or plan.plan_id is None or plan.summary is None:
            return False
        if not service.run_confirmed_plan(plan.plan_id, summary=plan.summary).ok:
            return False
    return True


def judge_example(lint: Lint, card: Card, result: PlanValidation) -> None:
    """An example plan validates with a tier other than ``blocked`` that fits ``confirmation``; an MFCMU example
    blocked only for its missing corrections (R-CORR-01, a fresh data folder) passes."""
    path, line = card.doc.path, card.example_line
    if result.tier is None:
        lint.add("example_plan", path, f"example plan does not validate on the simulator: {result.status} "
                                       f"({result.error_code}): {result.message}", line)
    elif blocked_by_corrections_only(result):
        return
    elif result.tier == "blocked":
        blocks = "; ".join(f"{f.rule_id} {f.message}" for f in result.findings if f.severity == "block")
        lint.add("example_plan", path, f"example plan is blocked on the simulator ({result.status}): "
                                       f"{blocks or result.message}", line)
    elif card.front.confirmation == "never" and result.tier != "ok":
        lint.add("card_confirmation", path, f"confirmation is never, but the example plan needs confirmation "
                                            f"({', '.join(result.confirm_reasons)})", line)
    elif card.front.confirmation == "always" and result.tier != "needs_confirmation":
        lint.add("card_confirmation", path, "confirmation is always, but the example plan has tier ok", line)


def find_card_paths(entry_dir: Path) -> list[Path]:
    """Every card file under ``cards/`` (any depth, so misplaced cards are found): Markdown files except ``_*.md``
    and the generated ``README.md``."""
    folder = entry_dir / CARDS_DIR
    if not folder.is_dir():
        return []
    return [p for p in sorted(folder.rglob("*.md"))
            if not p.name.startswith("_") and p.name != README and not p.is_symlink()]


def check_recipes(lint: Lint, registry: RecipeRegistry, entry_dir: Path) -> None:
    """Recipe side of the graph: every recipe has a card (``CARDLESS_RECIPES`` by design) in a family folder that
    lists it (a missing card file is ``dev recipe-check``'s)."""
    cards_dir = entry_dir / CARDS_DIR
    for recipe_id in registry.ids():
        entry = registry.entry(recipe_id)
        recipe = entry.recipe
        if recipe.card is None:
            if recipe_id not in CARDLESS_RECIPES:
                lint.add("recipe_card", entry.source, f"recipe {recipe_id} has no card: write "
                                                      f"{lint.rel(cards_dir)}/{recipe.family}/<card>.md and set the "
                                                      "recipe's card")
            continue
        card_path = Path(os.path.normpath(lint.root / recipe.card))
        rel = card_path.relative_to(cards_dir).parts if card_path.is_relative_to(cards_dir) else ()
        if len(rel) != 2 or rel[0] not in FAMILIES or card_path.name.startswith("_") or card_path.suffix != ".md":
            lint.add("recipe_card", entry.source, f"card {recipe.card!r} is not a test card in a family folder "
                                                  f"{lint.rel(cards_dir)}/<family>/")
            continue
        doc = lint.doc(card_path) if exists_exact(lint.root, card_path) and card_path.is_file() else None
        listed = doc.front.get("recipes") if doc is not None and isinstance(doc.front, dict) else None
        if doc is not None and (not isinstance(listed, list) or recipe_id not in listed):
            lint.add("recipe_card", entry.source, f"card {recipe.card} does not list {recipe_id} in its recipes")
