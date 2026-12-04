"""YAML 1.2 core scalars for ``config.load_yaml`` (configuration, recipes, cards, stage front matter).

PyYAML's YAML 1.1 rules surprise in a configuration: ``010`` is octal 8, ``1:30`` is 90 and ``yes``/``on`` are
booleans. ``core_resolvers`` makes only ``true``/``false`` booleans, reads decimal integers with leading zeros as
decimal (``0o``/``0x`` allowed), and keeps PyYAML's float pattern without base 60, so committed floats and recipe
digests read as PyYAML reads them. ``yaml_problem`` words a refused file for a human.
"""

from __future__ import annotations

import re
from typing import Any, Final

import yaml

TAG: Final = "tag:yaml.org,2002:"
INT_TAG: Final = f"{TAG}int"

_REPLACED = frozenset({f"{TAG}bool", INT_TAG, f"{TAG}float"})
_CORE: Final[tuple[tuple[str, re.Pattern[str], str], ...]] = (
    (f"{TAG}bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), "tTfF"),
    (INT_TAG, re.compile(r"^(?:[-+]?[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+)$"), "-+0123456789"),
    (f"{TAG}float", re.compile(r"""^(?:[-+]?[0-9][0-9_]*\.[0-9_]*(?:[eE][-+][0-9]+)?
        |\.[0-9][0-9_]*(?:[eE][-+][0-9]+)?
        |[-+]?\.(?:inf|Inf|INF)
        |\.(?:nan|NaN|NAN))$""", re.VERBOSE), "-+0123456789."),
)
"""(tag, pattern, first characters) of the scalars ``core_resolvers`` adds, in matching order (an integer before a
float)."""

_UTF16_BOMS: Final[dict[bytes, str]] = {b"\xff\xfe": "UTF-16 LE", b"\xfe\xff": "UTF-16 BE"}


def core_resolvers(base: type[yaml.SafeLoader]) -> dict[Any, list[tuple[str, re.Pattern[str]]]]:
    """A copy of ``base``'s implicit-resolver table with the core patterns (register ``construct_int`` too)."""
    table = {first: [(tag, regexp) for tag, regexp in resolvers if tag not in _REPLACED]
             for first, resolvers in base.yaml_implicit_resolvers.items()}
    for tag, regexp, first in _CORE:
        for char in first:
            table.setdefault(char, []).append((tag, regexp))
    return table


def construct_int(loader: yaml.SafeLoader, node: yaml.ScalarNode) -> int:
    """A YAML 1.2 core integer: decimal (``010`` is 10), ``0o`` octal, ``0x`` hexadecimal."""
    text = str(loader.construct_scalar(node))
    sign = -1 if text.startswith("-") else 1
    digits = text.lstrip("+-")
    if digits[:2] in ("0o", "0x"):
        return sign * int(digits[2:], 8 if digits[1] == "o" else 16)
    return sign * int(digits, 10)


def yaml_problem(exc: UnicodeDecodeError | yaml.YAMLError, raw: bytes) -> str:
    """Why the YAML reader refused a file: not UTF-8 (UTF-16 named) or a syntax error with its line and column."""
    if isinstance(exc, UnicodeDecodeError):
        encoding = next((name for bom, name in _UTF16_BOMS.items() if raw.startswith(bom)), None)
        if encoding is not None:
            return f"Not UTF-8: the file is {encoding} (byte-order mark); save it as UTF-8."
        return f"Not UTF-8: byte 0x{raw[exc.start]:02x} at offset {exc.start} does not decode; save the file as UTF-8."
    mark = getattr(exc, "problem_mark", None)
    problem = getattr(exc, "problem", None) or str(exc)
    if mark is None:
        return f"YAML error: {problem}"
    kind = "error" if isinstance(exc, yaml.constructor.ConstructorError) else "syntax error"
    return f"YAML {kind} at line {mark.line + 1}, column {mark.column + 1}: {problem}"
