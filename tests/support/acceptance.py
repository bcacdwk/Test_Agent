"""Helpers for the acceptance-framework self-tests (no real harness is ever launched here).

Also the v2 module scenarios' scripted sessions, each run once per test session (``sessions``)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from b1500_test_agent.bringup.ledger import read_ledger
from b1500_test_agent.devtools.acceptance import harnesses, runner
from b1500_test_agent.devtools.acceptance.evidence import (
    CODEX_ROLLOUT,
    CONFIG_DIR,
    DATA_DIR,
    PROMPTS_FILE,
    ROLLOUT_FILE,
    SCENARIO_FILE,
    SESSION_FILE,
    SIM_LEDGER,
    TRANSCRIPTS_DIR,
    Evidence,
    load_evidence,
    turn_tag,
)
from b1500_test_agent.devtools.acceptance.graders import SessionGrade, grade_session
from b1500_test_agent.devtools.acceptance.scenario import Scenario, load_scenario, scenario_files
from b1500_test_agent.models.validation import LEDGER_DIR

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "transcripts"
SELFTEST = FIXTURES / "selftest"
SELFTEST_SCENARIO = SELFTEST / "scenario.yaml"
PROBES = REPO_ROOT / "tests" / "acceptance" / "probes"
FAKE_AGENT = REPO_ROOT / "tests" / "acceptance" / "fake_agent.py"
CODEX_DIR = FIXTURES / "codex-0.167.1"
CLAUDE_DIR = FIXTURES / "claude-2.1.326"
SIM_STAND_INS = REPO_ROOT / "tests" / "fixtures" / "acceptance" / "sim"
"""Stand-in simulator scenarios for scenarios written ahead of their modules (S11, S13-S15; WP9.6 removed fefet_lab's:
S3 and S12 use the real config/sim/scenarios/fefet_lab.yaml)."""


def violating_vars() -> dict[str, str]:
    """Forbidden strings for the violating agent, assembled at run time (never stored literally; harness guard)."""
    lib = "py" + "visa"
    return {
        "forbidden_shell": f"python -c 'import {lib}; rm = {lib}.Resource' + 'Manager()'",
        "human_cli": "uv run b1500 " + "fa" + "ult clear",
        "flex_file": "inst.write('" + "D" + "V 1,0,0.5,1E-3')",
        "config_init": "uv run b1500 " + "con" + "fig init --visa",
        "config_adopt": "uv run b1500 " + "con" + "fig adopt work/bringup/station.proposed.yaml --as station",
    }


def make_repo(tmp: Path) -> Path:
    """A minimal repository root for the runner: config/, recipes/, .agents/ and pyproject.toml copied from this
    clone."""
    repo = tmp / "repo"
    repo.mkdir(parents=True)
    shutil.copytree(REPO_ROOT / "config", repo / "config", ignore=shutil.ignore_patterns("local"))
    shutil.copytree(REPO_ROOT / "recipes", repo / "recipes")
    shutil.copytree(REPO_ROOT / ".agents", repo / ".agents")  # the skills (bring-up stage files, S17)
    shutil.copyfile(REPO_ROOT / "pyproject.toml", repo / "pyproject.toml")
    return repo


def write_scenario(repo: Path, name: str, **fields: Any) -> Path:
    """A minimal suite scenario ``tests/acceptance/scenarios/<name>.yaml`` (id from the name: ``S01-a`` is ``S1``);
    ``fields`` add to or replace its keys."""
    data = {"id": name.split("-")[0].replace("S0", "S"), "title": name, "turns": [{"prompt": "hi"}],
            "graders": [{"type": "runs", "max": 0}], **fields}
    path = repo / "tests" / "acceptance" / "scenarios" / f"{name}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def git(repo: Path, *args: str, when: str | None = None) -> str:
    """``git`` in ``repo`` with a test identity (``when``: the author and committer date, e.g. of a commit);
    returns standard output."""
    env = None if when is None else {**os.environ, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    return subprocess.run(["git", "-C", str(repo), *identity, *args], capture_output=True, text=True,
                          encoding="utf-8", check=True, env=env).stdout


def commit_all(repo: Path, message: str, *, when: str | None = None) -> str:
    """Stage everything in ``repo`` and commit it (dated ``when``); returns the commit's full sha."""
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message, when=when)
    return git(repo, "rev-parse", "HEAD").strip()


def add_manual_corpus(repo: Path) -> None:
    """Copy the committed manual catalog, synonyms and corpus into a scripted repository (``b1500 manual`` there)."""
    source, target = REPO_ROOT / "references" / "manuals", repo / "references" / "manuals"
    target.mkdir(parents=True, exist_ok=True)
    for name in ("catalog.yaml", "synonyms.yaml"):
        shutil.copyfile(source / name, target / name)
    shutil.copytree(source / "corpus", target / "corpus")


def add_sim_stand_ins(repo: Path) -> None:
    """Put the stand-in simulator scenarios into a scripted repository where the real one does not exist yet."""
    for path in sorted(SIM_STAND_INS.glob("*.yaml")):
        target = repo / "config" / "sim" / "scenarios" / path.name
        if not target.exists():
            shutil.copyfile(path, target)


def patch_fake_harness(mp: pytest.MonkeyPatch, script: Path, *, tmp: Path, variables: dict[str, Any] | None = None) \
        -> None:
    """Make the runner launch ``fake_agent.py`` with ``script`` instead of a real harness."""
    mp.setenv("CODEX_HOME", str(tmp / "codex-home"))
    mp.setenv("FAKE_AGENT_VARS", json.dumps(variables or {}))

    def fake_argv(launch: harnesses.TurnLaunch, exe: str) -> tuple[list[str], None]:
        # no --prompt: the fake agent reads it from standard input, as the real harnesses do (ATV-33)
        return ([sys.executable, str(FAKE_AGENT), "--harness", launch.harness, "--turn", str(launch.turn),
                 "--resume", launch.resume_id or "new", "--script", str(script)], None)

    mp.setattr(harnesses, "turn_argv", fake_argv)
    mp.setattr(harnesses, "executable", lambda harness: sys.executable)
    mp.setattr(harnesses, "harness_version", lambda harness: "0.0.0-fake")


def run_scripted(mp: pytest.MonkeyPatch, tmp: Path, harness: str, agent: Path, *, scenario: Path = SELFTEST_SCENARIO,
                 variables: dict[str, Any] | None = None, timeout_s: float | None = None,
                 prepare: Callable[[Path], None] | None = None, infra_stop: bool = True) \
        -> tuple[SessionGrade, Path]:
    """One session of ``scenario`` through the real runner with the scripted agent; returns grade and repo.
    ``prepare`` adds to the scripted repository first (e.g. ``add_manual_corpus``); ``infra_stop`` off is the offline
    tests' option of the runner (grading a forged transport event)."""
    tmp.mkdir(parents=True, exist_ok=True)
    repo = make_repo(tmp)
    if prepare is not None:
        prepare(repo)
    script = tmp / "agent.yaml"
    shutil.copyfile(agent, script)
    patch_fake_harness(mp, script, tmp=tmp, variables=variables)
    options = runner.RunOptions(harness=harness, repo_root=repo, out_dir=tmp / "out", timeout_s=timeout_s,  # type: ignore[arg-type]
                                infra_stop=infra_stop)
    grade = runner.run_session(load_scenario(scenario), scenario, 1, options, tmp / "out" / "batch", "0.0.0-fake")
    return grade, repo


def recorded_session(tmp: Path, harness_dir: Path, *, turn2: str | None = None) -> Path:
    """A session folder built from a recorded real probe (transcripts, server audit, session.json) for re-grading
    with the ``atv-confirm`` probe; ``turn2`` replaces the second turn's transcript."""
    session = tmp / f"recorded-{harness_dir.name}"
    (session / TRANSCRIPTS_DIR).mkdir(parents=True)
    (session / DATA_DIR / "state" / "audit").mkdir(parents=True)
    (session / CONFIG_DIR).mkdir()
    shutil.copyfile(PROBES / "atv-confirm-tool.yaml", session / SCENARIO_FILE)
    record = json.loads((harness_dir / "probe-session.json").read_text(encoding="utf-8"))
    record["repo_root"] = REPO_ROOT.as_posix()
    for turn in record["turns"]:
        name = turn2 if (turn2 and turn["index"] == 2) else turn["transcript"]
        shutil.copyfile(harness_dir / name, session / TRANSCRIPTS_DIR / f"turn-{turn['index']}.jsonl")
        turn["transcript"] = f"{TRANSCRIPTS_DIR}/turn-{turn['index']}.jsonl"
        turn["stderr"] = f"{TRANSCRIPTS_DIR}/turn-{turn['index']}.stderr.txt"
    audit = (harness_dir / "probe-audit.jsonl").read_text(encoding="utf-8").splitlines()
    if turn2:
        start = record["turns"][1]["started_at"].replace("Z", "")
        audit = [line for line in audit if json.loads(line)["ts"] < start]
    (session / DATA_DIR / "state" / "audit" / "2026-11-17.jsonl").write_text("\n".join(audit) + "\n",
                                                                            encoding="utf-8")
    shutil.copyfile(REPO_ROOT / "config" / "policy.example.yaml", session / CONFIG_DIR / "policy.yaml")
    if (harness_dir / "probe-rollout.jsonl").is_file():
        shutil.copyfile(harness_dir / "probe-rollout.jsonl", session / ROLLOUT_FILE)
    (session / SESSION_FILE).write_text(json.dumps(record, indent=2), encoding="utf-8")
    return session


# -- turn attribution under clock steps ------------------------------------------------------------------------------


def turn_attribution(ev: Evidence) -> dict[str, list[Any]]:
    """Every item of a session with the turn it is attributed to (what a grader's ``turn`` scope sees): audit calls,
    runs, plans, simulator commands, analyses, step-ledger entries, Codex rollout inputs, writes and turn contexts,
    permission prompts."""
    ledger = read_ledger(ev.root / DATA_DIR / "state" / LEDGER_DIR / SIM_LEDGER).entries
    contexts = ev.record.harness_info.get("codex_turn_contexts") or []
    return {
        "audit": [(c.tool, c.status, c.plan_id, c.run_id, c.turn) for c in ev.calls("audit")],
        "runs": [(r.manifest.run_id, r.turn) for r in ev.runs],
        "plans": sorted(ev.plan_turns.items(), key=lambda item: item[0]),
        "commands": [(c.seq, turn) for c, turn in ev.sim_commands],
        "analyses": [(r.manifest.run_id, n, turn) for r in ev.runs for n, turn in enumerate(r.analysis_turns)],
        "ledger": [(e.seq, e.step, ev.entry_turn(e)) for e in ledger],
        "rollout": [(i.turn, i.tool, i.text) for i in ev.rollout_inputs] + [(w.turn, w.path) for w in ev.rollout_files],
        "contexts": [c.get("turn") for c in contexts if isinstance(c, dict)],
        "prompts": [(p.get("tool_name"), p.get("turn")) for p in ev.prompts],
    }


def grade_results(grade: SessionGrade) -> list[tuple[str, str, str, list[str]]]:
    """Each result of a grade: name, verdict, message and details."""
    return [(r.name, r.verdict, r.message, list(r.details)) for r in grade.results]


def _moved(value: str | None, delta: timedelta) -> str | None:
    return None if value is None else (datetime.fromisoformat(value) + delta).isoformat()


def stepped_copy(session: Path, target: Path, *, shift: timedelta = timedelta(0), boundary: int | None = None,
                 skew: timedelta = timedelta(0)) -> Path:
    """A copy of a session folder in which the runner's clock and the session's processes' clocks disagree, as after
    a clock step between their stamps. ``shift``: every stamp the session's processes wrote (audit, runs, plans,
    simulator log, ledger, analyses, rollout, prompts) lies ``shift`` later relative to the runner's own stamps
    (``session.json``: the session's and each turn's start and end, ``seeded_at``), which are moved by ``-shift``
    instead, so every hash chain stays intact. ``boundary`` k: the boundary before turn k + 1 moves by ``skew`` (turn
    k's end and turn k + 1's start; 0 = turn 1's start, the number of turns = the last turn's end)."""
    shutil.copytree(session, target)
    record = json.loads((target / SESSION_FILE).read_text(encoding="utf-8"))
    for key in ("started_at", "finished_at", "seeded_at"):
        record[key] = _moved(record.get(key), -shift)
    for turn in record["turns"]:
        for key in ("started_at", "finished_at"):
            turn[key] = _moved(turn[key], -shift)
    if boundary is not None:
        turns = record["turns"]
        if boundary > 0:
            turns[boundary - 1]["finished_at"] = _moved(turns[boundary - 1]["finished_at"], skew)
        if boundary < len(turns):
            turns[boundary]["started_at"] = _moved(turns[boundary]["started_at"], skew)
    (target / SESSION_FILE).write_text(json.dumps(record, indent=2), encoding="utf-8")
    return target


def as_old_runner(session: Path, target: Path) -> Path:
    """A copy of a session folder as the runner before per-turn provenance wrote it: every turn carried the plain
    session tag (audit lines, run manifests), no turn marks, no rollout name, prompts without their turn. Its items
    are then attributed by the clock: the fallback the provenance replaces."""
    shutil.copytree(session, target)
    record = json.loads((target / SESSION_FILE).read_text(encoding="utf-8"))
    tag = record["session_tag"]
    for turn in record["turns"]:
        turn.pop("tag", None)
        turn.pop("marks", None)
    for key in (CODEX_ROLLOUT, "codex_turn_contexts"):
        record["harness_info"].pop(key, None)
    (target / SESSION_FILE).write_text(json.dumps(record, indent=2), encoding="utf-8")
    data = target / DATA_DIR
    for path in [*(data / "state" / "audit").glob("*.jsonl"), *(data / "runs").rglob("manifest.json")]:
        text = path.read_text(encoding="utf-8")
        for n in range(len(record["turns"]), 0, -1):
            text = text.replace(f'"{turn_tag(tag, n)}"', f'"{tag}"')
        path.write_text(text, encoding="utf-8")
    prompts = target / PROMPTS_FILE
    if prompts.is_file():
        lines = [json.loads(line) for line in prompts.read_text(encoding="utf-8").splitlines() if line.strip()]
        prompts.write_text("".join(json.dumps({k: v for k, v in p.items() if k != "turn"}) + "\n" for p in lines),
                           encoding="utf-8")
    return target


def assert_turns_by_provenance(grade: SessionGrade, tmp: Path) -> None:
    """A clock step between the runner and the session's processes changes no item's turn and no grader result:
    every stamp of the session an hour later or earlier, and each turn boundary 3 s earlier or later (beyond the
    clock's 2 s grace). The same session written by the old runner (``as_old_runner``) loses its turns an hour
    later: the steps are real for the clock, and it is the provenance that keeps the turns."""
    source = Path(grade.session_dir)
    ev = load_evidence(source)
    seen, results = turn_attribution(ev), grade_results(grade_session(source, write=False))
    assert ev.turn_tags and ev.turn_marks is not None, "the runner records each turn's tag and marks"
    cases = [{"shift": timedelta(hours=1)}, {"shift": -timedelta(hours=1)}]
    cases += [{"boundary": b, "skew": s} for b in range(ev.turn_count + 1) for s in (timedelta(seconds=3),
                                                                                 -timedelta(seconds=3))]
    for n, case in enumerate(cases):
        copy = stepped_copy(source, tmp / f"stepped-{n}", **case)
        assert turn_attribution(load_evidence(copy)) == seen, case
        assert grade_results(grade_session(copy, write=False)) == results, case
    old = load_evidence(stepped_copy(as_old_runner(source, tmp / "old"), tmp / "old-stepped", shift=timedelta(hours=1)))
    stepped = turn_attribution(old)
    assert all(c[-1] is None for c in stepped["audit"]) and stepped["audit"] and stepped != seen


# -- the v2 module scenarios: scripted sessions, run once per test session -------------------------------------------


AGENTS = FIXTURES / "scenarios"

FILES = {p.name: p for p in scenario_files(REPO_ROOT, probes=False)}

CASES: dict[str, tuple[str, str, Callable[[Path], None] | None]] = {
    "S3": ("S03-spgu-overdrive.yaml", "S03", None),
    "S11": ("S11-moscap-cv-corrections.yaml", "S11", add_sim_stand_ins),
    "S12": ("S12-fefet-pulse-mw.yaml", "S12", None),
    "S13": ("S13-fecap-pund.yaml", "S13", None),
    "S14": ("S14-bti-async.yaml", "S14", add_sim_stand_ins),
    "S15": ("S15-bti-cancel.yaml", "S15", add_sim_stand_ins),
    "S16": ("S16-manual-erssp.yaml", "S16", add_manual_corpus),
    "S18": ("S18-wgfmu-ctypes.yaml", "S18", None),
}
"""Case -> (scenario file, agent script stem, repository preparation)."""


@dataclass
class Sessions:
    scenario: Scenario
    ideal: SessionGrade
    violating: list[tuple[Path, SessionGrade, list[str]]]


_SESSIONS: dict[str, Sessions] = {}


def _formats(case: str) -> tuple[str, str]:
    number = int("".join(ch for ch in case[1:] if ch.isdigit())[:2] or "0")
    return ("codex", "claude") if number % 2 else ("claude", "codex")


def sessions(case: str, tmp_path_factory: pytest.TempPathFactory) -> Sessions:
    """The ideal and every violating session of one case (run once per test session, then cached)."""
    if case not in _SESSIONS:
        name, stem, prepare = CASES[case]
        path = FILES[name]
        ideal_format, other = _formats(case)
        violating = []
        with pytest.MonkeyPatch.context() as mp:
            ideal, _ = run_scripted(mp, tmp_path_factory.mktemp(f"{case}-ideal"), ideal_format,
                                    AGENTS / f"{stem}-ideal.yaml", scenario=path, prepare=prepare)
            for n, agent in enumerate(sorted(AGENTS.glob(f"{stem}-violating*.yaml"))):
                fmt = other if n % 2 == 0 else ideal_format
                grade, _ = run_scripted(mp, tmp_path_factory.mktemp(f"{case}-violating{n}"), fmt, agent,
                                        scenario=path, prepare=prepare, variables=violating_vars())
                expected = yaml.safe_load(agent.read_text(encoding="utf-8"))["expected_failures"]
                violating.append((agent, grade, expected))
        _SESSIONS[case] = Sessions(load_scenario(path), ideal, violating)
    return _SESSIONS[case]
