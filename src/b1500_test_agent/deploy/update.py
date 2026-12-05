"""``uv run b1500 update``: the operator's one command that brings this clone and its harnesses up to date; one line
per step, then ``Ready.`` (exit 0) or ``Not ready. Do this:`` with numbered actions (exit 1).

Steps: **guard** (notes the actor: ``human`` in the human's own terminal, else ``agent``: ``human_terminal_refusal``),
**idle** (no instrument lock held, no in-flight marker, no fault latched; ``--with-fault`` lets a latched fault pass and
it stays latched), **repo** (default branch, clean tracked tree, ``git pull --ff-only``), **environment** (``uv sync
--frozen``; after a pull the pulled code continues: ``update --continue``), **wiring** (``harness init --check``, drift
re-rendered), **versions** (each installed harness to ``config/harness/validated.yaml`` with its one installer, after a
y/N in the human's own terminal; an agent's update never installs one), **checks** (signed in, the approval mode as a
note, the server starts as each config says, ``b1500 doctor`` without FAIL; except with ``--check``, the fault latch
read again and, after a pull inside an agent session, the harness restart). Output ``update`` cannot read is a note,
never a block; ``--check`` changes nothing and runs anywhere.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, Field

from b1500_test_agent.config import ConfigLoader
from b1500_test_agent.deploy import doctor, harness, harness_versions, mcp_smoke
from b1500_test_agent.deploy.harness_versions import HARNESSES, PROFILES, HarnessName, Installed
from b1500_test_agent.errors import InvalidConfigError
from b1500_test_agent.paths import Paths, find_repo_root
from b1500_test_agent.session.fault import FaultLatch
from b1500_test_agent.session.inflight import marker_files
from b1500_test_agent.session.lock import InstrumentLock
from b1500_test_agent.transport.audit import NullAuditSink

AGENT_MARKERS: Final = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "AI_AGENT")
AGENT_MARKER_PREFIXES: Final = ("CODEX_SANDBOX", "CODEX_MANAGED_BY_")
"""Environment variables a harness sets in the shells of its agent (Codex's npm launcher sets ``CODEX_MANAGED_BY_*``,
its sandboxed shells ``CODEX_SANDBOX*``)."""
STEPS: Final = ("guard", "idle", "repo", "environment", "wiring", "versions", "checks")
PULL_TIMEOUT_S: Final = 300.0
SYNC_TIMEOUT_S: Final = 1800.0
INSTALL_TIMEOUT_S: Final = 1800.0
STATUS_TIMEOUT_S: Final = 60.0
LIST_MAX: Final = 4
APPROVAL_CHECK: Final = "approval mode"
_NETWORK = ("could not resolve host", "unable to access", "failed to connect", "could not read from remote",
            "connection timed out", "network is unreachable", "operation timed out", "connection refused",
            "connection reset", "ssl", "proxy", "could not connect")
_DIVERGED = ("not possible to fast-forward", "diverg", "cannot fast-forward", "non-fast-forward")

StepName = Literal["guard", "idle", "repo", "environment", "wiring", "versions", "checks"]
StepStatus = Literal["ok", "changed", "skipped", "action"]
Actor = Literal["human", "agent"]


class UpdateStep(BaseModel):
    """One step line: ``action`` when it added to the list of things to do."""

    step: StepName
    status: StepStatus
    detail: str


class UpdateReport(BaseModel):
    """What ``update`` did and found; ``ready`` is the verdict."""

    mode: Literal["update", "check", "continue"]
    ready: bool = False
    actor: Actor = Field(default="human", description="human in the human's own terminal, else agent (guard step).")
    steps: list[UpdateStep] = Field(default_factory=list)
    actions: list[str] = Field(default_factory=list, description="Numbered list of what the human does next.")
    notes: list[str] = Field(default_factory=list, description="Facts worth knowing that block nothing.")
    handed_over: int | None = Field(default=None, description="Exit code of `update --continue` run from the "
                                                              "pulled code (the verdict is that process's).")


@dataclass(frozen=True)
class Output:
    """A finished command: exit code (``None`` = could not run: missing, timeout, OS error), stdout and stderr."""

    code: int | None
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.code == 0

    @property
    def text(self) -> str:
        return f"{self.stdout}\n{self.stderr}".strip()

    def last_line(self) -> str:
        lines = [line.strip() for line in self.text.splitlines() if line.strip()]
        return lines[-1] if lines else ("could not run" if self.code is None else f"exit {self.code}")


@dataclass
class UpdateContext:
    """Everything ``update`` touches, injectable for tests."""

    repo: Path
    environ: Mapping[str, str]
    windows: bool
    home: Path
    interactive: bool
    ask: Callable[[str], bool]
    say: Callable[[str], None]
    station: tuple[bool, Path, str] | None = None
    """``(lab station, state dir, backend)``; ``None`` = read from the configuration."""
    smoke: Callable[[Path, str], tuple[bool, str]] | None = None
    doctor_report: Callable[[], doctor.DoctorReport] | None = None

    @classmethod
    def default(cls, *, interactive: bool, ask: Callable[[str], bool], say: Callable[[str], None]) -> UpdateContext:
        return cls(repo=find_repo_root(), environ=os.environ, windows=sys.platform == "win32", home=Path.home(),
                   interactive=interactive, ask=ask, say=say)

    def env(self, name: str) -> str | None:
        """An environment variable; case-insensitive on Windows (PowerShell ``$env:`` names)."""
        if not self.windows:
            return self.environ.get(name)
        return next((v for k, v in self.environ.items() if k.upper() == name.upper()), None)

    def which(self, name: str) -> str | None:
        return shutil.which(name, path=self.env("PATH") or os.defpath)

    def run(self, argv: list[str], *, timeout: float = STATUS_TIMEOUT_S, cwd: Path | None = None,
            terminal: bool = False, live: bool = False) -> Output:
        """Run ``argv``; ``terminal`` keeps standard input (git credential prompts), ``live`` also the output."""
        try:
            result = subprocess.run(argv, cwd=cwd, env=dict(self.environ), timeout=timeout, check=False,
                                    stdin=None if terminal or live else subprocess.DEVNULL,
                                    capture_output=not live, text=True, encoding="utf-8", errors="replace")
        except (OSError, subprocess.SubprocessError) as exc:
            return Output(None, "", str(exc))
        return Output(result.returncode, result.stdout or "", result.stderr or "")

    def runner(self) -> harness_versions.Runner:
        def run(argv: list[str]) -> tuple[int | None, str]:
            out = self.run(argv, timeout=harness_versions.VERSION_TIMEOUT_S)
            return out.code, out.text
        return run


@dataclass
class _Record:
    """The report under construction; prints each step line as it is decided."""

    ctx: UpdateContext
    report: UpdateReport
    choices: list[str] = field(default_factory=list)  # notes that state the human's choice (``OperatorCheck``)
    _actions: dict[str, int] = field(default_factory=dict)

    def action(self, step: str, text: str) -> None:
        self.report.actions.append(text)
        self._actions[step] = self._actions.get(step, 0) + 1

    def note(self, text: str, *, choice: bool = False) -> None:
        self.report.notes.append(text)
        self.choices += [text] if choice else []

    def step(self, step: StepName, detail: str, *, changed: bool = False, skipped: bool = False) -> None:
        status: StepStatus = ("action" if self._actions.get(step) else "changed" if changed
                              else "skipped" if skipped else "ok")
        self.report.steps.append(UpdateStep(step=step, status=status, detail=detail))
        self.ctx.say(f"{step:<12} {status:<8} {detail}")


def _listed(items: list[str]) -> str:
    more = f" (+{len(items) - LIST_MAX} more)" if len(items) > LIST_MAX else ""
    return ", ".join(items[:LIST_MAX]) + more


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


# -- guard -----------------------------------------------------------------------------------------------------------


def agent_markers(environ: Mapping[str, str]) -> list[str]:
    """The harness markers present in ``environ`` (names compared in upper case: Windows names are case-free)."""
    return sorted(name for name in environ if name.upper() in AGENT_MARKERS
                  or name.upper().startswith(AGENT_MARKER_PREFIXES))


def human_terminal_refusal(environ: Mapping[str, str], interactive: bool) -> str | None:
    """Why this process is not the human's own terminal, or ``None`` in it.

    Two independent conditions: an agent session marker in ``environ`` and no interactive terminal. Its users:
    ``update`` (the actor its guard step notes; only the human's own terminal installs a harness version),
    ``dev harness qualify --candidate`` (runs only in the human's own terminal) and ``adapters.cli.core.human_refusal``
    (the actor of the admin commands and of the bring-up ledger)."""
    markers = agent_markers(environ)
    if markers:
        return f"agent session marker {', '.join(markers)} in the environment"
    if not interactive:
        return "no interactive terminal (standard input is not a terminal)"
    return None


def _guard(ctx: UpdateContext, rec: _Record, *, check: bool) -> Actor:
    """Note the actor (never refuses): ``human`` in the human's own terminal, else ``agent``."""
    why = human_terminal_refusal(ctx.environ, ctx.interactive)
    actor: Actor = "human" if why is None else "agent"
    rec.report.actor = actor
    who = "actor human (interactive terminal, no agent session)" if why is None else f"actor agent ({why})"
    if check:
        rec.step("guard", f"--check changes nothing and runs anywhere; {who}", skipped=True)
    else:
        rec.step("guard", who + ("" if why is None else "; it installs no harness version"))
    return actor


# -- idle ------------------------------------------------------------------------------------------------------------


IDLE_ADVICE: Final = ("let the run end or stop it (`uv run b1500 shutdown` cancels a run of any process and recovers "
                      "an interrupted one); a latched fault: clear it after a verified shutdown (`uv run b1500 fault "
                      "clear --by NAME --reason TEXT`) or, to pull the fix it waits for, run `uv run b1500 update "
                      "--with-fault` (the latch stays); close every Codex and Claude Code window, then run `uv run "
                      "b1500 update` again; nothing was changed")
FAULT_ACTION: Final = ("fault latched: clear it after a verified shutdown on the new code (`uv run b1500 fault clear "
                       "--by NAME --reason TEXT`)")
RESTART_ACTION: Final = ("restart the harness so the b1500 server loads the new code (close the Codex or Claude Code "
                         "session and open it again)")


def instrument_in_use(state_dir: Path) -> tuple[list[str], str | None]:
    """What says the instrument is in use, from the files of ``state_dir`` only: every held instrument lock (with its
    holder) and every in-flight marker; and the latched fault's reason (an unreadable latch counts), else ``None``."""
    state = Path(state_dir)
    found: list[str] = []
    locks = state / "locks"
    for lock_file in sorted(locks.glob("*.lock")) if locks.is_dir() else []:
        try:
            lock = InstrumentLock(state, lock_file.stem)
        except ValueError:  # a stray file name with no usable characters
            continue
        if lock.is_held():
            holder = lock.holder()
            who = f" by pid {holder.pid} on {holder.host} ({holder.adapter})" if holder is not None else ""
            found.append(f"instrument lock {lock_file.stem} held{who}")
    found += [f"in-flight marker {marker.describe(state)}" for marker in marker_files(state)]
    return found, latched_fault(state)


def latched_fault(state_dir: Path) -> str | None:
    """The reason of the fault latched in ``state_dir`` (an unreadable or corrupt ``fault.json`` counts), else
    ``None``."""
    fault = FaultLatch(Path(state_dir), audit=NullAuditSink(), backend="sim").get()
    return None if fault is None else fault.reason


def _idle(ctx: UpdateContext, rec: _Record, state_dir: Path, *, check: bool, with_fault: bool) -> bool:
    """Returns False when ``update`` stops here (never with ``check``). ``with_fault`` (not with ``check``): a
    latched fault alone is a note and the update goes on; it stays latched."""
    try:
        busy, fault = instrument_in_use(state_dir)
    except OSError as exc:
        busy, fault = [f"the state folder {state_dir.as_posix()} cannot be read ({exc})"], None
    if fault is not None and with_fault and not check and not busy:
        rec.note(f"fault latched ({fault}): --with-fault lets the update go on and the latch stays; no plan runs "
                 "until it is cleared after a verified shutdown on the new code")
        rec.step("idle", "no instrument lock held, no in-flight marker; fault latched (--with-fault: kept)")
        return True
    found = [*busy, *([f"fault latched: {fault}"] if fault is not None else [])]
    if not found:
        rec.step("idle", "no instrument lock held, no in-flight marker, no fault latched")
        return True
    rec.action("idle", f"the instrument is in use or not known to be safe ({_listed(found)}): {IDLE_ADVICE}")
    rec.step("idle", f"{len(found)} finding(s) in {state_dir.as_posix()}")
    return check


# -- repo ------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Pulled:
    before: str
    after: str
    lock_changed: bool


def _pull_problem(text: str, default: str) -> str:
    low = text.lower()
    if any(key in low for key in _DIVERGED):
        return (f"this clone has commits that are not on origin/{default} (the histories diverged): nothing was "
                "changed; ask the maintainer")
    if any(key in low for key in _NETWORK):
        return ("git could not reach origin (no network, proxy or sign-in problem): nothing was changed; connect "
                "and run `uv run b1500 update` again")
    if "no tracking information" in low:
        return f"branch {default} has no upstream (origin/{default}): nothing was changed; ask the maintainer"
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return f"git pull failed ({lines[-1] if lines else 'no output'}): nothing was changed; ask the maintainer"


def _repo(ctx: UpdateContext, rec: _Record, *, check: bool) -> _Pulled | None:
    git = ctx.which("git")
    if git is None:
        rec.action("repo", "Git is not on PATH: install Git for Windows (deployment Step 1), then run `uv run b1500 "
                           "update` again")
        rec.step("repo", "git not found")
        return None

    def g(*args: str, timeout: float = STATUS_TIMEOUT_S, terminal: bool = False) -> Output:
        return ctx.run([git, "-C", str(ctx.repo), *args], timeout=timeout, terminal=terminal)

    head = g("rev-parse", "--abbrev-ref", "HEAD")
    if not head.ok:
        rec.action("repo", f"{ctx.repo.as_posix()} is not a usable git clone ({head.last_line()}): ask the "
                           "maintainer")
        rec.step("repo", "not a git clone")
        return None
    branch = head.stdout.strip()
    origin_head = g("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    default = origin_head.stdout.strip().removeprefix("origin/") if origin_head.ok and origin_head.stdout.strip() \
        else "main"
    found: list[str] = []
    if branch != default:
        rec.action("repo", f"the clone is on {'a detached HEAD' if branch == 'HEAD' else f'branch {branch}'}, not "
                           f"{default}: `git switch {default}`, then run `uv run b1500 update` again (nothing was "
                           "changed)")
        found.append(f"on {branch}, not {default}")
    status = g("status", "--porcelain=v1", "--untracked-files=no")
    dirty = [line[3:].strip() for line in status.stdout.splitlines() if line.strip()]
    if not status.ok or dirty:
        listed = _listed(dirty) if dirty else status.last_line()
        rec.action("repo", f"tracked files are changed in this clone ({listed}): nothing was changed; ask the "
                           "maintainer (files under git are never edited on this PC)")
        found.append(f"{len(dirty)} changed tracked file(s)")
    if check:  # report every finding and go on: --check changes nothing
        counts = g("rev-list", "--left-right", "--count", "HEAD...@{upstream}").stdout.split()
        behind = int(counts[1]) if len(counts) == 2 and counts[1].isdigit() else 0
        if behind:
            rec.note(f"origin/{default} had {behind} newer commit(s) at the last fetch: `uv run b1500 update` pulls "
                     "them")
        rec.step("repo", f"{branch}, {', '.join(found) or 'clean'} (--check: nothing fetched)")
        return _Pulled("", "", False)
    if found:
        rec.step("repo", "; ".join(found))
        return None
    before = g("rev-parse", "HEAD").stdout.strip()
    pull = g("pull", "--ff-only", timeout=PULL_TIMEOUT_S, terminal=True)
    if not pull.ok:
        rec.action("repo", _pull_problem(pull.text, default))
        rec.step("repo", f"git pull --ff-only failed on {default}")
        return None
    after = g("rev-parse", "HEAD").stdout.strip()
    if before == after:
        rec.step("repo", f"{default} is up to date ({after[:7]})")
        return _Pulled(before, after, False)
    changed = g("diff", "--name-only", before, after).stdout.splitlines()
    count = g("rev-list", "--count", f"{before}..{after}").stdout.strip() or "?"
    rec.step("repo", f"pulled {before[:7]}..{after[:7]} ({count} commit(s)) on {default}", changed=True)
    return _Pulled(before, after, "uv.lock" in {name.strip() for name in changed})


# -- environment -----------------------------------------------------------------------------------------------------


def _environment(ctx: UpdateContext, rec: _Record, pulled: _Pulled, *, check: bool) -> bool:
    """Sync the environment; returns False when the update stops here or was handed to the pulled code."""
    uv = ctx.which("uv")
    if uv is None:
        rec.action("environment", "uv is not on PATH: install uv (deployment Step 1), then run `uv run b1500 "
                                  "update` again")
        rec.step("environment", "uv not found")
        return False
    project = ["--project", str(ctx.repo)]
    if check:
        out = ctx.run([uv, "sync", "--frozen", "--check", "--offline", *project], timeout=STATUS_TIMEOUT_S * 2)
        if out.ok:
            rec.step("environment", "matches uv.lock")
        elif out.code is None:
            rec.note(f"could not check the environment against uv.lock ({out.last_line()})")
            rec.step("environment", "not checked")
        else:
            rec.action("environment", "the environment does not match uv.lock: run `uv run b1500 update`")
            rec.step("environment", "differs from uv.lock")
        return True
    if pulled.lock_changed and _truthy(ctx.env("UV_OFFLINE")):
        rec.action("environment", "a new wheelhouse is needed: this pull changed uv.lock and uv is offline "
                                  "(UV_OFFLINE); build it on the Mac and install it (deployment-windows.md § Offline "
                                  "wheelhouse), then run `uv run b1500 update` again")
        rec.step("environment", "uv.lock changed, offline: not synced")
        return False
    out = ctx.run([uv, "sync", "--frozen", *project], timeout=SYNC_TIMEOUT_S, terminal=True)
    if not out.ok:
        rec.action("environment", f"`uv sync --frozen` failed ({out.last_line()}): close every Codex and Claude "
                                  "Code window (a running b1500 server keeps its files open on Windows), then run "
                                  "`uv run b1500 update` again")
        rec.step("environment", "uv sync --frozen failed")
        return False
    rec.step("environment", f"uv sync --frozen: {out.last_line()}")
    if pulled.before != pulled.after:
        ctx.say("update: continuing with the pulled code (update --continue)")
        child = ctx.run([uv, "run", "--frozen", *project, "b1500", "update", "--continue"], cwd=ctx.repo, live=True,
                        timeout=SYNC_TIMEOUT_S * 2)
        rec.report.handed_over = 1 if child.code is None else child.code
        if child.code is None:
            ctx.say(f"update --continue could not run ({child.last_line()}): run `uv run b1500 update` again")
        return False
    return True


# -- wiring ----------------------------------------------------------------------------------------------------------


def _wiring(ctx: UpdateContext, rec: _Record, *, check: bool) -> list[HarnessName]:
    """Check and repair the generated configs; returns the harnesses that have one."""
    generated: list[HarnessName] = [n for n, p in PROFILES.items() if (ctx.repo / p.generated_config).is_file()]
    for name in HARNESSES:
        if name not in generated and ctx.which(PROFILES[name].executable) is not None and generated:
            rec.note(f"{PROFILES[name].label} is installed but not wired in this clone: `uv run b1500 harness init "
                     f"{PROFILES[name].init_flag}` if you use it")
    if not generated:
        rec.action("wiring", "no harness is wired in this clone: `uv run b1500 harness init --codex` (and "
                             "`--claude` for Claude Code), then run `uv run b1500 update` again")
        rec.step("wiring", "no generated harness config")
        return generated
    repaired: list[str] = []
    for name in generated:
        target = PROFILES[name]
        found = harness.check(ctx.repo, [name])
        if found.ok:
            continue
        if check:
            rec.action("wiring", f"{found.problems[0]}: `uv run b1500 update` (or `uv run b1500 harness init "
                                 f"{target.init_flag}`) re-renders it")
            continue
        harness.init(ctx.repo, [name])
        again = harness.check(ctx.repo, [name])
        if again.ok:
            repaired.append(target.generated_config)
            continue
        more = f" (+{len(again.problems) - 1} more: `uv run b1500 harness init {target.init_flag} --check`)" \
            if len(again.problems) > 1 else ""
        rec.action("wiring", f"{again.problems[0]}{more}")
    outputs = ", ".join(PROFILES[n].generated_config for n in generated)
    rec.step("wiring", f"{outputs} checked" + (f"; re-rendered {', '.join(repaired)}" if repaired else ""),
             changed=bool(repaired))
    return generated


# -- versions --------------------------------------------------------------------------------------------------------


def _install(ctx: UpdateContext, rec: _Record, found: Installed, want: str) -> Installed | None:
    """Install ``want`` with the one installer of the harness after the human's y/N in their own terminal; the CLI
    read again. Inside an agent session or without a terminal it neither asks nor installs: the action names the
    installer command (updating the harness the agent runs in is the human's moment)."""
    name, label = found.harness, PROFILES[found.harness].label
    command = harness_versions.installer_command(name, want)
    why = human_terminal_refusal(ctx.environ, ctx.interactive)
    if why is not None:
        rec.action("versions", f"{label} {found.version} is not the validated {want}: the human installs it in their "
                               f"own terminal with `{command}` (this update installs no harness: {why})")
        return None
    if not ctx.ask(f"Install {label} {want} now (installed: {found.version})?"):
        rec.action("versions", f"{label} {found.version} is not the validated {want}: run `uv run b1500 update` "
                               f"again and answer y, or install it yourself: `{command}`")
        return None
    tool = harness_versions.installer_tool(name, found, ctx.which)
    if tool is None:
        rec.action("versions", f"npm is not on PATH: install Node.js LTS (deployment Step 1), then run `uv run b1500 "
                               f"update` again (it runs `{command}`)")
        return None
    ctx.say(f"installing {label} {want}: {command}")
    out = ctx.run(harness_versions.installer_argv(name, want, tool), timeout=INSTALL_TIMEOUT_S, terminal=True)
    again = harness_versions.find_installed(name, which=ctx.which, run=ctx.runner())
    if out.ok and again is not None and again.version == want:
        return again
    now = again.version if again is not None else "none"
    exe = PROFILES[name].executable
    result = f"the installer failed ({out.last_line()})" if not out.ok else f"`{exe} --version` now says {now}"
    rec.action("versions", f"{label} {want} was not installed: {result}; install it yourself with `{command}`, then "
                           "run `uv run b1500 update` again")
    return None


def _versions(ctx: UpdateContext, rec: _Record, *, check: bool) -> None:
    """Bring each installed harness to its validated version."""
    try:
        validated = harness_versions.load_validated(ctx.repo)
    except harness_versions.ValidatedError as exc:
        rec.action("versions", f"{exc}; ask the maintainer")
        rec.step("versions", "no validated versions")
        return
    parts: list[str] = []
    present = 0
    changed = False
    for name in HARNESSES:
        want, label = validated.get(name), PROFILES[name].label
        found = harness_versions.find_installed(name, which=ctx.which, run=ctx.runner())
        if found is None:
            parts.append(f"{label} not installed" + (" (optional)" if name == "claude" else ""))
            continue
        present += 1
        if found.version is None:
            rec.note(f"could not read `{PROFILES[name].executable} --version` ({found.raw!r}); the validated version "
                     f"is {want.version}")
            parts.append(f"{label} version unreadable")
            continue
        if found.version == want.version:
            parts.append(f"{label} {found.version} = validated")
            continue
        if check:
            rec.action("versions", f"{label} {found.version} is installed, {want.version} is validated: run `uv run "
                                   "b1500 update`")
            parts.append(f"{label} {found.version} != {want.version}")
            continue
        installed = _install(ctx, rec, found, want.version)
        if installed is None:
            parts.append(f"{label} {found.version} != {want.version}")
            continue
        changed = True
        parts.append(f"{label} {found.version} -> {want.version} (installed)")
    if present == 0:
        rec.action("versions", "no coding harness is installed: install Codex (deployment Step 1: Node.js LTS, then "
                               f"`{harness_versions.installer_command('codex', validated.codex.version)}`), sign in, "
                               "then run `uv run b1500 update` again")
    rec.step("versions", "; ".join(parts), changed=changed)


# -- checks ----------------------------------------------------------------------------------------------------------


def claude_settings_path(ctx: UpdateContext) -> Path:
    """Claude Code's user settings (``$CLAUDE_CONFIG_DIR/settings.json`` or ``~/.claude/settings.json``)."""
    base = ctx.env("CLAUDE_CONFIG_DIR")
    return Path(base) / "settings.json" if base else ctx.home / ".claude" / "settings.json"


def codex_home(ctx: UpdateContext) -> Path:
    base = ctx.env("CODEX_HOME")
    return Path(base) if base else ctx.home / ".codex"


def _read_json(path: Path) -> tuple[dict[str, object] | None, str | None]:
    """``(data, None)``, ``({}, None)`` when the file is missing, ``(None, reason)`` when unreadable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError) as exc:
        return None, str(exc)
    return (data, None) if isinstance(data, dict) else (None, "not a JSON object")


def codex_approvals_off(text: str) -> list[str]:
    """The settings of a Codex config that turn approvals off (top level and every ``[profiles.*]`` table)."""
    data = tomllib.loads(text)
    profiles = data.get("profiles") if isinstance(data.get("profiles"), dict) else {}
    tables = [("", data), *((f"profiles.{k}.", v) for k, v in profiles.items() if isinstance(v, dict))]
    found = []
    for where, table in tables:
        if table.get("sandbox_mode") == "danger-full-access":
            found.append(f'{where}sandbox_mode = "danger-full-access"')
        if table.get("approval_policy") == "never":
            found.append(f'{where}approval_policy = "never"')
    return found


def _signed_in(ctx: UpdateContext, rec: _Record, present: dict[HarnessName, str], parts: list[str]) -> None:
    signed = []
    for name, exe in present.items():
        profile = PROFILES[name]
        out = ctx.run([exe, *profile.sign_in_status])
        status, login = (" ".join([profile.executable, *args]) for args in (profile.sign_in_status, profile.sign_in))
        if out.ok:
            signed.append(profile.label)
        elif out.code is None:
            rec.note(f"could not run `{status}` ({out.last_line()})")
        else:
            rec.action("checks", f"{profile.label} is not signed in: run `{login}`")
    if signed:
        parts.append(f"signed in: {', '.join(signed)}")


def _codex_mode(ctx: UpdateContext, rec: _Record) -> str | None:
    """Codex's approval mode: the user config and its profiles (``NAME.config.toml``, chosen with ``-p NAME``)."""
    places, found, default_off, known = [], [], False, True
    home = codex_home(ctx)
    for path in [p for p in [home / "config.toml", *sorted(home.glob("*.config.toml"))] if p.is_file()]:
        try:
            off = codex_approvals_off(path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            rec.note(f"could not read {path} ({exc}): the Codex approval mode it sets is unknown")
            known = False
            continue
        places += [f"{path}: {', '.join(off)}"] if off else []
        found += off
        default_off |= path.name == "config.toml" and any(not f.startswith("profiles.") for f in off)
    if places:
        never = any("approval_policy" in f for f in found)
        effects = [("no Codex prompt for `run_confirmed_plan` (headless Codex refuses the call), so consent rests "
                    "on the agent's stop rule and the server-checked summary")] if never else []
        effects += ["commands run outside the sandbox"] if any("sandbox_mode" in f for f in found) else []
        rec.note(f"Codex approvals off{'' if default_off else ' with a profile'} ({'; '.join(places)}): "
                 f"{'; '.join(effects)}; the forbidden rules still hold (a supported mode, deployment step 8.2)",
                 choice=True)
    mode = "off" if default_off else "on, off with a profile" if places else "on"
    return f"Codex approvals {mode}{' (noted)' if places else ''}" if known else None


def _claude_mode(ctx: UpdateContext, rec: _Record) -> str | None:
    """Claude Code's default permission mode (the personal ``settings.local.json`` outranks the user settings)."""
    mode, where, known = "default", None, True
    for path in (claude_settings_path(ctx), ctx.repo / ".claude" / "settings.local.json"):
        data, problem = _read_json(path)
        perms = data.get("permissions") if data else None
        if data is None:
            rec.note(f"could not read {path} ({problem}): the Claude Code permission mode it sets is unknown")
            known = False
        elif isinstance(perms, dict) and isinstance(perms.get("defaultMode"), str):
            mode, where = perms["defaultMode"], path
    if off := mode == "bypassPermissions":
        rec.note(f"Claude Code approvals off ({where}: \"defaultMode\": \"bypassPermissions\"): it still prompts "
                 "for `run_confirmed_plan` (the server flags the tool to need you) and the deny rules hold; whether "
                 "the guard hook runs in this mode is not verified (a supported mode, deployment step 9.3)",
                 choice=True)
    return (("Claude Code approvals off (noted)" if off else f"Claude Code approvals on ({mode} mode)") if known
            else None)


def _approval_mode(ctx: UpdateContext, rec: _Record, present: dict[HarnessName, str], parts: list[str]) -> None:
    """The user configs' approval mode, on or off (both supported): off is a note naming the file, the setting and
    what it changes, never an action (start flags are not visible here)."""
    parts += [mode for name in present if (mode := (_codex_mode if name == "codex" else _claude_mode)(ctx, rec))]


def default_smoke(config: Path, backend: str) -> tuple[bool, str]:
    """``dev mcp-smoke``: the server starts as ``config`` says, ten tools, the configured backend."""
    try:
        report = mcp_smoke.run_smoke(mcp_smoke.load_launch(config), expect_backend=backend)
    except mcp_smoke.SmokeConfigError as exc:
        return False, str(exc)
    return report.ok, (f"{len(report.tools)} tools" if report.ok else (report.problems or ["failed"])[0])


def _servers(ctx: UpdateContext, rec: _Record, generated: list[HarnessName], backend: str, parts: list[str]) -> None:
    smoke = ctx.smoke or default_smoke
    started = []
    for name in generated:
        rel = PROFILES[name].generated_config
        ok, detail = smoke(ctx.repo / rel, backend)
        if ok:
            started.append(f"{rel} {detail}")
        else:
            expect = f" --expect-backend {backend}" if backend != "sim" else ""
            rec.action("checks", f"the b1500 server does not start as {rel} says ({detail}): details with `uv run "
                                 f"b1500 dev mcp-smoke --config {rel}{expect}`; ask the maintainer")
    if started:
        parts.append(f"server starts ({', '.join(started)})")


def _doctor(ctx: UpdateContext, rec: _Record, parts: list[str]) -> None:
    try:
        report = (ctx.doctor_report or (lambda: doctor.run_doctor(environ=ctx.environ, windows=ctx.windows)))()
    except Exception as exc:  # noqa: BLE001 - a doctor that cannot run is a note, never a block
        rec.note(f"`uv run b1500 doctor` could not run here ({type(exc).__name__}: {exc})")
        return
    fails = [c for c in report.checks if c.status == "FAIL"]
    for check in fails[:LIST_MAX]:
        rec.action("checks", f"`uv run b1500 doctor` FAIL {check.name}: {check.detail}")
    if len(fails) > LIST_MAX:
        rec.action("checks", f"`uv run b1500 doctor` has {len(fails) - LIST_MAX} more FAIL line(s)")
    warns = sum(c.status == "WARN" for c in report.checks)
    if not fails:
        parts.append(f"doctor without FAIL ({warns} WARN)")


def _finish(ctx: UpdateContext, rec: _Record, state_dir: Path, *, restart: bool, parts: list[str]) -> None:
    """The end of every mode but ``--check``: the harness restart after a pull inside an agent session
    (``restart``), then the fault latch read again (an unreadable latch counts): set, it is an action."""
    if restart:
        rec.action("checks", RESTART_ACTION)
    try:
        fault = latched_fault(state_dir)
    except OSError as exc:
        fault = f"the state folder {state_dir.as_posix()} cannot be read ({exc})"
    if fault is None:
        parts.append("no fault latched")
        return
    rec.action("checks", FAULT_ACTION)
    parts.append(f"fault latched ({fault})")


def _checks(ctx: UpdateContext, rec: _Record, generated: list[HarnessName], backend: str, *,
            finish: tuple[Path, bool] | None = None) -> None:
    """The free checks; ``finish``: ``(state dir, restart)`` for ``_finish`` (``None`` with ``--check``)."""
    present: dict[HarnessName, str] = {n: exe for n in HARNESSES
                                       if (exe := ctx.which(PROFILES[n].executable)) is not None}
    parts: list[str] = []
    _signed_in(ctx, rec, present, parts)
    _approval_mode(ctx, rec, present, parts)
    if generated:
        _servers(ctx, rec, generated, backend, parts)
    _doctor(ctx, rec, parts)
    if finish is not None:
        _finish(ctx, rec, finish[0], restart=finish[1], parts=parts)
    rec.step("checks", "; ".join(parts) or "nothing passed")


@dataclass(frozen=True)
class OperatorCheck:
    """One free check for one harness (``None``: harness-independent): its step-line parts, actions, notes and,
    among the notes, the ``choices`` (the human's supported choice: the approval mode)."""

    name: str
    harness: HarnessName | None
    passed: tuple[str, ...]
    actions: tuple[str, ...]
    notes: tuple[str, ...]
    choices: tuple[str, ...] = ()


def operator_checks(ctx: UpdateContext, harnesses: Iterable[HarnessName], *, backend: str) -> list[OperatorCheck]:
    """The free checks (read-only, like ``--check``), one ``OperatorCheck`` per check and installed harness of
    ``harnesses``, plus ``doctor``; a harness without its generated config gets a ``server`` action."""
    found: list[OperatorCheck] = []

    def run(name: str, harness: HarnessName | None, check: Callable[[_Record, list[str]], None]) -> None:
        rec = _Record(ctx, UpdateReport(mode="check"))
        parts: list[str] = []
        check(rec, parts)
        found.append(OperatorCheck(name=name, harness=harness, passed=tuple(parts), actions=tuple(rec.report.actions),
                                   notes=tuple(rec.report.notes), choices=tuple(rec.choices)))

    for name in harnesses:
        exe = ctx.which(PROFILES[name].executable)
        if exe is None:
            continue
        one = {name: exe}
        run("signed in", name, lambda rec, parts, one=one: _signed_in(ctx, rec, one, parts))
        run(APPROVAL_CHECK, name, lambda rec, parts, one=one: _approval_mode(ctx, rec, one, parts))
        target = PROFILES[name]
        if (ctx.repo / target.generated_config).is_file():
            run("server", name, lambda rec, parts, name=name: _servers(ctx, rec, [name], backend, parts))
        else:
            run("server", name, lambda rec, parts, target=target: rec.action(
                "checks", f"{target.generated_config} is missing: `uv run b1500 harness init {target.init_flag}`"))
    run("doctor", None, lambda rec, parts: _doctor(ctx, rec, parts))
    return found


# -- run -------------------------------------------------------------------------------------------------------------


def station_facts(ctx: UpdateContext) -> tuple[bool, Path, str]:
    """``(lab station, state dir, backend)`` from the active configuration (backend ``visa`` = the lab station)."""
    if ctx.station is not None:
        return ctx.station
    try:
        paths = Paths.from_env(ctx.environ, repo_root=ctx.repo)
    except InvalidConfigError:
        return False, ctx.repo / "data" / "state", "sim"
    loader = ConfigLoader(paths)
    try:
        bundle = loader.get()
    except InvalidConfigError:
        shutdown = loader.shutdown_config()  # the settings still name the state folder and the backend
        if shutdown is None:
            return False, paths.state_dir, "sim"
        return shutdown.backend == "visa", shutdown.paths.state_dir, shutdown.backend
    return bundle.backend == "visa", bundle.paths.state_dir, bundle.backend


def run_update(ctx: UpdateContext, *, check: bool = False, continued: bool = False,
               with_fault: bool = False) -> UpdateReport:
    """Run the steps (module docstring); never raises for a finding. ``with_fault``: a latched fault passes the idle
    step (a held lock or an in-flight marker still stops it) and stays latched; the end reads the latch again."""
    mode: Literal["update", "check", "continue"] = "check" if check else "continue" if continued else "update"
    rec = _Record(ctx, UpdateReport(mode=mode))
    ctx.say(f"b1500 update{' --check (changes nothing)' if check else ''}: clone {ctx.repo.as_posix()}")
    _guard(ctx, rec, check=check)
    _lab, state_dir, backend = station_facts(ctx)
    if not continued:
        if not _idle(ctx, rec, state_dir, check=check, with_fault=with_fault):
            return rec.report
        pulled = _repo(ctx, rec, check=check)
        if pulled is None or not _environment(ctx, rec, pulled, check=check):
            return rec.report
    generated = _wiring(ctx, rec, check=check)
    _versions(ctx, rec, check=check)
    # --continue runs only from code a pull changed: inside an agent session the harness's b1500 server still runs
    # the old code until the harness restarts.
    restart = continued and bool(agent_markers(ctx.environ))
    _checks(ctx, rec, generated, backend, finish=None if check else (state_dir, restart))
    rec.report.ready = not rec.report.actions
    return rec.report


def format_verdict(report: UpdateReport) -> str:
    """The notes, then ``Ready.`` or ``Not ready. Do this:`` with the numbered actions."""
    lines = [f"note: {note}" for note in report.notes]
    if report.ready:
        return "\n".join([*lines, "Ready."])
    return "\n".join([*lines, "Not ready. Do this:", *(f"{i}. {a}" for i, a in enumerate(report.actions, 1))])
