"""Import order: every package imports alone in a fresh interpreter, and so does every module of ``catalog`` (its
package ``__init__`` files used to import the executor and every kind, an order the composite kinds relied on:
``catalog.blocks`` imported first failed once they stopped). A package or module that needs another one imported
first fails here, whatever order the rest of the suite happens to import them in."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

PACKAGE_DIR = Path(__file__).resolve().parents[2] / "src" / "b1500_test_agent"


def module_name(path: Path) -> str:
    parts = ["b1500_test_agent", *path.relative_to(PACKAGE_DIR).with_suffix("").parts]
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


PACKAGES = sorted(module_name(p) for p in PACKAGE_DIR.rglob("__init__.py"))
CATALOG_MODULES = sorted(module_name(p) for p in (PACKAGE_DIR / "catalog").rglob("*.py")
                         if p.name != "__init__.py")


def import_alone(name: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-B", "-c", f"import {name}"], capture_output=True, text=True,
                          encoding="utf-8", check=False, timeout=120)


@pytest.mark.parametrize("name", PACKAGES)
def test_each_package_imports_alone_in_a_fresh_interpreter(name: str) -> None:
    result = import_alone(name)
    assert result.returncode == 0, result.stderr[-2000:]


@pytest.mark.parametrize("name", CATALOG_MODULES)
def test_each_catalog_module_imports_first_in_a_fresh_interpreter(name: str) -> None:
    result = import_alone(name)
    assert result.returncode == 0, result.stderr[-2000:]


def test_the_package_lists_are_the_tree() -> None:
    assert "b1500_test_agent.catalog.kinds" in PACKAGES and len(PACKAGES) >= 20
    assert "b1500_test_agent.catalog.blocks" in CATALOG_MODULES
    assert "b1500_test_agent.catalog.kinds._smu_common" in CATALOG_MODULES
