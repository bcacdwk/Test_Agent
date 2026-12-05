"""Debug skill ``b1500-debug``: the runbook structure, the symptom x family router reaching every runbook a card's
section 9 names, the long-run cards' interrupted-run row, the guarded fault clear and case recording (drafts in
``work/cases/``, the maintainer moves reviewed ones into the skill)."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest

from b1500_test_agent.devtools import skills as lint_skills
from b1500_test_agent.devtools.skills.cards import card_runbooks
from b1500_test_agent.devtools.skills.common import FAMILIES
from b1500_test_agent.devtools.skills.markdown import MarkdownDoc, parse_markdown

ROOT = Path(__file__).resolve().parents[2]
SKILL_DIR = ROOT / ".agents" / "skills" / "b1500-debug"
CARDS_DIR = ROOT / ".agents" / "skills" / "b1500-test" / "cards"
POSITIVE = ROOT / "tests" / "fixtures" / "skills" / "positive"
FIXTURE_CARD = ".agents/skills/b1500-test/cards/smu/mosfet-idvg.md"
RUNBOOKS = sorted(p.stem for p in (SKILL_DIR / "runbooks").glob("*.md"))
ROUTER = "3. Symptom router (family x symptom)"
LONG_RUN_CARDS = ("reliability/bti-stress-measure", "reliability/hci-silc", "reliability/igzo-bias-stress",
                  "reliability/tddb-bdv", "nvm/fefet-endurance-retention", "nvm/fefet-pulse-write-read",
                  "nvm/fecap-pund", "smu/smu-sampling", "smu/smu-spot-kelvin", "system/zero-check", "cmu/moscap-cf-ct",
                  "wgfmu/wgfmu-rtn-noise", "spgu/spgu-pulse-train")
"""Cards whose recipes run asynchronously (long plans): section 9 maps a symptom to ``async-run-interrupted``."""
RUNBOOK_SECTIONS = ("Symptom", "Likely causes", "First safe checks", "Physical checks to ask the human", "Do not",
                    "Stop and call safe_shutdown")
RUNBOOK_KEYS = ("id", "title", "maturity", "sources")
SKILL_PARTS = ("First moves", "Triage order (general practice)", "Symptom router (family x symptom)",
               "Safe software checks", "Physical checks: ask the human", "Forbidden \"fixes\"", "Recording a case",
               "Iteration policy")
CLEAR_COMMAND = "uv run b1500 fault clear --by NAME --reason TEXT"


def _doc(rel: str) -> MarkdownDoc:
    return parse_markdown(SKILL_DIR / rel, rel)


def _h2(doc: MarkdownDoc) -> list[str]:
    return [h.text for h in doc.headings if h.level == 2]


def _section(doc: MarkdownDoc, title: str) -> str:
    text = doc.section_text(title)
    assert text is not None, f"{doc.rel}: missing '## {title}'"
    return text


def _card_runbooks(path: Path) -> set[str]:
    return {runbook for _line, runbook in card_runbooks(parse_markdown(path, path.name))}


@pytest.mark.parametrize("runbook", RUNBOOKS)
def test_runbook_has_the_fixed_structure(runbook: str) -> None:
    doc = _doc(f"runbooks/{runbook}.md")
    assert doc.front_error is None and isinstance(doc.front, dict)
    assert tuple(doc.front) == RUNBOOK_KEYS
    assert doc.front["id"] == runbook and doc.front["title"] and doc.front["sources"]
    assert doc.front["maturity"] in ("seed", "draft", "reviewed")
    assert [h.level for h in doc.headings].count(1) == 1
    assert tuple(_h2(doc)) == RUNBOOK_SECTIONS
    assert [title for title in RUNBOOK_SECTIONS if not _section(doc, title).strip()] == []


def test_skill_has_the_parts_and_indexes_every_runbook() -> None:
    doc = _doc("SKILL.md")
    assert _h2(doc) == [f"{i}. {title}" for i, title in enumerate(SKILL_PARTS, 1)]
    index = _section(doc, ROUTER)
    targets = {target for target, _ in doc.links}
    assert [r for r in RUNBOOKS if f"runbooks/{r}.md" not in targets or f"[{r}]" not in index] == []
    triage = _section(doc, "2. Triage order (general practice)")
    order = [triage.index(word) for word in ("Physical", "Instrument", "Data", "DUT")]
    assert order == sorted(order)


def test_skill_names_the_safe_checks_forbidden_fixes_and_case_recording() -> None:
    doc = _doc("SKILL.md")
    checks = _section(doc, "4. Safe software checks")
    assert all(item in checks for item in ("station_status", "contact-resistor-check", "lifts the probes",
                                           "integration", "validate_plan"))
    forbidden = _section(doc, "6. Forbidden \"fixes\"")
    assert all(item in forbidden for item in ("compliance", "config/local/**", "suggesting bypass modes", "PyVISA",
                                              "Clearing a fault before the runbook's checks"))
    recording = _section(doc, "7. Recording a case")
    assert "annotate_run" in recording and "status: draft" in recording and "cases/_TEMPLATE.md" in recording
    assert "Draft `work/cases/<YYYY-MM-DD>-<slug>.md`" in recording  # git-ignored, travels with the transfer
    assert all(item in recording for item in ('"suspected code defect"', "the step id", "the run ids",
                                              "raw exchange lines", "`software_version`"))
    review = recording[recording.index("3. Review is the human's"):]
    order = [review.index(item) for item in ("answer the open questions", "set `status: reviewed` with their name",
                                             "the human transfers", ".agents/skills/b1500-debug/cases/",
                                             "uv run b1500 dev lint-skills", "and commits")]
    assert order == sorted(order) and "never set `status: reviewed`" in review


def _router_rows(doc: MarkdownDoc) -> dict[str, set[str]]:
    """Family cell -> the runbook ids linked in that row of the router table."""
    rows: dict[str, set[str]] = {}
    for line in _section(doc, ROUTER).splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if line.startswith("|") and len(cells) == 2 and cells[0] not in ("Family", "---"):
            rows[cells[0]] = set(re.findall(r"\(runbooks/([a-z0-9-]+)\.md\)", cells[1]))
    return rows


def test_router_has_a_row_per_family_and_reaches_every_card_runbook() -> None:
    """The ``any`` rows (state, data) plus a family's row link every runbook the family's cards name in section 9."""
    rows = _router_rows(_doc("SKILL.md"))
    assert list(rows) == ["any state", "any data", *FAMILIES]
    shared = rows["any state"] | rows["any data"]
    assert {"cleanup-failed-fault", "errx-codes", "async-run-interrupted"} <= rows["any state"]
    for family in FAMILIES:
        named = set().union(*(_card_runbooks(path) for path in sorted((CARDS_DIR / family).glob("*.md"))))
        assert named, family
        assert sorted(named - shared - rows[family]) == [], family
    assert set().union(*rows.values()) == set(RUNBOOKS)  # every runbook is reachable from the router


@pytest.mark.parametrize("card", LONG_RUN_CARDS)
def test_long_run_cards_name_the_interrupted_run_runbook(card: str) -> None:
    assert "async-run-interrupted" in _card_runbooks(CARDS_DIR / f"{card}.md")


def test_the_fault_latch_clears_after_the_checks_under_its_guard() -> None:
    """The clear names who and why (audited with the actor), runs only after the runbook's checks and the human's
    answers, and verifies a safe shutdown first; the latch and in-flight files are never deleted."""
    doc = _doc("runbooks/cleanup-failed-fault.md")
    assert any(fence.body.strip() == CLEAR_COMMAND for fence in doc.fences)
    text = " ".join(" ".join(doc.lines).split())
    assert "safe shutdown first" in text and "the actor" in text and "Report the clear" in text
    do_not = _section(doc, "Do not")
    assert "Clear the latch before the checks above" in do_not and "Delete or edit the latch file" in do_not


def test_interlock_runbook_has_no_high_voltage_path() -> None:
    doc = _doc("runbooks/interlock-open.md")
    assert "42 V" in _section(doc, "Likely causes")
    assert "defeating the interlock" in _section(doc, "Do not")


def test_lint_resolves_every_runbook_a_card_names(tmp_path: Path) -> None:
    root = tmp_path / "root"
    shutil.copytree(POSITIVE, root)
    shutil.rmtree(root / ".agents/skills/b1500-debug")
    shutil.copytree(SKILL_DIR, root / ".agents/skills/b1500-debug")
    card = root / FIXTURE_CARD
    text = card.read_text(encoding="utf-8")
    old = "| lower Vg stop | compliance-hit |"
    assert text.count(old) == 1
    card.write_text(text.replace(old, f"| lower Vg stop | {', '.join(RUNBOOKS)} |"), encoding="utf-8")
    report = lint_skills.lint_skills(root, config_dir=ROOT / "config")
    assert report.ok, lint_skills.format_report(report)
    assert report.runbooks == RUNBOOKS
    card.write_text(text.replace(old, "| lower Vg stop | `noisy-data`, `current-too-low` |"), encoding="utf-8")
    report = lint_skills.lint_skills(root, config_dir=ROOT / "config")
    assert [(p.code, p.file) for p in report.problems] == [("card_debug", FIXTURE_CARD)]
