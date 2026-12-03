"""Imports between test files: none imports a test module (``test_*.py``), a file of ``tests/<a>/`` imports from
another folder only ``tests.support`` and ``tests.fixtures``, and ``tests/support/`` holds no test and no conftest."""

from __future__ import annotations

import ast
from pathlib import Path

from tests.support import sources

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests"
SHARED = ("support", "fixtures")


def _is_module(dotted: str) -> bool:
    path = ROOT.joinpath(*dotted.split("."))
    return path.with_suffix(".py").is_file() or (path / "__init__.py").is_file()


def imported_modules(tree: ast.Module, package: str) -> list[tuple[int, str]]:
    """``(line, module)`` of every ``tests.*`` module imported; ``package`` resolves relative imports, and
    ``from package import name`` names ``package.name`` when that is a module."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [(node.lineno, a.name) for a in node.names if a.name.split(".")[0] == "tests"]
        elif isinstance(node, ast.ImportFrom):
            parts = package.split(".")
            module = (".".join(parts[:len(parts) - node.level + 1] + ([node.module] if node.module else []))
                      if node.level else node.module or "")
            if module.split(".")[0] != "tests":
                continue
            names = [f"{module}.{a.name}" for a in node.names if a.name != "*"]
            modules = [name for name in names if _is_module(name)]
            found += [(node.lineno, m) for m in (modules if len(modules) == len(names) else [module, *modules])]
    return found


def test_no_file_imports_a_test_module_or_another_folder() -> None:
    problems = []
    for path in sorted(TESTS.rglob("*.py")):
        rel = path.relative_to(ROOT)
        if "__pycache__" in rel.parts:
            continue
        folder = rel.parts[1] if len(rel.parts) > 2 else ""
        for line, module in imported_modules(sources.parsed(sources.source(path)), ".".join(rel.parts[:-1])):
            pieces = module.split(".")
            if pieces[-1].startswith("test_"):
                problems.append(f"{rel.as_posix()}:{line}: imports the test module {module}; move it to tests/support/")
            if folder and (pieces[1] if len(pieces) > 1 else "") not in (folder, *SHARED):
                problems.append(f"{rel.as_posix()}:{line}: imports {module} from another folder; share it through "
                                "tests/support/")
    assert problems == [], "\n".join(problems)
    support = TESTS / "support"
    assert not list(support.glob("test_*.py")) and not (support / "conftest.py").exists()
