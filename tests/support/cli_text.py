"""Plain text of CLI output: a Typer/Rich panel without ANSI colours, box borders or line wrapping (``plain``)."""

from __future__ import annotations

import re

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


def plain(text: str) -> str:
    """Words of a Typer/Rich usage-error panel: ANSI colours (Rich adds them when ``GITHUB_ACTIONS``, ``FORCE_COLOR``
    or ``PY_COLORS`` is set) and box borders removed, whitespace collapsed (the panel wraps at the terminal width)."""
    return " ".join(re.sub(r"[\u2500-\u257f]+", " ", ANSI.sub("", text)).split())
