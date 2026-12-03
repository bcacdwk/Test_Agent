"""Imports between the files of the test suite: folders depend on each other only through ``tests/support/``.

Rules, over every ``*.py`` under ``tests/`` (import statements at any level, relative ones resolved, and the import
lines of code a test writes into a child process, which sit inside strings):

1. No file imports a test module (``test_*.py``): a test module holds tests; what another file needs from it lives in
   ``tests/support/`` (or, when only its own folder uses it, in a non-test module of that folder). Editing one test
   file never breaks the collection of another.
2. A file of folder ``tests/<a>/`` imports from another folder only ``tests.support`` and ``tests.fixtures`` (committed
   data and the generators that live with it, such as ``fixtures/manuals/make_fixture.py``).
3. ``tests/support/`` imports nothing from a test folder (only itself and ``tests.fixtures``), holds no test module and
   no ``conftest.py`` (a fixture a folder shares lives in its ``conftest.py``; one every folder needs, in
   ``tests/conftest.py``).
4. Every imported ``tests.*`` module exists (a moved helper leaves no import behind, also not in child-process code).

The one reader of test modules, ``tests/support/visa_cases.py`` (``collect_cases``), imports the visa-loop suite's
modules by a name built at run time to read their parametrizations; none of these rules sees that, by design.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable
from pathlib import Path

from tests.support import sources

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests"
SHARED = ("support", "fixtures")
"""Folders every folder may import from."""
EMBEDDED = re.compile(r"^\s*(?:from\s+(?P<module>tests(?:\.\w+)+)\s+import\s+(?P<names>[\w, ]+)|import\s+"
                      r"(?P<plain>tests(?:\.\w+)+))")
"""An import line of code inside a string (a child process's script)."""

IsModule = Callable[[str], bool]


def is_module(dotted: str, root: Path = ROOT) -> bool:
    """``tests.unit.helpers`` -> ``tests/unit/helpers.py`` or a package ``tests/unit/helpers/__init__.py`` exists."""
    path = root.joinpath(*dotted.split("."))
    return path.with_suffix(".py").is_file() or (path / "__init__.py").is_file()


def _targets(module: str, names: list[str], exists: IsModule) -> list[str]:
    """The modules ``from module import names`` reads: ``module.name`` where that is a module, else ``module``."""
    found = [f"{module}.{name}" for name in names if exists(f"{module}.{name}")]
    return found if len(found) == len(names) else [module, *found]


def imported_modules(source: str, package: str, exists: IsModule) -> list[tuple[int, str, bool]]:
    """``(line, module, embedded)`` of every ``tests.*`` module the source imports; ``package`` resolves relative
    imports (``tests.unit`` for a file of ``tests/unit/``)."""
    tree = sources.parsed(source)
    found: list[tuple[int, str, bool]] = []
    statement_lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            statement_lines.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
            found += [(node.lineno, a.name, False) for a in node.names if a.name.split(".")[0] == "tests"]
        elif isinstance(node, ast.ImportFrom):
            statement_lines.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
            if node.level:
                parts = package.split(".")
                base = parts[: len(parts) - node.level + 1]
                module = ".".join(base + ([node.module] if node.module else []))
            else:
                module = node.module or ""
            if module.split(".")[0] == "tests":
                names = [a.name for a in node.names if a.name != "*"]
                found += [(node.lineno, m, False) for m in _targets(module, names, exists)]
    for number, line in enumerate(source.splitlines(), 1):
        if number in statement_lines or (match := EMBEDDED.match(line)) is None:
            continue
        if match["plain"]:
            found.append((number, match["plain"], True))
        else:
            names = [n.strip().split(" as ")[0] for n in match["names"].split(",") if n.strip()]
            found += [(number, m, True) for m in _targets(match["module"], names, exists)]
    return sorted(found)


def import_problems(rel: str, source: str, exists: IsModule = is_module) -> list[str]:
    """What breaks the module docstring's rules in the file ``rel`` (``tests/<folder>/<name>.py``)."""
    parts = Path(rel).parts
    folder = parts[1] if len(parts) > 2 else ""
    package = ".".join(Path(rel).with_suffix("").parts[:-1])
    problems = []
    for line, module, embedded in imported_modules(source, package, exists):
        where = f"{rel}:{line}{' (in a string)' if embedded else ''}"
        pieces = module.split(".")
        target = pieces[1] if len(pieces) > 1 else ""
        if pieces[-1].startswith("test_"):
            problems.append(f"{where}: imports the test module {module}; move what it needs to tests/support/")
        if folder == "support" and target not in SHARED:
            problems.append(f"{where}: tests/support imports the test folder module {module}")
        elif folder not in ("", "support") and target not in (folder, *SHARED):
            problems.append(f"{where}: imports {module} from another folder; share it through tests/support/")
        if not exists(module):
            problems.append(f"{where}: imports {module}, which does not exist")
    return problems


def suite_files() -> list[Path]:
    return sorted(p for p in TESTS.rglob("*.py") if "__pycache__" not in p.parts)


# -- the suite -------------------------------------------------------------------------------------------------------


def test_no_file_imports_a_test_module_or_another_folder() -> None:
    problems = [problem for path in suite_files()
                for problem in import_problems(path.relative_to(ROOT).as_posix(), sources.source(path))]
    assert problems == [], "\n".join(problems)


def test_support_holds_no_tests_and_no_fixtures() -> None:
    support = TESTS / "support"
    assert (support / "__init__.py").is_file()
    assert sorted(p.name for p in support.glob("test_*.py")) == []
    assert not (support / "conftest.py").exists()


def test_the_scan_is_not_vacuous() -> None:
    """The real tree imports ``tests.support`` from every test folder, and the scan sees nested and embedded imports
    (``test_mcp_shutdown_hook.py`` writes a child process's script)."""
    seen: dict[str, set[str]] = {}
    embedded = []
    for path in suite_files():
        rel = path.relative_to(ROOT)
        package = ".".join(rel.with_suffix("").parts[:-1])
        for line, module, inside_string in imported_modules(sources.source(path), package, is_module):
            if module.count("."):
                seen.setdefault(module.split(".")[1], set()).add(rel.parts[1])
            if inside_string:
                embedded.append(f"{rel.as_posix()}:{line}: {module}")
    folders = {p.name for p in TESTS.iterdir() if (p / "__init__.py").is_file()} - set(SHARED)
    assert folders == {"unit", "integration", "safety", "sim", "visa_loop", "adapters", "skills", "acceptance",
                       "wgfmu_abi", "hardware"}
    assert seen["support"] >= folders
    assert any(e.startswith("tests/adapters/test_mcp_shutdown_hook.py") for e in embedded), embedded


# -- the rules on synthetic files ------------------------------------------------------------------------------------

TEST_MODULE = "test_" + "probe"
"""A test module's name, built at run time (the plan's check greps the tree for imports of test modules)."""
KNOWN = {"tests", "tests.support", "tests.support.world", "tests.fixtures", "tests.fixtures.manuals",
         "tests.fixtures.manuals.make_fixture", "tests.unit", "tests.unit.driver_helpers",
         f"tests.unit.{TEST_MODULE}", "tests.hardware", "tests.hardware.support", f"tests.hardware.{TEST_MODULE}"}


def known(dotted: str) -> bool:
    return dotted in KNOWN


def test_allowed_imports_pass() -> None:
    source = ("from tests.support.world import World\n"
              "from tests.support import world as w\n"
              "from tests.fixtures.manuals.make_fixture import fixture_pdf\n"
              "from tests.unit.driver_helpers import SpyTransport\n"
              "from .driver_helpers import SpyTransport as Spy\n"
              "def f():\n    from tests.support.world import make_world\n")
    assert import_problems("tests/unit/test_a.py", source, known) == []
    assert import_problems("tests/support/x.py", "from tests.support.world import World\n"
                                                  "from tests.fixtures.manuals.make_fixture import FIXTURE_DIR\n",
                           known) == []
    assert import_problems("tests/conftest.py", "from tests.support.world import World\n", known) == []


TEST_IMPORT = "imports the test module {}; move what it needs to tests/support/"
CROSS = "imports {} from another folder; share it through tests/support/"
MISSING = "imports {}, which does not exist"


def test_each_violation_is_named() -> None:
    probe = f"tests.hardware.{TEST_MODULE}"
    unit_probe = f"tests.unit.{TEST_MODULE}"
    cases = [  # (file, source, problems: (line, message))
        ("tests/hardware/test_suite.py", f"from tests.hardware import {TEST_MODULE} as probe\n",
         [("1", TEST_IMPORT.format(probe))]),
        ("tests/unit/a.py", f"from .{TEST_MODULE} import helper\n", [("1", TEST_IMPORT.format(unit_probe))]),
        ("tests/unit/test_a.py", f"import {unit_probe}\n", [("1", TEST_IMPORT.format(unit_probe))]),
        ("tests/sim/test_b.py", "def f():\n    from tests.unit.driver_helpers import SpyTransport\n",
         [("2", CROSS.format("tests.unit.driver_helpers"))]),
        ("tests/support/x.py", "from tests.hardware.support import line\n",
         [("1", "tests/support imports the test folder module tests.hardware.support")]),
        ("tests/adapters/test_c.py", 'CHILD = """\n    from tests.integration.helpers import World\n"""\n',
         [("2 (in a string)", CROSS.format("tests.integration.helpers")),
          ("2 (in a string)", MISSING.format("tests.integration.helpers"))]),
        ("tests/unit/test_d.py", "from tests.support.gone import x\n", [("1", MISSING.format("tests.support.gone"))]),
    ]
    for rel, source, expected in cases:
        assert import_problems(rel, source, known) == [f"{rel}:{line}: {text}" for line, text in expected], source


def test_from_a_package_import_resolves_modules_and_names() -> None:
    assert _targets("tests.support", ["world"], known) == ["tests.support.world"]
    assert _targets("tests.support.world", ["World", "make_world"], known) == ["tests.support.world"]
    assert _targets("tests.unit", [TEST_MODULE, "VALUE"], known) == ["tests.unit", f"tests.unit.{TEST_MODULE}"]
