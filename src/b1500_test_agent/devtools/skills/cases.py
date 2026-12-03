"""Debug cases of skill ``b1500-debug`` (problem code ``case``): plain Markdown drafts
``cases/<YYYY-MM-DD>-<slug>.md`` written from ``cases/_TEMPLATE.md``. An agent writes ``status: draft`` with
``reviewed_by: null``; only a human sets ``status: reviewed`` with their name, once ``open_questions`` is 0 (the guard
hook blocks an agent write of that line). The lint checks the frontmatter, the sections, the runbook and the count of
numbered open questions; the template keeps the keys and sections of a case."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Final, Literal

from pydantic import Field, model_validator

from b1500_test_agent.devtools.skills.common import RUNBOOKS_DIR, TEMPLATE, KebabId, Lint, NonEmptyStr, model_front
from b1500_test_agent.devtools.skills.markdown import MarkdownDoc, norm_title
from b1500_test_agent.models.analysis import RunId
from b1500_test_agent.models.common import StrictModel

CASES_DIR: Final = "cases"
NEW_RUNBOOK: Final = "new"
"""``runbook`` of a case no runbook covered."""
QUESTIONS_SECTION: Final = "Open questions for the owner"
CASE_SECTIONS: Final = ("Symptom", "Data", "Checks", "Result", QUESTIONS_SECTION)
CASE_NAME: Final = re.compile(r"\d{4}-\d{2}-\d{2}-[a-z0-9]+(?:-[a-z0-9]+)*")
_NUMBERED = re.compile(r"^\d+\.\s+\S")


class CaseFrontmatter(StrictModel):
    """Frontmatter of a debug case; ``runs`` are the observation's runs of its ``backend`` (``S…`` sim, ``H…``
    visa)."""

    id: Annotated[str, Field(pattern=rf"^{CASE_NAME.pattern}$")]
    title: NonEmptyStr
    status: Literal["draft", "reviewed"]
    reviewed_by: NonEmptyStr | None
    runbook: KebabId
    backend: Literal["sim", "visa"]
    runs: list[RunId]
    open_questions: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def _review_rules(self) -> CaseFrontmatter:
        if (self.status == "reviewed") != (self.reviewed_by is not None):
            raise ValueError("status draft goes with reviewed_by: null, status reviewed with the reviewer's name")
        if self.status == "reviewed" and self.open_questions:
            raise ValueError(f"status reviewed needs open_questions: 0 (has {self.open_questions})")
        prefix = "H" if self.backend == "visa" else "S"
        foreign = [run for run in self.runs if not run.startswith(prefix)]
        if foreign:
            raise ValueError(f"runs of backend {self.backend} start with {prefix}: {foreign}")
        return self


def check_cases(lint: Lint, debug_dir: Path, runbooks: set[str]) -> int:
    """Lint the template and every case under ``debug_dir/cases``; returns the number of cases."""
    folder = debug_dir / CASES_DIR
    template = lint.doc(folder / TEMPLATE) if (folder / TEMPLATE).is_file() else None
    if template is not None:
        if isinstance(template.front, dict) and list(template.front) != list(CaseFrontmatter.model_fields):
            lint.add("case", template.path, f"keys are {', '.join(CaseFrontmatter.model_fields)}", 1)
        _check_sections(lint, template)
    paths = sorted(p for p in folder.glob("[!_]*.md") if not p.is_symlink()) if folder.is_dir() else []
    for path in paths:
        doc = lint.doc(path)
        if doc is None:
            continue
        if not CASE_NAME.fullmatch(path.stem):
            lint.add("case", path, f"{path.name}: a case is named <YYYY-MM-DD>-<slug>.md (date of the observation)")
        _check_sections(lint, doc)
        front: CaseFrontmatter | None = model_front(lint, doc, CaseFrontmatter, "debug case")
        if front is None:
            continue
        if front.id != path.stem:
            lint.add("case", path, f"id {front.id!r} differs from the file name {path.stem!r}", 1)
        if front.runbook != NEW_RUNBOOK and front.runbook not in runbooks:
            lint.add("case", path, f"runbook {front.runbook!r} is not a {RUNBOOKS_DIR}/<id>.md file (or 'new')", 1)
        questions = _numbered_items(doc)
        if questions != front.open_questions:
            lint.add("case", path, f"open_questions is {front.open_questions} but the section {QUESTIONS_SECTION!r} "
                                   f"has {questions} numbered question(s)", 1)
    return len(paths)


def _check_sections(lint: Lint, doc: MarkdownDoc) -> None:
    found = [h.text for h in doc.headings if h.level == 2]
    if [norm_title(t) for t in found] != [norm_title(t) for t in CASE_SECTIONS]:
        lint.add("case", doc.path, "sections are " + " · ".join(f"## {t}" for t in CASE_SECTIONS)
                 + f" in this order (has {' · '.join(found) or 'none'})")


def _numbered_items(doc: MarkdownDoc) -> int:
    span = doc.section(QUESTIONS_SECTION)
    lines = doc.lines[span[0]:span[1] - 1] if span else []
    return sum(1 for line in lines if _NUMBERED.match(line))
