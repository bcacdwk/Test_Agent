"""``b1500 dev gate [--quick]`` and ``b1500 dev regen``: the one gate of a change and the one refresh of every
generated file.

**Gate** (``STEPS``): the whole check sequence, in this order, and the only place it is written:
``.github/workflows/ci.yml`` runs ``uv run b1500 dev gate`` as its one check step on macOS and Windows.

1. the simulator, visa-loop and fake-ABI tests in parallel (``-n auto``), without the ``wall_clock`` and
   ``rehearsal`` tests;
2. the ``wall_clock`` tests alone (they assert wall-clock bounds: other workers would take the CPU they measure);
3. the bring-up rehearsal (``rehearsal``) serially, as one long walk;
4. ``ruff check``, ``dev recipe-check``, ``dev lint-skills``, ``dev gen-index --check``, ``dev coverage --check``,
   ``dev sync-harness --check``, ``dev tool-budget``, ``manual status`` (``manual build --check`` needs the PDFs) and
   ``doctor`` (installation and configuration on the active backend; exit 1 on a FAIL).

The three test steps split the selection ``not hardware and not acceptance`` without a gap or an overlap: hardware
tests need the lab PC, acceptance sessions are live harness runs. Every step runs, also after an earlier one failed,
each as its own ``uv run`` process in the clone with its output streamed; after it one line ``PASS``/``FAIL`` with
its time, and at the end the same lines as a summary. On GitHub Actions (``GITHUB_ACTIONS=true``) each step's output
is a collapsed log group and a failed step also an error annotation. Exit 0 when every step passed, 1 otherwise, 2
when ``uv`` is not on ``PATH``, 130 when interrupted (Ctrl-C stops the remaining steps).

``--quick`` (``QUICK_STEPS``), for iterating: the parallel test step over ``tests/unit``, ``tests/sim``,
``tests/safety`` and ``tests/wgfmu_abi`` only, then every check of step 4. It is not the gate: a change is done when
``dev gate`` passes.

**Regen** (``regen``): every generated, committed file, in dependency order: ``dev gen-index`` (the card index
``.agents/skills/b1500-test/cards/README.md``, the section list of ``.agents/skills/b1500-test/knowledge/README.md``
and ``docs/open-questions.md``), ``dev coverage --write`` (``docs/coverage.md``), ``dev sync-harness`` (the
``.claude/skills/`` copy, after the card index and knowledge list it copies) and the
committed harness config examples (``.codex/config.example.toml``, ``.mcp.example.json``, rendered from their
templates as ``harness init --examples`` does; the machine-specific configs are left alone). Each writes only what
differs, so a second run writes nothing and a clean tree stays clean; every generator runs, also after one reports a
problem. The manual corpus is not regenerated here (``manual build`` needs the PDFs).
"""

from __future__ import annotations

import shutil
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, Field

from b1500_test_agent.deploy import harness, sync_harness
from b1500_test_agent.devtools import coverage
from b1500_test_agent.devtools.skills import index as card_index

GATE_SELECTION: Final = "not hardware and not acceptance"
"""The tests of the gate: neither the lab PC's hardware tests nor the live harness acceptance sessions."""
PARALLEL_SELECTION: Final = f"{GATE_SELECTION} and not wall_clock and not rehearsal"
QUICK_TEST_DIRS: Final = ("tests/unit", "tests/sim", "tests/safety", "tests/wgfmu_abi")
GITHUB_ENV: Final = "GITHUB_ACTIONS"
INTERRUPTED: Final = 130
"""Exit code after Ctrl-C (128 + SIGINT)."""
NO_UV: Final = 2


@dataclass(frozen=True)
class Step:
    """One gate step: a short name and the command line it runs in the clone."""

    name: str
    argv: tuple[str, ...]

    @property
    def command(self) -> str:
        """The command as typed in a shell (a word with a space in double quotes)."""
        return " ".join(f'"{word}"' if " " in word else word for word in self.argv)


def _uv_run(*words: str) -> tuple[str, ...]:
    return ("uv", "run", *words)


CHECKS: Final[tuple[Step, ...]] = (
    Step("ruff", _uv_run("ruff", "check")),
    Step("recipe-check", _uv_run("b1500", "dev", "recipe-check")),
    Step("lint-skills", _uv_run("b1500", "dev", "lint-skills")),
    Step("gen-index", _uv_run("b1500", "dev", "gen-index", "--check")),
    Step("coverage", _uv_run("b1500", "dev", "coverage", "--check")),
    Step("sync-harness", _uv_run("b1500", "dev", "sync-harness", "--check")),
    Step("tool-budget", _uv_run("b1500", "dev", "tool-budget")),
    Step("manual status", _uv_run("b1500", "manual", "status")),
    Step("doctor", _uv_run("b1500", "doctor")),
)
"""Step 4 of the module docstring: the checks after the tests."""
STEPS: Final[tuple[Step, ...]] = (
    Step("tests", _uv_run("pytest", "-q", "-m", PARALLEL_SELECTION, "-n", "auto")),
    Step("wall-clock tests", _uv_run("pytest", "-q", "-m", f"wall_clock and {GATE_SELECTION}")),
    Step("rehearsal", _uv_run("pytest", "-q", "-m", f"rehearsal and {GATE_SELECTION}")),
    *CHECKS,
)
"""The gate, in order (module docstring)."""
QUICK_STEPS: Final[tuple[Step, ...]] = (
    Step("quick tests", _uv_run("pytest", "-q", "-m", PARALLEL_SELECTION, "-n", "auto", *QUICK_TEST_DIRS)),
    *CHECKS,
)
"""``dev gate --quick``: the parallel tests of the core folders, then every check."""

StepRunner = Callable[[Sequence[str], Path], int]
"""Runs one step's command line in the clone, its output on this process's streams; returns the exit code (raises
``OSError`` when it cannot start)."""


class GateRefused(RuntimeError):
    """The gate cannot start (``uv`` is not on ``PATH``)."""


class StepResult(BaseModel):
    """One step's outcome: ``code`` ``None`` when it could not start or was interrupted."""

    name: str
    command: str
    status: Literal["PASS", "FAIL"]
    code: int | None
    seconds: float
    detail: str = ""


class GateReport(BaseModel):
    """Every step's result; ``ok`` iff every step passed and nothing interrupted the run."""

    quick: bool
    ok: bool
    interrupted: bool = False
    seconds: float
    steps: list[StepResult] = Field(default_factory=list)


def uv_runner() -> StepRunner:
    """The real runner: ``uv`` from ``PATH`` (``GateRefused`` when it is missing), the step's output streamed."""
    uv = shutil.which("uv")
    if uv is None:
        raise GateRefused("uv is not on PATH: the gate runs every step as `uv run ...` (install uv, see README)")

    def run(argv: Sequence[str], cwd: Path) -> int:
        return subprocess.run([uv, *argv[1:]], cwd=cwd, check=False).returncode

    return run


def step_line(result: StepResult) -> str:
    """The one line of a step: verdict, name, time, command and, for a failure, why."""
    why = f" ({result.detail})" if result.detail else ""
    return f"{result.status:<4}  {result.name:<16} {result.seconds:7.1f} s  {result.command}{why}"


def run_gate(repo_root: Path, run: StepRunner, say: Callable[[str], None], *, quick: bool = False,
             environ: Mapping[str, str] | None = None, clock: Callable[[], float] = time.monotonic) -> GateReport:
    """Run every step of ``STEPS`` (``QUICK_STEPS`` with ``quick``) in ``repo_root``, each after the last one
    whatever its result; ``say`` prints this command's own lines (flushed before the next step starts)."""
    github = (environ or {}).get(GITHUB_ENV) == "true"
    steps = QUICK_STEPS if quick else STEPS
    report = GateReport(quick=quick, ok=True, seconds=0.0)
    started = clock()
    say(f"gate{' --quick' if quick else ''}: {len(steps)} steps in {repo_root.as_posix()}")
    for step in steps:
        say(f"::group::{step.name}: {step.command}" if github else f"--- {step.name}: {step.command}")
        begin = clock()
        code: int | None = None
        detail = ""
        try:
            code = run(step.argv, repo_root)
        except KeyboardInterrupt:
            report.interrupted = True
            detail = "interrupted"
        except OSError as exc:
            detail = f"could not start: {exc}"
        if code is not None and code != 0:
            detail = f"exit {code}"
        result = StepResult(name=step.name, command=step.command, status="PASS" if code == 0 else "FAIL", code=code,
                            seconds=clock() - begin, detail=detail)
        report.steps.append(result)
        if github:
            say("::endgroup::")
        say(step_line(result))
        if github and result.status == "FAIL":
            say(f"::error title=gate step {step.name} failed::{step.command} ({result.detail})")
        if report.interrupted:
            break
    report.seconds = clock() - started
    report.ok = not report.interrupted and all(r.status == "PASS" for r in report.steps)
    say(format_summary(report))
    return report


def format_summary(report: GateReport) -> str:
    """One line per step that ran, then the verdict."""
    failed = sum(r.status == "FAIL" for r in report.steps)
    passed = len(report.steps) - failed
    total = len(QUICK_STEPS if report.quick else STEPS)
    verdict = "PASS" if report.ok else "INTERRUPTED" if report.interrupted else "FAIL"
    skipped = f", {total - len(report.steps)} not run" if len(report.steps) < total else ""
    head = f"gate{' --quick' if report.quick else ''} summary:"
    tail = f"gate: {verdict} ({passed} passed, {failed} failed{skipped}; {report.seconds:.1f} s)"
    return "\n".join([head, *(step_line(r) for r in report.steps), tail])


def exit_code(report: GateReport) -> int:
    return 0 if report.ok else INTERRUPTED if report.interrupted else 1


# -- regen -----------------------------------------------------------------------------------------------------------


class RegenItem(BaseModel):
    """One generator: the files it owns, what it wrote or removed, its problems."""

    name: str
    files: list[str]
    written: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)
    problems: list[str] = Field(default_factory=list)


class RegenReport(BaseModel):
    """Every generator's item; ``ok`` iff none reported a problem."""

    ok: bool
    root: str
    items: list[RegenItem] = Field(default_factory=list)

    @property
    def changed(self) -> list[str]:
        return [path for item in self.items for path in [*item.written, *item.removed]]


def _gen_index(root: Path) -> RegenItem:
    report = card_index.gen_index(root)
    written = [path for path, done in ((report.path, report.written),
                                       (report.knowledge_path, report.knowledge_written),
                                       (report.questions_path, report.questions_written)) if done]
    return RegenItem(name="gen-index", files=[report.path, report.knowledge_path, report.questions_path],
                     written=written, problems=list(report.problems))


def _coverage(root: Path) -> RegenItem:
    report = coverage.coverage(root)
    return RegenItem(name="coverage", files=[report.path], written=[report.path] if report.written else [],
                     problems=list(report.problems))


def _sync_harness(root: Path) -> RegenItem:
    report = sync_harness.sync(root)
    problems = list(report.problems)
    if not report.ok and not problems:
        problems.append(f"{len(report.drift)} path(s) still drift after the copy: {sync_harness.format_report(report)}")
    return RegenItem(name="sync-harness", files=[f"{sync_harness.MIRROR_DIR}/"], written=list(report.written),
                     removed=list(report.removed), problems=problems)


def _harness_examples(root: Path) -> RegenItem:
    report = harness.write_examples(root)
    return RegenItem(name="harness examples", files=[t.example for t in harness.TARGETS.values()],
                     written=list(report.written), problems=list(report.problems))


Generator = Callable[[Path], RegenItem]
GENERATORS: Final[tuple[tuple[str, Generator], ...]] = (
    ("gen-index", _gen_index), ("coverage", _coverage), ("sync-harness", _sync_harness),
    ("harness examples", _harness_examples),
)
"""The generators in dependency order (module docstring)."""


def regen(root: Path, generators: Sequence[tuple[str, Generator]] = GENERATORS) -> RegenReport:
    """Run every generator on the clone at ``root`` (each one also after another reported a problem or raised)."""
    report = RegenReport(ok=True, root=root.as_posix())
    for name, generate in generators:
        try:
            item = generate(root)
        except Exception as exc:  # noqa: BLE001 - one broken generator must not hide the others' results
            item = RegenItem(name=name, files=[], problems=[f"{type(exc).__name__}: {exc}"])
        report.items.append(item)
    report.ok = not any(item.problems for item in report.items)
    return report


def format_regen(report: RegenReport) -> str:
    """One line per generator, then the verdict."""
    lines = []
    for item in report.items:
        if item.problems:
            state = f"PROBLEM: {'; '.join(item.problems)}"
        elif item.written or item.removed:
            state = ", ".join([*(f"wrote {p}" for p in item.written), *(f"removed {p}" for p in item.removed)])
        else:
            state = f"unchanged ({', '.join(item.files)})"
        lines.append(f"regen {item.name}: {state}")
    changed = len(report.changed)
    if not report.ok:
        lines.append(f"regen: PROBLEMS ({changed} file(s) changed)")
    else:
        lines.append(f"regen: {changed} file(s) changed" if changed else "regen: every generated file up to date")
    return "\n".join(lines)
