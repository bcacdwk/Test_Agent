"""Every validated recipe is run against the simulator's model truth by an integration test.

A recipe is ``sim_validated`` only when an integration test runs it on the simulator and compares its result with
what the simulator's model says: the device parameters, a known standard (a 100 kOhm resistor, a 100 pF capacitor)
or the state of the instrument model (a selector port, a self-test code). That test carries
``@pytest.mark.sim_truth("<recipe id>", ...)``. This test reads the test sources (AST; nothing is imported or run)
and fails for a validated recipe that no marker names ("no model-truth test runs <id>"), a marker that names an
unregistered recipe or a recipe its module never uses, a marker whose arguments are not string literals, and a
marker outside ``tests/integration/`` or off a test function. ``hw_validated`` recipes keep their marker: a
promotion adds hardware evidence, it does not retire the simulator check.
"""

from __future__ import annotations

import ast
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from b1500_test_agent.catalog.registry import RecipeRegistry
from tests.support import sources
from tests.support.repo import REPO_ROOT, VALIDATED

TESTS = REPO_ROOT / "tests"
INTEGRATION = TESTS / "integration"
MARKER = "sim_truth"


@dataclass(frozen=True)
class Marker:
    """One ``sim_truth`` marker: where it is, the test it marks, the recipe ids it names and the other string
    literals of its module (the recipe a marked test runs must appear there too)."""

    path: str
    line: int
    test: str
    recipe_ids: tuple[str, ...]
    module_strings: frozenset[str] = field(repr=False)


@dataclass
class Scan:
    markers: list[Marker] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    def named(self) -> set[str]:
        return {r for m in self.markers for r in m.recipe_ids}


def _is_sim_truth(node: ast.expr) -> bool:
    """``node`` is ``<...>.mark.sim_truth`` (``pytest.mark.sim_truth``)."""
    return isinstance(node, ast.Attribute) and node.attr == MARKER and isinstance(node.value, ast.Attribute) \
        and node.value.attr == "mark"


def _references(tree: ast.Module) -> list[ast.expr]:
    """Every ``sim_truth`` marker of a module: the call ``pytest.mark.sim_truth(...)`` or the bare attribute."""
    callees = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    return [n for n in ast.walk(tree)
            if (isinstance(n, ast.Call) and _is_sim_truth(n.func)) or (_is_sim_truth(n) and id(n) not in callees)]


def scan(root: Path, integration: Path) -> Scan:
    """Every ``sim_truth`` marker under ``root``; problems for markers outside ``integration``, not on a ``test_*``
    function, without recipe ids, with arguments that are not string literals, or naming a recipe twice."""
    result = Scan()
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root.parent).as_posix()
        tree = sources.parsed(path.read_text(encoding="utf-8"))
        owner: dict[int, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                kind = "test" if not isinstance(node, ast.ClassDef) and node.name.startswith("test_") else "other"
                owner.update({id(d): f"{kind}:{node.name}" for d in node.decorator_list})
        references = _references(tree)
        arguments = {id(a) for r in references if isinstance(r, ast.Call) for a in r.args}
        module_strings = frozenset(n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)
                                   and isinstance(n.value, str) and id(n) not in arguments)
        for node in references:
            where = f"{rel}:{node.lineno}"
            kind, _, name = owner.get(id(node), "value:").partition(":")
            if not path.is_relative_to(integration):
                result.problems.append(f"{where}: sim_truth outside tests/integration/ (model-truth tests are "
                                       "integration tests)")
                continue
            if kind != "test":
                result.problems.append(f"{where}: sim_truth must decorate a test_* function, not {name or 'a value'}")
                continue
            args = node.args if isinstance(node, ast.Call) else []
            if not args or (isinstance(node, ast.Call) and node.keywords):
                result.problems.append(f"{where}: sim_truth names no recipe (write the recipe ids as arguments)")
                continue
            if not all(isinstance(a, ast.Constant) and isinstance(a.value, str) for a in args):
                result.problems.append(f"{where}: sim_truth arguments must be string literals (recipe ids)")
                continue
            ids = tuple(str(a.value) for a in args if isinstance(a, ast.Constant))
            if len(set(ids)) != len(ids):
                result.problems.append(f"{where}: sim_truth names a recipe twice")
            result.markers.append(Marker(rel, node.lineno, name, ids, module_strings))
    return result


@pytest.fixture(scope="module")
def committed() -> Scan:
    return scan(TESTS, INTEGRATION)


@pytest.fixture(scope="module")
def registry() -> RecipeRegistry:
    return RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)


def test_every_validated_recipe_has_a_model_truth_test(committed: Scan, registry: RecipeRegistry) -> None:
    validated = [r for r in registry.ids() if registry.get(r).status in VALIDATED]
    missing = [r for r in validated if r not in committed.named()]
    assert missing == [], "\n".join(
        f"no model-truth test runs {r}: mark the integration test that compares its simulator run with the model "
        f'with @pytest.mark.{MARKER}("{r}")' for r in missing)


def test_the_markers_are_readable_and_name_recipes_their_modules_use(committed: Scan,
                                                                     registry: RecipeRegistry) -> None:
    assert committed.problems == []
    known = set(registry.ids())
    for marker in committed.markers:
        unknown = [r for r in marker.recipe_ids if r not in known]
        assert unknown == [], f"{marker.path}:{marker.line} {marker.test}: unregistered recipe(s) {unknown}"
        unused = [r for r in marker.recipe_ids if r not in marker.module_strings]
        assert unused == [], f"{marker.path}:{marker.line} {marker.test}: the module never names {unused}"


SYNTHETIC = '''
import pytest

RECIPE = "basic.other"


@pytest.mark.parametrize("recipe_id", ["basic.thing"])
@pytest.mark.sim_truth("basic.thing", "basic.other")
def test_good(recipe_id):
    run(RECIPE)


@pytest.mark.sim_truth(RECIPE)
def test_not_a_literal():
    pass


@pytest.mark.sim_truth
def test_no_recipe():
    pass


@pytest.mark.sim_truth("basic.thing", "basic.thing")
def test_twice():
    pass


@pytest.mark.sim_truth("basic.thing")
def helper():
    pass


pytestmark = pytest.mark.sim_truth("basic.thing")
'''


def test_the_scan_reads_markers_and_reports_each_problem(tmp_path: Path) -> None:
    """The scan is not vacuous: a good marker is read with its ids (stacked with ``parametrize``), each malformed
    one is a problem, and a marker outside the integration folder does not count."""
    integration = tmp_path / "tests" / "integration"
    integration.mkdir(parents=True)
    (integration / "test_x.py").write_text(SYNTHETIC, encoding="utf-8")
    (tmp_path / "tests" / "test_elsewhere.py").write_text(
        'import pytest\n\n\n@pytest.mark.sim_truth("basic.thing")\ndef test_outside():\n    pass\n', encoding="utf-8")
    found = scan(tmp_path / "tests", integration)
    good = [m for m in found.markers if m.test == "test_good"]
    assert [(m.test, m.recipe_ids) for m in good] == [("test_good", ("basic.thing", "basic.other"))]
    assert {"basic.thing", "basic.other"} <= good[0].module_strings  # the parametrize value, the module constant
    problems = "\n".join(found.problems)
    assert "tests/test_elsewhere.py:4: sim_truth outside tests/integration/" in problems
    assert "tests/integration/test_x.py:13: sim_truth arguments must be string literals" in problems
    assert "tests/integration/test_x.py:18: sim_truth names no recipe" in problems
    assert "tests/integration/test_x.py:23: sim_truth names a recipe twice" in problems
    assert "tests/integration/test_x.py:28: sim_truth must decorate a test_* function, not helper" in problems
    assert "tests/integration/test_x.py:33: sim_truth must decorate a test_* function, not a value" in problems
    assert len(found.problems) == 6 and found.named() == {"basic.thing", "basic.other"}


def test_the_pytest_configuration_fails_loudly() -> None:
    """``--strict-markers``: a mistyped ``sim_truth`` is an error, not a silent unknown marker; an empty parameter
    set fails at collection, so a status- or registry-derived parametrization that empties (after a promotion, a
    deleted recipe) fails instead of skipping its cases."""
    options = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["pytest"][
        "ini_options"]
    assert "--strict-markers" in options["addopts"] and options["empty_parameter_set_mark"] == "fail_at_collect"
    assert any(line.startswith(f"{MARKER}(") for line in options["markers"])
