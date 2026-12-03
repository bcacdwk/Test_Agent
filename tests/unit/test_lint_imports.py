"""Confined imports over every ``*.py`` of ``src/``, ``scripts/`` and ``tests/``: ``pyvisa``, ``ctypes`` (with every
DLL loader name) and ``fastmcp`` appear only in their owner files. An import is a static import at any level or a
literal ``__import__``/``import_module``/``importorskip``; strings and docstrings are not code."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.support import sources

ROOT = Path(__file__).resolve().parents[2]
SRC = "src/b1500_test_agent/"
LOADERS = frozenset({"WinDLL", "windll", "CDLL", "cdll", "OleDLL", "oledll", "PyDLL", "pydll", "LoadLibrary",
                     "LoadLibraryA", "LoadLibraryW", "LoadLibraryEx", "LoadLibraryExA", "LoadLibraryExW"})
CONFINED: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "pyvisa": (frozenset({f"{SRC}transport/visa.py"}), frozenset()),
    "ctypes": (frozenset({f"{SRC}transport/wgfmu/dll.py"}), LOADERS),
    "fastmcp": (frozenset({f"{SRC}adapters/mcp_server.py", f"{SRC}devtools/", "tests/"}), frozenset()),
}
"""Module -> (the files, or folders ending in ``/``, that may use it; names that count as a use of it)."""
DYNAMIC_IMPORTERS = frozenset({"__import__", "import_module", "importorskip"})


def _module(name: str) -> str | None:
    return next((module for module in CONFINED if name == module or name.startswith(f"{module}.")), None)


def confined_uses(source: str) -> list[tuple[int, str]]:
    """``(line, module)`` of every import of a confined module and every use of one of its names."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(sources.parsed(source)):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names = [node.module or ""]
        elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
            func = node.func
            caller = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
            names = [node.args[0].value] if caller in DYNAMIC_IMPORTERS and isinstance(node.args[0].value, str) else []
        found += [(node.lineno, module) for name in names if (module := _module(name))]
        word = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""
        found += [(node.lineno, module) for module, (_, used) in CONFINED.items() if word in used]
    return found


def allowed(rel: str, module: str) -> bool:
    return any(rel == owner or (owner.endswith("/") and rel.startswith(owner)) for owner in CONFINED[module][0])


def test_confined_modules_appear_only_in_their_owner_files() -> None:
    offenders, scanned = [], 0
    for directory in ("src", "scripts", "tests"):
        for path in sorted((ROOT / directory).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            scanned += 1
            offenders += [f"{rel}:{line}: {module}" for line, module in confined_uses(sources.source(path))
                          if not allowed(rel, module)]
    assert scanned > 200 and offenders == []
    for module, (owners, _) in CONFINED.items():  # not vacuous: the first owner file uses its module
        assert module in {m for _, m in confined_uses(sources.source(ROOT / min(owners)))}, module


FLAGGED = {
    "pyvisa": ("import pyvisa", "import pyvisa.constants as c", "import os, pyvisa",
               "from pyvisa import ResourceManager", "from pyvisa.resources import MessageBasedResource",
               "def f():\n    import pyvisa\n",
               "import importlib\nvisa = importlib.import_module('pyvisa')", "visa = __import__('pyvisa')",
               "import pytest\nvisa = pytest.importorskip('pyvisa')"),
    "ctypes": ("import ctypes", "import ctypes.wintypes as w", "import os, ctypes", "from ctypes import c_int",
               "from ctypes import WinDLL", "def f():\n    import ctypes\n",
               "import importlib\nc = importlib.import_module('ctypes')", "c = __import__('ctypes')",
               "lib = windll.wgfmu", "lib = x.WinDLL('wgfmu.dll')", "lib = CDLL('wgfmu.dll')",
               "kernel.LoadLibraryExW(path, None, 0)"),
    "fastmcp": ("import fastmcp", "from fastmcp import FastMCP", "def f():\n    from fastmcp import Client\n"),
}


@pytest.mark.parametrize(("module", "source"), [(m, s) for m, cases in FLAGGED.items() for s in cases])
def test_detector_flags(module: str, source: str) -> None:
    assert module in {m for _, m in confined_uses(source)}


@pytest.mark.parametrize("source", [
    "import pyvisa_sim", "from pyvisa_sim import x", "text = 'import pyvisa'", "from .pyvisa import x",
    "import visa_tools", "x = 'pyvisa'", "import ctypeslib",
    "import numpy as np\nview = np.ctypeslib.as_array(pointer, shape=(3,))",
    "text = 'load wgfmu.dll with ctypes.WinDLL'", '"""Docstring: ctypes.WinDLL(path)."""',
    "monkeypatch.setattr(module.ctypes, 'WinDLL', recorder, raising=False)", "import fastmcp_tools",
])
def test_detector_ignores_strings_and_lookalikes(source: str) -> None:
    assert confined_uses(source) == []


@pytest.mark.parametrize(("rel", "module", "ok"), [
    (f"{SRC}transport/visa.py", "pyvisa", True), ("tests/visa_loop/test_transport.py", "pyvisa", False),
    (f"{SRC}transport/wgfmu/dll.py", "ctypes", True), ("tests/support/fake_wgfmu.py", "ctypes", False),
    (f"{SRC}adapters/mcp_server.py", "fastmcp", True), (f"{SRC}devtools/budget.py", "fastmcp", True),
    ("tests/support/mcp_client.py", "fastmcp", True), (f"{SRC}adapters/cli/core.py", "fastmcp", False),
    (f"{SRC}service/core.py", "fastmcp", False), (f"{SRC}deploy/doctor.py", "fastmcp", False),
])
def test_owner_files(rel: str, module: str, ok: bool) -> None:
    assert allowed(rel, module) is ok
