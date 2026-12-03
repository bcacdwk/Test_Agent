"""Repository files read and parsed once per test process: ``source(path)`` (the UTF-8 text, cached by path) and
``parsed(text)`` (the syntax tree, cached by text). The source-scanning lints (``tests/unit/test_lint_*.py``,
``test_import_layering.py``, ``test_dead_code.py``, ``test_test_imports.py``, ``test_sim_truth_coverage.py`` and the
string-literal scan of ``literals.py``) each walk the whole package or test tree; an xdist worker that runs several of
them, or one that scans a file twice, parses it once. The trees are shared: callers only read them. ``source`` is for
committed files no test writes; a temporary file is read with ``Path.read_text`` as usual."""

from __future__ import annotations

import ast
from functools import cache
from pathlib import Path


@cache
def source(path: Path) -> str:
    """The UTF-8 text of the committed file ``path``, read once per process."""
    return path.read_text(encoding="utf-8")


@cache
def parsed(text: str) -> ast.Module:
    """The syntax tree of ``text``, parsed once per process (shared: never mutate it)."""
    return ast.parse(text)
