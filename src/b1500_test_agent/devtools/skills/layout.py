"""Skill layout checks: ``SKILL.md`` frontmatter, the Markdown files of a skill, symlinks (Windows checkouts turn
them into text files) and the generated-copy marker."""

from __future__ import annotations

import os
from pathlib import Path

from b1500_test_agent.deploy.sync_harness import GENERATED_LINE
from b1500_test_agent.devtools.skills.common import Lint, SkillFrontmatter, model_front
from b1500_test_agent.devtools.skills.markdown import MarkdownDoc


def check_skill_front(lint: Lint, doc: MarkdownDoc, skill: str) -> None:
    front: SkillFrontmatter | None = model_front(lint, doc, SkillFrontmatter, "SKILL.md")
    if front is not None and front.name != skill:
        lint.add("frontmatter", doc.path, f"name {front.name!r} must equal the folder name {skill!r}", 1)


def skill_files(lint: Lint, skill_dir: Path) -> list[Path]:
    """Markdown files of one skill (sorted); symlinks and the generated-copy marker are problems."""
    markdown: list[Path] = []
    for folder, dirs, files in os.walk(skill_dir):
        for name in sorted(dirs + files):
            path = Path(folder) / name
            if path.is_symlink():
                lint.add("skill_layout", path, "symlink inside a skill (Windows checkouts break them); use a real "
                                               "file")
            elif name in files and name.lower().endswith(".md"):
                markdown.append(path)
    for path in sorted(markdown):
        doc = lint.doc(path)
        if doc is not None and any(line.strip() == GENERATED_LINE for line in doc.lines):
            lint.add("generated_marker", path, "source file carries the generated-copy marker; edit the source and "
                                               "regenerate .claude/skills with b1500 dev sync-harness")
    return sorted(markdown)
