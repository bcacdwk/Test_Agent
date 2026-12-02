"""``b1500 update`` names untracked copies that an incoming commit adds (the record transfer of the bring-up: the lab
copies its reviewed records and fixtures, the maintainer commits them, the lab updates).

A real git round trip in temporary folders: a bare remote, the maintainer's clone and the lab clone. The lab holds
untracked copies of a reviewed record (byte for byte what the maintainer commits) and of a fixture (edited since);
the maintainer commits and pushes both. ``git pull --ff-only`` then refuses to overwrite the untracked files: the repo
step names each and says whether it is identical to the incoming file (the identical one is safe to delete) and
changes nothing, ``--check`` names them after a fetch, and once the human deleted the copies the pull goes through.
Only ``git`` is on the ``PATH`` of the update (a wrapper around the real one), so nothing after the repo step runs
anything real.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from b1500_test_agent.devtools import update
from b1500_test_agent.devtools.update import Output, UpdateContext, UpdateReport

GIT = shutil.which("git")
RECORD = "validation/hw/stage-l0.yaml"
FIXTURE = "tests/fixtures/hw/H20261203T091500Z-1a2b/idn_01.txt"
MARKERS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "AI_AGENT")

pytestmark = pytest.mark.skipif(GIT is None, reason="git is not installed")


def _env(home: Path, path: str) -> dict[str, str]:
    """This process's environment without harness markers, an empty home, no system git config, ``PATH`` = ``path``."""
    env = {k: v for k, v in os.environ.items()
           if k.upper() not in MARKERS and not k.upper().startswith(("CODEX_SANDBOX", "CODEX_MANAGED_BY_", "GIT_"))}
    env.update(HOME=str(home), USERPROFILE=str(home), GIT_CONFIG_NOSYSTEM="1", PATH=path)
    return env


def _git(env: dict[str, str], cwd: Path, *args: str) -> str:
    result = subprocess.run([GIT or "git", "-c", "user.name=Maintainer", "-c", "user.email=maintainer@example.invalid",
                             "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args], cwd=cwd, env=env,
                            capture_output=True, text=True, encoding="utf-8", check=False)
    assert result.returncode == 0, (args, result.stdout, result.stderr)
    return result.stdout


def _write(root: Path, rel: str, data: bytes) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


class RoundTrip:
    """The remote, the maintainer's clone and the lab clone (module docstring)."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        home = tmp / "home"
        home.mkdir()
        self.env = _env(home, os.environ.get("PATH", ""))
        self.bin = tmp / "bin"
        self.bin.mkdir()
        if sys.platform == "win32":
            (self.bin / "git.cmd").write_text(f'@"{GIT}" %*\r\n', encoding="utf-8")
        else:
            wrapper = self.bin / "git"
            wrapper.write_text(f'#!/bin/sh\nexec "{GIT}" "$@"\n', encoding="utf-8")
            wrapper.chmod(0o755)
        self.update_env = _env(home, str(self.bin))  # git only: no uv, no harness CLI
        remote = tmp / "remote.git"
        _git(self.env, tmp, "init", "--bare", "-b", "main", str(remote))
        self.maint = tmp / "maint"
        _git(self.env, tmp, "clone", str(remote), str(self.maint))
        _write(self.maint, "README.md", b"repo\n")
        self.commit(self.maint, "README.md")
        self.lab = tmp / "lab"
        _git(self.env, tmp, "clone", str(remote), str(self.lab))
        self.state = tmp / "state"

    def commit(self, root: Path, *paths: str) -> None:
        _git(self.env, root, "add", *paths)
        _git(self.env, root, "commit", "-m", "transfer")
        _git(self.env, root, "push", "origin", "main")

    def head(self) -> str:
        return _git(self.env, self.lab, "rev-parse", "HEAD").strip()

    def update(self, *, check: bool = False) -> UpdateReport:
        ctx = UpdateContext(repo=self.lab, environ=self.update_env, windows=sys.platform == "win32",
                            home=self.tmp / "home", interactive=True, ask=lambda _q: False, say=lambda _line: None,
                            station=(False, self.state, "sim"))
        return update.run_update(ctx, check=check)


def _repo(report: UpdateReport) -> update.UpdateStep:
    return next(s for s in report.steps if s.step == "repo")


@pytest.fixture
def trip(tmp_path: Path) -> RoundTrip:
    trip = RoundTrip(tmp_path)
    record = b"schema_version: 2\nstage: L0\nreviewer: A. Reviewer\n"
    _write(trip.lab, RECORD, record)  # the lab's copies of what it handed over
    _write(trip.lab, FIXTURE, b"# source: hardware capture\nAgilent Technologies,B1500A,0,A.06\n")
    _write(trip.maint, RECORD, record)  # the maintainer commits the same record and a reviewed (edited) fixture
    _write(trip.maint, FIXTURE, b"# source: hardware capture (reviewed)\nAgilent Technologies,B1500A,0,A.06\n")
    trip.commit(trip.maint, RECORD, FIXTURE)
    return trip


def test_update_names_the_untracked_copies_an_incoming_commit_adds(trip: RoundTrip) -> None:
    before = trip.head()
    report = trip.update()
    assert not report.ready and not report.refused
    step = _repo(report)
    assert step.status == "action"
    assert step.detail == "git pull --ff-only failed on main: 2 untracked file(s) the incoming commits add"
    [action] = report.actions
    assert action.startswith("the incoming commits add 2 file(s) this clone holds as untracked copies, so git cannot "
                             "pull: ")
    assert f"1 identical to the incoming file (the maintainer committed your copies; delete them: {RECORD})" in action
    differ = f"1 that differ (keep a copy outside the clone, delete them here and ask the maintainer: {FIXTURE})"
    assert differ in action
    assert action.endswith("(nothing was changed)") and "git pull failed" not in action
    assert trip.head() == before and (trip.lab / RECORD).is_file() and (trip.lab / FIXTURE).is_file()
    checked = trip.update(check=True)  # the failed pull fetched: --check names them too, against the last fetch
    assert any(a.startswith("the incoming commits add 2 file(s)") for a in checked.actions)
    assert "2 untracked file(s) the incoming commits add" in _repo(checked).detail
    (trip.lab / RECORD).unlink()  # the human deletes the copies
    (trip.lab / FIXTURE).unlink()
    pulled = trip.update()
    assert _repo(pulled).status == "changed" and _repo(pulled).detail.startswith("pulled ")
    assert trip.head() != before and (trip.lab / RECORD).read_bytes().startswith(b"schema_version: 2")
    assert any("uv is not on PATH" in a for a in pulled.actions)  # the update stops at the next step here


def test_a_pull_without_such_files_keeps_its_plain_reason() -> None:
    calls: list[tuple[str, ...]] = []

    def git(*args: str) -> Output:
        calls.append(args)
        if args[0] == "diff":
            return Output(0, "validation/hw/a.yaml\0")
        if args[0] == "ls-files":
            return Output(0, "work/notes.txt\0")
        return Output(1, "", "fatal")

    assert update.incoming_untracked(git) == []
    assert update.incoming_untracked(lambda *args: Output(None, "", "no git")) == []
    shown = update.untracked_action([(f"validation/hw/r{i}.yaml", True) for i in range(15)])
    assert "validation/hw/r11.yaml (+3 more)" in shown and "differ" not in shown
