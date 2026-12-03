"""``b1500 dev gate [--quick]`` and ``b1500 dev regen`` (``devtools/gate.py``; v3 plan §3.3, D30-12).

- the gate runs every step in order, also after a failure, with one PASS/FAIL line per step and a summary; on
  GitHub Actions each step is a log group and a failed step an error annotation; Ctrl-C stops the remaining steps
  (exit 130), a step that cannot start fails, the command refuses without ``uv`` (exit 2);
- ``--quick`` runs the parallel tests of the core folders and every check, nothing else;
- regen runs every generator in dependency order, each also after another failed; on a copy of the clone it
  rewrites each stale generated file, a second run writes nothing and every ``--check`` is clean afterwards.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from typer.testing import CliRunner

from b1500_test_agent.adapters.cli import app
from b1500_test_agent.deploy import harness, sync_harness
from b1500_test_agent.devtools import coverage, gate
from b1500_test_agent.devtools.skills import index as card_index

ROOT = Path(__file__).resolve().parents[2]
runner = CliRunner()


class FakeRun:
    """Records each step's command line; fails the named steps with exit 1 (or raises their exception)."""

    def __init__(self, fail: dict[str, int | BaseException] | None = None) -> None:
        self.fail = fail or {}
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, argv: Sequence[str], cwd: Path) -> int:
        assert cwd == ROOT
        self.calls.append(tuple(argv))
        name = next(step.name for step in (*gate.STEPS, *gate.QUICK_STEPS) if step.argv == tuple(argv))
        outcome = self.fail.get(name, 0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _clock() -> object:
    ticks = iter(range(1000))
    return lambda: float(next(ticks))


def test_every_step_runs_after_a_failure_with_one_line_each() -> None:
    run, said = FakeRun({"wall-clock tests": 1, "ruff": 3}), []
    report = gate.run_gate(ROOT, run, said.append, clock=_clock())  # type: ignore[arg-type]
    assert run.calls == [step.argv for step in gate.STEPS]
    assert not report.ok and gate.exit_code(report) == 1
    assert [(r.name, r.status) for r in report.steps] == [
        (s.name, "FAIL" if s.name in ("wall-clock tests", "ruff") else "PASS") for s in gate.STEPS]
    summary = said[-1].splitlines()
    assert summary[0] == "gate summary:" and len(summary) == len(gate.STEPS) + 2
    assert summary[-1].startswith("gate: FAIL (10 passed, 2 failed;")
    for line, step in zip(summary[1:-1], gate.STEPS, strict=True):
        assert line.split()[0] in ("PASS", "FAIL") and line.split()[1] == step.name.split()[0]
        assert step.command in line
    assert any(line.startswith("FAIL") and line.endswith("(exit 3)") for line in summary)
    step_lines = [text for text in said[:-1] if text.startswith(("PASS ", "FAIL "))]
    assert step_lines == summary[1:-1]  # the same line right after each step
    assert not any(text.startswith("::") for text in said)  # no GitHub commands outside GitHub Actions


def test_on_github_actions_each_step_is_a_log_group_and_a_failure_an_annotation() -> None:
    said: list[str] = []
    report = gate.run_gate(ROOT, FakeRun({"doctor": 1}), said.append, environ={"GITHUB_ACTIONS": "true"},
                           clock=_clock())  # type: ignore[arg-type]
    assert not report.ok
    groups = [text for text in said if text.startswith("::group::")]
    assert groups == [f"::group::{s.name}: {s.command}" for s in gate.STEPS]
    assert said.count("::endgroup::") == len(gate.STEPS)
    for index, text in enumerate(said):
        if text == "::endgroup::":
            assert said[index + 1].startswith(("PASS ", "FAIL "))  # the verdict line stays outside the group
    errors = [text for text in said if text.startswith("::error")]
    assert errors == ["::error title=gate step doctor failed::uv run b1500 doctor (exit 1)"]


def test_a_passing_gate_exits_0_and_says_pass() -> None:
    said: list[str] = []
    report = gate.run_gate(ROOT, FakeRun(), said.append, clock=_clock())  # type: ignore[arg-type]
    assert report.ok and gate.exit_code(report) == 0
    assert said[-1].splitlines()[-1].startswith(f"gate: PASS ({len(gate.STEPS)} passed, 0 failed;")


def test_ctrl_c_stops_the_remaining_steps_and_a_step_that_cannot_start_fails() -> None:
    said: list[str] = []
    run = FakeRun({"rehearsal": KeyboardInterrupt(), "tests": OSError("no such file")})
    report = gate.run_gate(ROOT, run, said.append, clock=_clock())  # type: ignore[arg-type]
    assert [r.name for r in report.steps] == ["tests", "wall-clock tests", "rehearsal"]
    assert report.interrupted and not report.ok and gate.exit_code(report) == gate.INTERRUPTED == 130
    assert report.steps[0].detail == "could not start: no such file" and report.steps[0].code is None
    assert report.steps[2].status == "FAIL" and report.steps[2].detail == "interrupted"
    assert said[-1].splitlines()[-1].startswith(
        f"gate: INTERRUPTED (1 passed, 2 failed, {len(gate.STEPS) - 3} not run;")


def test_quick_runs_the_core_test_folders_and_every_check() -> None:
    run, said = FakeRun(), []
    report = gate.run_gate(ROOT, run, said.append, quick=True, clock=_clock())  # type: ignore[arg-type]
    assert report.ok and report.quick and run.calls == [step.argv for step in gate.QUICK_STEPS]
    tests, *checks = gate.QUICK_STEPS
    assert tuple(checks) == gate.STEPS[3:] == gate.CHECKS
    parallel = gate.STEPS[0].argv
    assert tests.argv[:len(parallel)] == parallel  # same selection and workers as the gate's parallel step
    folders = tests.argv[len(parallel):]
    assert folders == ("tests/unit", "tests/sim", "tests/safety", "tests/wgfmu_abi")
    assert all((ROOT / folder).is_dir() for folder in folders)
    assert said[0].startswith("gate --quick:") and said[-1].splitlines()[0] == "gate --quick summary:"


def test_the_cli_refuses_without_uv_and_exits_with_the_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate.shutil, "which", lambda name: None)
    refused = runner.invoke(app, ["dev", "gate"])
    assert refused.exit_code == 2 and "uv is not on PATH" in refused.output
    calls: list[tuple[str, ...]] = []

    def fake_runner() -> gate.StepRunner:
        def run(argv: Sequence[str], cwd: Path) -> int:
            calls.append(tuple(argv))
            return 1 if argv[-1] == "status" else 0
        return run

    monkeypatch.setattr(gate, "uv_runner", fake_runner)
    result = runner.invoke(app, ["dev", "gate", "--quick"])
    assert result.exit_code == 1 and calls == [step.argv for step in gate.QUICK_STEPS]
    assert "FAIL  manual status" in result.output and "gate: FAIL" in result.output


def test_the_uv_runner_runs_the_step_with_uv_from_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: list[tuple[list[str], Path]] = []

    def fake_subprocess_run(argv: list[str], *, cwd: Path, check: bool) -> subprocess.CompletedProcess[bytes]:
        seen.append((argv, cwd))
        return subprocess.CompletedProcess(argv, 4)

    monkeypatch.setattr(gate.shutil, "which", lambda name: f"/opt/uv/bin/{name}")
    monkeypatch.setattr(gate.subprocess, "run", fake_subprocess_run)
    assert gate.uv_runner()(("uv", "run", "ruff", "check"), tmp_path) == 4
    assert seen == [(["/opt/uv/bin/uv", "run", "ruff", "check"], tmp_path)]


# -- regen -----------------------------------------------------------------------------------------------------------


def test_regen_runs_every_generator_in_order_also_after_a_problem(tmp_path: Path) -> None:
    order: list[str] = []

    def make(name: str, *, fail: bool = False, written: tuple[str, ...] = ()) -> gate.Generator:
        def generate(root: Path) -> gate.RegenItem:
            order.append(name)
            if fail:
                raise ValueError("broken card")
            return gate.RegenItem(name=name, files=[f"{name}.md"], written=list(written))
        return generate

    generators = [("a", make("a", written=("a.md",))), ("b", make("b", fail=True)), ("c", make("c"))]
    report = gate.regen(tmp_path, generators)
    assert order == ["a", "b", "c"] and not report.ok and report.changed == ["a.md"]
    text = gate.format_regen(report)
    assert "regen a: wrote a.md" in text and "regen b: PROBLEM: ValueError: broken card" in text
    assert "regen c: unchanged (c.md)" in text and text.endswith("regen: PROBLEMS (1 file(s) changed)")
    assert [name for name, _ in gate.GENERATORS] == ["gen-index", "coverage", "sync-harness", "harness examples"]


@pytest.fixture(scope="module")
def pristine(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The committed files the generators read and write, copied once (no git, no ``config/local/``; of ``tests/``
    only the test modules, whose test names ``docs/coverage.md`` cites, without ``tests/fixtures/``)."""
    root = tmp_path_factory.mktemp("regen") / "clone"

    def ignore(folder: str, names: list[str]) -> set[str]:
        return {n for n in names if n in ("__pycache__", "local") or n.endswith((".pyc", ".lock"))}

    def python_only(folder: str, names: list[str]) -> set[str]:
        return {n for n in names if n in ("__pycache__", "fixtures") or ((Path(folder) / n).is_file()
                                                                         and not n.endswith(".py"))}

    for rel in (".agents", ".claude", "recipes", "config", "validation", "src/b1500_test_agent", "docs"):
        shutil.copytree(ROOT / rel, root / rel, ignore=ignore)
    shutil.copytree(ROOT / "tests", root / "tests", ignore=python_only)
    for rel in ("README.md", "AGENTS.md", "CLAUDE.md", ".codex/config.example.toml", ".mcp.example.json"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / rel, root / rel)
    return root


def _clone(pristine: Path, tmp_path: Path) -> Path:
    root = tmp_path / "clone"
    shutil.copytree(pristine, root)
    return root


def test_regen_rewrites_every_stale_generated_file_and_a_second_run_writes_nothing(pristine: Path,
                                                                                    tmp_path: Path) -> None:
    root = _clone(pristine, tmp_path)
    first = gate.regen(root)
    assert first.ok and first.changed == [], gate.format_regen(first)  # the committed files are current
    stale = [card_index.INDEX_REL, card_index.QUESTIONS_REL, coverage.COVERAGE_REL,
             f"{sync_harness.MIRROR_DIR}/b1500-test/SKILL.md", *(t.example for t in harness.TARGETS.values())]
    for rel in stale:
        path = root / rel
        path.write_text(path.read_text(encoding="utf-8") + "\nhand edit\n", encoding="utf-8")
    planted = root / sync_harness.MIRROR_DIR / "b1500-test" / "planted.md"
    planted.write_text("not from the source\n", encoding="utf-8")
    second = gate.regen(root)
    assert second.ok, gate.format_regen(second)
    assert sorted(second.changed) == sorted([*stale, planted.relative_to(root).as_posix()])
    third = gate.regen(root)
    assert third.ok and third.changed == [] and gate.format_regen(third).endswith("every generated file up to date")
    assert card_index.gen_index(root, check=True).ok and coverage.coverage(root, check=True).ok
    assert sync_harness.check(root).ok and not planted.exists()
    for target in harness.TARGETS.values():
        template = (root / target.template).read_text(encoding="utf-8")
        assert (root / target.example).read_text(encoding="utf-8") == harness.render(target, template, None)
        assert not (root / target.output).exists()  # the machine-specific configs are never written


def test_the_regen_cli_reports_and_exits_1_on_a_problem(pristine: Path, tmp_path: Path) -> None:
    root = _clone(pristine, tmp_path)
    ok = runner.invoke(app, ["dev", "regen", "--root", str(root)])
    assert ok.exit_code == 0 and ok.output.strip().endswith("regen: every generated file up to date")
    (root / harness.TARGETS["codex"].template).unlink()
    broken = runner.invoke(app, ["dev", "regen", "--root", str(root)])
    assert broken.exit_code == 1 and "regen harness examples: PROBLEM: config/harness/codex.config.toml: missing" in \
        broken.output
