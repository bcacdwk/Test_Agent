"""No dead definitions: every function, class, method and module-level constant defined in ``src/`` is named
somewhere else, in ``src/`` (beyond its own definition), the tests, ``scripts/`` or the committed text (recipes,
configuration, skills, docs, harness files, ``pyproject.toml``). A name referenced only by tests is allowed (simulator
truth accessors, audit sinks). Decorated registrations (rules, handlers, CLI commands, validators, tools) and the
protocol methods kinds and transports implement are called by name through their registries and are not counted.

A token match, not a call graph: a definition whose name occurs nowhere else at all is dead for certain; a name that
occurs elsewhere may still be unused (this check finds the certain cases only)."""

from __future__ import annotations

import ast
import re
from collections import Counter
from pathlib import Path

from tests.support import sources

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC = REPO_ROOT / "src" / "b1500_test_agent"
IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
TEXT_DIRS = ("recipes", "config", ".agents", "docs", ".codex", ".claude")
TEXT_SUFFIXES = {".yaml", ".yml", ".toml", ".json", ".md", ".rules"}
LOCAL_ONLY = (REPO_ROOT / "config" / "local",)
"""Gitignored folders whose text is not committed, so it counts as no reference."""
REGISTERING_DECORATORS = frozenset({
    "handles", "learns", "field_validator", "model_validator", "computed_field", "property", "app", "command",
    "callback", "tool", "register", "method", "rule", "staticmethod", "classmethod", "cached_property", "verifier",
    "verify_kind", "check", "lint", "grader", "overload", "abstractmethod", "contextmanager", "field_serializer",
    "model_serializer", "pytest",
})
PROTOCOL_METHODS = frozenset({
    "model_post_init", "compile", "execute", "estimate", "run", "close", "open", "read", "write", "query", "check",
    "lock", "unlock", "emit", "envelope", "plan", "handle", "reset",
})
"""Public methods a protocol or a base class calls on its implementations."""


def tokens(paths: list[Path]) -> Counter[str]:
    found: Counter[str] = Counter()
    for path in paths:
        try:
            found.update(IDENT.findall(path.read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError):
            continue
    return found


def definitions(path: Path) -> list[tuple[str, int, str]]:
    """``(name, line, kind)`` of the definitions of one module that the check counts."""
    found: list[tuple[str, int, str]] = []

    def visit(body: list[ast.stmt], in_class: bool) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names = {ast.unparse(d).split("(")[0].split(".")[-1] for d in node.decorator_list}
                registered = bool(names & REGISTERING_DECORATORS) or any(
                    ast.unparse(d).startswith(("app.", "dev_app.", "mcp.")) for d in node.decorator_list)
                kind = "class" if isinstance(node, ast.ClassDef) else "method" if in_class else "function"
                if not registered and not (kind == "method" and node.name in PROTOCOL_METHODS):
                    found.append((node.name, node.lineno, kind))
                if isinstance(node, ast.ClassDef):
                    visit(node.body, True)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)) and not in_class:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                found.extend((t.id, node.lineno, "constant") for t in targets
                             if isinstance(t, ast.Name) and t.id.isupper())

    visit(sources.parsed(path.read_text(encoding="utf-8")).body, False)
    return [(n, line, kind) for n, line, kind in found if not (n.startswith("__") and n.endswith("__"))]


def test_every_definition_in_src_is_named_somewhere_else() -> None:
    src_files = sorted(SRC.rglob("*.py"))
    in_src = tokens(src_files)
    elsewhere = tokens(sorted((REPO_ROOT / "tests").rglob("*.py")) + sorted((REPO_ROOT / "scripts").rglob("*.py")))
    text = [p for base in TEXT_DIRS for p in (REPO_ROOT / base).rglob("*")
            if p.suffix in TEXT_SUFFIXES and p.is_file() and not any(p.is_relative_to(d) for d in LOCAL_ONLY)]
    elsewhere += tokens([*text, REPO_ROOT / "pyproject.toml"])
    dead = [f"{path.relative_to(SRC).as_posix()}:{line} {kind} {name}"
            for path in src_files for name, line, kind in definitions(path)
            if in_src[name] <= 1 and not elsewhere[name]]
    assert not dead, "defined but never named anywhere else (delete, or use them):\n" + "\n".join(dead)


def test_the_check_finds_a_planted_definition(tmp_path: Path) -> None:
    module = tmp_path / "planted.py"
    module.write_text("UNUSED_LIMIT = 3\n\n\ndef orphan_helper():\n    return UNUSED_LIMIT\n\n\n@property\n"
                      "def registered():\n    return 1\n", encoding="utf-8")
    names = {name for name, _line, _kind in definitions(module)}
    assert names == {"UNUSED_LIMIT", "orphan_helper"}
    counts = tokens([module])
    assert counts["orphan_helper"] == 1 and counts["UNUSED_LIMIT"] == 2  # defined once; the constant is also used
