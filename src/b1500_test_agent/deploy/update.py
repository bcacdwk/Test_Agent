"""``uv run b1500 update`` (v2.1 plan §2.2): the operator's one command that brings this clone and its harnesses up
to date and says plainly whether the station is ready.

Steps, one line each, then ``Ready.`` (exit 0) or ``Not ready. Do this:`` with a numbered list (exit 1):

1. **guard**: refuses inside an agent session (a harness marker in the environment: ``CLAUDECODE``,
   ``CLAUDE_CODE_ENTRYPOINT``, ``AI_AGENT``, ``CODEX_SANDBOX*``, ``CODEX_MANAGED_BY_*``) and without an interactive
   terminal (two independent conditions, ``human_terminal_refusal``: the same check the human-only CLI commands
   make); ``--check`` runs anywhere.
1b. **idle**: stops before anything changes while the instrument is in use or not known to be safe: an instrument
   lock held (a run or session of any process), an in-flight marker (a run going on or interrupted) or the fault
   latch set, read from the state folder of the active configuration (file reads only, as ``b1500 lock status``;
   while the configuration is invalid, the state folder ``safe_shutdown`` uses). A pull and ``uv sync`` under a
   running server or run would swap the code it loads during its cleanup or recovery. ``--check`` reports it as an
   action; ``--continue`` (after the pull) does not repeat it.
2. **repo**: on the default branch with a clean tracked tree, ``git pull --ff-only``. A changed tracked file, another
   branch, diverged history or no network stops it with one plain action; nothing is changed. Untracked files that
   the incoming commits add (the lab's copies of reviewed records and fixtures, handed over and committed by the
   maintainer) make the pull refuse: ``incoming_untracked`` names each and says whether its bytes are identical to
   the incoming file (then the copy is safe to delete); ``--check`` names them against the last fetch.
3. **environment**: ``uv sync --frozen``; when the pull brought commits it re-runs itself from the pulled code
   (``update --continue``: steps 4-8), so a change to ``update`` takes effect in the same call. Offline
   (``UV_OFFLINE``) with a changed ``uv.lock``: a new wheelhouse is needed (it stops before syncing).
4. **wiring**: ``harness init --check`` per generated config; drift is re-rendered (``harness init``) and checked
   again; a harness CLI without its config is a note, no config at all an action.
5. **versions**: each installed harness against ``config/harness/validated.yaml`` (``harness_versions``); another
   version is installed after a y/N question with the one installer per harness, then read again; another install
   method gets its one-time switch command; a missing CLI is skipped (Claude Code is optional), none at all is an
   action.
6. **hold** (lab station = backend ``visa``): Claude Code's auto-update off (``DISABLE_AUTOUPDATER`` in the environment
   or the user settings' ``env``; never ``DISABLE_UPDATES``) and, on Windows, the local qualification of the validated
   versions; notes, never a block.
7. **checks** (free): signed in (``codex login status``, ``claude auth status``), the user configs' approval mode (off
   is a note, OD30-10), ``claude doctor`` lists no invalid entry of ``.claude/settings.json`` (ATV-34), ``codex
   execpolicy check`` forbids every spelling of the human-only commands (``harness.FORBIDDEN_PREFIXES``), the clone
   trusted by each harness, ``dev mcp-smoke`` per generated config, ``b1500 doctor`` without FAIL.
8. **verdict**.

Fail-safe rule: output ``update`` cannot read (a changed ``claude doctor`` wording, an unreadable user config) is a
note, never a block: the same versions passed the maintainer's checks first. ``--check`` changes nothing (no pull,
sync, re-render or install; only the harnesses' own status commands and a throw-away server start run).
``operator_checks`` runs the checks of step 7 one by one per harness for the maintainer's ``dev harness qualify``
(T0, ``harness_qualify.py``).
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
from b1500_test_agent.deploy import doctor, harness, harness_versions, mcp_smoke, trust
from b1500_test_agent.deploy.harness_versions import HARNESSES, PROFILES, HarnessName, Installed
from b1500_test_agent.errors import InvalidConfigError
from b1500_test_agent.paths import Paths, find_repo_root
from b1500_test_agent.session.fault import FaultLatch
from b1500_test_agent.session.inflight import marker_files
from b1500_test_agent.session.lock import InstrumentLock
from b1500_test_agent.transport.audit import NullAuditSink

AGENT_MARKERS: Final = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "AI_AGENT")
AGENT_MARKER_PREFIXES: Final = ("CODEX_SANDBOX", "CODEX_MANAGED_BY_")
"""Environment variables a harness sets in the shells of its agent (Codex's npm launcher sets ``CODEX_MANAGED_BY_*``;
its sandboxed shells ``CODEX_SANDBOX*``, ATV-40)."""
REFUSAL: Final = "Run `uv run b1500 update` yourself in a terminal window, not through the agent."
STEPS: Final = ("guard", "idle", "repo", "environment", "wiring", "versions", "hold", "checks")
PULL_TIMEOUT_S: Final = 300.0
SYNC_TIMEOUT_S: Final = 1800.0
INSTALL_TIMEOUT_S: Final = 1800.0
STATUS_TIMEOUT_S: Final = 60.0
LIST_MAX: Final = 4
APPROVAL_CHECK: Final = "approval mode"
UNTRACKED_MAX: Final = 12
"""Untracked copies named per kind (identical, differing) in the repo step's action."""
_NETWORK = ("could not resolve host", "unable to access", "failed to connect", "could not read from remote",
            "connection timed out", "network is unreachable", "operation timed out", "connection refused",
            "connection reset", "ssl", "proxy", "could not connect")
_DIVERGED = ("not possible to fast-forward", "diverg", "cannot fast-forward", "non-fast-forward")

StepName = Literal["guard", "idle", "repo", "environment", "wiring", "versions", "hold", "checks"]
StepStatus = Literal["ok", "changed", "skipped", "action", "refused"]


class UpdateStep(BaseModel):
    """One step line: ``action`` when it added to the list of things to do."""

    step: StepName
    status: StepStatus
    detail: str


class UpdateReport(BaseModel):
    """What ``update`` did and found; ``ready`` is the verdict."""

    mode: Literal["update", "check", "continue"]
    ready: bool = False
    refused: bool = False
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
    """Everything ``update`` touches, injectable for tests (platform, environment, home folder, prompts, server
    smoke test, doctor, station facts)."""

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


# -- 1 guard ---------------------------------------------------------------------------------------------------------


def agent_markers(environ: Mapping[str, str]) -> list[str]:
    """The harness markers present in ``environ`` (names compared in upper case: Windows names are case-free)."""
    return sorted(name for name in environ if name.upper() in AGENT_MARKERS
                  or name.upper().startswith(AGENT_MARKER_PREFIXES))


def human_terminal_refusal(environ: Mapping[str, str], interactive: bool) -> str | None:
    """Why a command that belongs to the human refuses to run here, or ``None`` in the human's own terminal.

    Two independent conditions: an agent session marker in ``environ`` (``agent_markers``) and no interactive terminal
    (``interactive`` false: standard input is not a TTY). The one check of ``update`` (step 1), ``dev harness qualify
    --candidate`` and the human-only CLI commands ``fault clear``, ``run --confirm``, ``config init`` and ``config
    adopt``: the harness rules stop the literal spellings, this check stops every spelling that reaches the CLI from an
    agent's shell."""
    markers = agent_markers(environ)
    if markers:
        return f"agent session marker {', '.join(markers)} in the environment"
    if not interactive:
        return "no interactive terminal (standard input is not a terminal)"
    return None


def _guard(ctx: UpdateContext, rec: _Record, *, check: bool) -> bool:
    if check:
        rec.step("guard", "--check changes nothing and runs anywhere", skipped=True)
        return True
    why = human_terminal_refusal(ctx.environ, ctx.interactive)
    if why is None:
        rec.step("guard", "interactive terminal, no agent session")
        return True
    rec.report.refused = True
    rec.report.steps.append(UpdateStep(step="guard", status="refused", detail=f"{why}; nothing was changed"))
    ctx.say(f"{'guard':<12} {'refused':<8} {why}; nothing was changed")
    return False


# -- 1b idle ---------------------------------------------------------------------------------------------------------


IDLE_ADVICE: Final = ("let the run end or stop it (`uv run b1500 shutdown` cancels a run of any process and recovers "
                      "an interrupted one), have a latched fault reviewed and cleared by a human (`uv run b1500 fault "
                      "clear`), close every Codex and Claude Code window, then run `uv run b1500 update` again; "
                      "nothing was changed")


def instrument_in_use(state_dir: Path) -> list[str]:
    """What says the instrument is in use or not known to be safe, from the files of ``state_dir`` only (as ``b1500
    lock status``; nothing is sent to the instrument): every instrument lock some process holds (with its holder when
    the sidecar names it), every in-flight marker (running or stale) and the fault latch (an unreadable
    ``fault.json`` counts as latched)."""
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
    fault = FaultLatch(state, audit=NullAuditSink(), backend="sim").get()
    if fault is not None:
        found.append(f"fault latched: {fault.reason}")
    return found


def _idle(ctx: UpdateContext, rec: _Record, state_dir: Path, *, check: bool) -> bool:
    """Step 1b; returns False when ``update`` stops here (never with ``check``)."""
    try:
        busy = instrument_in_use(state_dir)
    except OSError as exc:
        busy = [f"the state folder {state_dir.as_posix()} cannot be read ({exc})"]
    if not busy:
        rec.step("idle", "no instrument lock held, no in-flight marker, no fault latched")
        return True
    rec.action("idle", f"the instrument is in use or not known to be safe ({_listed(busy)}): {IDLE_ADVICE}")
    rec.step("idle", f"{len(busy)} finding(s) in {state_dir.as_posix()}")
    return check


# -- 2 repo ----------------------------------------------------------------------------------------------------------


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
            clash = incoming_untracked(g)
            if clash:
                rec.action("repo", untracked_action(clash))
                found.append(f"{len(clash)} untracked file(s) the incoming commits add")
        rec.step("repo", f"{branch}, {', '.join(found) or 'clean'} (--check: nothing fetched)")
        return _Pulled("", "", False)
    if found:
        rec.step("repo", "; ".join(found))
        return None
    before = g("rev-parse", "HEAD").stdout.strip()
    pull = g("pull", "--ff-only", timeout=PULL_TIMEOUT_S, terminal=True)
    if not pull.ok:
        clash = incoming_untracked(g)  # the pull fetched first: the upstream is the incoming state
        rec.action("repo", untracked_action(clash) if clash else _pull_problem(pull.text, default))
        rec.step("repo", f"git pull --ff-only failed on {default}"
                         + (f": {len(clash)} untracked file(s) the incoming commits add" if clash else ""))
        return None
    after = g("rev-parse", "HEAD").stdout.strip()
    if before == after:
        rec.step("repo", f"{default} is up to date ({after[:7]})")
        return _Pulled(before, after, False)
    changed = g("diff", "--name-only", before, after).stdout.splitlines()
    count = g("rev-list", "--count", f"{before}..{after}").stdout.strip() or "?"
    rec.step("repo", f"pulled {before[:7]}..{after[:7]} ({count} commit(s)) on {default}", changed=True)
    return _Pulled(before, after, "uv.lock" in {name.strip() for name in changed})


def incoming_untracked(git: Callable[..., Output], upstream: str = "@{upstream}") -> list[tuple[str, bool]]:
    """The untracked files of the work tree (``.gitignore`` respected) that the commits up to ``upstream`` add, each
    with whether the copy here is identical to the incoming file: ``git hash-object`` of the copy (git's own line-end
    rules applied) equals the incoming blob, so deleting the copy loses nothing. Empty when git cannot say (the caller
    then reports the plain git failure)."""
    added = git("diff", "--name-only", "-z", "--no-renames", "--diff-filter=A", "HEAD", upstream)
    untracked = git("ls-files", "-z", "--others", "--exclude-standard")
    if not added.ok or not untracked.ok:
        return []
    clash = sorted({p for p in added.stdout.split("\0") if p} & {p for p in untracked.stdout.split("\0") if p})
    found = []
    for name in clash:
        mine, theirs = git("hash-object", "--", name), git("rev-parse", "--verify", "--quiet", f"{upstream}:{name}")
        found.append((name, mine.ok and theirs.ok and mine.stdout.strip() == theirs.stdout.strip() != ""))
    return found


def untracked_action(clash: list[tuple[str, bool]]) -> str:
    """The action for untracked copies the incoming commits add: the identical ones are deleted, the others kept
    outside the clone for the maintainer; ``update`` itself never deletes a file."""
    same = [name for name, identical in clash if identical]
    other = [name for name, identical in clash if not identical]
    parts = []
    if same:
        parts.append(f"{len(same)} identical to the incoming file (the maintainer committed your copies; delete them: "
                     f"{', '.join(same[:UNTRACKED_MAX])}{_more(same)})")
    if other:
        parts.append(f"{len(other)} that differ (keep a copy outside the clone, delete them here and ask the "
                     f"maintainer: {', '.join(other[:UNTRACKED_MAX])}{_more(other)})")
    return (f"the incoming commits add {len(clash)} file(s) this clone holds as untracked copies, so git cannot pull: "
            + "; ".join(parts) + "; `git status` lists them; then run `uv run b1500 update` again (nothing was "
            "changed)")


def _more(items: list[str]) -> str:
    return f" (+{len(items) - UNTRACKED_MAX} more)" if len(items) > UNTRACKED_MAX else ""


# -- 3 environment ---------------------------------------------------------------------------------------------------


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


# -- 4 wiring --------------------------------------------------------------------------------------------------------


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


# -- 5 versions ------------------------------------------------------------------------------------------------------


def _install(ctx: UpdateContext, rec: _Record, found: Installed, want: str) -> Installed | None:
    """Install ``want`` with the one installer of the harness after the human's y/N; the CLI read again."""
    name, label = found.harness, PROFILES[found.harness].label
    command = harness_versions.installer_command(name, want)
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
    fallback = (f"`{harness_versions.native_installer_command(want, windows=ctx.windows)}`"
                if PROFILES[name].install == "native" else f"`{command}`")
    exe = PROFILES[name].executable
    result = f"the installer failed ({out.last_line()})" if not out.ok else f"`{exe} --version` now says {now}"
    rec.action("versions", f"{label} {want} was not installed: {result}; install it yourself with {fallback}, then run "
                           "`uv run b1500 update` again")
    return None


def _versions(ctx: UpdateContext, rec: _Record, *, check: bool) -> dict[HarnessName, Installed]:
    """Bring each installed harness to its validated version; returns the CLIs that are on it."""
    try:
        validated = harness_versions.load_validated(ctx.repo)
    except harness_versions.ValidatedError as exc:
        rec.action("versions", f"{exc}; ask the maintainer")
        rec.step("versions", "no validated versions")
        return {}
    ready: dict[HarnessName, Installed] = {}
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
        if found.method != want.install:
            switch = harness_versions.switch_command(name, found, want.version, windows=ctx.windows)
            rec.action("versions", f"{label} at {found.executable} is a {found.method} install, the validated one is "
                                   f"{want.install} (one install method per harness): {switch}; then run `uv run "
                                   "b1500 update` again")
            parts.append(f"{label} {found.version or '?'} ({found.method}, not {want.install})")
            continue
        if found.version is None:
            rec.note(f"could not read `{PROFILES[name].executable} --version` ({found.raw!r}); the validated version "
                     f"is {want.version}")
            parts.append(f"{label} version unreadable")
            continue
        if found.version == want.version:
            ready[name] = found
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
        ready[name] = installed
        changed = True
        parts.append(f"{label} {found.version} -> {want.version} (installed)")
    if present == 0:
        rec.action("versions", "no coding harness is installed: install Codex (deployment Step 1: Node.js LTS, then "
                               f"`{harness_versions.installer_command('codex', validated.codex.version)}`), sign in, "
                               "then run `uv run b1500 update` again")
    rec.step("versions", "; ".join(parts), changed=changed)
    return ready


# -- 6 hold ----------------------------------------------------------------------------------------------------------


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


def _hold(ctx: UpdateContext, rec: _Record, *, lab: bool, backend: str, state_dir: Path,
          ready: dict[HarnessName, Installed]) -> None:
    if not lab:
        rec.step("hold", f"not the lab station (backend {backend}): nothing to hold", skipped=True)
        return
    parts: list[str] = []
    if ctx.which(PROFILES["claude"].executable) is not None:
        path = claude_settings_path(ctx)
        settings, problem = _read_json(path)
        raw = settings.get("env") if settings else None
        env: dict[str, object] = raw if isinstance(raw, dict) else {}
        if _truthy(ctx.env("DISABLE_UPDATES")) or _truthy(str(env.get("DISABLE_UPDATES", ""))):
            rec.note("DISABLE_UPDATES is set: it also blocks `claude install`, which `update` uses; remove it "
                     "(DISABLE_AUTOUPDATER=1 is the setting that holds the version)")
        if _truthy(ctx.env("DISABLE_AUTOUPDATER")):
            parts.append("Claude Code auto-update off (environment)")
        elif _truthy(str(env.get("DISABLE_AUTOUPDATER", ""))):
            parts.append(f"Claude Code auto-update off ({path.name})")
        else:
            unread = f" (it cannot be read now: {problem})" if problem else ""
            rec.note(f"Claude Code updates itself: add \"env\": {{\"DISABLE_AUTOUPDATER\": \"1\"}} to {path}{unread} "
                     "once (never DISABLE_UPDATES, which also blocks `claude install`)")
            parts.append("Claude Code auto-update on")
    if ctx.which(PROFILES["codex"].executable) is not None:
        parts.append("Codex from npm does not update itself")
    if ctx.windows and ready:
        record = harness_versions.load_windows_qualification(state_dir)
        missing = [f"{PROFILES[n].label} {found.version}" for n, found in ready.items()
                   if record is None or record.version(n) != found.version]
        if missing:
            rec.note(f"maintainer: run `uv run b1500 dev harness qualify --windows` once ({', '.join(missing)} not "
                     "yet qualified on this PC)")
        parts.append(f"Windows qualification {'missing for ' + ', '.join(missing) if missing else 'recorded'}")
    rec.step("hold", "; ".join(parts) or "no harness installed")


# -- 7 checks --------------------------------------------------------------------------------------------------------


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
        effects = [("no Codex prompt for `run_confirmed_plan` (headless Codex refuses the call, ATV-6), so consent "
                    "rests on the agent's stop rule and the server-checked summary")] if never else []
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
                 "the guard hook runs in this mode is not verified (ATV-8) (a supported mode, deployment step 9.3)",
                 choice=True)
    return (("Claude Code approvals off (noted)" if off else f"Claude Code approvals on ({mode} mode)") if known
            else None)


def _approval_mode(ctx: UpdateContext, rec: _Record, present: dict[HarnessName, str], parts: list[str]) -> None:
    """The user configs' approval mode, on or off (both supported, OD30-10): off is a note naming the file, the
    setting and what it changes, never an action (start flags are not visible here)."""
    parts += [mode for name in present if (mode := (_codex_mode if name == "codex" else _claude_mode)(ctx, rec))]


def _claude_doctor(ctx: UpdateContext, rec: _Record, exe: str, parts: list[str]) -> None:
    out = ctx.run([exe, "doctor"], cwd=ctx.repo)
    entries = claude_doctor_entries(out.stdout) if out.ok else None
    if entries is None:
        rec.note(f"could not read `claude doctor` ({out.last_line()}); `/doctor` in a Claude Code session shows "
                 "invalid settings too")
        return
    project = [e for e in entries if _project_entry(e, ctx.repo)]
    other = [e for e in entries if e not in project]
    if project:
        rec.action("checks", f"Claude Code ignores parts of .claude/settings.json: {project[0]}"
                             + (f" (+{len(project) - 1} more)" if len(project) > 1 else "")
                             + "; do not use Claude Code here and ask the maintainer")
    for entry in other[:LIST_MAX]:
        rec.note(f"`claude doctor` reports an invalid setting outside the project file: {entry}")
    if not project:
        parts.append("claude doctor: project settings valid")


def _execpolicy(ctx: UpdateContext, rec: _Record, exe: str, parts: list[str]) -> None:
    rules = ctx.repo / harness.CODEX_RULES
    allowed, unread = [], []
    for prefix in harness.FORBIDDEN_PREFIXES:
        out = ctx.run([exe, "execpolicy", "check", "--rules", str(rules), *prefix])
        data = _json(out.stdout) if out.ok else None
        if not isinstance(data, dict):
            unread.append(" ".join(prefix))
        elif data.get("decision") != "forbidden":
            allowed.append(" ".join(prefix))
    if allowed:
        rec.action("checks", f"Codex does not forbid {_listed([f'`{a}`' for a in allowed])} with {harness.CODEX_RULES}:"
                             " do not use Codex here and ask the maintainer")
    if unread:
        rec.note(f"could not read `codex execpolicy check` for {_listed(unread)}")
    if not allowed and not unread:
        parts.append(f"Codex forbids the {len(harness.FORBIDDEN_PREFIXES)} human-only command spellings")


def _json(text: str) -> object | None:
    try:
        return json.loads(text)
    except ValueError:
        return None


def _trusted(ctx: UpdateContext, rec: _Record, present: dict[HarnessName, str], parts: list[str]) -> None:
    env = {**ctx.environ, "CODEX_HOME": str(codex_home(ctx))}
    checks = {"codex": lambda: trust.codex_project_trusted(ctx.repo, env),
              "claude": lambda: trust.claude_project_trusted(ctx.repo, env)}
    trusted = []
    for name in present:
        state = checks[name]()
        label = PROFILES[name].label
        if state is True:
            trusted.append(label)
        elif state is None:
            rec.note(f"could not read whether {label} trusts this clone")
        else:
            rec.action("checks", f"{label} does not trust this clone yet: start `{PROFILES[name].executable}` in the "
                                 "clone once and accept the trust question, then close it")
    if trusted:
        parts.append(f"trusted by {', '.join(trusted)}")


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


def _checks(ctx: UpdateContext, rec: _Record, generated: list[HarnessName], backend: str) -> None:
    present: dict[HarnessName, str] = {n: exe for n in HARNESSES
                                       if (exe := ctx.which(PROFILES[n].executable)) is not None}
    parts: list[str] = []
    _signed_in(ctx, rec, present, parts)
    _approval_mode(ctx, rec, present, parts)
    if "claude" in present:
        _claude_doctor(ctx, rec, present["claude"], parts)
    if "codex" in present:
        _execpolicy(ctx, rec, present["codex"], parts)
    _trusted(ctx, rec, present, parts)
    if generated:
        _servers(ctx, rec, generated, backend, parts)
    _doctor(ctx, rec, parts)
    rec.step("checks", "; ".join(parts) or "nothing passed")


@dataclass(frozen=True)
class OperatorCheck:
    """One free check of step 7 for one harness (``harness`` ``None``: harness-independent): its step-line parts,
    actions, notes and, among the notes, the ``choices`` (the human's supported choice, i.e. the approval mode)."""

    name: str
    harness: HarnessName | None
    passed: tuple[str, ...]
    actions: tuple[str, ...]
    notes: tuple[str, ...]
    choices: tuple[str, ...] = ()


def operator_checks(ctx: UpdateContext, harnesses: Iterable[HarnessName], *, backend: str) -> list[OperatorCheck]:
    """The free checks of step 7, one ``OperatorCheck`` per check and installed harness of ``harnesses`` plus the
    harness-independent ``doctor`` (read-only, like ``--check``). A harness without its generated config gets a
    ``server`` action (the server must start as the harness's config says)."""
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
        if name == "claude":
            run("claude doctor", name, lambda rec, parts, exe=exe: _claude_doctor(ctx, rec, exe, parts))
        else:
            run("execpolicy", name, lambda rec, parts, exe=exe: _execpolicy(ctx, rec, exe, parts))
        run("trusted", name, lambda rec, parts, one=one: _trusted(ctx, rec, one, parts))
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


def run_update(ctx: UpdateContext, *, check: bool = False, continued: bool = False) -> UpdateReport:
    """Run the steps of the module docstring; never raises for a finding."""
    mode: Literal["update", "check", "continue"] = "check" if check else "continue" if continued else "update"
    rec = _Record(ctx, UpdateReport(mode=mode))
    ctx.say(f"b1500 update{' --check (changes nothing)' if check else ''}: clone {ctx.repo.as_posix()}")
    if not _guard(ctx, rec, check=check):
        return rec.report
    lab, state_dir, backend = station_facts(ctx)
    if not continued:
        if not _idle(ctx, rec, state_dir, check=check):
            return rec.report
        pulled = _repo(ctx, rec, check=check)
        if pulled is None or not _environment(ctx, rec, pulled, check=check):
            return rec.report
    generated = _wiring(ctx, rec, check=check)
    ready = _versions(ctx, rec, check=check)
    _hold(ctx, rec, lab=lab, backend=backend, state_dir=state_dir, ready=ready)
    _checks(ctx, rec, generated, backend)
    rec.report.ready = not rec.report.actions
    return rec.report


def format_verdict(report: UpdateReport) -> str:
    """The notes, then ``Ready.`` or ``Not ready. Do this:`` with the numbered actions (or the refusal)."""
    lines = [f"note: {note}" for note in report.notes]
    if report.refused:
        return "\n".join([*lines, REFUSAL])
    if report.ready:
        return "\n".join([*lines, "Ready."])
    return "\n".join([*lines, "Not ready. Do this:", *(f"{i}. {a}" for i, a in enumerate(report.actions, 1))])
