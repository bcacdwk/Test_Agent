"""``b1500 dev gate [--tier core|full]`` and ``b1500 dev regen``: the gate of a change, in two tiers, and the one
refresh of every generated file.

**Gate** (``steps(tier)``): the check sequence of each tier, the only place it is written.
``.github/workflows/ci.yml`` runs ``uv run b1500 dev gate --tier core`` on every push and pull request and
``--tier full`` on a release tag (``v*``) and a manual run, each on macOS and Windows (owner decision OD30-11: the
core job about 100 s or less per OS, the full job under 60 min).

- **core** (the default): ``ruff check``, ``dev recipe-check``, ``dev gen-index --check``, ``dev coverage --check``
  and ``dev sync-harness --check`` (``CORE_CHECKS``), then the tests that ``tests/core.txt`` lists for this OS, in
  parallel (``-n auto``), without the ``full``-marked ones (``CORE_SELECTION``). The list is opt-in: the fastest, most
  important and most revealing tests within the budget, nothing in it because it must be; a test not listed runs in
  the full tier only, and ``@pytest.mark.full`` keeps a slow test of a listed file out of the core. The list has two
  parts (``core_parts``; owner, 2026-12-03: Windows, the lab OS, first): the entries above its ``[macos]`` line run on
  every OS (what the OS can break, and a thin cross-platform smoke: the whole Windows core), the entries below it only
  in the macOS core (``CoreSystem`` "macos": any OS but Windows), because their result cannot differ by OS.
- **full**: every check (``CHECKS``: the core checks, ``dev lint-skills``, ``dev tool-budget``, ``manual status``
  (``manual build --check`` needs the PDFs) and ``doctor``), then every simulator, visa-loop and fake-ABI test in
  parallel without the ``wall_clock`` and ``rehearsal`` tests, the ``wall_clock`` tests alone (they assert wall-clock
  bounds: other workers would take the CPU they measure) from ``WALL_CLOCK_FILES``, and the bring-up rehearsal
  (``rehearsal``) serially from ``REHEARSAL_FILES``. The three test steps split the selection ``not hardware and not
  acceptance`` without a gap or an overlap (hardware tests need the lab PC, acceptance sessions are live harness
  runs); neither ``tests/core.txt`` nor the ``full`` marker narrows the full tier.

The checks of a tier start together, one ``uv run`` child each with its output captured, and are printed in step
order once all have ended; the test steps then run one after another with their output streamed. Every step runs,
also after an earlier one failed; after each step one line ``PASS``/``FAIL`` with its time, at the end the same lines
as a summary. On GitHub Actions (``GITHUB_ACTIONS=true``) each step's output is a collapsed log group, a failed step
an error annotation and a gate slower than its tier's ``BUDGET_S`` a warning (never a failure: runner noise). Exit 0
when every step passed, 1 otherwise, 2 when ``uv`` is not on ``PATH`` or ``tests/core.txt`` cannot be read, 130 when
interrupted (Ctrl-C stops the running children and the remaining steps).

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
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, Protocol

from pydantic import BaseModel, Field

from b1500_test_agent.deploy import harness, sync_harness
from b1500_test_agent.devtools import coverage
from b1500_test_agent.devtools.skills import index as card_index

Tier = Literal["core", "full"]
TIERS: Final[tuple[Tier, ...]] = ("core", "full")
GATE_SELECTION: Final = "not hardware and not acceptance"
"""The tests of the gate: neither the lab PC's hardware tests nor the live harness acceptance sessions."""
PARALLEL_SELECTION: Final = f"{GATE_SELECTION} and not wall_clock and not rehearsal"
CORE_SELECTION: Final = f"{GATE_SELECTION} and not full"
"""The core test step: the listed tests without the slow ones of a listed file (``@pytest.mark.full``)."""
CORE_LIST: Final = "tests/core.txt"
"""The core tier's tests: one path or pytest node id per line, ``#`` comments, one ``MACOS_PART`` line
(``core_parts``)."""
CoreSystem = Literal["windows", "macos"]
"""Whose core a gate runs: ``windows`` (the every-OS part of the list) or ``macos`` (any other OS: both parts)."""
CORE_SYSTEMS: Final[tuple[CoreSystem, ...]] = ("windows", "macos")
MACOS_PART: Final = "[macos]"
"""The line of ``tests/core.txt`` after which the entries run only in the macOS core: tests whose result cannot
differ by OS, run where they are fast (the Windows runner is ~4-5x slower per test)."""
WALL_CLOCK_FILES: Final = (
    "tests/adapters/test_async_mcp.py", "tests/integration/test_async_runs.py",
    "tests/integration/test_recipes_nvm_schedules.py", "tests/integration/test_recipes_pund.py",
    "tests/integration/test_recipes_sampling.py", "tests/integration/test_recipes_stress.py",
    "tests/sim/test_async_support.py", "tests/sim/test_spgu_kinetics.py", "tests/unit/test_data_contract.py",
    "tests/visa_loop/test_bus_lifecycle.py",
)
"""The files that hold ``wall_clock`` tests: the wall-clock step collects only these (the CI workflow test keeps the
list equal to the files that carry the marker, so no such test drops out of the full tier)."""
REHEARSAL_FILES: Final = ("tests/integration/test_bringup_sequence.py", "tests/visa_loop/test_bringup_sequence_visa.py")
"""The files of the bring-up rehearsal: the rehearsal step collects only these (same guard)."""
BUDGET_S: Final[Mapping[str, float]] = {"core": 75.0, "full": 45 * 60.0}
"""Gate seconds above which GitHub Actions shows a warning: core 75 s (its job is then about 100 s with checkout and
install), full 45 min (the job stops at 60 min)."""
GITHUB_ENV: Final = "GITHUB_ACTIONS"
INTERRUPTED: Final = 130
"""Exit code after Ctrl-C (128 + SIGINT)."""
REFUSED: Final = 2
"""Exit code when the gate cannot start (no ``uv``, no readable ``tests/core.txt``)."""
POLL_S: Final = 0.2
"""How often the main thread wakes while the checks run, so that Ctrl-C reaches it on every OS."""


@dataclass(frozen=True)
class Step:
    """One gate step: a short name and the command line it runs in the clone; the last ``listed`` words are the
    entries of ``tests/core.txt``, printed as ``<tests/core.txt: N entries>``."""

    name: str
    argv: tuple[str, ...]
    listed: int = 0
    system: str = ""
    """The OS whose part of ``tests/core.txt`` the listed entries are (``CoreSystem``)."""

    @property
    def command(self) -> str:
        """The command as typed in a shell (a word with a space in double quotes), the list entries named by count."""
        shown = self.argv[:len(self.argv) - self.listed]
        text = " ".join(f'"{word}"' if " " in word else word for word in shown)
        return f"{text} <{CORE_LIST}, {self.system}: {self.listed} entries>" if self.listed else text


def _uv_run(*words: str) -> tuple[str, ...]:
    return ("uv", "run", *words)


CORE_CHECKS: Final[tuple[Step, ...]] = (
    Step("ruff", _uv_run("ruff", "check")),
    Step("recipe-check", _uv_run("b1500", "dev", "recipe-check")),
    Step("gen-index", _uv_run("b1500", "dev", "gen-index", "--check")),
    Step("coverage", _uv_run("b1500", "dev", "coverage", "--check")),
    Step("sync-harness", _uv_run("b1500", "dev", "sync-harness", "--check")),
)
"""The checks of the core tier (a few seconds each, mostly interpreter start)."""
CHECKS: Final[tuple[Step, ...]] = (
    *CORE_CHECKS,
    Step("lint-skills", _uv_run("b1500", "dev", "lint-skills")),
    Step("tool-budget", _uv_run("b1500", "dev", "tool-budget")),
    Step("manual status", _uv_run("b1500", "manual", "status")),
    Step("doctor", _uv_run("b1500", "doctor")),
)
"""The checks of the full tier."""
FULL_TESTS: Final[tuple[Step, ...]] = (
    Step("tests", _uv_run("pytest", "-q", "-n", "auto", "-m", PARALLEL_SELECTION, "--durations=25")),
    Step("wall-clock tests", _uv_run("pytest", "-q", "-m", f"wall_clock and {GATE_SELECTION}", *WALL_CLOCK_FILES)),
    Step("rehearsal", _uv_run("pytest", "-q", "-m", f"rehearsal and {GATE_SELECTION}", *REHEARSAL_FILES)),
)
"""The test steps of the full tier, in order."""


class GateRefused(RuntimeError):
    """The gate cannot start (``uv`` is not on ``PATH``, ``tests/core.txt`` cannot be read)."""


def this_system(platform: str = sys.platform) -> CoreSystem:
    """The core this OS runs: ``windows`` on Windows, ``macos`` on every other OS."""
    return "windows" if platform == "win32" else "macos"


def core_parts(root: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The two parts of ``tests/core.txt`` in ``root``: the entries above its ``[macos]`` line (every OS runs them)
    and those below it (only the macOS core); an entry is a line that is neither blank nor a ``#`` comment. Refused:
    another ``[...]`` line or a second ``[macos]`` (a typo would move tests silently), and no entry above
    ``[macos]`` (pytest without paths would run the whole tree)."""
    try:
        text = (root / CORE_LIST).read_text(encoding="utf-8")
    except OSError as exc:
        raise GateRefused(f"{CORE_LIST} cannot be read ({exc}): it lists the tests of the core tier") from exc
    every: list[str] = []
    macos: list[str] = []
    part = every
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            if line != MACOS_PART or part is macos:
                raise GateRefused(f"{CORE_LIST}: unexpected line {line!r}, the list has one {MACOS_PART} line")
            part = macos
            continue
        part.append(line)
    if not every:
        raise GateRefused(f"{CORE_LIST} lists no test above {MACOS_PART}: the Windows core would run the whole tree")
    return tuple(every), tuple(macos)


def core_entries(root: Path, system: CoreSystem | None = None) -> tuple[str, ...]:
    """The entries of ``tests/core.txt`` that ``system`` (default: this OS) runs: Windows the every-OS part, macOS
    both parts."""
    every, macos = core_parts(root)
    return every if (system or this_system()) == "windows" else (*every, *macos)


def core_test_step(root: Path, system: CoreSystem | None = None) -> Step:
    """The core tier's test step over the entries of ``tests/core.txt`` that ``system`` (default: this OS) runs."""
    system = system or this_system()
    entries = core_entries(root, system)
    return Step("core tests", _uv_run("pytest", "-q", "-n", "auto", "-m", CORE_SELECTION, "--durations=10", *entries),
                listed=len(entries), system=system)


def steps(tier: Tier, root: Path, system: CoreSystem | None = None) -> tuple[Step, ...]:
    """The steps of ``tier`` in order: its checks (run together), then its test steps (one after another); the core
    tests are those of ``system`` (default: this OS)."""
    if tier == "core":
        return (*CORE_CHECKS, core_test_step(root, system))
    if tier == "full":
        return (*CHECKS, *FULL_TESTS)
    raise ValueError(f"unknown gate tier {tier!r}: one of {', '.join(TIERS)}")


class StepRunner(Protocol):
    """Runs step command lines in the clone; may be called from several threads at once."""

    def __call__(self, argv: Sequence[str], cwd: Path, *, capture: bool = False) -> tuple[int, str]:
        """Run ``argv``; return its exit code and, with ``capture``, its output (stdout and stderr merged; without it
        the output goes to this process's streams and ``""`` comes back). Raises ``OSError`` when it cannot start."""
        ...

    def stop(self) -> None:
        """Terminate every child still running and refuse to start new ones (Ctrl-C)."""
        ...


class UvRunner:
    """The real runner: each step's ``uv`` word replaced by ``uv`` from ``PATH``."""

    def __init__(self, uv: str) -> None:
        self.uv = uv
        self._lock = threading.Lock()
        self._running: set[subprocess.Popen[str]] = set()
        self._stopped = False

    def __call__(self, argv: Sequence[str], cwd: Path, *, capture: bool = False) -> tuple[int, str]:
        with self._lock:
            if self._stopped:
                raise OSError("the gate was interrupted")
            pipe = subprocess.PIPE if capture else None
            child = subprocess.Popen([self.uv, *argv[1:]], cwd=cwd, stdout=pipe,
                                     stderr=subprocess.STDOUT if capture else None, text=True, encoding="utf-8",
                                     errors="replace")
            self._running.add(child)
        try:
            output, _ = child.communicate()
        except BaseException:  # Ctrl-C while a streamed step runs: end the child before passing it on
            _end(child)
            raise
        finally:
            with self._lock:
                self._running.discard(child)
        return child.returncode, output or ""

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            children = list(self._running)
        for child in children:
            _end(child)


def _end(child: subprocess.Popen[str]) -> None:
    """Terminate ``child``; kill it when it has not ended 5 s later."""
    if child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def uv_runner() -> UvRunner:
    """The real runner with ``uv`` from ``PATH`` (``GateRefused`` when it is missing)."""
    uv = shutil.which("uv")
    if uv is None:
        raise GateRefused("uv is not on PATH: the gate runs every step as `uv run ...` (install uv, see README)")
    return UvRunner(uv)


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

    tier: Tier
    ok: bool
    interrupted: bool = False
    seconds: float
    total: int = 0
    """How many steps the tier has (fewer ran when interrupted)."""
    steps: list[StepResult] = Field(default_factory=list)


def step_line(result: StepResult) -> str:
    """The one line of a step: verdict, name, time, command and, for a failure, why."""
    why = f" ({result.detail})" if result.detail else ""
    return f"{result.status:<4}  {result.name:<16} {result.seconds:7.1f} s  {result.command}{why}"


def _execute(step: Step, run: StepRunner, root: Path, clock: Callable[[], float], *,
             capture: bool) -> tuple[StepResult, str]:
    """Run one step; its result and captured output (``KeyboardInterrupt`` becomes the result ``interrupted``)."""
    begin = clock()
    code: int | None = None
    output = detail = ""
    try:
        code, output = run(step.argv, root, capture=capture)
    except KeyboardInterrupt:
        detail = "interrupted"
    except OSError as exc:
        detail = f"could not start: {exc}"
    if code is not None and code != 0:
        detail = f"exit {code}"
    return StepResult(name=step.name, command=step.command, status="PASS" if code == 0 else "FAIL", code=code,
                      seconds=clock() - begin, detail=detail), output


def _run_together(checks: Sequence[Step], run: StepRunner, root: Path,
                  clock: Callable[[], float]) -> tuple[list[tuple[StepResult, str]], bool]:
    """Run ``checks`` at once, one thread each; their results in step order and whether Ctrl-C stopped them (the
    checks still running then are terminated and reported ``interrupted``)."""
    if not checks:
        return [], False
    stopped = False
    pending: set[int] = set()
    pool = ThreadPoolExecutor(max_workers=len(checks), thread_name_prefix="gate-check")
    try:
        futures: list[Future[tuple[StepResult, str]]] = [
            pool.submit(_execute, step, run, root, clock, capture=True) for step in checks]
        try:
            while not all(future.done() for future in futures):
                wait(futures, timeout=POLL_S)
        except KeyboardInterrupt:
            stopped = True
            pending = {index for index, future in enumerate(futures) if not future.done()}
            run.stop()
        wait(futures)
    finally:
        pool.shutdown(wait=True)
    results = []
    for index, future in enumerate(futures):
        result, output = future.result()
        if index in pending:
            result = result.model_copy(update={"status": "FAIL", "code": None, "detail": "interrupted"})
        results.append((result, output))
    return results, stopped


def run_gate(repo_root: Path, run: StepRunner, say: Callable[[str], None], *, tier: Tier = "core",
             environ: Mapping[str, str] | None = None, clock: Callable[[], float] = time.monotonic,
             system: CoreSystem | None = None) -> GateReport:
    """Run every step of ``steps(tier, system)`` in ``repo_root`` (``system`` default: this OS): the checks together,
    then each test step after the last one whatever its result; ``say`` prints this command's own lines
    (``GateRefused`` when ``tests/core.txt`` cannot be read)."""
    github = (environ or {}).get(GITHUB_ENV) == "true"
    plan = steps(tier, repo_root, system)
    checks = [step for step in plan if step in CHECKS]
    tests = [step for step in plan if step not in CHECKS]
    report = GateReport(tier=tier, ok=True, seconds=0.0, total=len(plan))
    started = clock()
    say(f"gate --tier {tier}: {len(plan)} steps in {repo_root.as_posix()} ({len(checks)} checks together, then "
        f"{len(tests)} test step{'s' if len(tests) != 1 else ''})")

    def show(result: StepResult, output: str | None) -> None:
        report.steps.append(result)
        if output is not None:  # a check: its header and output come now, after it ended
            say(f"::group::{result.name}: {result.command}" if github else f"--- {result.name}: {result.command}")
            if output.strip():
                say(output.rstrip("\n"))
        if github:
            say("::endgroup::")
        say(step_line(result))
        if github and result.status == "FAIL":
            say(f"::error title=gate step {result.name} failed::{result.command} ({result.detail})")

    together, report.interrupted = _run_together(checks, run, repo_root, clock)
    for result, output in together:
        show(result, output)
    for step in tests:
        if report.interrupted:
            break
        say(f"::group::{step.name}: {step.command}" if github else f"--- {step.name}: {step.command}")
        result, _ = _execute(step, run, repo_root, clock, capture=False)
        report.interrupted = result.detail == "interrupted"
        show(result, None)
    report.seconds = clock() - started
    report.ok = not report.interrupted and all(r.status == "PASS" for r in report.steps)
    budget = BUDGET_S[tier]
    if github and report.seconds > budget:
        say(f"::warning title=gate {tier} over budget::the {tier} gate took {report.seconds:.0f} s, its budget is "
            f"{budget:.0f} s (see tests/core.txt and docs/maintainer.md)")
    say(format_summary(report))
    return report


def format_summary(report: GateReport) -> str:
    """One line per step that ran, then the verdict."""
    failed = sum(r.status == "FAIL" for r in report.steps)
    passed = len(report.steps) - failed
    verdict = "PASS" if report.ok else "INTERRUPTED" if report.interrupted else "FAIL"
    skipped = f", {report.total - len(report.steps)} not run" if len(report.steps) < report.total else ""
    head = f"gate --tier {report.tier} summary:"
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
