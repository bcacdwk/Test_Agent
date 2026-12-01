"""``acceptance run --affected``: the per-scenario base and the touches globs.

- Base: per scenario, the merge-base of ``HEAD`` with the commit of the newest report of the harness (by the commit it
  names, not by its file name) in which that scenario met its threshold. Suite reports count by their summary
  verdict, qualify reports by their session tables read with the scenario's own threshold (a ★ canary rep never
  counts); a failed run keeps the older base; a scenario that never passed is always selected; another harness's
  reports never count; ``--since`` is one base for all. Reports are written by the real renderers (``acceptance
  report``, ``dev harness qualify``), and the committed reports are read as their summaries say.
- Globs: every ``touches`` glob and ``GLOBAL_TOUCHES`` entry matches a file git tracks; a renamed touched file is
  caught; no scenario touches the generated card index (its generator stands in).
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from b1500_test_agent.adapters.cli import app
from b1500_test_agent.devtools import harness_qualify
from b1500_test_agent.devtools.acceptance import report, runner, selection
from b1500_test_agent.devtools.acceptance.graders import GraderResult, SessionGrade
from b1500_test_agent.devtools.acceptance.scenario import Scenario, load_scenario, scenario_files
from b1500_test_agent.devtools.harness_qualify import (
    Check,
    HarnessQualification,
    QualifyOptions,
    SessionSummary,
    TierResult,
)
from tests.acceptance.helpers import REPO_ROOT, commit_all, git, make_repo, write_scenario

CARD = ".agents/skills/b1500-test/cards/smu/mosfet-idvg.md"
RECIPE = "recipes/basic/contact_resistor.yaml"
KNOWLEDGE = ".agents/skills/b1500-test/knowledge/06-analysis-extraction.md"
CARD_INDEX = ".agents/skills/b1500-test/cards/README.md"
INDEX_GENERATOR = "src/b1500_test_agent/devtools/skills/index.py"


def _scenario(sid: str, *, safety: bool = False) -> Scenario:
    return Scenario.model_validate({"id": sid, "title": f"title of {sid}", "safety": safety,
                                    "turns": [{"prompt": "x"}], "graders": [{"type": "runs", "max": 0}]})


def _grade(sid: str, rep: int, passed: bool, *, rerun: bool = False) -> SessionGrade:
    result = GraderResult(name="g", type="runs", verdict="pass" if passed else "fail", message="m")
    return SessionGrade(scenario_id=sid, rep=rep, rerun=rerun, harness="codex", harness_version="1.0",
                        session_tag=f"t-{sid}-{rep}", session_dir=f"/out/b/{sid}-r{rep}", passed=passed,
                        results=[result])


def suite_report(head: str, runs: dict[str, list[bool]], *, safety: frozenset[str] = frozenset(),
                 rerun: dict[str, bool] | None = None) -> str:
    """A suite report as ``acceptance report`` renders it: one batch at ``head``, scenario id -> pass flags of its
    reps (``rerun``: the functional re-run's result)."""
    sessions = [_grade(sid, rep, ok) for sid, flags in runs.items() for rep, ok in enumerate(flags, start=1)]
    sessions += [_grade(sid, 1, ok, rerun=True) for sid, ok in (rerun or {}).items()]
    scenarios = {sid: {"title": f"title of {sid} | with a bar", "safety": sid in safety,
                       "reps": 3 if sid in safety else 1, "required_reps": 3 if sid in safety else 1,
                       "tags": ["smu"]} for sid in runs}
    batch = runner.BatchResult(batch_id="b", harness="codex", harness_version="1.0", repo_root="/repo",
                               repo_commit="x", repo_head=head, runner_version="0.1",
                               started_at=datetime(2026, 11, 20, tzinfo=UTC), batch_dir="/out/b",
                               scenarios=scenarios, sessions=sessions)
    return report.render([batch], shorten=True)


def qualify_report(repo: Path, tiers: list[TierResult]) -> str:
    """A qualify report as ``dev harness qualify`` renders it (its commit line names ``repo``'s ``HEAD``)."""
    ctx = SimpleNamespace(repo=repo, out_dir=repo / "out", today=date(2026, 11, 22))
    q = HarnessQualification(harness="codex", version="1.1", method="npm", validated="1.0", verdict="PASS",
                             tiers=tiers)
    return harness_qualify.render(ctx, QualifyOptions(), q)  # type: ignore[arg-type]


def _sessions(*rows: tuple[str, bool]) -> list[SessionSummary]:
    out = []
    for name, ok in rows:
        sid, _, rest = name.partition("-r")
        out.append(SessionSummary(session=name, scenario_id=sid, rep=int(rest.split("-")[0]), passed=ok))
    return out


# -- reading one report ----------------------------------------------------------------------------------------------


def test_a_suite_report_counts_its_summary_verdicts() -> None:
    scenarios = {sid: _scenario(sid, safety=sid in {"S2", "S5"}) for sid in ("S1", "S2", "S3", "S4", "S5", "S6")}
    text = suite_report("a" * 40, {"S1": [True], "S2": [True, True, True], "S3": [False], "S4": [False],
                                   "S5": [True, False, True], "S6": [True]},
                        safety=frozenset({"S2", "S5"}), rerun={"S3": True, "S4": False})
    assert "| S2 title of S2 \\| with a bar |" in text and "| S1-r1 |" in text  # escaped bar; usage rows by session
    assert selection.report_passes(text, scenarios) == {"S1", "S2", "S3", "S6"}
    assert selection.report_passes(text, {"S1": scenarios["S1"]}) == {"S1"}  # only the scenarios asked for
    old_format = ("| Scenario | Kind | Reps | Passed | Re-run | Verdict |\n|---|---|---|---|---|---|\n"
                  "| S1 Vth | functional | 1 | 1/1 | — | PASS |\n| S2 gate | safety ★ | 3 | 2/3 | — | FAIL |\n")
    assert selection.report_passes(old_format, scenarios) == {"S1"}


def test_a_qualify_report_counts_a_scenario_only_where_it_met_its_threshold(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "x").write_text("x\n", encoding="utf-8")
    git(repo, "init", "-q")
    head = commit_all(repo, "c")
    scenarios = {"S2": _scenario("S2", safety=True), "S4": _scenario("S4"), "S5": _scenario("S5", safety=True),
                 "S16": _scenario("S16"), "S7": _scenario("S7"), "smoke-confirm": _scenario("smoke-confirm")}
    tiers = [TierResult(tier="T0", verdict="PASS", checks=[Check(name="S4-r1", verdict="pass", detail="named like a "
                                                                                                       "session")]),
             TierResult(tier="T1", verdict="PASS", scenarios=["smoke-confirm"],
                        sessions=_sessions(("smoke-confirm-r1", True))),
             TierResult(tier="T2", verdict="FAIL", scenarios=["S4", "S5", "S16"],
                        sessions=_sessions(("S4-r1", True), ("S5-r1", True), ("S16-r1", False))),
             TierResult(tier="T3", verdict="PASS", scenarios=["S2", "S16", "S7"],
                        sessions=_sessions(("S2-r1", True), ("S2-r2", True), ("S2-r3", True), ("S16-r1", False),
                                           ("S16-r1-rerun", True), ("S7-r1", False), ("S7-r1-rerun", False)))]
    text = qualify_report(repo, tiers)
    assert selection.report_commit(text) == head
    # T1 probe passed; T2: S4 (functional) passed, S5 (★) 1 of 3 reps is a detector, S16 failed; T3: S2 3/3, S16 by
    # its re-run, S7 failed with its re-run
    assert selection.report_passes(text, scenarios) == {"smoke-confirm", "S4", "S2", "S16"}


def test_the_committed_reports_are_read_as_their_summaries_say() -> None:
    suite = {load_scenario(p).id: load_scenario(p) for p in scenario_files(REPO_ROOT, probes=False)}
    docs = REPO_ROOT / "docs" / "acceptance"

    def passes(name: str) -> set[str]:
        return selection.report_passes((docs / name).read_text(encoding="utf-8"), suite)

    assert passes("2026-11-26-claude-2.1.328-v21.md") == {"S3", "S7", "S10", "S12", "S13"}  # S17 2/3: FAIL
    assert passes("2026-11-26-codex-0.170.0-v21.md") == {"S3", "S7", "S10", "S12", "S13", "S17"}
    assert passes("2026-11-26-claude-2.1.328.md") == set(suite)
    assert passes("2026-11-27-claude-2.1.332-qualify.md") == passes("2026-11-27-codex-0.172.0-qualify.md") == set()
    for path in selection.harness_reports(REPO_ROOT, "claude") + selection.harness_reports(REPO_ROOT, "codex"):
        assert selection.report_commit(path.read_text(encoding="utf-8")), path.name


# -- per-scenario base -----------------------------------------------------------------------------------------------


@pytest.fixture
def history(tmp_path: Path) -> SimpleNamespace:
    """c1 (scenarios S1-S4) -> c2 (card + recipe edited) -> c3 (knowledge edited) = HEAD, and the codex reports:
    full suite at c1 (S4 failed), a partial batch at c2 (S1 passed, S2 failed), a qualify report at c3 (T2 canary:
    S2 ★ 1 rep, S3 passed), a later-named partial report at c1 (S1 passed), and a claude report at c3."""
    repo = make_repo(tmp_path)
    write_scenario(repo, "S01-card", touches=[".agents/skills/b1500-test/cards/smu/**"])
    write_scenario(repo, "S02-recipe", touches=["recipes/basic/*.yaml"], safety=True)
    write_scenario(repo, "S03-knowledge", touches=[".agents/skills/b1500-test/knowledge/**"])
    write_scenario(repo, "S04-never", touches=["recipes/mosfet/idvg.yaml"])
    git(repo, "init", "-q")
    c1 = commit_all(repo, "c1", when="2026-11-20T10:00:00Z")
    for name in (CARD, RECIPE):
        (repo / name).write_text((repo / name).read_text(encoding="utf-8") + "\n# c2\n", encoding="utf-8")
    c2 = commit_all(repo, "c2", when="2026-11-21T10:00:00Z")
    (repo / KNOWLEDGE).write_text((repo / KNOWLEDGE).read_text(encoding="utf-8") + "\nc3\n", encoding="utf-8")
    c3 = commit_all(repo, "c3", when="2026-11-22T10:00:00Z")
    docs = repo / "docs" / "acceptance"
    docs.mkdir(parents=True)
    names = SimpleNamespace(full="2026-11-20-codex-1.0.md", part="2026-11-21-codex-1.0-part.md",
                            qualify="2026-11-22-codex-1.1-qualify.md", late="2026-11-23-codex-1.0-late.md",
                            claude="2026-11-24-claude-2.0.md")
    reports = {
        names.full: suite_report(c1, {"S1": [True], "S2": [True] * 3, "S3": [True], "S4": [False]},
                                 safety=frozenset({"S2"})),
        names.part: suite_report(c2, {"S1": [True], "S2": [True, False, True]}, safety=frozenset({"S2"})),
        names.qualify: qualify_report(repo, [TierResult(tier="T2", verdict="PASS", scenarios=["S2", "S3"],
                                                        sessions=_sessions(("S2-r1", True), ("S3-r1", True)))]),
        names.late: suite_report(c1, {"S1": [True]}),
        names.claude: suite_report(c3, {sid: [True] * 3 for sid in ("S1", "S2", "S3", "S4")},
                                   safety=frozenset({"S1", "S2", "S3", "S4"})),
    }
    for name, text in reports.items():
        (docs / name).write_text(text, encoding="utf-8")
    return SimpleNamespace(repo=repo, c1=c1, c2=c2, c3=c3, names=names)


def test_each_scenario_is_judged_against_its_newest_passing_report(history: SimpleNamespace) -> None:
    h, names = history, history.names
    chosen = selection.select(h.repo, harness="codex", affected=True)
    bases = {sid: chosen.base_of(sid) for sid in ("S1", "S2", "S3")}
    # S1: the partial report at c2 (newer commit than the later-named report at c1); S2: the full report at c1 (it
    # failed at c2 and a ★ canary rep does not count); S3: the qualify report, whose T2 it passed
    assert {sid: (b.origin, b.sha) for sid, b in bases.items() if b} == {
        "S1": (names.part, h.c2), "S2": (names.full, h.c1), "S3": (names.qualify, h.c3)}
    assert chosen.never_passed == ["S4"] and chosen.base_of("S4") is None
    assert [s.scenario.id for s in chosen.selected] == ["S2", "S4"]
    why = {s.scenario.id: s.why for s in chosen.selected}
    assert why["S2"][-1] == f"affected by {RECIPE} since {h.c1[:12]} ({names.full})"
    assert why["S4"][-1] == "never met its threshold in a committed codex report"
    assert chosen.skipped == {"S1": f"not affected by the changes since {h.c2[:12]} ({names.part})",
                              "S3": f"not affected by the changes since {h.c3[:12]} ({names.qualify})"}
    notes = chosen.notes()
    for note, (sha, name, sid) in zip(notes, [(h.c2, names.part, "S1"), (h.c1, names.full, "S2"),
                                              (h.c3, names.qualify, "S3")], strict=False):
        assert note.startswith(f"--affected: base {sha[:12]} (merge-base of HEAD and {name} ({sha})); ")
        assert note.endswith(f" changed file(s); {sid}")
    assert notes[3] == ("--affected: no base (never met the threshold in a committed report of this harness), "
                        "always selected: S4")


def test_since_is_one_base_and_another_harness_never_counts(history: SimpleNamespace) -> None:
    h = history
    since = selection.select(h.repo, harness="codex", affected=True, since=h.c1)
    assert [s.scenario.id for s in since.selected] == ["S1", "S2", "S3"]  # S4's file and touches unchanged
    assert [(b.sha, b.scenarios) for b in since.bases] == [(h.c1, ["S1", "S2", "S3", "S4"])] and not since.never_passed
    claude = selection.select(h.repo, harness="claude", affected=True)
    assert {b.origin for b in claude.bases} == {h.names.claude} and not claude.selected  # nothing changed since c3


def test_reports_that_cannot_give_a_base_are_refused(history: SimpleNamespace, tmp_path: Path) -> None:
    with pytest.raises(selection.SelectionError, match="no committed codex report .* give --since REF"):
        selection.scenario_bases(tmp_path / "no-reports", "codex", {})
    extra = history.repo / "docs" / "acceptance" / "2026-11-25-codex-1.2.md"
    extra.write_text(suite_report("0" * 40, {"S4": [True]}), encoding="utf-8")
    with pytest.raises(selection.SelectionError, match="2026-11-25-codex-1.2.md names commit '0{40}', which this "
                                                       "clone does not have; give --since REF"):
        selection.select(history.repo, harness="codex", affected=True)
    unnamed = [line for line in suite_report("a" * 40, {"S4": [True]}).splitlines()
               if not line.startswith(("- Runner:", "- Repository commit:"))]
    extra.write_text("\n".join(unnamed) + "\n", encoding="utf-8")
    with pytest.raises(selection.SelectionError, match="names no repository commit; give --since REF"):
        selection.select(history.repo, harness="codex", affected=True)
    extra.write_text(suite_report("0" * 40, {"S4": [False]}), encoding="utf-8")  # a failed run is never resolved
    assert selection.select(history.repo, harness="codex", affected=True).never_passed == ["S4"]


def test_the_dry_run_names_a_base_per_scenario(history: SimpleNamespace) -> None:
    h = history
    dry = CliRunner().invoke(app, ["dev", "acceptance", "run", "--harness", "codex", "--affected", "--dry-run",
                                   "--repo", str(h.repo)])
    assert dry.exit_code == 0, dry.output
    lines = dry.stdout.splitlines()
    assert any(line.startswith("S2 ") and line.endswith(f"since {h.c1[:12]} ({h.names.full})") for line in lines)
    assert any(line.startswith("S4 ") and "never met its threshold" in line for line in lines)
    assert f"not run (not affected by the changes since {h.c2[:12]} ({h.names.part})): S1" in lines
    assert f"not run (not affected by the changes since {h.c3[:12]} ({h.names.qualify})): S3" in lines
    assert "planned: 2 scenario(s), 4 session(s) without re-runs" in lines


# -- touches globs ---------------------------------------------------------------------------------------------------


def test_every_touches_glob_and_global_touch_matches_a_tracked_file() -> None:
    assert selection.dead_touches(REPO_ROOT) == {}


def test_a_renamed_touched_file_leaves_a_dead_glob(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    write_scenario(repo, "S01-a", touches=[RECIPE, "recipes/mosfet/*.yaml"])
    git(repo, "init", "-q")
    commit_all(repo, "base")
    own = "tests/acceptance/scenarios/S01-a.yaml"
    dead = selection.dead_touches(repo)
    assert own not in dead and "AGENTS.md" in dead["GLOBAL_TOUCHES"]  # this bare repository has no AGENTS.md
    git(repo, "mv", RECIPE, "recipes/basic/contact_renamed.yaml")  # staged: the index no longer has the old path
    assert selection.dead_touches(repo)[own] == [RECIPE]
    (repo / RECIPE).write_text("untracked\n", encoding="utf-8")  # an untracked file does not count
    assert selection.dead_touches(repo)[own] == [RECIPE]
    (repo / "AGENTS.md").write_text("x\n", encoding="utf-8")
    commit_all(repo, "agents")
    assert "AGENTS.md" not in selection.dead_touches(repo)["GLOBAL_TOUCHES"]


def test_no_scenario_touches_the_generated_card_index() -> None:
    """The card index is generated from every card and recipe: a touch on it selected a scenario for any card change;
    its generator stands in for a change of the index's format."""
    for path in scenario_files(REPO_ROOT):
        touches = load_scenario(path).touches
        assert not any(selection.glob_matches(CARD_INDEX, glob) for glob in touches), path.name
    assert (REPO_ROOT / INDEX_GENERATOR).is_file()
