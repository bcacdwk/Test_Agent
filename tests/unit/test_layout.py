"""No Python source file under ``src/`` has more than 1,000 lines: a module that grows past it is split per family or
concern, never exempted."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MAX_LINES = 1_000


def test_no_source_file_exceeds_1000_lines() -> None:
    files = sorted((ROOT / "src").rglob("*.py"))
    assert len(files) > 100
    oversized = [f"{p.relative_to(ROOT).as_posix()}: {n} lines" for p in files
                 if (n := len(p.read_text(encoding="utf-8").splitlines())) > MAX_LINES]
    assert oversized == [], f"split these per family (limit {MAX_LINES} lines)"
