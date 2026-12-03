"""String literals of Python source, docstrings left out (``string_literals``): what the FLEX-literal and WGFMU-symbol
lints scan (``tests/unit/test_lint_flex_literals.py``, ``tests/unit/test_lint_wgfmu_symbols.py``), on the shared
parse of ``sources.parsed``."""

from __future__ import annotations

import ast

from tests.support.sources import parsed


def _docstring_nodes(tree: ast.AST) -> set[int]:
    """Bare string statements: module/class/function docstrings and attribute docstrings."""
    return {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
    }


def string_literals(source: str) -> list[tuple[int, str]]:
    """``(line, text)`` of every non-docstring string or bytes literal; f-string placeholders become ``0``."""
    tree = parsed(source)
    skip = _docstring_nodes(tree)
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            parts = []
            for value in node.values:
                skip.add(id(value))
                parts.append(value.value if isinstance(value, ast.Constant) else "0")
            found.append((node.lineno, "".join(str(p) for p in parts)))
        elif isinstance(node, ast.Constant) and id(node) not in skip:
            if isinstance(node.value, str):
                found.append((node.lineno, node.value))
            elif isinstance(node.value, bytes):
                found.append((node.lineno, node.value.decode("latin-1")))
    return found
