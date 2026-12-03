"""``C_SIGNATURES`` (``transport/wgfmu/dll.py``) against the API extract and the manual corpus: every bound function is
documented with matching parameter base types, and its prototype is the one on the cited WG Ed. 5 pages and in Ed. 8."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from b1500_test_agent.manuals.catalog import ManualPaths
from b1500_test_agent.manuals.search import Corpus
from b1500_test_agent.transport.wgfmu import api, dll
from b1500_test_agent.transport.wgfmu.dll import C_SIGNATURES, argtypes_of
from tests.support.fake_wgfmu import ctype_name

pytestmark = pytest.mark.wgfmu

ROOT = Path(__file__).resolve().parents[2]
API_YAML = ROOT / "references" / "manuals" / "structured" / "b1530a-wgfmu-api-reference.yaml"
PROTOTYPE = re.compile(r"Syntax\s+int\s+(WGFMU_\w+)\s*\(([^)]*)\)\s*;")
ERROR_FUNCTIONS = {"WGFMU_getErrorSize", "WGFMU_getError"}
"""Read by the binding after a failing call (WG p97 (4-27)), not behind a protocol method."""


def _base(c_type: str) -> str:
    text = c_type.replace("const", "").replace("*", "").replace("[]", "").strip()
    return "char" if text == "string" else text


def _types(parameters: str) -> tuple[str, ...]:
    flat = " ".join(parameters.split())
    if flat in ("", "void"):
        return ()
    return tuple(re.sub(r"\s*\*", "*", re.fullmatch(r"(.+?)\s*\b\w+", p.strip()).group(1).strip())  # type: ignore[union-attr]
                 for p in flat.split(","))


def _prototypes(corpus: Any, doc: str, pages: list[int] | None = None) -> dict[str, tuple[str, ...]]:
    """C function -> parameter types of every prototype on ``pages`` of ``doc`` (all when ``None``), read across a
    page break."""
    texts = {page.p: page.text for page in corpus.doc_pages(doc)}
    found: dict[str, tuple[str, ...]] = {}
    for p in sorted(texts) if pages is None else [p for p in pages if p in texts]:
        for match in PROTOTYPE.finditer(texts[p] + "\n" + texts.get(p + 1, "")):
            found.setdefault(match.group(1), _types(match.group(2)))
    return found


@pytest.fixture(scope="module")
def corpus() -> Any:
    loaded = Corpus.load(ManualPaths.for_repo(ROOT))
    assert loaded is not None, "manual corpus missing (references/manuals/corpus/)"
    return loaded


def test_the_table_binds_exactly_the_protocol_functions() -> None:
    used = {name for names in api.C_FUNCTIONS.values() for name in names}
    assert set(C_SIGNATURES) == used | ERROR_FUNCTIONS
    assert set(api.C_FUNCTIONS) == set(api.API_METHODS)


def test_every_function_is_the_manuals_prototype(corpus: Any) -> None:
    data = yaml.safe_load(API_YAML.read_text(encoding="utf-8"))
    assert data["source"]["edition"].startswith("Edition 5")
    items = [item for item in data["api_items"] if item.get("type") == "function"]
    ed8 = _prototypes(corpus, "WG")
    for name, signature in C_SIGNATURES.items():
        [item] = [i for i in items if name in (part.strip() for part in i["name"].split("/"))]
        assert str(item.get("implementation_status")).startswith("documented"), name
        bases = {_base(alt) for param in item.get("parameters") or []
                 for alt in str(param.get("type", "")).split(" or ")}
        assert {_base(t) for t in signature} <= bases, (name, signature, bases)
        assert _prototypes(corpus, "WG5", [int(p) for p in item.get("pdf_pages") or []]).get(name) == signature, name
        assert ed8.get(name) == signature, name


def test_argtypes_and_restype_map_to_ctypes() -> None:
    names = {name: [ctype_name(t) for t in argtypes_of(name)] for name in C_SIGNATURES}
    assert names["WGFMU_openSession"] == ["c_char_p"]
    assert names["WGFMU_getMeasureValues"] == ["c_int", "c_int", "LP_c_int", "LP_c_double", "LP_c_double"]
    assert names["WGFMU_doSelfTest"] == ["LP_c_int", "c_char_p", "LP_c_int"] and names["WGFMU_execute"] == []
    assert ctype_name(dll.RESTYPE) == "c_int"
    assert set(dll.C_TYPES) == {"int", "double", "const char*", "char*", "int*", "double*"}
