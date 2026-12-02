"""YAML 1.2 core scalars for the package's YAML reader (``config.load_yaml``: configuration, recipes, cards, stage
front matter), and the wording of a file it refuses.

PyYAML resolves plain scalars by the YAML 1.1 rules, which surprise in a configuration: ``010`` is octal 8 (a
zero-padded channel lands elsewhere), ``1:30`` is the base-60 number 90 (a time ``h:mm`` becomes a number of hours),
and ``yes``/``no``/``on``/``off``/``y``/``n`` are booleans (``voltage_v: yes`` reads as 1.0). ``core_resolvers``
replaces the boolean, integer and float patterns of a loader class:

- **booleans** (YAML 1.2 core): ``true``/``false`` in the spellings ``true``, ``True``, ``TRUE``; every other word is
  text, so a numeric field holding one is refused;
- **integers** (YAML 1.2 core): decimal ``[-+]?[0-9]+`` (leading zeros allowed: ``010`` is ten), ``0o`` octal,
  ``0x`` hexadecimal (``construct_int``); ``0b``, ``_`` separators and base 60 are text;
- **floats**: PyYAML's YAML 1.1 pattern without its base-60 branch (``1.0e-3``, ``.5``, ``.inf``, ``.nan``), so the
  committed files read exactly as before (``1e-3`` and ``1.0e4`` stay text, which a numeric field still reads as a
  number; YAML 1.2's own float pattern would change the recipe digests of such values).

Timestamps, nulls, merge keys and every other PyYAML rule are unchanged.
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
    """A copy of ``base``'s implicit-resolver table with the boolean, integer and float patterns replaced by the ones
    of the module docstring; assign it to a loader subclass's ``yaml_implicit_resolvers`` and register
    ``construct_int`` for ``INT_TAG``. ``base`` itself is not changed."""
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
    """What is wrong with a file the YAML reader refused, for a human: an encoding problem (not UTF-8: a UTF-16 file,
    as Windows PowerShell 5 ``Out-File`` and ``>`` write, or the first byte that does not decode) is told apart from a
    YAML syntax error, which names its line and column (1-based)."""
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
