"""``*RST`` lint: nothing outside ``driver/flex/`` (the builder) and the simulator (the instrument side) references
``RST`` or calls ``.reset(...)``, so no tool sends ``*RST`` (it drops the MFCMU corrections, sets the SPGU to free run
and resets the switch paths, PG p179-180 (2-91), Tables 2-12 and 2-13)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.support import sources

ROOT = Path(__file__).resolve().parents[2]
PACKAGE_DIR = ROOT / "src" / "b1500_test_agent"

EXEMPT_PREFIXES = ("driver/flex/", "transport/sim/")
FLEX_PACKAGE = "b1500_test_agent.driver.flex"


def rst_findings(source: str) -> list[tuple[int, str]]:
    """``(line, what)`` of every ``RST`` reference and every ``.reset(...)`` call."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(sources.parsed(source)):
        name = node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else None
        if name == "RST":
            found.append((node.lineno, "RST reference"))
        elif isinstance(node, ast.ImportFrom) and any(
                alias.name == "RST" or (alias.name == "*" and (node.module or "").startswith(FLEX_PACKAGE))
                for alias in node.names):
            found.append((node.lineno, "RST import"))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "reset":
            found.append((node.lineno, "reset() call"))
    return found


def problems_of(source: str, rel: str) -> list[str]:
    """Lint problems of one package file at ``rel`` (POSIX, relative to the package directory)."""
    return [f"{rel}:{line}: {what} (no tool sends *RST)" for line, what in rst_findings(source)]


def _scanned_files() -> list[Path]:
    return [p for p in sorted(PACKAGE_DIR.rglob("*.py"))
            if not p.relative_to(PACKAGE_DIR).as_posix().startswith(EXEMPT_PREFIXES)]


def test_no_tool_sends_rst() -> None:
    files = _scanned_files()
    assert len(files) > 50
    problems = [p for path in files
                for p in problems_of(sources.source(path), path.relative_to(PACKAGE_DIR).as_posix())]
    assert problems == []


def test_the_builder_defines_rst_so_the_lint_is_not_vacuous() -> None:
    flex_core = (PACKAGE_DIR / "driver" / "flex" / "core.py").read_text(encoding="utf-8")
    assert any(what == "RST reference" for _, what in rst_findings(flex_core))


@pytest.mark.parametrize(
    ("rel", "source"),
    [
        ("session/transaction.py", "def cleanup(tx):\n    tx.driver.reset()\n"),
        ("service.py", "def f(d):\n    d.reset()\n"),
        ("catalog/kinds/smu_staircase.py", "from b1500_test_agent.driver import flex\nX = [flex.RST]\n"),
        ("catalog/kinds/system.py", "from b1500_test_agent.driver import flex\nQ = flex.RST\n"),
        ("catalog/kinds/system.py", "def acquire(tx):\n    tx.driver.reset()\n"),
        ("driver/ops/core.py", "def reset(self):\n    self._write(flex.RST)\n"),
        ("driver/ops/smu.py", "from b1500_test_agent.driver.flex import RST\n"),
        ("driver/ops/smu.py", "from b1500_test_agent.driver.flex.core import *\n"),
        ("session/session.py", "def f():\n    from b1500_test_agent.driver.flex import RST\n    return RST\n"),
    ],
)
def test_detector_flags_rst_outside_the_system_path(rel: str, source: str) -> None:
    assert problems_of(source, rel)


@pytest.mark.parametrize(
    ("rel", "source"),
    [
        ("session/transaction.py", "def cleanup(tx):\n    tx.driver.zero()\n    tx.driver.disconnect()\n"),
        ("service.py", "text = 'reset the plan'\nRESET = 1\n"),
        ("transport/factory.py", "def f(state):\n    state.reset_settings()\n"),
    ],
)
def test_detector_accepts_everything_else(rel: str, source: str) -> None:
    assert problems_of(source, rel) == []
