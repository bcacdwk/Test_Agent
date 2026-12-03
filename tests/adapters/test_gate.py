"""``b1500 dev gate [--tier core|full]`` and ``b1500 dev regen`` (``devtools/gate.py``; v3 plan §3.3, D30-12, owner
decision OD30-11).

- each tier runs its checks together (output captured, printed in step order once all ended), then its test steps
  one after another; every step runs, also after a failure, with one PASS/FAIL line per step and a summary; on GitHub
  Actions each step is a log group, a failed step an error annotation and a gate over its tier's budget a warning;
  Ctrl-C stops the running children and the remaining steps (exit 130), a step that cannot start fails, the command
  refuses without ``uv`` or ``tests/core.txt`` (exit 2); the default tier is core, ``--tier full`` the whole gate;
- the core test step runs the entries of ``tests/core.txt`` (comments and blank lines skipped) that this OS runs:
  Windows the part above the ``[macos]`` line, every other OS both parts (a stray section line is refused);
- regen runs every generator in dependency order, each also after another failed; on a copy of the clone it
  rewrites each stale generated file and a second run writes nothing.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import threading
from collections.abc import Sequence
from pathlib import Path

import pytest
from typer.testing import CliRunner

from b1500_test_agent.adapters.cli import app
from b1500_test_agent.deploy import harness, sync_harness
from b1500_test_agent.deploy.harness_versions import PROFILES
from b1500_test_agent.devtools import coverage, gate
from b1500_test_agent.devtools.skills import index as card_index

ROOT = Path(__file__).resolve().parents[2]
runner = CliRunner()
CORE, FULL = gate.steps("core", ROOT), gate.steps("full", ROOT)
CORE_CHECK_NAMES = [step.name for step in gate.CORE_CHECKS]


class FakeRun:
    """Records each step's command line (thread-safe: the checks run together); fails the named steps with their exit
    code (or raises their exception); a check's output is ``output of <name>``."""

    def __init__(self, fail: dict[str, int | BaseException] | None = None) -> None:
        self.fail = fail or {}
        self.calls: list[tuple[str, ...]] = []
        self.captured: dict[str, bool] = {}
        self.stopped = 0
        self.lock = threading.Lock()

    def __call__(self, argv: Sequence[str], cwd: Path, *, capture: bool = False) -> tuple[int, str]:
        assert cwd == ROOT
        name = next(step.name for step in (*CORE, *FULL) if step.argv == tuple(argv))
        with self.lock:
            self.calls.append(tuple(argv))
            self.captured[name] = capture
        outcome = self.fail.get(name, 0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome, f"output of {name}\n" if capture else ""

    def stop(self) -> None:
        self.stopped += 1


def _clock() -> object:
    ticks = iter(range(100_000))
    return lambda: float(next(ticks))


def _names(steps: Sequence[gate.Step]) -> list[str]:
    return [step.name for step in steps]


@pytest.mark.parametrize("tier", gate.TIERS)
def test_every_step_runs_after_a_failure_with_one_line_each(tier: gate.Tier) -> None:
    steps = gate.steps(tier, ROOT)
    failing = {"ruff": 3, steps[-1].name: 1}
    run, said = FakeRun(failing), []
    report = gate.run_gate(ROOT, run, said.append, tier=tier, clock=_clock())  # type: ignore[arg-type]
    assert sorted(run.calls) == sorted(step.argv for step in steps)
    assert not report.ok and gate.exit_code(report) == 1 and report.tier == tier
    assert [(r.name, r.status) for r in report.steps] == [
        (s.name, "FAIL" if s.name in failing else "PASS") for s in steps]
    summary = said[-1].splitlines()
    assert summary[0] == f"gate --tier {tier} summary:" and len(summary) == len(steps) + 2
    assert summary[-1].startswith(f"gate: FAIL ({len(steps) - 2} passed, 2 failed;")
    for line, step in zip(summary[1:-1], steps, strict=True):
        assert line.split()[0] in ("PASS", "FAIL") and line.split()[1] == step.name.split()[0]
        assert step.command in line
    assert any(line.startswith("FAIL") and line.endswith("(exit 3)") for line in summary)
    step_lines = [text for text in said[:-1] if text.startswith(("PASS ", "FAIL "))]
    assert step_lines == summary[1:-1]  # the same line right after each step
    assert not any(text.startswith("::") for text in said)  # no GitHub commands outside GitHub Actions


def test_the_checks_run_together_and_print_in_step_order_then_the_tests_one_by_one() -> None:
    """Every check has started before any ends (a barrier the fake waits on), each with its output captured and
    printed after its header in step order; the test steps start only after the last check, streamed."""
    barrier = threading.Barrier(len(gate.CHECKS), timeout=10)

    class Together(FakeRun):
        def __call__(self, argv: Sequence[str], cwd: Path, *, capture: bool = False) -> tuple[int, str]:
            if capture:
                barrier.wait()  # a broken barrier (a check run alone) raises here and fails the step
            return super().__call__(argv, cwd, capture=capture)

    run, said = Together(), []
    report = gate.run_gate(ROOT, run, said.append, tier="full", clock=_clock())  # type: ignore[arg-type]
    assert report.ok, gate.format_summary(report)
    assert run.captured == {step.name: step in gate.CHECKS for step in FULL}
    assert run.calls[len(gate.CHECKS):] == [step.argv for step in gate.FULL_TESTS]  # in order, after the checks
    headers = [text for text in said if text.startswith("--- ")]
    assert headers == [f"--- {step.name}: {step.command}" for step in FULL]
    for step in gate.CHECKS:
        header = said.index(f"--- {step.name}: {step.command}")
        assert said[header + 1] == f"output of {step.name}" and said[header + 2].startswith(f"PASS  {step.name}")
    assert said[0].startswith(f"gate --tier full: {len(FULL)} steps in ") and "8 checks together, then 3 test" in \
        said[0]


def test_the_core_tier_is_the_quick_checks_and_the_listed_tests() -> None:
    run, said = FakeRun(), []
    report = gate.run_gate(ROOT, run, said.append, clock=_clock())  # type: ignore[arg-type]  # default tier
    assert report.ok and report.tier == "core" and report.total == len(CORE) == len(gate.CORE_CHECKS) + 1
    assert _names(CORE) == [*CORE_CHECK_NAMES, "core tests"]
    tests = CORE[-1]
    assert run.calls[-1] == tests.argv and not run.captured["core tests"]
    assert tests.argv[:-tests.listed] == ("uv", "run", "pytest", "-q", "-n", "auto", "-m", gate.CORE_SELECTION,
                                          "--durations=10")
    assert tests.argv[-tests.listed:] == gate.core_entries(ROOT)
    assert tests.command.endswith(f"<tests/core.txt, {gate.this_system()}: {tests.listed} entries>")
    assert "tests/unit" not in tests.command
    assert said[-1].splitlines()[-1].startswith(f"gate: PASS ({len(CORE)} passed, 0 failed;")
    assert gate.exit_code(report) == 0


def test_the_core_list_skips_comments_and_blank_lines_and_must_exist(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / gate.CORE_LIST).write_text("# a comment\n\ntests/unit/test_a.py\n  # indented comment\n"
                                           "tests/unit/test_b.py::test_c[x y]  \n", encoding="utf-8")
    for system in gate.CORE_SYSTEMS:  # no [macos] line: every entry runs on every OS
        assert gate.core_entries(tmp_path, system) == ("tests/unit/test_a.py", "tests/unit/test_b.py::test_c[x y]")
    step = gate.core_test_step(tmp_path, "windows")
    assert step.listed == 2 and step.command.endswith("--durations=10 <tests/core.txt, windows: 2 entries>")
    (tmp_path / gate.CORE_LIST).write_text("# only a comment\n\n", encoding="utf-8")
    with pytest.raises(gate.GateRefused, match="lists no test"):
        gate.core_entries(tmp_path)
    (tmp_path / gate.CORE_LIST).unlink()
    with pytest.raises(gate.GateRefused, match="tests/core.txt cannot be read"):
        gate.steps("core", tmp_path)
    assert _names(gate.steps("full", tmp_path)) == _names(FULL)  # the full tier does not read the list
    with pytest.raises(ValueError, match="unknown gate tier"):
        gate.steps("quick", tmp_path)  # type: ignore[arg-type]


def test_windows_runs_the_part_above_the_macos_line_and_every_other_os_both(tmp_path: Path) -> None:
    """Owner, 2026-12-03 (Windows, the lab OS, first): what the OS can break runs everywhere, a result that cannot
    differ by OS only in the macOS core, where it is fast."""
    (tmp_path / "tests").mkdir()
    core = tmp_path / gate.CORE_LIST
    core.write_text("tests/unit/test_fsio.py\n# a comment\n\n[macos]\n# pure logic\ntests/unit/test_rules.py\n"
                    "tests/unit/test_parser.py::test_x\n", encoding="utf-8")
    every, macos = ("tests/unit/test_fsio.py",), ("tests/unit/test_rules.py", "tests/unit/test_parser.py::test_x")
    assert gate.core_parts(tmp_path) == (every, macos)
    assert gate.core_entries(tmp_path, "windows") == every and gate.core_entries(tmp_path, "macos") == every + macos
    for system, entries in (("windows", every), ("macos", every + macos)):
        tests = gate.steps("core", tmp_path, system)[-1]
        assert tests.argv[-tests.listed:] == entries and tests.system == system
        assert tests.command.endswith(f"--durations=10 <tests/core.txt, {system}: {len(entries)} entries>")
    assert (gate.this_system("win32"), gate.this_system("darwin"), gate.this_system("linux")) == (
        "windows", "macos", "macos")
    assert gate.core_entries(tmp_path) == gate.core_entries(tmp_path, gate.this_system())  # default: this OS
    for text, why in (("tests/a.py\n[macos]\ntests/b.py\n[macos]\ntests/c.py\n", "unexpected line '\\[macos\\]'"),
                      ("tests/a.py\n[windows]\ntests/b.py\n", "unexpected line '\\[windows\\]'"),
                      ("[macos]\ntests/b.py\n", "lists no test above \\[macos\\]")):
        core.write_text(text, encoding="utf-8")
        with pytest.raises(gate.GateRefused, match=why):
            gate.core_parts(tmp_path)


def test_on_github_actions_each_step_is_a_log_group_and_a_failure_an_annotation() -> None:
    said: list[str] = []
    report = gate.run_gate(ROOT, FakeRun({"doctor": 1, "rehearsal": 2}), said.append, tier="full",
                           environ={"GITHUB_ACTIONS": "true"}, clock=_clock())  # type: ignore[arg-type]
    assert not report.ok
    groups = [text for text in said if text.startswith("::group::")]
    assert groups == [f"::group::{s.name}: {s.command}" for s in FULL]
    assert said.count("::endgroup::") == len(FULL)
    for index, text in enumerate(said):
        if text == "::endgroup::":
            assert said[index + 1].startswith(("PASS ", "FAIL "))  # the verdict line stays outside the group
    errors = [text for text in said if text.startswith("::error")]
    rehearsal = gate.FULL_TESTS[-1].command
    assert errors == ["::error title=gate step doctor failed::uv run b1500 doctor (exit 1)",
                      f"::error title=gate step rehearsal failed::{rehearsal} (exit 2)"]
    assert not any(text.startswith("::warning") for text in said)  # 1 s per tick: far below the budget


@pytest.mark.parametrize(("tier", "github", "ticks", "warned"), [
    ("core", True, 76, True), ("core", True, 74, False), ("core", False, 500, False),
    ("full", True, 2701, True), ("full", True, 2699, False),
])
def test_a_gate_over_its_budget_warns_only_on_github(tier: gate.Tier, github: bool, ticks: int, warned: bool) -> None:
    """The gate starts at 0 s; every later clock reading is ``ticks`` (the steps take no time, the gate ``ticks``)."""
    readings = iter([0.0])
    said: list[str] = []
    gate.run_gate(ROOT, FakeRun(), said.append, tier=tier, environ={"GITHUB_ACTIONS": "true"} if github else {},
                  clock=lambda: next(readings, float(ticks)))  # type: ignore[arg-type]
    warnings = [text for text in said if text.startswith("::warning")]
    budget = gate.BUDGET_S[tier]
    expected = (f"::warning title=gate {tier} over budget::the {tier} gate took {ticks} s, its budget is "
                f"{budget:.0f} s (see tests/core.txt and docs/maintainer.md)")
    assert warnings == ([expected] if warned else [])
    assert gate.BUDGET_S == {"core": 75.0, "full": 2700.0}  # the core job ~100 s, the full job < 60 min (OD30-11)


def test_ctrl_c_in_a_test_step_stops_the_remaining_steps_and_a_step_that_cannot_start_fails() -> None:
    said: list[str] = []
    run = FakeRun({"wall-clock tests": KeyboardInterrupt(), "ruff": OSError("no such file")})
    report = gate.run_gate(ROOT, run, said.append, tier="full", clock=_clock())  # type: ignore[arg-type]
    assert _names(report.steps) == [*_names(gate.CHECKS), "tests", "wall-clock tests"]
    assert report.interrupted and not report.ok and gate.exit_code(report) == gate.INTERRUPTED == 130
    ruff = report.steps[0]
    assert ruff.status == "FAIL" and ruff.detail == "could not start: no such file" and ruff.code is None
    assert report.steps[-1].status == "FAIL" and report.steps[-1].detail == "interrupted"
    assert said[-1].splitlines()[-1].startswith(
        f"gate: INTERRUPTED ({len(gate.CHECKS)} passed, 2 failed, 1 not run;")


def test_ctrl_c_while_the_checks_run_stops_their_children_and_every_test_step() -> None:
    """The main thread waits for the checks in short slices, so Ctrl-C reaches it; it then stops the runner (the real
    one terminates its children), reports every check still running as interrupted and starts no test step."""
    release = threading.Event()

    class Hanging(FakeRun):
        def __call__(self, argv: Sequence[str], cwd: Path, *, capture: bool = False) -> tuple[int, str]:
            if argv == gate.CORE_CHECKS[1].argv:  # recipe-check hangs until stopped
                release.wait(timeout=10)
                return -15, "terminated\n"
            return super().__call__(argv, cwd, capture=capture)

        def stop(self) -> None:
            super().stop()
            release.set()

    calls = {"n": 0}

    def wait_then_interrupt(futures: object, timeout: float | None = None) -> object:
        calls["n"] += 1
        if calls["n"] == 3:
            raise KeyboardInterrupt
        return real_wait(futures, timeout=timeout)  # type: ignore[arg-type]

    real_wait = gate.wait
    run, said = Hanging(), []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gate, "wait", wait_then_interrupt)
        report = gate.run_gate(ROOT, run, said.append, clock=_clock())  # type: ignore[arg-type]
    assert run.stopped == 1 and report.interrupted and gate.exit_code(report) == 130
    assert _names(report.steps) == CORE_CHECK_NAMES  # no test step started
    interrupted = [r.name for r in report.steps if r.detail == "interrupted"]
    assert "recipe-check" in interrupted and all(r.status == "FAIL" for r in report.steps if r.name in interrupted)
    assert said[-1].splitlines()[-1].startswith("gate: INTERRUPTED (") and "1 not run;" in said[-1]


def test_the_cli_runs_the_core_by_default_and_the_full_tier_on_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate.shutil, "which", lambda name: None)
    refused = runner.invoke(app, ["dev", "gate"])
    assert refused.exit_code == 2 and "uv is not on PATH" in refused.output
    calls: list[tuple[str, ...]] = []

    class Recording(FakeRun):
        def __call__(self, argv: Sequence[str], cwd: Path, *, capture: bool = False) -> tuple[int, str]:
            calls.append(tuple(argv))
            return (1, "") if argv[-1] == "status" else (0, "")

    monkeypatch.setattr(gate, "uv_runner", Recording)
    core = runner.invoke(app, ["dev", "gate"])
    assert core.exit_code == 0 and sorted(calls) == sorted(step.argv for step in CORE)
    assert "gate --tier core:" in core.output and "gate: PASS" in core.output
    calls.clear()
    full = runner.invoke(app, ["dev", "gate", "--tier", "full"])
    assert full.exit_code == 1 and sorted(calls) == sorted(step.argv for step in FULL)
    assert "FAIL  manual status" in full.output and "gate: FAIL" in full.output
    assert runner.invoke(app, ["dev", "gate", "--quick"]).exit_code == 2  # retired: the core tier replaced it
    assert runner.invoke(app, ["dev", "gate", "--tier", "quick"]).exit_code == 2


def test_the_cli_refuses_without_the_core_list(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(gate, "uv_runner", FakeRun)
    monkeypatch.setattr("b1500_test_agent.adapters.cli.dev.find_repo_root", lambda: tmp_path)
    result = runner.invoke(app, ["dev", "gate"])
    assert result.exit_code == gate.REFUSED == 2 and "tests/core.txt cannot be read" in result.output


def test_the_uv_runner_runs_the_step_with_uv_from_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: list[tuple[list[str], Path, object, object]] = []

    class FakePopen:
        returncode = 4

        def __init__(self, argv: list[str], *, cwd: Path, stdout: object, stderr: object, **_: object) -> None:
            seen.append((argv, cwd, stdout, stderr))

        def communicate(self) -> tuple[str | None, None]:
            return ("captured\n" if seen[-1][2] is subprocess.PIPE else None), None

    monkeypatch.setattr(gate.shutil, "which", lambda name: f"/opt/uv/bin/{name}")
    monkeypatch.setattr(gate.subprocess, "Popen", FakePopen)
    run = gate.uv_runner()
    assert run(("uv", "run", "ruff", "check"), tmp_path) == (4, "")
    assert run(("uv", "run", "ruff", "check"), tmp_path, capture=True) == (4, "captured\n")
    assert seen == [(["/opt/uv/bin/uv", "run", "ruff", "check"], tmp_path, None, None),
                    (["/opt/uv/bin/uv", "run", "ruff", "check"], tmp_path, subprocess.PIPE, subprocess.STDOUT)]


def test_stop_terminates_the_running_children_and_refuses_new_ones(tmp_path: Path) -> None:
    """A real child that would sleep a minute ends when the runner is stopped; a later step cannot start."""
    run = gate.UvRunner(sys.executable)
    result: list[tuple[int, str]] = []
    worker = threading.Thread(target=lambda: result.append(
        run(("uv", "-c", "import time; print('up', flush=True); time.sleep(60)"), tmp_path, capture=True)))
    worker.start()
    for _ in range(200):
        if run._running:  # the child has started
            break
        threading.Event().wait(0.05)
    run.stop()
    worker.join(timeout=30)
    assert not worker.is_alive() and result and result[0][0] != 0
    with pytest.raises(OSError, match="interrupted"):
        run(("uv", "-c", "pass"), tmp_path)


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
    stale = [card_index.INDEX_REL, card_index.QUESTIONS_REL, coverage.COVERAGE_REL,
             f"{sync_harness.MIRROR_DIR}/b1500-test/SKILL.md", *(p.example_config for p in PROFILES.values())]
    for rel in stale:
        path = root / rel
        path.write_text(path.read_text(encoding="utf-8") + "\nhand edit\n", encoding="utf-8")
    planted = root / sync_harness.MIRROR_DIR / "b1500-test" / "planted.md"
    planted.write_text("not from the source\n", encoding="utf-8")
    second = gate.regen(root)
    assert second.ok, gate.format_regen(second)
    # exactly the edited files: every other committed generated file was current
    assert sorted(second.changed) == sorted([*stale, planted.relative_to(root).as_posix()])
    third = gate.regen(root)  # nothing left to write: every repair holds
    assert third.ok and third.changed == [] and gate.format_regen(third).endswith("every generated file up to date")
    assert not planted.exists()
    for profile in PROFILES.values():
        template = (root / profile.config_template).read_text(encoding="utf-8")
        assert (root / profile.example_config).read_text(encoding="utf-8") == harness.render(profile, template, None)
        assert not (root / profile.generated_config).exists()  # the machine-specific configs are never written


def test_the_regen_cli_reports_and_exits_1_on_a_problem(pristine: Path, tmp_path: Path) -> None:
    root = _clone(pristine, tmp_path)
    ok = runner.invoke(app, ["dev", "regen", "--root", str(root)])
    assert ok.exit_code == 0 and ok.output.strip().endswith("regen: every generated file up to date")
    (root / PROFILES["codex"].config_template).unlink()
    broken = runner.invoke(app, ["dev", "regen", "--root", str(root)])
    assert broken.exit_code == 1 and "regen harness examples: PROBLEM: config/harness/codex.config.toml: missing" in \
        broken.output
