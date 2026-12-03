"""Import order: every package imports alone in a fresh interpreter, and so does every module of ``catalog`` (its
package ``__init__`` files used to import the executor and every kind, an order the composite kinds relied on:
``catalog.blocks`` imported first failed once they stopped). A package or module that needs another one imported
first fails here, whatever order the rest of the suite happens to import them in.

One child interpreter per list: before each name it drops every ``b1500_test_agent`` module from ``sys.modules``, so
each name is imported first, as in a fresh interpreter (the third-party modules stay loaded: the property is the
package's own import order), and it reports every name that failed with its traceback."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parents[2] / "src" / "b1500_test_agent"
MARKER = "fresh-imports:"
CHILD = f"""
import importlib, json, sys, traceback
failures = {{}}
for name in json.loads(sys.argv[1]):
    for loaded in [m for m in sys.modules if m == "b1500_test_agent" or m.startswith("b1500_test_agent.")]:
        del sys.modules[loaded]
    try:
        importlib.import_module(name)
    except (Exception, SystemExit):
        failures[name] = traceback.format_exc()[-2000:]
print({MARKER!r} + json.dumps(failures))
"""
"""The child: imports each name of its argument (a JSON list) first and prints the failures as one JSON line."""


def module_name(path: Path) -> str:
    parts = ["b1500_test_agent", *path.relative_to(PACKAGE_DIR).with_suffix("").parts]
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


PACKAGES = sorted(module_name(p) for p in PACKAGE_DIR.rglob("__init__.py"))
CATALOG_MODULES = sorted(module_name(p) for p in (PACKAGE_DIR / "catalog").rglob("*.py")
                         if p.name != "__init__.py")


def each_imported_first(names: list[str]) -> dict[str, str]:
    """``name -> traceback`` of every name that fails when it is the first ``b1500_test_agent`` module imported."""
    result = subprocess.run([sys.executable, "-B", "-c", CHILD, json.dumps(names)], capture_output=True, text=True,
                            encoding="utf-8", check=False, timeout=300)
    lines = [line for line in result.stdout.splitlines() if line.startswith(MARKER)]
    assert result.returncode == 0 and lines, result.stderr[-2000:]
    return json.loads(lines[-1].removeprefix(MARKER))


def test_each_package_imports_alone_in_a_fresh_interpreter() -> None:
    failures = each_imported_first(PACKAGES)
    assert failures == {}, "\n".join(f"{name}:\n{trace}" for name, trace in failures.items())


def test_each_catalog_module_imports_first_in_a_fresh_interpreter() -> None:
    failures = each_imported_first(CATALOG_MODULES)
    assert failures == {}, "\n".join(f"{name}:\n{trace}" for name, trace in failures.items())


def test_the_package_lists_are_the_tree_and_a_broken_import_is_reported() -> None:
    assert "b1500_test_agent.catalog.kinds" in PACKAGES and len(PACKAGES) >= 20
    assert "b1500_test_agent.catalog.blocks" in CATALOG_MODULES
    assert "b1500_test_agent.catalog.kinds._smu_common" in CATALOG_MODULES
    failures = each_imported_first(["b1500_test_agent.paths", "b1500_test_agent.no_such_module"])
    assert list(failures) == ["b1500_test_agent.no_such_module"] and "ModuleNotFoundError" in \
        failures["b1500_test_agent.no_such_module"]
