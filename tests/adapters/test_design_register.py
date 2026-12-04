"""Plan ids stay resolvable in a fresh clone: every ``OD``, ``OD21``, ``OD30``, ``KD``, ``D-n``, ``D30`` or ``ATV``
id cited outside ``docs/design/`` has a row in ``docs/design/README.md``, and no tracked file outside that folder
points into the gitignored maintainer scratch (``tmp/``). Binary files are skipped; v1's ``D1``-``D3`` are not
scanned for because the deployment steps share that spelling."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Iterable
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DESIGN_REL = "docs/design/"
DESIGN_PAGE = ROOT / DESIGN_REL / "README.md"

NAMESPACES = ("OD", "OD21", "OD30", "KD", "D", "D30", "ATV")
CITED = re.compile(r"(?<![A-Za-z0-9_])(?:" + "|".join(NAMESPACES) + r")-\d+(?!\d)")
"""A plan id as other files cite it; the look-behind keeps ``OD-7`` from also counting as ``D-7``."""
ROW_ID = re.compile(r"(?:D[1-3]|(?:" + "|".join(NAMESPACES) + r")-\d+)")
SCRATCH = re.compile(r"tmp/v\d+_orch")
"""A path into the maintainer's orchestration scratch (plans, briefs, repros before they were committed)."""


def _repository_files() -> list[str]:
    """Repository-relative paths of the tracked and new (not ignored) files."""
    listed = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                            capture_output=True, check=True).stdout.decode("utf-8")
    return sorted(name for name in listed.split("\0") if name and (ROOT / name).is_file())


def _text(path: Path) -> str | None:
    """The file's UTF-8 text, or ``None`` for a binary file."""
    data = path.read_bytes()
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def scan(root: Path, rels: Iterable[str]) -> tuple[dict[str, list[str]], list[str]]:
    """Cited ids (id -> ``file:line`` places) and scratch paths (``file:line``) of the files outside
    ``docs/design/``."""
    cited: dict[str, list[str]] = {}
    scratch: list[str] = []
    for rel in rels:
        if rel.startswith(DESIGN_REL):
            continue
        text = _text(root / rel)
        if text is None:
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            for found in CITED.findall(line):
                cited.setdefault(found, []).append(f"{rel}:{number}")
            if SCRATCH.search(line):
                scratch.append(f"{rel}:{number}")
    return cited, scratch


def unresolved(cited: dict[str, list[str]], registered: Iterable[str]) -> dict[str, list[str]]:
    """The cited ids without a row on the design page, with their places."""
    known = set(registered)
    return {ident: places for ident, places in sorted(cited.items()) if ident not in known}


def row_ids(text: str) -> list[str]:
    """The id of every table row of ``text`` whose first cell is one."""
    ids = []
    for line in text.splitlines():
        cells = [cell.strip() for cell in re.split(r"(?<!\\)\|", line)[1:-1]] if line.startswith("| ") else []
        if cells and ROW_ID.fullmatch(cells[0]):
            assert len(cells) == 3, line
            ids.append(cells[0])
    return ids


@pytest.fixture(scope="module")
def rows() -> set[str]:
    found = row_ids(DESIGN_PAGE.read_text(encoding="utf-8"))
    duplicates = sorted({ident for ident in found if found.count(ident) > 1})
    assert not duplicates, f"rows twice on the design page: {duplicates}"
    assert len(found) > 30, found
    return set(found)


def test_every_cited_id_outside_design_has_a_row(rows: set[str]) -> None:
    cited, _ = scan(ROOT, _repository_files())
    assert len(cited) > 30, sorted(cited)  # the scan sees the repository (ATV ids alone are cited in dozens of files)
    missing = unresolved(cited, rows)
    assert not missing, "ids without a row in docs/design/README.md: " + "; ".join(
        f"{ident} ({', '.join(places[:3])})" for ident, places in missing.items())


def test_no_file_outside_design_points_into_the_maintainer_scratch() -> None:
    _, scratch = scan(ROOT, _repository_files())
    assert not scratch, f"paths into the gitignored orchestration scratch (cite docs/design/ instead): {scratch}"


def test_an_unknown_id_or_a_scratch_path_fails(tmp_path: Path, rows: set[str]) -> None:
    unknown = "OD30-" + "999"  # built here, so this file cites no unknown id itself
    scratch = "tmp/" + "v9_orch/notes.md"
    files = {
        "docs/guide.md": f"Owner decision {unknown} applies.\nSee {scratch} and OD21-5.\n",
        "src/pkg/mod.py": f'"""Rule from ATV-14 and {unknown}."""\n',
        "docs/design/plan.md": f"{unknown} defined here; notes in {scratch}.\n",  # history: not scanned
    }
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    (tmp_path / "data.bin").write_bytes(b"\0" + unknown.encode("ascii"))  # binary: skipped
    cited, found_scratch = scan(tmp_path, [*files, "data.bin"])
    assert unresolved(cited, rows) == {unknown: ["docs/guide.md:1", "src/pkg/mod.py:1"]}
    assert found_scratch == ["docs/guide.md:2"]
    assert set(cited) == {unknown, "OD21-5", "ATV-14"}


def test_the_id_pattern_tells_the_namespaces_apart() -> None:
    line = "OD-5, KD-1, OD21-5, D30-26, ATV-14 and D-7; not ATV-x, WP30.1, D1-D12, R-LIM-02, PUND-1 or 3D-4"
    assert CITED.findall(line) == ["OD-5", "KD-1", "OD21-5", "D30-26", "ATV-14", "D-7"]
