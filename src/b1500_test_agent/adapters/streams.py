"""Console streams that never fail on a character they cannot encode. On Windows without UTF-8 mode a redirected
stdout/stderr uses the ANSI code page (cp1252, cp936) and raises ``UnicodeEncodeError`` at the first ``Ω`` or CJK
character; ``safe_streams()`` keeps the encoding and switches the error handler to ``backslashreplace``. UTF-8 streams
are left alone; the MCP server's JSON-RPC channel writes UTF-8 bytes itself.
"""

from __future__ import annotations

import codecs
import sys

STREAMS = ("stdout", "stderr")
ERRORS = "backslashreplace"


def is_utf(encoding: str | None) -> bool:
    """True for any UTF encoding name (``utf-8``, ``UTF8``, ``utf_8_sig``, ``utf-16`` ...)."""
    try:
        return codecs.lookup(encoding or "").name.startswith("utf")
    except LookupError:
        return False


def safe_streams() -> list[str]:
    """Give each non-UTF standard stream the ``backslashreplace`` handler; the names of those changed. Never raises."""
    changed: list[str] = []
    for name in STREAMS:
        stream = getattr(sys, name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None or is_utf(getattr(stream, "encoding", None)):
            continue
        if getattr(stream, "errors", None) == ERRORS:
            continue
        try:
            reconfigure(errors=ERRORS)
        except (ValueError, OSError, TypeError):
            continue
        changed.append(name)
    return changed
