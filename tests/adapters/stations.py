"""A station of fake executables for the ``update`` and ``dev harness qualify`` tests (``test_update.py``,
``test_harness_qualify.py``): a clone with the committed harness files and generated configs, a home folder with the
user configs of both harnesses, and ``fake_tools.py`` launchers on ``PATH`` (Codex as an npm install, Claude Code as
the native build). Every call of a fake is logged, so a test can assert what was and was not run.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from b1500_test_agent.devtools import harness, update
from b1500_test_agent.devtools.doctor import DoctorCheck, DoctorReport
from b1500_test_agent.devtools.update import UpdateContext, UpdateReport

REPO_ROOT = Path(__file__).resolve().parents[2]
FAKE = Path(__file__).with_name("fake_tools.py")
WINDOWS = os.name == "nt"
COMMITTED = (".claude/settings.json", ".codex/rules/b1500.rules", "scripts/hooks/b1500_guard.py", "pyproject.toml",
             "config/harness/codex.config.toml", "config/harness/mcp.json",
             ".codex/config.example.toml", ".mcp.example.json")
VALIDATED = "config/harness/validated.yaml"
SEED_VALIDATED = (
    "# Harness versions validated for this repository (v2.1 plan §2.1). Written only by "
    "`uv run b1500 dev harness qualify`\n"
    "# (the maintainer commits it); `uv run b1500 update` installs exactly these versions, with the one install "
    "method per\n"
    "# harness: Codex from npm (`npm install -g @openai/codex@<version>`), Claude Code as the native build\n"
    "# (`claude install <version>`). Seeded from the S1-S18 full-suite reports of 2026-11-26 (WP21.1).\n"
    "codex:  {version: 0.170.0, install: npm,    validated: 2026-11-26, "
    "report: docs/acceptance/2026-11-26-codex-0.170.0.md}\n"
    "claude: {version: 2.1.328, install: native, validated: 2026-11-26, "
    "report: docs/acceptance/2026-11-26-claude-2.1.328.md}\n"
)
"""The WP21.1 seed of ``validated.yaml`` that every station clone carries: the fakes report these versions by default
(``fake_tools.py``), so the tests stay true when the maintainer's ``dev harness qualify`` bumps the committed file."""


def commit_clone(root: Path) -> str:
    """Make ``root`` a git clone whose ``HEAD`` holds every file in it (the guard hook's integrity is checked against
    ``HEAD``: ``harness.hook_problems``); returns the commit's sha. Real git, a throw-away identity, no hooks."""
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
                "-c", "core.autocrlf=false"]
    for args in (["init", "-q"], [*identity, "add", "-A"],
                 [*identity, "commit", "-q", "--no-verify", "-m", "test clone"], ["rev-parse", "HEAD"]):
        out = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, encoding="utf-8",
                             check=True)
    return out.stdout.strip()


def write_seed_validated(repo: Path) -> Path:
    """``config/harness/validated.yaml`` of a test clone: the seed (``SEED_VALIDATED``)."""
    path = repo / VALIDATED
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SEED_VALIDATED, encoding="utf-8")
    return path
DROP = ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "UV_OFFLINE", "DISABLE_AUTOUPDATER", "DISABLE_UPDATES")


def wrapper(folder: Path, tool: str, name: str | None = None) -> Path:
    """A launcher of ``fake_tools.py <tool>`` named ``name`` (``tool`` by default) in ``folder``."""
    folder.mkdir(parents=True, exist_ok=True)
    stem = name or tool
    if WINDOWS:
        path = folder / f"{stem}.cmd"
        path.write_text(f'@"{sys.executable}" -I -S "{FAKE}" {tool} %*\r\n', encoding="utf-8")
    else:
        path = folder / stem
        path.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I -S "{FAKE}" {tool} "$@"\n', encoding="utf-8")
        path.chmod(0o755)
    return path


@dataclass
class Station:
    """A clone, a home folder and the fakes; ``run`` calls ``update.run_update`` over them."""

    tmp: Path
    repo: Path
    home: Path
    environ: dict[str, str]
    answers: list[bool] = field(default_factory=list)
    asked: list[str] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    smoke_ok: bool = True
    doctor_checks: list[DoctorCheck] = field(default_factory=list)

    @property
    def world_file(self) -> Path:
        return self.tmp / "world.json"

    def world(self) -> dict[str, Any]:
        return json.loads(self.world_file.read_text(encoding="utf-8"))

    def set(self, **sections: dict[str, Any]) -> None:
        world = self.world()
        for key, values in sections.items():
            world.setdefault(key, {}).update(values)
        self.world_file.write_text(json.dumps(world), encoding="utf-8")

    def calls(self, tool: str | None = None) -> list[list[str]]:
        log = self.tmp / "calls.jsonl"
        rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.is_file() else []
        return [row for row in rows if tool is None or row[0] == tool]

    def ran(self, *words: str) -> bool:
        """True when a logged call starts with ``words`` (``git -C <repo>`` counted as ``git``)."""
        for row in self.calls(words[0]):
            args = row[1:]
            if args[:1] == ["-C"]:
                args = args[2:]
            if args[:len(words) - 1] == list(words[1:]):
                return True
        return False

    def ask(self, question: str) -> bool:
        self.asked.append(question)
        return self.answers.pop(0) if self.answers else False

    def ctx(self, *, interactive: bool = True, lab: bool = False, windows: bool = WINDOWS,
            environ: dict[str, str] | None = None) -> UpdateContext:
        return UpdateContext(
            repo=self.repo, environ=self.environ if environ is None else environ, windows=windows, home=self.home,
            interactive=interactive, ask=self.ask, say=self.lines.append,
            station=(lab, self.tmp / "state", "visa" if lab else "sim"),
            smoke=lambda config, backend: (self.smoke_ok, "10 tools" if self.smoke_ok else "timed out (startup)"),
            doctor_report=lambda: DoctorReport(ok=all(c.status != "FAIL" for c in self.doctor_checks),
                                               checks=self.doctor_checks or [DoctorCheck(name="python", status="PASS",
                                                                                         detail="ok")]))

    def run(self, *, check: bool = False, continued: bool = False, **kwargs: Any) -> UpdateReport:
        return update.run_update(self.ctx(**kwargs), check=check, continued=continued)


def make_station(tmp_path: Path) -> Station:
    """A clone (committed harness files, configs generated by ``harness init``), a home folder with the user configs of
    both harnesses and the fakes (Codex as an npm install, Claude Code as the native build)."""
    tmp = tmp_path.resolve()
    repo, home, bin_dir = tmp / "clone with space", tmp / "home", tmp / "bin"
    for rel in COMMITTED:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO_ROOT / rel, repo / rel)
    write_seed_validated(repo)
    commit_clone(repo)
    assert harness.init(repo, ["codex", "claude"]).ok
    for tool in ("git", "uv", "npm"):
        wrapper(bin_dir, tool)
    npm_prefix = tmp / "npm"
    if WINDOWS:  # npm on Windows: %APPDATA%\npm\codex.cmd next to node_modules\@openai\codex
        codex_dir = npm_prefix
        (npm_prefix / "node_modules" / "@openai" / "codex").mkdir(parents=True)
    else:  # npm on POSIX: <prefix>/bin/codex next to <prefix>/lib/node_modules/@openai/codex
        codex_dir = npm_prefix / "bin"
        (npm_prefix / "lib" / "node_modules" / "@openai" / "codex").mkdir(parents=True)
    wrapper(codex_dir, "codex")
    wrapper(home / ".local" / "bin", "claude")  # the native build's launcher folder
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "config.toml").write_text(f'model = "x"\n\n[projects.{json.dumps(repo.as_posix())}]\n'
                                                 'trust_level = "trusted"\n', encoding="utf-8")
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / ".claude.json").write_text(json.dumps({"projects": {repo.as_posix(): {
        "hasTrustDialogAccepted": True}}}), encoding="utf-8")
    (home / ".claude" / "settings.json").write_text('{"theme": "dark"}', encoding="utf-8")
    base = {k: v for k, v in os.environ.items() if k not in DROP and not update.agent_markers({k: v})
            and not k.startswith("B1500_")}
    environ = {**base, "PATH": os.pathsep.join(str(p) for p in (bin_dir, codex_dir, home / ".local" / "bin")),
               "FAKE_TOOLS_WORLD": str(tmp / "world.json"), "FAKE_TOOLS_LOG": str(tmp / "calls.jsonl"),
               "CODEX_HOME": str(home / ".codex"), "CLAUDE_CONFIG_DIR": str(home / ".claude")}
    (tmp / "world.json").write_text(json.dumps({"claude": {"repo": repo.as_posix()}}), encoding="utf-8")
    return Station(tmp=tmp, repo=repo, home=home, environ=environ)
