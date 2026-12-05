"""The admin commands (``fault clear``, ``run --confirm``, ``config init|adopt``) under their code guards (owner
decision): outside the human's own terminal (an agent session marker, or no interactive terminal) the actor is
``agent`` and each command runs only with its guard's input: ``fault clear`` with ``--by`` and ``--reason`` after a
verified safe shutdown, ``run --confirm`` with the exact plan summary (``run_confirmed_plan``'s own check),
``config init|adopt`` with ``--by``; a refusal does nothing. The audit names the actor. In the human's own terminal the
old forms work. Command words are concatenated so no maintainer shell command names them."""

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
from b1500_test_agent.analysis import load_run
from b1500_test_agent.deploy.update import AGENT_MARKERS, agent_markers
from b1500_test_agent.models.audit import AuditEvent
from b1500_test_agent.session.fault import FaultLatch
from b1500_test_agent.transport.audit import NullAuditSink
from tests.support.world import REPO_ROOT, World, as_human

runner = CliRunner()
FAULT = "fa" + "ult"
CONFIRM = "--con" + "firm"
COMMANDS = (f"{FAULT} clear", f"run {CONFIRM}", "config init", "config adopt")
MARKERS = (*AGENT_MARKERS, "CODEX_SANDBOX", "CODEX_MANAGED_BY_NPM")
PLAN = ["plan", "mosfet.idvg", "--pin-map", "mosfet-4t", "--dut", "nmos-generic", "-p", "vg_stop=3.5", "--json"]
AGENT = ("marker", "no-tty")
"""The two ways a process is not the human's own terminal."""


def invoke(*args: str, input: str | None = None) -> Result:
    return runner.invoke(app, list(args), input=input)


def as_agent(monkeypatch: pytest.MonkeyPatch, how: str = "marker", marker: str = "CLAUDECODE") -> None:
    """Not the human's own terminal: a harness marker in a terminal (``marker``) or no terminal and no marker."""
    as_human(monkeypatch)
    if how == "marker":
        monkeypatch.setenv(marker, "1")
    else:
        monkeypatch.setattr(cli, "is_interactive", lambda: False)


def latch(world: World) -> FaultLatch:
    found = FaultLatch(world.state_dir, audit=NullAuditSink(), backend="sim")
    found.set("test latch", None)
    return found


def latched(world: World) -> bool:
    return FaultLatch(world.state_dir, audit=NullAuditSink(), backend="sim").get() is not None


def events(world: World, ev: str, tool: str | None = None) -> list[AuditEvent]:
    return [e for e in world.audit_events() if e.ev == ev and (tool is None or (e.data or {}).get("tool") == tool)]


def make_plan() -> dict[str, Any]:
    planned = invoke(*PLAN)
    plan = json.loads(planned.stdout)
    assert plan["tier"] == "needs_confirmation", planned.output
    return plan


def proposal(tmp_path: Path, name: str = "adopted-by-test") -> Path:
    path = tmp_path / "station.proposed.yaml"
    station = yaml.safe_load((REPO_ROOT / "config" / "station.example.yaml").read_text(encoding="utf-8"))
    station["name"] = name
    path.write_text(yaml.safe_dump(station, sort_keys=False), encoding="utf-8")
    return path


# -- fault clear -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("how", AGENT)
@pytest.mark.parametrize("given", [[], ["--by", "owner"], ["--reason", "relay repaired"],
                                   ["--by", "  ", "--reason", "relay repaired"], ["--by", "owner", "--reason", " "]],
                         ids=["neither", "by-only", "reason-only", "blank-by", "blank-reason"])
def test_an_agent_fault_clear_without_by_and_reason_does_nothing(cli_world: World, monkeypatch: pytest.MonkeyPatch,
                                                                 how: str, given: list[str]) -> None:
    latch(cli_world)
    as_agent(monkeypatch, how)
    before = cli_world.io_marker()
    result = invoke(FAULT, "clear", *given, "--json")
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert (payload["ok"], payload["status"], payload["error_code"]) == (False, "refused", "invalid_input")
    assert payload["actor"] == "agent" and "nothing was done" in payload["message"] and not payload["cleared"]
    assert latched(cli_world) and cli_world.io_marker() == before  # no shutdown ran, the latch stays
    assert not events(cli_world, "fault_cleared")
    call = events(cli_world, "tool_call", "fault_clear")
    assert len(call) == 1 and call[0].data is not None and call[0].data["status"] == "refused"
    assert call[0].data["actor"] == "agent" and "args_sha256" in call[0].data


def test_an_agent_clears_after_a_verified_shutdown_and_the_audit_names_it(cli_world: World,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    latch(cli_world)
    as_agent(monkeypatch)
    result = invoke(FAULT, "clear", "--by", "owner", "--reason", "relay repaired, ERRX? reviewed", "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["cleared"] and payload["actor"] == "agent" and payload["cleanup"]["verified"] == "sim_state"
    assert "cleared by owner (agent)" in payload["message"] and not latched(cli_world)
    cleared = events(cli_world, "fault_cleared")
    assert len(cleared) == 1 and cleared[0].data is not None
    assert {k: cleared[0].data[k] for k in ("actor", "by", "why", "reason")} == {
        "actor": "agent", "by": "owner", "why": "relay repaired, ERRX? reviewed", "reason": "test latch"}
    shutdown = [e for e in cli_world.audit_events() if (e.intent or "").startswith("safe_shutdown: fault clear")]
    assert shutdown and all("owner (agent)" in (e.intent or "") for e in shutdown)
    call = events(cli_world, "tool_call", "fault_clear")
    assert len(call) == 1 and call[0].data is not None and call[0].data["status"] == "ok"
    assert {k: call[0].data[k] for k in ("actor", "by", "why")} == {
        "actor": "agent", "by": "owner", "why": "relay repaired, ERRX? reviewed"}
    assert "args_sha256" in call[0].data


def test_the_reason_is_kept_to_300_characters(cli_world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    latch(cli_world)
    as_agent(monkeypatch)
    assert invoke(FAULT, "clear", "--by", "owner", "--reason", "x" * 500).exit_code == 0
    why = events(cli_world, "fault_cleared")[0].data["why"]  # type: ignore[index]
    assert isinstance(why, str) and len(why) == 300 and why.endswith("...")
    assert events(cli_world, "tool_call", "fault_clear")[0].data["why"] == why  # type: ignore[index]


def test_a_failed_verification_still_refuses_an_agent(cli_world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The transport cannot be opened: the shutdown proves nothing, so even a complete agent clear is refused."""
    from b1500_test_agent.transport.base import TransportError
    from b1500_test_agent.transport.sim.instrument import SimTransport

    latch(cli_world)
    as_agent(monkeypatch)

    def fail_open(self: Any) -> None:
        raise TransportError("link down (test)")

    monkeypatch.setattr(SimTransport, "open", fail_open)
    result = invoke(FAULT, "clear", "--by", "owner", "--reason", "looks fine", "--json")
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert (payload["error_code"], payload["cleared"], payload["actor"]) == ("cleanup_unverified", False, "agent")
    assert latched(cli_world) and not events(cli_world, "fault_cleared")


# -- run --confirm -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("how", AGENT)
def test_an_agent_run_confirm_without_the_exact_summary_runs_nothing(cli_world: World,
                                                                    monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    plan = make_plan()
    as_agent(monkeypatch, how)
    missing = invoke("run", CONFIRM, plan["plan_id"], "--json", input="y\n")
    assert missing.exit_code == 1
    payload = json.loads(missing.stdout)
    assert payload["error_code"] == "confirmation_required" and "--summary" in payload["message"]
    assert payload["summary"] == plan["summary"] and cli_world.run_dirs() == []
    wrong = invoke("run", CONFIRM, plan["plan_id"], "--summary", plan["summary"][:-1], "--json")
    assert wrong.exit_code == 1 and json.loads(wrong.stdout)["error_code"] == "summary_mismatch"
    assert cli_world.run_dirs() == [] and cli_world.sim_log() == []


@pytest.mark.parametrize("how", AGENT)
def test_an_agent_run_confirm_runs_the_exact_summary(cli_world: World, monkeypatch: pytest.MonkeyPatch,
                                                     how: str) -> None:
    """The plan runs through ``run_confirmed_plan`` with the summary the human consented to in chat (rule 3)."""
    plan = make_plan()
    as_agent(monkeypatch, how)
    exact = invoke("run", CONFIRM, plan["plan_id"], "--summary", plan["summary"], "--json")
    assert exact.exit_code == 0, exact.output
    assert json.loads(exact.stdout)["outcome"] == "completed" and len(cli_world.run_dirs()) == 1
    manifest = load_run(cli_world.run_dirs()[0].name, data_root=cli_world.data).manifest
    assert manifest.confirmed_summary == plan["summary"] and manifest.client.adapter == "cli"


def test_summary_goes_with_confirm(cli_world: World) -> None:
    result = invoke("run", "P-anything", "--summary", "x")
    assert result.exit_code == 2 and cli_world.run_dirs() == []


def test_the_human_may_give_the_summary_too_and_still_answers(cli_world: World,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    plan = make_plan()
    as_human(monkeypatch)
    wrong = invoke("run", CONFIRM, plan["plan_id"], "--summary", "something else", input="y\n")
    assert wrong.exit_code == 1 and "summary_mismatch" in wrong.stdout and cli_world.run_dirs() == []
    declined = invoke("run", CONFIRM, plan["plan_id"], "--summary", plan["summary"], input="n\n")
    assert declined.exit_code == 1 and "nothing was run" in declined.stdout and cli_world.run_dirs() == []


# -- config init | adopt -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("how", AGENT)
def test_an_agent_config_adopt_needs_by(cli_world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                        how: str) -> None:
    source = proposal(tmp_path)
    station = cli_world.cfg / "station.yaml"
    before = station.read_text(encoding="utf-8") if station.is_file() else None
    as_agent(monkeypatch, how)
    refused = invoke("config", "adopt", str(source), "--as", "station", "--json")
    assert refused.exit_code == 1
    payload = json.loads(refused.stdout)
    assert not payload["adopted"] and payload["actor"] == "agent" and "--by NAME" in payload["problems"][0]
    assert (station.read_text(encoding="utf-8") if station.is_file() else None) == before
    audited = events(cli_world, "config_adopted")
    assert [e.data["status"] for e in audited if e.data] == ["refused"]


def test_an_agent_adopts_with_by_and_the_audit_names_it(cli_world: World, monkeypatch: pytest.MonkeyPatch,
                                                        tmp_path: Path) -> None:
    source = proposal(tmp_path)
    as_agent(monkeypatch)
    result = invoke("config", "adopt", str(source), "--as", "station", "--by", "owner", "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["adopted"] and (payload["actor"], payload["by"]) == ("agent", "owner")
    assert "adopted-by-test" in (cli_world.cfg / "station.yaml").read_text(encoding="utf-8")
    audited = events(cli_world, "config_adopted")
    assert len(audited) == 1 and audited[0].data is not None and audited[0].intent == "cli:config_adopt"
    data = audited[0].data
    assert (data["status"], data["kind"], data["actor"], data["by"]) == ("ok", "station", "agent", "owner")
    assert data["target"] == payload["target"] and data["source"] == payload["source"]
    assert "backup" in data


def loose_policy(tmp_path: Path) -> Path:
    """The example policy with its soft voltage limit raised: plans that needed consent would pass as ``ok``."""
    path = tmp_path / "policy.proposed.yaml"
    policy = yaml.safe_load((REPO_ROOT / "config" / "policy.example.yaml").read_text(encoding="utf-8"))
    policy["soft_limits"]["voltage_v"] = 20.0
    path.write_text(yaml.safe_dump(policy, sort_keys=False), encoding="utf-8")
    return path


def local_policy(world: World) -> str | None:
    found = world.cfg / "policy.yaml"
    return found.read_text(encoding="utf-8") if found.is_file() else None


@pytest.mark.parametrize("how", AGENT)
@pytest.mark.parametrize("given", [[], ["--by", "owner"]], ids=["no-by", "by"])
def test_an_agent_cannot_adopt_the_policy(cli_world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                          how: str, given: list[str]) -> None:
    """The policy decides which plans need the human's consent: an agent's adoption is refused, ``--by`` or not, and
    nothing is written (no policy file, no ``.bak``)."""
    source = loose_policy(tmp_path)
    before = sorted(p.name for p in cli_world.cfg.rglob("*")), local_policy(cli_world)
    as_agent(monkeypatch, how)
    refused = invoke("config", "adopt", str(source), "--as", "policy", *given, "--json")
    assert refused.exit_code == 1, refused.output
    payload = json.loads(refused.stdout)
    assert not payload["adopted"] and payload["actor"] == "agent" and len(payload["problems"]) == 1
    if given:
        assert "the human's to adopt in their own terminal" in payload["problems"][0]
        assert "consent" in payload["problems"][0] and "nothing was written" in payload["problems"][0]
    assert (sorted(p.name for p in cli_world.cfg.rglob("*")), local_policy(cli_world)) == before
    assert [e.data["status"] for e in events(cli_world, "config_adopted") if e.data] == ["refused"]


def test_the_human_adopts_the_policy_in_their_terminal(cli_world: World, monkeypatch: pytest.MonkeyPatch,
                                                       tmp_path: Path) -> None:
    source = loose_policy(tmp_path)
    as_human(monkeypatch)
    result = invoke("config", "adopt", str(source), "--as", "policy", "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["adopted"] and (payload["actor"], payload["kind"]) == ("human", "policy")
    adopted = local_policy(cli_world)
    assert adopted is not None and yaml.safe_load(adopted)["soft_limits"]["voltage_v"] == 20.0


def test_an_agent_config_init_needs_by(cli_world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    as_agent(monkeypatch)
    before = sorted(p.name for p in cli_world.cfg.glob("*.yaml"))
    refused = invoke("config", "init", "--json")
    assert refused.exit_code == 1 and "--by NAME" in json.loads(refused.stdout)["problems"][0]
    assert sorted(p.name for p in cli_world.cfg.glob("*.yaml")) == before
    done = invoke("config", "init", "--by", "owner", "--json")
    payload = json.loads(done.stdout)
    assert payload["ok"] and payload["copied"] and (payload["actor"], payload["by"]) == ("agent", "owner")
    statuses = [(e.data or {}).get("status") for e in events(cli_world, "config_initialized")]
    assert statuses == ["refused", "ok"]


# -- the human's own terminal ------------------------------------------------------------------------------------------


class Stage:
    """One admin command in its old form over the CLI world: its argv, what it would change, how to see it."""

    def __init__(self, world: World, command: str, tmp_path: Path) -> None:
        self.world, self.command = world, command
        if command.startswith(FAULT):
            latch(world)
            self.argv = [FAULT, "clear", "--by", "tester"]
        elif command.startswith("run"):
            self.argv = ["run", CONFIRM, make_plan()["plan_id"]]
        elif command == "config init":
            self.argv = ["config", "init"]
        else:
            self.argv = ["config", "adopt", str(proposal(tmp_path)), "--as", "station"]

    def state(self) -> Any:
        """What the command changes: the latch, the run folders, the local core files, the local station file."""
        if self.command.startswith(FAULT):
            return latched(self.world)
        if self.command.startswith("run"):
            return len(self.world.run_dirs())
        if self.command == "config init":
            return sorted(p.name for p in self.world.cfg.glob("*.yaml"))
        station = self.world.cfg / "station.yaml"
        return station.read_text(encoding="utf-8") if station.is_file() else None


@pytest.fixture
def stage(cli_world: World, tmp_path: Path, request: pytest.FixtureRequest) -> Stage:
    return Stage(cli_world, request.param, tmp_path)


@pytest.mark.parametrize("stage", COMMANDS, indirect=True)
def test_each_command_runs_in_the_humans_terminal(stage: Stage, monkeypatch: pytest.MonkeyPatch) -> None:
    """The seam (a TTY, no marker): the old form does its work; the audit names the human."""
    as_human(monkeypatch)
    before = stage.state()
    result = invoke(*stage.argv, input="y\n")
    assert result.exit_code == 0, result.output
    after = stage.state()
    assert after != before
    if stage.command.startswith(FAULT):
        assert after is False and "fault latch: clear" in result.stdout
        data = events(stage.world, "fault_cleared")[0].data or {}
        assert (data["actor"], data["by"], data["why"]) == ("human", "tester", None)
    elif stage.command == "config adopt":
        assert "adopted-by-test" in after and "by human" in result.stdout
        assert [(e.data or {}).get("actor") for e in events(stage.world, "config_adopted")] == ["human"]


@pytest.mark.parametrize("marker", MARKERS)
def test_every_harness_marker_makes_the_actor_an_agent(cli_world: World, monkeypatch: pytest.MonkeyPatch,
                                                       marker: str) -> None:
    """A terminal is not enough: with a harness marker the actor is ``agent`` and the clear needs its guard input."""
    latch(cli_world)
    as_agent(monkeypatch, "marker", marker)
    assert cli.actor() == "agent"
    result = invoke(FAULT, "clear", "--by", "tester", input="y\n")
    assert result.exit_code == 1 and "--reason TEXT" in result.stdout and latched(cli_world)


# -- spellings the harness rules do not see ----------------------------------------------------------------------------


def _clean_env(world: World) -> dict[str, str]:
    base = {k: v for k, v in os.environ.items() if not agent_markers({k: v}) and not k.startswith("B1500_")}
    return {**base, **world.env(), "PYTHONUTF8": "1"}


def _main(argv: list[str]) -> str:
    return ("import sys; from b1500_test_agent.adapters.cli import main; "
            f"sys.argv = {['b1500', *argv]!r}; main()")


def test_a_spelling_the_rules_miss_still_meets_the_guard(cli_world: World) -> None:
    """``python -c`` calling the CLI's ``main`` in an agent's shell (``CLAUDECODE`` set, standard input not a
    terminal): the actor is ``agent``, so a clear without ``--reason`` is refused and changes nothing."""
    latch(cli_world)
    out = subprocess.run([sys.executable, "-c", _main([FAULT, "clear", "--by", "tester"])],
                         env={**_clean_env(cli_world), "CLAUDECODE": "1"}, stdin=subprocess.DEVNULL,
                         capture_output=True, text=True, encoding="utf-8", timeout=120, check=False)
    assert out.returncode == 1, out.stdout + out.stderr
    assert "--reason TEXT" in out.stdout and latched(cli_world)


def test_without_a_marker_a_pipe_is_no_terminal(cli_world: World) -> None:
    """``echo y | b1500 ...`` in a shell without harness markers: standard input is a pipe, so the actor is
    ``agent`` and the old form of the clear is refused."""
    latch(cli_world)
    out = subprocess.run([sys.executable, "-c", _main([FAULT, "clear", "--by", "tester"])],
                         env=_clean_env(cli_world), input="y\n", capture_output=True, text=True, encoding="utf-8",
                         timeout=120, check=False)
    assert out.returncode == 1 and "--reason TEXT" in out.stdout, out.stdout + out.stderr
    assert latched(cli_world)
