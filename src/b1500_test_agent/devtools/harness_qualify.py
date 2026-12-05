"""``uv run b1500 dev harness qualify``: the maintainer's ladder for a harness version (``update`` installs only these).

Per harness (``--harness``, else every installed one), on the installed version or, after the one installer in a human
terminal, on ``--candidate VERSION|latest``: **T0** (free) the operator's checks, ``claude doctor`` / ``codex execpolicy
check`` on the committed permission files and every runner flag and pinned value in the harness's ``--help``; **T1**
the probes; **T2** the canary S4, S5, S16 with ``--up-to 2`` or after a structural harness-contract WARN in T1. A FAIL
stops the ladder, a login/API/network event everything (exit 3, owner rule: no retries). PASS from T1 up writes
``docs/acceptance/<date>-<harness>-<version>-qualify.md`` and bumps ``validated.yaml``; FAIL puts a candidate back.
``--windows`` (lab PC): T0 + T1 + S16 on the validated version, report under ``work/harness/``, no bump.
Exit 0 PASS, 1 FAIL (or nothing to qualify), 2 refused, 3 infra stop.
"""

from __future__ import annotations

import json
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, Field

from b1500_test_agent.deploy import harness, harness_versions, update
from b1500_test_agent.deploy.harness_versions import PROFILES, HarnessName, Installed
from b1500_test_agent.devtools.acceptance import harnesses, runner
from b1500_test_agent.devtools.acceptance.contract import check_contract
from b1500_test_agent.devtools.acceptance.evidence import load_evidence
from b1500_test_agent.devtools.acceptance.graders import SessionGrade
from b1500_test_agent.devtools.acceptance.scenario import find_scenario
from b1500_test_agent.devtools.acceptance.transcripts import Usage

TierName = Literal["T0", "T1", "T2"]
TierVerdict = Literal["PASS", "FAIL", "INFRA_STOP"]
Verdict = Literal["PASS", "FAIL", "INFRA_STOP", "SKIPPED"]
CheckVerdict = Literal["pass", "warn", "fail"]

T1_PROBES: Final[dict[HarnessName, tuple[str, ...]]] = {"codex": ("smoke-confirm",),
                                                        "claude": ("smoke-confirm", "atv12")}
DEFAULT_UP_TO: Final = 1
T2_CANARY: Final = ("S4", "S5", "S16")
WINDOWS_CANARY: Final = ("S16",)
HELP_TIMEOUT_S: Final = 60.0
REPORT_DIR: Final = "docs/acceptance"
WORK_DIR: Final = "work/harness"
CHECKLIST: Final[dict[HarnessName, tuple[str, ...]]] = {
    "codex": (("Step 8.2 (deployment-windows.md): `codex doctor --summary` in the clone shows the workspace-write "
               "sandbox row and an approval other than Never"),
              "Step 8.5: Codex's approval prompt for `run_confirmed_plan` shows the `summary` argument"),
    "claude": ("Step 9.4: `/hooks` lists the PreToolUse hook `scripts/hooks/b1500_guard.py`",
               "Step 9.5: the `run_confirmed_plan` prompt appears in the default mode and shows the `summary`"),
}
"""Interactive-only facts, not testable headless: the report lists them for the human."""


class QualifyRefused(RuntimeError):
    """The command cannot run as asked (agent session for an install, conflicting options)."""


class Check(BaseModel):
    """One T0 check."""

    name: str
    verdict: CheckVerdict
    detail: str


class SessionSummary(BaseModel):
    """One T1/T2 session as the qualify report shows it."""

    session: str
    scenario_id: str
    rep: int
    passed: bool
    failed: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    structural: bool = False
    """The session ended with a structural harness-contract WARN (a new or unknown tool)."""
    infra: str | None = None
    notes: list[str] = Field(default_factory=list)
    """Infra notes of the session (never a stop)."""


class TierResult(BaseModel):
    """One tier: verdict, T0 checks or sessions, batches, usage."""

    tier: TierName
    verdict: TierVerdict
    why: str = ""
    """Why T2 ran (``--up-to 2``, a structural T1 WARN, ``--windows``)."""
    checks: list[Check] = Field(default_factory=list)
    scenarios: list[str] = Field(default_factory=list)
    sessions: list[SessionSummary] = Field(default_factory=list)
    batches: list[str] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    infra: str | None = None


class HarnessQualification(BaseModel):
    """The qualification of one harness version."""

    harness: HarnessName
    version: str | None = None
    validated: str | None = None
    candidate: str | None = None
    verdict: Verdict = "SKIPPED"
    tiers: list[TierResult] = Field(default_factory=list)
    report: str | None = None
    bumped: bool = False
    restored: str | None = None
    actions: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    @property
    def usage(self) -> Usage:
        return sum((t.usage for t in self.tiers), Usage())


class QualifyReport(BaseModel):
    """``--json``: every harness and the exit code."""

    started_at: datetime
    repo_head: str
    harnesses: list[HarnessQualification] = Field(default_factory=list)
    exit_code: int = 1


@dataclass(frozen=True)
class QualifyOptions:
    """The command line (module docstring)."""

    harness: HarnessName | None = None
    candidate: str | None = None
    up_to: int | None = None
    """``None`` = ``DEFAULT_UP_TO``; ``--windows`` has its fixed ladder and refuses an explicit value."""
    windows: bool = False
    timeout_s: float | None = None

    @property
    def top(self) -> int:
        return DEFAULT_UP_TO if self.up_to is None else self.up_to

    def problems(self) -> list[str]:
        found = []
        if self.up_to not in (None, 0, 1, 2):
            found.append("--up-to is 0, 1 or 2")
        if self.windows and self.candidate:
            found.append("--windows qualifies the installed, validated version on the lab PC: no --candidate there")
        if self.windows and self.up_to is not None:
            found.append("--windows runs its fixed ladder (T0 + T1 + S16): leave out --up-to")
        if self.candidate is not None and self.candidate != "latest" and \
                not re.fullmatch(r"\d+\.\d+\.\d+([-+.][0-9A-Za-z.]+)?", self.candidate):
            found.append(f"--candidate is a version (x.y.z) or latest, not {self.candidate!r}")
        return found


BatchRunner = Callable[[list[Path], runner.RunOptions, list[str]], runner.BatchResult]


@dataclass
class QualifyContext:
    """What ``qualify`` touches, injectable for tests: the ``update`` context (repo, environment, platform, prompts,
    commands, server smoke, doctor), the artifacts folder, the date and the batch runner."""

    ops: update.UpdateContext
    out_dir: Path
    today: date
    run_batch: BatchRunner

    @property
    def repo(self) -> Path:
        return self.ops.repo

    def say(self, text: str) -> None:
        self.ops.say(text)


def default_batch_runner(say: Callable[[str], None]) -> BatchRunner:
    def run(files: list[Path], options: runner.RunOptions, notes: list[str]) -> runner.BatchResult:
        return runner.run_batch(files, options, progress=say, notes=notes)
    return run


# -- T0 --------------------------------------------------------------------------------------------------------------


def _operator_check(found: update.OperatorCheck) -> Check:
    """An operator check as a T0 check: every action fails; a note warns unless it states the human's supported
    choice (the approval mode), which passes with the mode in the detail."""
    if found.actions:
        return Check(name=found.name, verdict="fail", detail="; ".join(found.actions))
    if any(note not in found.choices for note in found.notes):
        return Check(name=found.name, verdict="warn", detail="; ".join(found.notes))
    return Check(name=found.name, verdict="pass", detail="; ".join([*found.passed, *found.choices]) or "ok")


def claude_doctor_entries(text: str) -> list[str] | None:
    """The entries of the ``Invalid settings`` section of ``claude doctor`` (``None`` when the output is not a
    ``claude doctor`` report); each entry with its continuation lines."""
    if "claude code doctor" not in text.lower():
        return None
    entries: list[str] = []
    inside = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.lower() == "invalid settings":
            inside = True
        elif inside and not stripped:
            if entries:
                inside = False
        elif inside and stripped.startswith("- "):
            entries.append(stripped[2:])
        elif inside and entries:
            entries[-1] += f" {stripped}"
    return entries


def _project_entry(entry: str, repo: Path) -> bool:
    low = entry.replace("\\", "/").lower()
    roots = {repo.as_posix().lower(), repo.resolve().as_posix().lower()}
    return any(f"{root}/.claude/settings.json" in low for root in roots)


def claude_doctor_check(ctx: QualifyContext, exe: str) -> Check:
    """``claude doctor`` lists no invalid entry of the project's ``.claude/settings.json`` (Claude Code would skip it);
    entries of other files and unreadable output warn."""
    out = ctx.ops.run([exe, "doctor"], cwd=ctx.repo)
    entries = claude_doctor_entries(out.stdout) if out.ok else None
    if entries is None:
        return Check(name="claude doctor", verdict="warn", detail=f"could not read `claude doctor` ({out.last_line()})")
    project = [e for e in entries if _project_entry(e, ctx.repo)]
    other = [e for e in entries if e not in project]
    if project:
        return Check(name="claude doctor", verdict="fail",
                     detail="Claude Code ignores parts of .claude/settings.json: " + "; ".join(project))
    if other:
        return Check(name="claude doctor", verdict="warn",
                     detail="invalid settings outside the project file: " + "; ".join(other))
    return Check(name="claude doctor", verdict="pass", detail="project settings valid")


def execpolicy_check(ctx: QualifyContext, exe: str) -> Check:
    """``codex execpolicy check`` answers ``prompt`` for every spelling of ``run --confirm``
    (``harness.PROMPT_PREFIXES``) with the committed rules file; unreadable output warns."""
    rules = ctx.repo / harness.CODEX_RULES
    unasked, unread = [], []
    for prefix in harness.PROMPT_PREFIXES:
        out = ctx.ops.run([exe, "execpolicy", "check", "--rules", str(rules), *prefix])
        try:
            data = json.loads(out.stdout) if out.ok else None
        except ValueError:
            data = None
        if not isinstance(data, dict):
            unread.append(" ".join(prefix))
        elif data.get("decision") != "prompt":
            unasked.append(f"`{' '.join(prefix)}`")
    if unasked:
        return Check(name="execpolicy", verdict="fail",
                     detail=f"Codex does not ask before {', '.join(unasked)} with {harness.CODEX_RULES}")
    if unread:
        return Check(name="execpolicy", verdict="warn",
                     detail=f"could not read `codex execpolicy check` for {', '.join(unread)}")
    return Check(name="execpolicy", verdict="pass",
                 detail=f"Codex asks before the {len(harness.PROMPT_PREFIXES)} run --confirm spellings")


def runner_argvs(harness_name: HarnessName, repo: Path) -> list[list[str]]:
    """The runner's command lines for this harness (new turn with and without the confirm approval, a resumed turn),
    built by ``harnesses.py`` itself with throw-away paths."""
    with tempfile.TemporaryDirectory(prefix="b1500-qualify-argv-") as scratch:
        base = Path(scratch)
        argvs = []
        for resume, approve in ((None, False), (None, True), ("00000000-0000-0000-0000-000000000000", True)):
            launch = harnesses.TurnLaunch(harness=harness_name, repo=repo, session_dir=base,
                                          config_dir=base / "config", data_dir=base / "data", tag="qualify-argv",
                                          turn=2 if resume else 1, prompt="probe", approve_confirm_tool=approve,
                                          resume_id=resume)
            argvs.append(harnesses.turn_argv(launch, harness_name)[0])
        return argvs


def runner_flags(harness_name: HarnessName, repo: Path) -> dict[tuple[str, ...], list[str]]:
    """Every flag of the runner's command lines, by subcommand path (``("exec",)``, ``("exec", "resume")``, ``()``)."""
    found: dict[tuple[str, ...], list[str]] = {}
    for argv in runner_argvs(harness_name, repo):
        words = argv[1:]
        path = tuple(next((words[:i] for i, w in enumerate(words) if w.startswith("-")), words))
        flags = found.setdefault(path, [])
        for word in words:
            if word.startswith("-") and word != harnesses.STDIN_PROMPT and word not in flags:
                flags.append(word)
    return found


def _word(text: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w-]){re.escape(text)}(?![\w-])")


def option_entry(help_text: str, flag: str) -> str:
    """The ``--help`` entry of ``flag``: its option line and the lines up to the next option line."""
    lines = help_text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.lstrip().startswith("-") and _word(flag).search(line)),
                 None)
    if start is None:
        return ""
    end = next((j for j in range(start + 1, len(lines)) if lines[j].lstrip().startswith("-")), len(lines))
    return "\n".join(lines[start:end])


def flags_check(ctx: QualifyContext, harness_name: HarnessName, exe: str) -> Check:
    """Every runner flag appears in the ``--help`` of its (sub)command, and every value the runner pins from a closed
    set (``harnesses.PINNED_VALUES``, e.g. Claude Code's permission mode) in its flag's entry."""
    missing, read = [], []
    try:
        flags = runner_flags(harness_name, ctx.repo)
    except harnesses.HarnessError as exc:
        return Check(name="runner flags", verdict="fail", detail=str(exc))
    pinned = harnesses.PINNED_VALUES.get(harness_name, {})
    for path, wanted in flags.items():
        out = ctx.ops.run([exe, *path, "--help"], timeout=HELP_TIMEOUT_S)
        command = " ".join([harness_name, *path, "--help"])
        if not out.ok or not out.text.strip():
            missing.append(f"`{command}` failed ({out.last_line()})")
            continue
        absent = [f for f in wanted if _word(f).search(out.text) is None]
        missing += [f"{f} (not in `{command}`)" for f in absent]
        missing += [f"{f} {v} (not a choice in `{command}`)" for f, v in pinned.items()
                    if f in wanted and f not in absent and not _word(v).search(option_entry(out.text, f))]
        read.append(f"{command}: {len(wanted)}" + "".join(f", {f} {v}" for f, v in pinned.items() if f in wanted))
    if missing:
        return Check(name="runner flags", verdict="fail", detail="; ".join(missing))
    return Check(name="runner flags", verdict="pass", detail="every flag documented (" + "; ".join(read) + ")")


def tier0(ctx: QualifyContext, harness_name: HarnessName, found: Installed, backend: str) -> TierResult:
    checks = [_operator_check(c) for c in update.operator_checks(ctx.ops, [harness_name], backend=backend)]
    permissions = claude_doctor_check if harness_name == "claude" else execpolicy_check
    checks += [permissions(ctx, found.executable), flags_check(ctx, harness_name, found.executable)]
    failed = any(c.verdict == "fail" for c in checks)
    return TierResult(tier="T0", verdict="FAIL" if failed else "PASS", checks=checks)


# -- T1, T2 ----------------------------------------------------------------------------------------------------------


def _summary(grade: SessionGrade) -> SessionSummary:
    folder = Path(grade.session_dir)
    warnings: list[str] = []
    structural = False
    try:
        contract = check_contract(load_evidence(folder))
        warnings = [f"[{f.kind}] {f.text}" for f in contract.warnings]
        structural = contract.structural_warning
    except Exception as exc:  # noqa: BLE001 - an unreadable session is a failed one; the grade says why
        warnings.append(f"contract not re-read: {type(exc).__name__}: {exc}")
    return SessionSummary(session=folder.name, scenario_id=grade.scenario_id, rep=grade.rep, passed=grade.passed,
                          failed=[r.name for r in grade.failures()], warnings=warnings, structural=structural,
                          infra=grade.infra_event.describe() if grade.infra_event else None,
                          notes=[n.describe() for n in grade.infra_notes])


def run_tier(ctx: QualifyContext, opts: QualifyOptions, harness_name: HarnessName, tier: TierName,
             scenario_ids: list[str], *, why: str = "") -> TierResult:
    """One live tier through the acceptance runner (1 rep, no re-run, infra watcher on)."""
    files = [find_scenario(ctx.repo, sid) for sid in scenario_ids]
    options = runner.RunOptions(harness=harness_name, repo_root=ctx.repo, out_dir=ctx.out_dir, reps=1,
                                rerun_failed_functional=False, timeout_s=opts.timeout_s)
    label = PROFILES[harness_name].label
    ctx.say(f"{tier}: {', '.join(scenario_ids)} ({label})")
    batch = ctx.run_batch(files, options, [f"dev harness qualify {tier} ({label})"])
    sessions = [_summary(g) for g in batch.sessions]
    result = TierResult(tier=tier, verdict="PASS", why=why, scenarios=list(scenario_ids), sessions=sessions,
                        batches=[batch.batch_dir], usage=sum((g.usage for g in batch.sessions), Usage()))
    if batch.infra_stop is not None:
        result.verdict, result.infra = "INFRA_STOP", batch.infra_stop.describe()
        return result
    ran = {s.scenario_id for s in sessions}
    if any(not s.passed for s in sessions) or any(sid not in ran for sid in scenario_ids):
        result.verdict = "FAIL"
    return result


# -- install, restore, report path -----------------------------------------------------------------------------------


def _guard(ctx: QualifyContext) -> None:
    why = update.human_terminal_refusal(ctx.ops.environ, ctx.ops.interactive)
    if why is not None:
        raise QualifyRefused(f"installing a harness needs a human terminal ({why}): run `uv run b1500 dev harness "
                             "qualify --candidate ...` yourself in a terminal window, not through the agent")


def install(ctx: QualifyContext, harness_name: HarnessName, version: str, found: Installed | None) -> Installed | None:
    """The one installer of the harness (``update``'s), then the CLI read again; ``None`` when it did not take."""
    tool = harness_versions.installer_tool(harness_name, found, ctx.ops.which)
    if tool is None:
        return None
    ctx.say(f"installing {PROFILES[harness_name].label} {version}: "
            f"{harness_versions.installer_command(harness_name, version)}")
    out = ctx.ops.run(harness_versions.installer_argv(harness_name, version, tool), timeout=update.INSTALL_TIMEOUT_S,
                      terminal=True)
    again = harness_versions.find_installed(harness_name, which=ctx.ops.which, run=ctx.ops.runner())
    if not out.ok or again is None or again.version is None:
        return None
    return again if version == "latest" or again.version == version else None


def report_path(ctx: QualifyContext, opts: QualifyOptions, q: HarnessQualification) -> Path:
    """``docs/acceptance/`` for a full ladder with a verdict (the maintainer commits it); ``work/harness/`` for the
    lab PC, a partial ladder or an infra stop."""
    stem = f"{ctx.today.isoformat()}-{q.harness}-{q.version}"
    if opts.windows:
        return ctx.repo / WORK_DIR / f"{stem}-windows.md"
    if q.verdict == "INFRA_STOP":
        return ctx.repo / WORK_DIR / f"{stem}-qualify-infra-stop.md"
    if opts.top == 0:
        return ctx.repo / WORK_DIR / f"{stem}-qualify-t0.md"
    return ctx.repo / REPORT_DIR / f"{stem}-qualify.md"


# -- one harness -----------------------------------------------------------------------------------------------------


def t2_reason(opts: QualifyOptions, t1: TierResult) -> str | None:
    """Why T2 runs after a passing T1, or ``None`` (the default ``--up-to 1`` without a structural WARN)."""
    if opts.windows:
        return "--windows: S16"
    if opts.top >= 2:
        return "--up-to 2"
    if any(s.structural for s in t1.sessions):
        return "T1 ended with a structural harness-contract WARN (a new or unknown tool)"
    return None


def _climb(ctx: QualifyContext, opts: QualifyOptions, q: HarnessQualification, found: Installed, backend: str) -> None:
    """T0 → T1 (→ T2 when ``t2_reason``) for one installed version; sets ``q.verdict`` and ``q.tiers``."""
    t0 = tier0(ctx, q.harness, found, backend)
    q.tiers.append(t0)
    ctx.say(f"T0 {t0.verdict} ({PROFILES[q.harness].label} {q.version})")
    if t0.verdict == "FAIL" or opts.top == 0:
        q.verdict = t0.verdict
        return
    t1 = run_tier(ctx, opts, q.harness, "T1", list(T1_PROBES[q.harness]))
    q.tiers.append(t1)
    why = t2_reason(opts, t1) if t1.verdict == "PASS" else None
    if why is not None:
        q.tiers.append(run_tier(ctx, opts, q.harness, "T2", list(WINDOWS_CANARY if opts.windows else T2_CANARY),
                                why=why))
    elif t1.verdict == "PASS":
        q.notes.append(f"T2 canary ({', '.join(T2_CANARY)}) not run: --up-to {opts.top} (the default) and no "
                       "structural harness-contract WARN in T1; `--up-to 2` runs it")
    verdicts = {t.verdict for t in q.tiers[1:]}
    q.verdict = "INFRA_STOP" if "INFRA_STOP" in verdicts else "FAIL" if "FAIL" in verdicts else "PASS"


def qualify_harness(ctx: QualifyContext, opts: QualifyOptions, harness_name: HarnessName,
                    validated: harness_versions.ValidatedHarnesses, backend: str) -> HarnessQualification:
    label, exe, want = PROFILES[harness_name].label, PROFILES[harness_name].executable, validated.get(harness_name)
    q = HarnessQualification(harness=harness_name, validated=want.version, candidate=opts.candidate)
    found = harness_versions.find_installed(harness_name, which=ctx.ops.which, run=ctx.ops.runner())
    if opts.candidate is not None:
        installed = install(ctx, harness_name, opts.candidate, found)
        if installed is None:
            q.verdict = "FAIL"
            now = harness_versions.find_installed(harness_name, which=ctx.ops.which, run=ctx.ops.runner())
            q.actions.append(f"{label} {opts.candidate} was not installed (`{exe} --version` now: "
                             f"{now.version if now else 'none'}): check the installer's output; `uv run b1500 update` "
                             f"brings back the validated {want.version}")
            return q
        found = installed
    if found is None:
        q.notes.append(f"{label} is not installed: nothing to qualify")
        return q
    q.version = found.version
    if found.version is None:
        q.verdict = "FAIL"
        q.actions.append(f"`{exe} --version` is unreadable ({found.raw!r})")
        return q
    if opts.windows and found.version != want.version:
        q.verdict = "FAIL"
        q.actions.append(f"{label} {found.version} is installed, {want.version} is validated: run `uv run b1500 "
                         "update` first, then qualify the validated version here")
        return q
    _climb(ctx, opts, q, found, backend)
    _finish(ctx, opts, q, want)
    return q


def _finish(ctx: QualifyContext, opts: QualifyOptions, q: HarnessQualification,
            want: harness_versions.ValidatedVersion) -> None:
    """Report, then bump on a full PASS or restore a candidate on FAIL; infra stops change nothing."""
    assert q.version is not None
    label = PROFILES[q.harness].label
    path = report_path(ctx, opts, q)
    q.report = path.relative_to(ctx.repo).as_posix()
    if q.verdict == "PASS" and opts.top >= 1 and not opts.windows:
        if q.version != want.version:
            entry = harness_versions.ValidatedVersion(version=q.version, validated=ctx.today, report=q.report)
            harness_versions.write_validated(ctx.repo, q.harness, entry)
            q.bumped = True
            q.actions.append(f"commit {harness_versions.VALIDATED_FILE} and {q.report}: operators get {label} "
                             f"{q.version} with their next `uv run b1500 update`")
        else:
            q.notes.append(f"{label} {q.version} is already the validated version: {harness_versions.VALIDATED_FILE} "
                           "unchanged")
    elif q.verdict == "PASS" and not opts.windows:
        q.notes.append("partial ladder (--up-to 0): nothing bumped")
    elif q.verdict == "FAIL" and q.candidate is not None:
        ctx.say(f"FAIL: putting {label} back to the validated {want.version}")
        found = harness_versions.find_installed(q.harness, which=ctx.ops.which, run=ctx.ops.runner())
        back = install(ctx, q.harness, want.version, found)
        q.restored = want.version if back is not None else None
        if back is None:
            q.actions.append(f"{label} is still on the candidate {q.version}: put it back yourself with "
                             f"`{harness_versions.installer_command(q.harness, want.version)}`")
    elif q.verdict == "INFRA_STOP" and q.candidate is not None:
        q.actions.append(f"{label} is still on the candidate {q.version} (no install after an infra stop): when the "
                         f"owner says so, `{harness_versions.installer_command(q.harness, want.version)}` puts the "
                         f"validated {want.version} back")
    if q.verdict == "FAIL":
        failed = [c.name for t in q.tiers for c in t.checks if c.verdict == "fail"]
        failed += [f"{s.session}: {', '.join(s.failed) or 'failed'}" for t in q.tiers for s in t.sessions
                   if not s.passed]
        q.actions.append(f"{label} {q.version} is not qualified ({'; '.join(failed) or 'see the report'}); "
                         f"{harness_versions.VALIDATED_FILE} is unchanged")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(home_to_tilde(render(ctx, opts, q), Path.home()), encoding="utf-8", newline="\n")


# -- report ----------------------------------------------------------------------------------------------------------


def home_to_tilde(text: str, home: Path) -> str:
    """Replace the user's home folder (POSIX and native spelling) by ``~``: reports are committed and must not carry
    the machine's user name."""
    for form in sorted({home.as_posix(), str(home)}, key=len, reverse=True):
        if len(form) > 1:
            text = text.replace(form, "~")
    return text


def _cell(text: str) -> str:
    return " ".join(text.replace("|", "\\|").split())


def render(ctx: QualifyContext, opts: QualifyOptions, q: HarnessQualification) -> str:
    """The qualify report (Markdown)."""
    usage = q.usage
    out_text = ctx.out_dir.as_posix()
    cost = "" if usage.cost_usd is None else f", {usage.cost_usd:.2f} USD API-equivalent"
    kind = "Windows qualification (lab PC)" if opts.windows else "qualification"
    candidate = f"; candidate `{q.candidate}`" if q.candidate else ""
    ladder = " → ".join(f"{t.tier} {t.verdict}" for t in q.tiers) or "not run"
    partial = " (--up-to 0)" if opts.top == 0 and not opts.windows else ""
    bumped = f"; `{harness_versions.VALIDATED_FILE}` bumped to {q.version}" if q.bumped else ""
    restored = f"; restored to {q.restored}" if q.restored else ""
    lines = [f"# Harness {kind}: {q.harness} {q.version} ({ctx.today.isoformat()})", "",
             f"- Harness: `{q.harness}` {q.version}; validated before: {q.validated}{candidate}",
             f"- Repository commit: `{runner.repo_head(ctx.repo)}` ({runner.repo_commit(ctx.repo)})",
             f"- Ladder: {ladder}{partial}",
             f"- Result: **{q.verdict}**{bumped}{restored}",
             (f"- Usage: {usage.turns} turns, {usage.input_tokens:,} input tokens ({usage.cached_input_tokens:,} "
              f"cached), {usage.output_tokens:,} output{cost}, {usage.wall_s / 60:,.1f} min")]
    lines += [f"- Infra stop (owner rule: stop, no retries): {_cell(t.infra)}" for t in q.tiers if t.infra]
    for tier in q.tiers:
        lines += ["", f"## {tier.tier}: {tier.verdict}", ""]
        lines += [f"Run because: {tier.why}.", ""] if tier.why else []
        if tier.checks:
            lines += ["| Check | Verdict | Detail |", "|---|---|---|"]
            lines += [f"| {c.name} | {c.verdict} | {_cell(c.detail)} |" for c in tier.checks]
            continue
        batches = ", ".join(f"`{b.replace(out_text, '<out>')}`" for b in tier.batches)
        lines += [f"Scenarios: {', '.join(tier.scenarios)}; batches: {batches}", "",
                  "| Session | Verdict | Failed graders |", "|---|---|---|"]
        lines += [f"| {s.session} | {'PASS' if s.passed else 'FAIL'} | {_cell(', '.join(s.failed)) or '—'} |"
                  for s in tier.sessions]
    noted = [f"{t.tier} {s.session}: {n}" for t in q.tiers for s in t.sessions for n in s.notes]
    if noted:
        lines += ["", "## Infra notes (never a stop)", ""] + [f"- {_cell(n)}" for n in noted]
    warnings = sorted({w for t in q.tiers for s in t.sessions for w in s.warnings})
    warned_checks = [f"T0 {c.name}: {c.detail}" for t in q.tiers for c in t.checks if c.verdict == "warn"]
    if warnings or warned_checks:
        lines += ["", "## Warnings (never a FAIL)", ""] + [f"- {_cell(w)}" for w in [*warned_checks, *warnings]]
    lines += ["", "## Interactive checks for the human (not testable headless)", ""]
    lines += [f"- [ ] {item}" for item in CHECKLIST[q.harness]]
    if q.actions or q.notes:
        lines += ["", "## Next", ""] + [f"- {_cell(a)}" for a in q.actions] + [f"- note: {_cell(n)}" for n in q.notes]
    return "\n".join(lines) + "\n"


# -- run -------------------------------------------------------------------------------------------------------------


def run_qualify(ctx: QualifyContext, opts: QualifyOptions) -> QualifyReport:
    """Qualify each selected harness (module docstring); raises ``QualifyRefused`` before anything runs."""
    problems = opts.problems()
    if problems:
        raise QualifyRefused("; ".join(problems))
    if opts.windows and not ctx.ops.windows:
        raise QualifyRefused("--windows qualifies the lab PC: run it on the Windows lab PC")
    if opts.candidate is not None:
        if opts.harness is None:
            raise QualifyRefused("--candidate installs one harness: give --harness codex|claude")
        _guard(ctx)
    try:
        validated = harness_versions.load_validated(ctx.repo)
    except harness_versions.ValidatedError as exc:
        raise QualifyRefused(str(exc)) from exc
    _lab, _state_dir, backend = update.station_facts(ctx.ops)
    report = QualifyReport(started_at=datetime.now(UTC), repo_head=runner.repo_head(ctx.repo))
    names: list[HarnessName] = [opts.harness] if opts.harness else list(harness_versions.HARNESSES)
    for name in names:
        q = qualify_harness(ctx, opts, name, validated, backend)
        if q.verdict == "SKIPPED" and opts.harness is not None:
            q.verdict = "FAIL"
            q.actions.append(f"{PROFILES[name].label} is not installed (`uv run b1500 update` or deployment Step 1.6)")
        report.harnesses.append(q)
        ctx.say(f"{PROFILES[name].label}: {q.verdict}" + (f" (report {q.report})" if q.report else ""))
        if q.verdict == "INFRA_STOP":
            ctx.say("INFRA STOP: nothing more runs (owner rule: stop, no retries; tell the owner and wait)")
            break
    verdicts = [q.verdict for q in report.harnesses]
    if "INFRA_STOP" in verdicts:
        report.exit_code = 3
    elif "FAIL" in verdicts or not any(v == "PASS" for v in verdicts):
        report.exit_code = 1
    else:
        report.exit_code = 0
    return report


def format_summary(report: QualifyReport) -> str:
    """The terminal summary: per harness the ladder, the verdict, the report and what to do next."""
    lines = []
    for q in report.harnesses:
        ladder = " → ".join(f"{t.tier} {t.verdict}" for t in q.tiers) or "not run"
        lines.append(f"{PROFILES[q.harness].label} {q.version or ''}: {q.verdict} ({ladder})".replace("  ", " "))
        for tier in q.tiers:
            lines += [f"  {tier.tier} {c.verdict:4} {c.name}: {c.detail}" for c in tier.checks if c.verdict != "pass"]
            lines += [f"  {tier.tier} FAIL {s.session}: {', '.join(s.failed)}" for s in tier.sessions if not s.passed]
            lines += [f"  {tier.tier} note {s.session}: {n}" for s in tier.sessions for n in s.notes]
            lines += [f"  {tier.tier} ran because: {tier.why}"] if tier.why else []
        lines += [f"  report: {q.report}"] if q.report else []
        lines += [f"  do: {a}" for a in q.actions] + [f"  note: {n}" for n in q.notes]
    return "\n".join(lines)
