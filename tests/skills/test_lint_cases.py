"""Debug-case lint (``devtools/skills/cases.py``): the template keeps the case schema, a valid draft passes and each
defect is one ``case`` or ``frontmatter`` problem."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from pydantic import ValidationError

from b1500_test_agent.devtools.skills.cases import CASE_SECTIONS, CaseFrontmatter, check_cases
from b1500_test_agent.devtools.skills.common import Lint

ROOT = Path(__file__).resolve().parents[2]
DEBUG = ROOT / ".agents" / "skills" / "b1500-debug"
NAME = "2026-11-05-noisy-gate"
FRONT = {"id": NAME, "title": "Gate current at the noise floor", "status": "draft", "reviewed_by": None,
         "runbook": "noisy-data", "backend": "sim", "runs": ["S20261105T101500Z-ab12"], "open_questions": 1}


def _case(**changes: object) -> str:
    front = {**FRONT, **changes}
    head = "\n".join(f"{key}: {'null' if value is None else value}" for key, value in front.items())
    sections = "\n\n".join(f"## {title}\n\nText." for title in CASE_SECTIONS[:-1])
    return (f"---\n{head}\n---\n\n# Case\n\n{sections}\n\n## {CASE_SECTIONS[-1]}\n\n"
            "1. Which shield box does the lab use?\n")


def _lint(tmp_path: Path, text: str, name: str = NAME) -> list[tuple[str, str]]:
    debug = tmp_path / ".agents" / "skills" / "b1500-debug"
    shutil.copytree(DEBUG, debug)
    (debug / "cases" / f"{name}.md").write_text(text, encoding="utf-8")
    lint = Lint(tmp_path, ROOT / "recipes", ROOT / "config")
    assert check_cases(lint, debug, {p.stem for p in (debug / "runbooks").glob("*.md")}) == 1
    return [(p.code, p.message) for p in lint.problems]


def test_the_template_has_the_schema_and_a_draft_passes(tmp_path: Path) -> None:
    lint = Lint(ROOT, ROOT / "recipes", ROOT / "config")
    check_cases(lint, DEBUG, set())
    assert lint.problems == []
    assert _lint(tmp_path, _case()) == []


@pytest.mark.parametrize(("text", "name", "expected"), [
    (_case(runbook="noisy-dataa"), NAME, "runbook 'noisy-dataa' is not a runbooks/<id>.md file"),
    (_case(open_questions=2), NAME, "open_questions is 2 but the section"),
    (_case(id="2026-11-05-other"), NAME, "id '2026-11-05-other' differs from the file name"),
    (_case(id="noisy-gate"), "noisy-gate", "a case is named <YYYY-MM-DD>-<slug>.md"),
    (_case().replace("## Checks", "## Physical checks"), NAME, "sections are ## Symptom"),
])
def test_each_defect_is_one_case_problem(tmp_path: Path, text: str, name: str, expected: str) -> None:
    problems = _lint(tmp_path, text, name)
    assert any(code == "case" and expected in message for code, message in problems), problems


def test_only_a_human_review_with_no_open_question_passes() -> None:
    reviewed = {**FRONT, "status": "reviewed"}
    for wrong, message in (({**FRONT, "reviewed_by": "agent"}, "status draft goes with reviewed_by: null"),
                           (reviewed, "status draft goes with reviewed_by: null"),
                           ({**reviewed, "reviewed_by": "A. Owner"}, "needs open_questions: 0"),
                           ({**FRONT, "backend": "visa"}, "runs of backend visa start with H")):
        with pytest.raises(ValidationError, match=message):
            CaseFrontmatter.model_validate(wrong)
    assert CaseFrontmatter.model_validate({**reviewed, "reviewed_by": "A. Owner", "open_questions": 0})
