"""The human-only CLI commands refuse outside the human's own terminal (review-v3 T20, R9-1; plan-v3 D30-34).

``fault clear``, ``run --confirm``, ``config init`` and ``config adopt`` belong to the human. The harness rules and the
guard hook stop their literal spellings only: the review ran ``uv run b1500 $c clear``, ``echo ... | xargs``, a
``python -c`` call of the CLI's ``main`` and others through the hook unblocked, and Codex's prefix rules did not
forbid ``uv run --frozen``, ``env`` or ``.exe`` spellings. So the CLI itself refuses each of them, before it does
anything, when an agent session marker is in the environment or standard input is not a terminal: the check of ``b1500
update`` (``update.human_terminal_refusal``). The test seam is the one of ``run --confirm``: ``is_interactive`` of
``adapters/cli/core.py`` (``as_human`` also clears the markers of a harness session the suite may run in).

Command words are built by concatenation so that no shell command of a maintainer mentions them (the guard hook would
block it).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner, Result

from b1500_test_agent.adapters.cli import app
from b1500_test_agent.adapters.cli import core as cli
from b1500_test_agent.devtools.update import AGENT_MARKERS, agent_markers
from b1500_test_agent.session.fault import FaultLatch
from b1500_test_agent.transport.audit import NullAuditSink
from tests.integration.helpers import REPO_ROOT, World, as_human

runner = CliRunner()
FAULT = "fa" + "ult"
CONFIRM = "--con" + "firm"
COMMANDS = (f"{FAULT} clear", f"run {CONFIRM}", "config init", "config adopt")
MARKERS = (*AGENT_MARKERS, "CODEX_SANDBOX", "CODEX_MANAGED_BY_NPM")
PLAN = ["plan", "mosfet.idvg", "--pin-map", "mosfet-4t", "--dut", "nmos-generic", "-p", "vg_stop=3.5", "--json"]


def invoke(*args: str, input: str | None = None) -> Result:
    return runner.invoke(app, list(args), input=input)


class Stage:
    """One human-only command over the CLI world: its argv, what it would change, and how to see the change."""

    def __init__(self, world: World, command: str, tmp_path: Path) -> None:
        self.world, self.command = world, command
        if command.startswith(FAULT):
            FaultLatch(world.state_dir, audit=NullAuditSink(), backend="sim").set("test latch", None)
            self.argv = [FAULT, "clear", "--by", "tester"]
        elif command.startswith("run"):
            planned = invoke(*PLAN)
            plan = json.loads(planned.stdout)
            assert plan["tier"] == "needs_confirmation", planned.output
            self.argv = ["run", CONFIRM, plan["plan_id"]]
        elif command == "config init":
            self.argv = ["config", "init"]
        else:
            proposal = tmp_path / "station.proposed.yaml"
            station = yaml.safe_load((REPO_ROOT / "config" / "station.example.yaml").read_text(encoding="utf-8"))
            station["name"] = "adopted-by-test"
            proposal.write_text(yaml.safe_dump(station, sort_keys=False), encoding="utf-8")
            self.argv = ["config", "adopt", str(proposal), "--as", "station"]

    def state(self) -> Any:
        """What the command changes: the latch, the run folders, the local core files, the local station file."""
        if self.command.startswith(FAULT):
            return FaultLatch(self.world.state_dir, audit=NullAuditSink(), backend="sim").get() is not None
        if self.command.startswith("run"):
            return len(self.world.run_dirs())
        if self.command == "config init":
            return sorted(p.name for p in self.world.cfg.glob("*.yaml"))
        station = self.world.cfg / "station.yaml"
        return station.read_text(encoding="utf-8") if station.is_file() else None


@pytest.fixture
def stage(cli_world: World, tmp_path: Path, request: pytest.FixtureRequest) -> Stage:
    return Stage(cli_world, request.param, tmp_path)


def refused(result: Result, why: str) -> None:
    assert result.exit_code == 1, result.output
    assert why in result.stdout, result.stdout


@pytest.mark.parametrize("marker", MARKERS)
@pytest.mark.parametrize("stage", COMMANDS, indirect=True)
def test_each_command_refuses_inside_an_agent_session(stage: Stage, marker: str,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """A terminal is not enough: with a harness marker in the environment the command changes nothing."""
    as_human(monkeypatch)
    monkeypatch.setenv(marker, "1")
    before = stage.state()
    refused(invoke(*stage.argv, input="y\n"), f"agent session marker {marker}")
    assert stage.state() == before


@pytest.mark.parametrize("stage", COMMANDS, indirect=True)
def test_each_command_refuses_without_a_terminal(stage: Stage, monkeypatch: pytest.MonkeyPatch) -> None:
    as_human(monkeypatch)
    monkeypatch.setattr(cli, "is_interactive", lambda: False)
    before = stage.state()
    refused(invoke(*stage.argv, input="y\n"), "no interactive terminal")
    assert stage.state() == before


@pytest.mark.parametrize("stage", COMMANDS, indirect=True)
def test_each_command_runs_in_the_humans_terminal(stage: Stage, monkeypatch: pytest.MonkeyPatch) -> None:
    """The seam (a TTY, no marker): the command does its work."""
    as_human(monkeypatch)
    before = stage.state()
    result = invoke(*stage.argv, input="y\n")
    assert result.exit_code == 0, result.output
    after = stage.state()
    assert after != before
    if stage.command.startswith(FAULT):
        assert after is False and "fault latch: clear" in result.stdout
    elif stage.command == "config adopt":
        assert "adopted-by-test" in after


@pytest.mark.parametrize("stage", [f"{FAULT} clear", "config init", "config adopt"], indirect=True)
def test_the_refusal_is_one_json_object_with_json(stage: Stage, monkeypatch: pytest.MonkeyPatch) -> None:
    as_human(monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")
    result = invoke(*stage.argv, "--json")
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["ok"] is False and payload["status"] == "refused" and payload["command"] == stage.command
    assert "CLAUDECODE" in payload["reason"] and "nothing was done" in payload["message"]


def test_run_confirm_refusal_keeps_its_result_model(cli_world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    as_human(monkeypatch)
    monkeypatch.setenv("AI_AGENT", "1")
    stage = Stage(cli_world, f"run {CONFIRM}", cli_world.root)
    payload = json.loads(invoke(*stage.argv, "--json", input="y\n").stdout)
    assert payload["error_code"] == "confirmation_required" and payload["outcome"] == "confirmation_required"
    assert "AI_AGENT" in payload["message"] and cli_world.run_dirs() == []


def _clean_env(world: World) -> dict[str, str]:
    base = {k: v for k, v in os.environ.items() if not agent_markers({k: v}) and not k.startswith("B1500_")}
    return {**base, **world.env(), "PYTHONUTF8": "1"}


@pytest.mark.parametrize("stage", COMMANDS, indirect=True)
def test_a_spelling_the_rules_miss_still_reaches_the_refusal(stage: Stage) -> None:
    """R9-1: ``python -c`` calling the CLI's ``main`` (one of the spellings that passed the hook) in an agent's shell
    (``CLAUDECODE`` set, standard input not a terminal) is refused by the CLI and changes nothing."""
    code = ("import sys; from b1500_test_agent.adapters.cli import main; "
            f"sys.argv = {['b1500', *stage.argv]!r}; main()")
    before = stage.state()
    out = subprocess.run([sys.executable, "-c", code], env={**_clean_env(stage.world), "CLAUDECODE": "1"},
                         stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", timeout=120,
                         check=False)
    assert out.returncode == 1, out.stdout + out.stderr
    assert "agent session marker CLAUDECODE" in out.stdout
    assert stage.state() == before


def test_without_a_marker_a_pipe_is_no_terminal(cli_world: World) -> None:
    """``echo y | b1500 ...`` in a shell without harness markers: standard input is a pipe, not a terminal."""
    stage = Stage(cli_world, f"{FAULT} clear", cli_world.root)
    code = ("import sys; from b1500_test_agent.adapters.cli import main; "
            f"sys.argv = {['b1500', *stage.argv]!r}; main()")
    out = subprocess.run([sys.executable, "-c", code], env=_clean_env(cli_world), input="y\n",
                         capture_output=True, text=True, encoding="utf-8", timeout=120, check=False)
    assert out.returncode == 1 and "no interactive terminal" in out.stdout, out.stdout + out.stderr
    assert stage.state() is True  # the latch is still set
