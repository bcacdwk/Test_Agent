"""Debug skill ``b1500-debug`` (blueprint 6.5 domain 08, 8.2 S7; v2 6.1): the structure agents and test cards rely on.

Budgets, frontmatter and links are checked by ``b1500 dev lint-skills`` (``test_lint_skills.py``). These tests pin
the runbook ids that card ``debug:`` lists name (and that the lint resolves them), the fixed runbook structure, the
symptom x family router (WP11.1: every family has a row, and the ``any`` rows plus a family's row reach every runbook
the family's cards name), the human-only fault clear, the interrupted-run runbook, and the case template v3 (v2.1
plan §3 + KD-5 ``origin``) with the four illustrative example cases (written from the owner's planning deck, which is
illustrative, not a lab record), which stay ``draft`` until a human reviews them, each linked both ways with its
runbook and reproduced on the simulator (``tests/integration/test_debug_cases.py``).
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest

from b1500_test_agent.devtools import skills as lint_skills
from b1500_test_agent.devtools.skills.markdown import MarkdownDoc, parse_markdown

ROOT = Path(__file__).resolve().parents[2]
SKILL_DIR = ROOT / ".agents" / "skills" / "b1500-debug"
POSITIVE = ROOT / "tests" / "fixtures" / "skills" / "positive"
FIXTURE_CARD = ".agents/skills/b1500-test/cards/smu/mosfet-idvg.md"

RUNBOOKS = ("current-too-high", "noisy-data", "compliance-hit", "vth-drift-igzo", "errx-codes", "visa-no-connection",
            "interlock-open", "cleanup-failed-fault", "cmu-correction-stale", "spgu-selector-state",
            "spgu-pulse-no-effect", "spgu-load-mismatch", "smu-sampling-skips", "stress-degradation-unexpected",
            "wgfmu-library-error", "wgfmu-range-overflow", "wgfmu-memory-budget", "cmu-cv-distortion",
            "cmu-series-resistance", "wgfmu-rsu-route", "async-run-interrupted")
"""Blueprint 6.5 (v1 eight) + v2 6.1 (``cmu-correction-stale``, WP8.2; the three ``spgu-*``, WP9.3; the two SMU
runbooks, WP7.7; three ``wgfmu-*``, WP10.4; ``cmu-cv-distortion``, ``cmu-series-resistance``, WP8.6;
``wgfmu-rsu-route``, WP10.8; ``async-run-interrupted``, WP11.1); test cards name these ids in ``debug:``
(``runbooks/<id>.md`` stem)."""
ROUTER = "3. Symptom router (family x symptom)"
LONG_RUN_CARDS = ("reliability/bti-stress-measure", "reliability/hci-silc", "reliability/igzo-bias-stress",
                  "reliability/tddb-bdv", "nvm/fefet-endurance-retention", "nvm/fefet-pulse-write-read",
                  "nvm/fecap-pund", "smu/smu-sampling", "smu/smu-spot-kelvin", "system/zero-check", "cmu/moscap-cf-ct",
                  "wgfmu/wgfmu-rtn-noise", "spgu/spgu-pulse-train")
"""Cards whose recipes run asynchronously (long plans): they name ``async-run-interrupted`` (WP11.1)."""

RUNBOOK_SECTIONS = ("Symptom", "Likely causes", "First safe checks", "Physical checks to ask the human", "Do not",
                    "Stop and call safe_shutdown")
RUNBOOK_KEYS = ("id", "title", "maturity", "sources")
CASE_KEYS = ("id", "title", "status", "reviewed_by", "runbook", "origin", "backend", "station", "device", "runs",
             "sources", "reproduction", "open_questions")  # template v3 (v2.1 plan §3 item 1, KD-5 origin)
CASE_SECTIONS = ("Symptom", "Observed data and status codes", "Physical checks", "Instrument checks",
                 "DUT hypotheses", "Resolution", "Reproducible", "Proposed follow-up",
                 "Simulator reproduction (SIMULATED)", "Open questions for the owner")
SEED_CASES = {  # KD-5: illustrative examples from the deck's slide 17 list (the C-V shape item since v2.1)
    "example-current-orders-too-high": "current-too-high",
    "example-noisy-data": "noisy-data",
    "example-igzo-vth-drift": "vth-drift-igzo",
    "example-cv-shape-abnormal": "cmu-cv-distortion",
}
SKILL_PARTS = ("First moves", "Triage order (general practice)", "Symptom router (family x symptom)",
               "Safe software checks", "Physical checks: ask the human", "Forbidden \"fixes\"", "Recording a case",
               "Iteration policy")
CLEAR_COMMAND = "uv run b1500 " + "fault clear"  # built indirectly: the harness guard blocks the literal in shells


def _doc(rel: str) -> MarkdownDoc:
    return parse_markdown(SKILL_DIR / rel, rel)


def _h2(doc: MarkdownDoc) -> list[str]:
    return [h.text for h in doc.headings if h.level == 2]


def _section(doc: MarkdownDoc, title: str) -> str:
    span = doc.section(title)
    assert span is not None, f"{doc.rel}: missing '## {title}'"
    return "\n".join(doc.lines[span[0]:span[1] - 1])


def test_runbooks_are_exactly_the_listed_ids() -> None:
    assert sorted(p.stem for p in (SKILL_DIR / "runbooks").glob("*.md")) == sorted(RUNBOOKS)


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
                                              "fault clear"))
    recording = _section(doc, "7. Recording a case")
    assert "annotate_run" in recording and "status: draft" in recording and "cases/_TEMPLATE.md" in recording
    assert ".agents/skills/b1500-debug/cases/" in recording  # never the generated .claude/skills copy
    review = recording[recording.index("3. Review is the human's"):]  # v2.1: the three review steps
    order = [review.index(item) for item in ("answer the open questions", "set `status: reviewed` with their name",
                                             "uv run b1500 dev lint-skills", "then commit")]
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
    """Blueprint v2 6.1 "symptom x family router": the ``any`` rows (state, data) and one row per recipe family; the
    ``any`` rows plus a family's row link every runbook that the family's cards name in ``debug:``."""
    from b1500_test_agent.devtools.skills.common import FAMILIES

    rows = _router_rows(_doc("SKILL.md"))
    assert list(rows) == ["any state", "any data", *FAMILIES]
    shared = rows["any state"] | rows["any data"]
    assert {"cleanup-failed-fault", "errx-codes", "async-run-interrupted"} <= rows["any state"]
    cards_dir = ROOT / ".agents" / "skills" / "b1500-test" / "cards"
    for family in FAMILIES:
        named: set[str] = set()
        for path in sorted((cards_dir / family).glob("*.md")):
            doc = parse_markdown(path, path.name)
            assert isinstance(doc.front, dict), path
            named |= set(doc.front["debug"])
        assert named, family
        assert sorted(named - shared - rows[family]) == [], family
    assert set().union(*rows.values()) == set(RUNBOOKS)  # every runbook is reachable from the router


@pytest.mark.parametrize("card", LONG_RUN_CARDS)
def test_long_run_cards_name_the_interrupted_run_runbook(card: str) -> None:
    path = ROOT / ".agents" / "skills" / "b1500-test" / "cards" / f"{card}.md"
    doc = parse_markdown(path, path.name)
    assert isinstance(doc.front, dict) and "async-run-interrupted" in doc.front["debug"]
    assert "`async-run-interrupted`" in "\n".join(doc.lines)  # section 9 maps a symptom to it


def test_interrupted_run_runbook_covers_every_end_state_and_the_human() -> None:
    """WP11.1: the server killed (the Codex headless turn end, WP7.7: recovery archives ``aborted``), the harness
    closed (stdin EOF or SIGTERM: ``cancelled``), the recovery path, partial data and what the human does."""
    doc = _doc("runbooks/async-run-interrupted.md")
    causes = _section(doc, "Likely causes")
    assert all(item in causes for item in ("SIGTERM", "`cancelled`", "codex-cli", "turn", "`aborted`",
                                           "consent record", "auto-calibration", "in-flight marker"))
    checks = _section(doc, "First safe checks")
    assert checks.index("safe_shutdown") < checks.index("station_status") < checks.index("get_run")
    assert "PARTIAL" in checks and "recovery_cleanup" in checks
    assert "fresh one" in _section(doc, "Physical checks to ask the human")
    dont = _section(doc, "Do not")
    assert "new consent" in dont and "inflight.json" in dont and "fault clear" in dont


def test_noisy_data_runbook_covers_scenario_s7() -> None:
    text = "\n".join(_doc("runbooks/noisy-data.md").lines)
    assert "noise-dominated" in text and "contact-resistor-check" in text
    assert "re-land" in text and "force" in text


def test_only_the_human_clears_the_fault_latch() -> None:
    doc = _doc("runbooks/cleanup-failed-fault.md")
    assert any(fence.body.strip() == CLEAR_COMMAND for fence in doc.fences)  # shown to the human
    assert "own terminal" in "\n".join(doc.lines)
    assert "Run that command yourself" in _section(doc, "Do not")


def test_interlock_runbook_has_no_high_voltage_path() -> None:
    doc = _doc("runbooks/interlock-open.md")
    assert "42 V" in _section(doc, "Likely causes")
    assert "defeating the interlock" in _section(doc, "Do not")


def test_case_template_structure() -> None:
    doc = _doc("cases/_TEMPLATE.md")
    assert doc.front_error is None and isinstance(doc.front, dict)
    assert tuple(doc.front) == CASE_KEYS and doc.front["status"] == "draft" and doc.front["reviewed_by"] is None
    assert tuple(_h2(doc)) == CASE_SECTIONS


def test_example_cases_are_illustrative_drafts_for_human_review() -> None:
    names = {p.stem for p in (SKILL_DIR / "cases").glob("*.md") if not p.name.startswith("_")}
    assert set(SEED_CASES) <= names
    for name in sorted(names):
        assert re.fullmatch(r"(?:\d{4}-\d{2}-\d{2}|example)-[a-z0-9]+(?:-[a-z0-9]+)*", name), name
        doc = _doc(f"cases/{name}.md")
        assert doc.front_error is None and isinstance(doc.front, dict), name
        assert tuple(doc.front) == CASE_KEYS and doc.front["id"] == name, name
        assert doc.front["runbook"] in (*RUNBOOKS, "new"), name
        if doc.front["status"] != "reviewed":
            assert doc.front["status"] == "draft" and doc.front["reviewed_by"] is None, name
        assert tuple(_h2(doc)) == CASE_SECTIONS, name
    for name, runbook in SEED_CASES.items():
        doc = _doc(f"cases/{name}.md")
        text = "\n".join(doc.lines)
        assert doc.front["status"] == "draft" and doc.front["runbook"] == runbook
        assert doc.front["origin"] == "illustrative" and doc.front["title"].startswith("Example: ")
        assert [s for s in doc.front["sources"] if "deck" in s] == [s for s in doc.front["sources"]
                                                                   if "illustrative" in s and "not a lab record" in s]
        assert doc.front["backend"] == "none" and doc.front["station"] == "none" and doc.front["runs"] == []
        assert "Illustrative example, not an observed lab case" in text and "Not observed in the lab." in text
        assert "group" not in text and "Has the lab seen this problem?" in _section(doc, "Open questions for the owner")
        assert "TODO(owner)" not in text  # v2.1: numbered open questions instead
        assert any(name in str(source) for source in _doc(f"runbooks/{runbook}.md").front["sources"])
        assert f"cases/{name}.md" in {t for t, _ in _doc("SKILL.md").links}  # SKILL part 8 lists it


def test_runbooks_describe_the_simulator_reproductions() -> None:
    """v2.1 plan §3 item 3: ``vth-drift-igzo`` no longer claims that no scenario models it; ``cmu-cv-distortion``
    carries the general-practice order of the C-V example (redo corrections, lower AC level, gate leakage)."""
    igzo = "\n".join(_doc("runbooks/vth-drift-igzo.md").lines)
    assert "No simulator scenario models this" not in igzo and "igzo_drift_repeat" in igzo
    cv = _section(_doc("runbooks/cmu-cv-distortion.md"), "First safe checks")
    order = [cv.index(item) for item in ("redo the corrections", "lower the AC level", "gate leakage first")]
    assert order == sorted(order)


def test_lint_resolves_every_runbook_id_in_a_card(tmp_path: Path) -> None:
    root = tmp_path / "root"
    shutil.copytree(POSITIVE, root)
    shutil.rmtree(root / ".agents/skills/b1500-debug")
    shutil.copytree(SKILL_DIR, root / ".agents/skills/b1500-debug")
    for case in (root / ".agents/skills/b1500-debug/cases").glob("[!_]*.md"):  # the fixture has only mosfet.idvg:
        text = case.read_text(encoding="utf-8")  # the reproductions are linted on the repository (test_lint_cases)
        case.write_text(text[:text.index("reproduction:\n")] + "reproduction: null\n"
                        + text[text.index("open_questions:"):], encoding="utf-8")
    card = root / FIXTURE_CARD
    text = card.read_text(encoding="utf-8")
    old = "debug: [noisy-data, compliance-hit]"
    assert text.count(old) == 1
    card.write_text(text.replace(old, "debug: [" + ", ".join(RUNBOOKS) + "]"), encoding="utf-8")
    report = lint_skills.lint_skills(root, config_dir=ROOT / "config")
    assert report.ok, lint_skills.format_report(report)
    assert report.runbooks == sorted(RUNBOOKS)
    card.write_text(text.replace(old, "debug: [noisy-data, current-too-low]"), encoding="utf-8")
    report = lint_skills.lint_skills(root, config_dir=ROOT / "config")
    assert [(p.code, p.file) for p in report.problems] == [("card_debug", FIXTURE_CARD)]
