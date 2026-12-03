"""``b1500 dev sync-harness [--check]``: the generated Claude Code copy of the canonical skills.

Codex reads ``.agents/skills/``, Claude Code only ``.claude/skills/``: every skill folder with a ``SKILL.md`` is copied
in full (no symlinks), so relative links resolve the same in both. Markdown files get ``GENERATED_LINE`` after their
frontmatter (first without one) and are normalised to UTF-8 without BOM and LF; other files are copied byte for byte.
``sync`` writes what differs and deletes files without a source, and the mirror of a removed skill (its ``SKILL.md``
carries ``GENERATED_LINE``); other folders under ``.claude/skills/`` stay. ``check`` lists the drift and writes nothing.
OS junk (``.DS_Store`` and the like) is ignored on both sides.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import Field

from b1500_test_agent.deploy.harness_versions import PROFILES
from b1500_test_agent.models.common import StrictModel

SOURCE_DIR = PROFILES["codex"].skills_dir
MIRROR_DIR = PROFILES["claude"].skills_dir
GENERATED_LINE = f"<!-- GENERATED from {SOURCE_DIR} by b1500 dev sync-harness; edit the source -->"
SKILL_FILE = "SKILL.md"
JUNK_FILES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})
JUNK_DIRS = frozenset({"__pycache__"})
DriftKind = Literal["missing", "extra", "changed"]


class SyncError(ValueError):
    """A source tree that cannot be mirrored (a Markdown file that is not UTF-8)."""


class DriftItem(StrictModel):
    """One path where the mirror differs from the expected copy (repository-relative, POSIX)."""

    kind: DriftKind
    path: str


class SyncReport(StrictModel):
    """Outcome of ``check`` or ``sync``: ``ok`` iff there are no problems and no drift (after writing, for sync)."""

    ok: bool
    mode: Literal["check", "sync"]
    root: str
    skills: list[str] = Field(default_factory=list)
    files: int = 0
    written: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)
    drift: list[DriftItem] = Field(default_factory=list)
    problems: list[str] = Field(default_factory=list)


def normalize_text(raw: bytes) -> str:
    """UTF-8 text without BOM and with LF line endings; raises ``UnicodeDecodeError`` for non-UTF-8 bytes."""
    text = raw.decode("utf-8")
    return text.removeprefix("﻿").replace("\r\n", "\n").replace("\r", "\n")


def frontmatter_end(lines: list[str]) -> int | None:
    """Index of the closing ``---`` line of a YAML frontmatter that opens on line 0, else ``None``."""
    if not lines or lines[0].rstrip() != "---":
        return None
    for index in range(1, len(lines)):
        if lines[index].rstrip() == "---":
            return index
    return None


def render_markdown(raw: bytes) -> bytes:
    """The mirrored form of one Markdown file: ``GENERATED_LINE`` after the frontmatter (or first), UTF-8, LF."""
    text = normalize_text(raw)
    lines = text.split("\n")
    end = frontmatter_end(lines)
    if end is None:
        return (GENERATED_LINE + "\n" + text).encode("utf-8")
    head = "\n".join(lines[: end + 1]) + "\n"
    return (head + GENERATED_LINE + "\n" + "\n".join(lines[end + 1:])).encode("utf-8")


def render_file(rel: str, raw: bytes) -> bytes:
    """Mirrored bytes of the source file at skill-relative ``rel``."""
    if rel.lower().endswith(".md"):
        try:
            return render_markdown(raw)
        except UnicodeDecodeError as exc:
            raise SyncError(f"{rel}: not UTF-8 ({exc.reason} at byte {exc.start})") from None
    return raw


@dataclass(frozen=True)
class Tree:
    """Regular files (relative POSIX path → absolute path) and symlinks found under one folder."""

    files: dict[str, Path]
    links: list[str]


def scan_tree(top: Path) -> Tree:
    """Walk ``top`` without following symlinks, skipping OS junk; paths relative to ``top``."""
    files: dict[str, Path] = {}
    links: list[str] = []
    for current, dirnames, filenames in os.walk(top, followlinks=False):
        base = Path(current)
        rel_base = base.relative_to(top)
        kept = []
        for name in sorted(n for n in dirnames if n not in JUNK_DIRS):
            if (base / name).is_symlink():
                links.append((rel_base / name).as_posix())
            else:
                kept.append(name)
        dirnames[:] = kept
        for name in sorted(n for n in filenames if n not in JUNK_FILES):
            rel = (rel_base / name).as_posix()
            if (base / name).is_symlink():
                links.append(rel)
            else:
                files[rel] = base / name
    return Tree(files=files, links=sorted(links))


def source_skills(root: Path) -> list[str]:
    """Names of the skill folders under ``.agents/skills/`` that hold a ``SKILL.md``, sorted."""
    base = Path(root) / SOURCE_DIR
    if not base.is_dir():
        return []
    return sorted(p.name for p in base.iterdir() if p.is_dir() and (p / SKILL_FILE).is_file())


def _managed(root: Path) -> list[str]:
    """The source skills plus the mirror folders this tool wrote (``GENERATED_LINE`` in their ``SKILL.md``)."""
    base = root / MIRROR_DIR
    generated = [p.name for p in base.iterdir() if (p / SKILL_FILE).is_file()
                 and GENERATED_LINE.encode("utf-8") in (p / SKILL_FILE).read_bytes()] if base.is_dir() else []
    return sorted(set(source_skills(root)) | set(generated))


def expected_mirror(root: Path) -> dict[str, bytes]:
    """The expected mirror: repository-relative POSIX path under ``.claude/skills/`` → bytes."""
    return {f"{MIRROR_DIR}/{skill}/{rel}": render_file(rel, path.read_bytes())
            for skill in source_skills(root)
            for rel, path in sorted(scan_tree(root / SOURCE_DIR / skill).files.items())}


def _actual(root: Path, skills: list[str]) -> dict[str, Path]:
    """The files of the managed mirror folders (repository-relative POSIX paths)."""
    return {f"{MIRROR_DIR}/{skill}/{rel}": path for skill in skills if (root / MIRROR_DIR / skill).is_dir()
            for rel, path in scan_tree(root / MIRROR_DIR / skill).files.items()}


def diff(expected: dict[str, bytes], files: dict[str, Path]) -> list[DriftItem]:
    """Drift between the expected copy and the mirror's files, sorted by path."""
    items = [DriftItem(kind="missing" if path not in files else "changed", path=path)
             for path, data in expected.items() if path not in files or files[path].read_bytes() != data]
    items += [DriftItem(kind="extra", path=path) for path in files if path not in expected]
    return sorted(items, key=lambda item: (item.path, item.kind))


def check(root: Path) -> SyncReport:
    """Compare the mirror with the expected copy; writes nothing."""
    root = Path(root)
    try:
        expected = expected_mirror(root)
        drift = diff(expected, _actual(root, _managed(root)))
    except (SyncError, OSError) as exc:
        return SyncReport(ok=False, mode="check", root=root.as_posix(), problems=[str(exc)])
    return SyncReport(ok=not drift, mode="check", root=root.as_posix(), skills=source_skills(root),
                      files=len(expected), drift=drift)


def _prune_empty(top: Path) -> None:
    """Remove the empty folders under ``top`` (and ``top`` itself), bottom-up."""
    for folder in sorted((p for p in [top, *top.rglob("*")] if p.is_dir()), key=lambda p: -len(p.parts)):
        if not any(folder.iterdir()):
            folder.rmdir()


def sync(root: Path) -> SyncReport:
    """Write the expected copy into ``.claude/skills/`` (only changed files), delete stale files, then re-check."""
    root = Path(root)
    written: list[str] = []
    removed: list[str] = []
    try:
        expected = expected_mirror(root)
        skills = _managed(root)
        files = _actual(root, skills)
        for path in sorted(set(files) - set(expected)):
            (root / path).unlink()
            removed.append(path)
        for skill in skills:
            if (root / MIRROR_DIR / skill).is_dir():
                _prune_empty(root / MIRROR_DIR / skill)
        for path, data in expected.items():
            if path in files and files[path].read_bytes() == data:
                continue
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_bytes(data)
            written.append(path)
    except (SyncError, OSError) as exc:
        report = check(root)
        return report.model_copy(update={"ok": False, "mode": "sync", "written": written, "removed": removed,
                                         "problems": [*report.problems, str(exc)]})
    return check(root).model_copy(update={"mode": "sync", "written": written, "removed": removed})


def format_report(report: SyncReport) -> str:
    """Human-readable report: verdict, then written/removed paths or the drift list."""
    skills = ", ".join(report.skills) or "none"
    if report.problems:
        head = f"skills mirror: ERROR ({MIRROR_DIR} from {SOURCE_DIR})"
    elif report.ok:
        head = f"skills mirror: in sync ({report.files} files; skills: {skills})"
    else:
        head = f"skills mirror: DRIFT ({len(report.drift)} paths; run uv run b1500 dev sync-harness)"
    lines = [head]
    lines += [f"  wrote   {path}" for path in report.written]
    lines += [f"  removed {path}" for path in report.removed]
    lines += [f"  {item.kind:<7} {item.path}" for item in report.drift]
    lines += [f"  problem: {problem}" for problem in report.problems]
    return "\n".join(lines)
