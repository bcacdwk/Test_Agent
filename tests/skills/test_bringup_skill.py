"""Skill ``b1500-bringup``: the trigger description, the rules (the human does every physical step and gives every
station fact; admin commands only under their guards; stop on any abort criterion; no records from simulator runs),
the stage table in the stage order, the draft-record template and the next-do-done loop (the human's defer, the
code-defect stop, no healthy run stopped to end a session)."""

from __future__ import annotations

from pathlib import Path

import yaml

from b1500_test_agent.devtools.skills.common import RECORD_KEYS, STAGES
from b1500_test_agent.devtools.skills.markdown import parse_markdown

ROOT = Path(__file__).resolve().parents[2]
SKILL_DIR = ROOT / ".agents" / "skills" / "b1500-bringup"
MAX_DESCRIPTION_CHARS = 300
CLAUDE_DESCRIPTION_CAP = 1536  # Claude Code's per-skill listing cap


def _skill_text() -> str:
    return (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")


def test_description_has_trigger_words_first_and_fits_both_listings() -> None:
    front = parse_markdown(SKILL_DIR / "SKILL.md", "SKILL.md").front
    description = front["description"]
    assert front["name"] == "b1500-bringup"
    assert description.startswith("B1500A hardware bring-up")
    assert len(description) <= MAX_DESCRIPTION_CHARS <= CLAUDE_DESCRIPTION_CAP
    for word in ("lab PC", "visa", "rehearsal", "rewiring", "validation records", "Not for routine measurements"):
        assert word in description, word


def test_rules_hand_physical_steps_and_config_to_the_human() -> None:
    doc = parse_markdown(SKILL_DIR / "SKILL.md", "SKILL.md")
    span = doc.section("1. Rules")
    assert span is not None
    rules = " ".join(" ".join(doc.lines[span[0]:span[1] - 1]).split())
    for needle in ("The human does every physical step", "The human reviews configuration", "`config/local/**`",
                   "Stop on any abort criterion", "`safe_shutdown(reason)`", "Never relax",
                   "Records only from hardware runs", "`S...`", "never become validation records",
                   "Never write `validation/hw/`", "never set `hw_validated`", "`first_hw_run`",
                   "The harness approval prompt is not consent", "gives every station fact",
                   "`config init|adopt` with `--by NAME` after the human reviewed", "`fault clear` per `b1500-debug`",
                   "`run --confirm` only as `run_confirmed_plan`", "(unverified, harmless)",
                   "until the recipe is promoted to `hw_validated`"):
        assert needle in rules, needle
    assert "skill `b1500-test`" in _skill_text()


def test_stage_table_lists_every_stage_in_order_with_its_file() -> None:
    doc = parse_markdown(SKILL_DIR / "SKILL.md", "SKILL.md")
    span = doc.section("2. Stages")
    assert span is not None
    rows = [line for line in doc.lines[span[0]:span[1] - 1] if line.startswith("| ") and not line.startswith("| Stage")]
    assert [row.split("|")[1].strip() for row in rows] == list(STAGES)
    assert "(L7 and L8 before L6)" in " ".join(doc.lines[span[0]:span[1] - 1])
    for row, (stem, _goal) in zip(rows, STAGES.values(), strict=True):
        assert row.rstrip().endswith(f"`stages/{stem}.md` |")


def test_record_template_is_a_draft_without_reviewer_or_runs() -> None:
    data = yaml.safe_load((SKILL_DIR / "records" / "_TEMPLATE.yaml").read_text(encoding="utf-8"))
    assert list(data) == list(RECORD_KEYS)
    assert data["reviewer"] == "" and data["reviewed_on"] is None and data["runs"] == []
    assert data["backend"] == "visa"
    assert sorted(p.name for p in (SKILL_DIR / "records").iterdir()) == ["_TEMPLATE.yaml"]


def test_working_a_stage_is_the_next_do_done_loop() -> None:
    """Part 3 walks the step sequence: ``bringup next``, the step, ``bringup done`` (one call per step) with the
    evidence and the human's own words, a defer only on the human's own reasoned message, a suspected code defect
    ending the session with a case, ``bringup check`` at the session end without stopping a healthy run; part 6 lists
    the verbs among the commands the agent may run."""
    doc = parse_markdown(SKILL_DIR / "SKILL.md", "SKILL.md")
    span = doc.section("3. Working a stage: next, do, done")
    assert span is not None
    loop = " ".join(" ".join(doc.lines[span[0]:span[1] - 1]).split())
    for needle in ("`uv run b1500 bringup next`", "`uv run b1500 bringup done STEP`", "one call per step",
                   "`--fixtures` per captured run", '`--human "QUOTE" --by NAME`', "never words they did not write",
                   "`refused`", "`fail`: recorded", "`uv run b1500 bringup check`", "E1-E5",
                   '`--defer --human "QUOTE" --by NAME`', "only on the human's own chat message giving the reason",
                   "never suggest it", "suspected code defect", "skill `b1500-debug` part 7",
                   "a healthy run is never stopped"):
        assert needle in loop, needle
    text = " ".join(_skill_text().split())
    assert "`uv run b1500 bringup status|next|done|check|propose-station|capture|record`" in text
    assert "D1-D12" in text and "R1-R4" in text and "`rehearsed`" in text
