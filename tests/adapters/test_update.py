"""``b1500 update`` over a station of fake ``git``/``uv``/``npm``/``claude``/``codex`` (``stations.py``): every step
row, the guard, ``--check`` and ``--continue``; Windows paths and the PowerShell environment by platform injection.
The fakes log every call, so the tests assert what was and was not run."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from b1500_test_agent.adapters.cli import app
from b1500_test_agent.adapters.cli import core as cli
from b1500_test_agent.deploy import update
from b1500_test_agent.deploy.doctor import DoctorCheck
from b1500_test_agent.deploy.update import UpdateContext, UpdateReport
from b1500_test_agent.session.fault import FaultLatch
from b1500_test_agent.transport.audit import NullAuditSink
from tests.adapters.stations import Station, make_station


def step(report: UpdateReport, name: str) -> update.UpdateStep:
    return next(s for s in report.steps if s.step == name)


def actions(report: UpdateReport) -> str:
    return "\n".join(report.actions)


@pytest.fixture
def station(tmp_path: Path) -> Station:
    return make_station(tmp_path)


# -- the ready path, a clean pull, --continue ---------------------------------------------------------------------


def test_everything_current_is_ready_and_installs_nothing(station: Station) -> None:
    report = station.run()
    assert report.ready and report.actions == [] and update.format_verdict(report).endswith("Ready.")
    assert [s.step for s in report.steps] == list(update.STEPS)
    assert station.ran("git", "pull", "--ff-only") and station.ran("uv", "sync", "--frozen")
    assert not station.ran("npm") and not station.ran("claude", "install") and station.asked == []
    assert not station.ran("uv", "run")  # nothing pulled: no hand-over
    assert "Codex 0.170.0 = validated; Claude Code 2.1.328 = validated" in step(report, "versions").detail
    checks = step(report, "checks").detail
    for part in ("signed in: Codex, Claude Code", "Codex approvals on", "Claude Code approvals on (default mode)",
                 "server starts", "doctor without FAIL"):
        assert part in checks, part
    assert not station.ran("codex", "execpolicy") and not station.ran("claude", "doctor")  # qualify T0 runs them
    assert any(line.startswith("versions") for line in station.lines)


@pytest.mark.parametrize("child_exit", [0, 1])
def test_a_clean_pull_syncs_and_hands_over_to_the_pulled_code(station: Station, child_exit: int) -> None:
    station.set(git={"pull": "ok"}, uv={"continue_exit": child_exit})
    report = station.run()
    assert step(report, "repo").status == "changed" and "pulled aaaaaaa..bbbbbbb (3 commit(s))" in \
        step(report, "repo").detail
    uv_calls = [row[1:] for row in station.calls("uv")]
    assert uv_calls[0][:2] == ["sync", "--frozen"]
    assert uv_calls[1][:2] == ["run", "--frozen"] and uv_calls[1][-3:] == ["b1500", "update", "--continue"]
    assert report.handed_over == child_exit and [s.step for s in report.steps][-1] == "environment"
    assert not station.ran("codex", "login")  # steps 4-8 are the pulled code's (--continue)


def test_continue_skips_pull_and_sync(station: Station) -> None:
    report = station.run(continued=True)
    assert report.ready and report.mode == "continue"
    assert not station.ran("git") and not station.ran("uv")
    assert [s.step for s in report.steps] == ["guard", "wiring", "versions", "checks"]


# -- the guard -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("marker", ["CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "AI_AGENT", "CODEX_SANDBOX",
                                    "CODEX_SANDBOX_NETWORK_DISABLED", "CODEX_MANAGED_BY_NPM"])
def test_an_agent_session_is_noted_as_the_actor_and_the_update_runs(station: Station, marker: str) -> None:
    report = station.run(environ={**station.environ, marker: "1"})
    assert report.actor == "agent" and report.ready, report.actions
    guard = step(report, "guard")
    assert guard.status == "ok" and marker in guard.detail and "installs no harness version" in guard.detail
    assert station.ran("git", "pull", "--ff-only") and update.format_verdict(report).endswith("Ready.")


def test_no_interactive_terminal_makes_the_actor_an_agent(station: Station) -> None:
    report = station.run(interactive=False)
    assert report.actor == "agent" and "no interactive terminal" in step(report, "guard").detail
    assert report.ready and station.ran("git", "pull")


def test_the_humans_terminal_is_the_human_actor(station: Station) -> None:
    report = station.run()
    assert report.actor == "human" and "actor human" in step(report, "guard").detail


def test_powershell_environment_names_are_case_free_on_windows(station: Station) -> None:
    """PowerShell's ``$env:`` names are case-insensitive: a marker in any case makes the actor an agent when Windows
    is injected, and the PATH is found under ``Path``."""
    env = {("Path" if k == "PATH" else k): v for k, v in station.environ.items()}
    marked = station.run(windows=True, environ={**env, "Codex_Sandbox": "restricted-token"})
    assert marked.actor == "agent" and "Codex_Sandbox" in step(marked, "guard").detail
    ctx = station.ctx(windows=True, environ=env)
    assert ctx.env("path") == station.environ["PATH"] and ctx.which("git") is not None


def test_check_runs_inside_an_agent_session_and_changes_nothing(station: Station) -> None:
    station.set(codex={"version": "0.169.0"}, uv={"check": "differs"})
    config = station.repo / ".codex" / "config.toml"
    config.write_text(config.read_text(encoding="utf-8").replace("tool_timeout_sec = 600", "tool_timeout_sec = 60"),
                      encoding="utf-8")
    drifted = config.read_text(encoding="utf-8")
    report = station.run(check=True, interactive=False, environ={**station.environ, "CLAUDECODE": "1"})
    assert report.mode == "check" and report.actor == "agent" and not report.ready
    assert not station.ran("git", "pull") and not station.ran("uv", "sync", "--frozen", "--project")
    assert station.ran("uv", "sync", "--frozen", "--check", "--offline")
    assert not station.ran("npm") and station.asked == [] and config.read_text(encoding="utf-8") == drifted
    text = actions(report)
    assert "the environment does not match uv.lock: run `uv run b1500 update`" in text
    assert "Codex 0.169.0 is installed, 0.170.0 is validated: run `uv run b1500 update`" in text
    assert "tool_timeout_sec" in text and "re-renders it" in text


def test_check_reports_repo_findings_and_goes_on(station: Station) -> None:
    station.set(git={"branch": "lab/bringup-2026-12-01", "dirty": ["uv.lock"], "behind": 2})
    report = station.run(check=True)
    assert "`git switch main`" in actions(report) and "uv.lock" in actions(report)
    assert any("2 newer commit(s)" in n for n in report.notes)
    assert [s.step for s in report.steps] == list(update.STEPS)  # every later step still ran


# -- the repository --------------------------------------------------------------------------------------------


def test_a_dirty_tree_stops_before_anything_changes(station: Station) -> None:
    station.set(git={"dirty": ["recipes/mosfet/idvg.yaml", "AGENTS.md"]})
    report = station.run()
    assert not report.ready and "recipes/mosfet/idvg.yaml, AGENTS.md" in actions(report)
    assert "nothing was changed; ask the maintainer" in actions(report)
    assert not station.ran("git", "pull") and not station.ran("uv") and [s.step for s in report.steps][-1] == "repo"


def test_another_branch_asks_for_git_switch(station: Station) -> None:
    station.set(git={"branch": "lab/bringup-2026-12-01"})
    report = station.run()
    assert report.actions == [("the clone is on branch lab/bringup-2026-12-01, not main: `git switch main`, then run "
                               "`uv run b1500 update` again (nothing was changed)")]
    assert not station.ran("git", "pull")


@pytest.mark.parametrize(("mode", "says"), [
    ("diverged", "the histories diverged): nothing was changed; ask the maintainer"),
    ("offline", "git could not reach origin (no network"),
    ("error", "git pull failed (fatal: something unexpected)"),
])
def test_a_failed_pull_says_why_and_stops(station: Station, mode: str, says: str) -> None:
    station.set(git={"pull": mode})
    report = station.run()
    assert len(report.actions) == 1 and says in report.actions[0]
    assert not station.ran("uv") and [s.step for s in report.steps][-1] == "repo"


# -- the environment -------------------------------------------------------------------------------------------


def test_offline_with_a_changed_lock_needs_a_new_wheelhouse(station: Station) -> None:
    station.set(git={"pull": "ok", "lock_changed": True})
    report = station.run(environ={**station.environ, "UV_OFFLINE": "1"})
    assert report.actions[0].startswith("a new wheelhouse is needed") and "Offline wheelhouse" in report.actions[0]
    assert not station.ran("uv")  # stops before syncing


def test_offline_without_a_lock_change_syncs(station: Station) -> None:
    station.set(git={"pull": "ok"})
    report = station.run(environ={**station.environ, "UV_OFFLINE": "1"})
    assert station.ran("uv", "sync", "--frozen") and report.handed_over == 0


def test_a_failed_sync_names_the_open_windows(station: Station) -> None:
    station.set(uv={"sync": "fail"})
    report = station.run()
    assert "`uv sync --frozen` failed (error: failed to remove file" in actions(report)
    assert "close every Codex and Claude Code window" in actions(report)


# -- the wiring ------------------------------------------------------------------------------------------------


def test_drift_is_re_rendered_and_checked_again(station: Station) -> None:
    config = station.repo / ".codex" / "config.toml"
    good = config.read_text(encoding="utf-8")
    config.write_text(good.replace('approval_mode = "prompt"', 'approval_mode = "approve"'), encoding="utf-8")
    report = station.run()
    assert report.ready and config.read_text(encoding="utf-8") == good
    assert step(report, "wiring").status == "changed" and "re-rendered .codex/config.toml" in \
        step(report, "wiring").detail


def test_drift_that_cannot_be_repaired_names_the_file_and_the_fix(station: Station) -> None:
    (station.repo / ".mcp.json").write_text('{"mcpServers": {"b1500": {"command": "python"}, "other": {}}}',
                                            encoding="utf-8")
    report = station.run()
    assert not report.ready and ".mcp.json" in actions(report) and "harness init --claude" in actions(report)


def test_no_generated_config_is_an_action_and_an_unwired_cli_a_note(station: Station) -> None:
    (station.repo / ".mcp.json").unlink()
    report = station.run()
    assert report.ready and any("Claude Code is installed but not wired" in n for n in report.notes)
    (station.repo / ".codex" / "config.toml").unlink()
    report = station.run()
    assert "no harness is wired in this clone: `uv run b1500 harness init --codex`" in actions(report)


# -- the versions ----------------------------------------------------------------------------------------------


def test_install_yes_runs_the_one_installer_and_reads_the_version_again(station: Station) -> None:
    station.set(codex={"version": "0.172.0"}, claude={"version": "2.1.300"})
    station.answers = [True, True]
    report = station.run()
    assert report.ready, report.actions
    assert station.asked == ["Install Codex 0.170.0 now (installed: 0.172.0)?",
                             "Install Claude Code 2.1.328 now (installed: 2.1.300)?"]
    assert ["npm", "install", "-g", "@openai/codex@0.170.0"] in station.calls("npm")
    assert ["claude", "install", "2.1.328"] in station.calls("claude")
    assert step(report, "versions").status == "changed"
    assert "Codex 0.172.0 -> 0.170.0 (installed)" in step(report, "versions").detail


def test_install_no_installs_nothing_and_names_the_command(station: Station) -> None:
    station.set(codex={"version": "0.169.0"})
    station.answers = [False]
    report = station.run()
    assert not station.ran("npm") and report.actions == [
        ("Codex 0.169.0 is not the validated 0.170.0: run `uv run b1500 update` again and answer y, or install it "
         "yourself: `npm install -g @openai/codex@0.170.0`")]


@pytest.mark.parametrize("agent", ["no-tty", "marker"])
def test_an_agents_update_never_asks_or_installs_and_names_the_installer(station: Station, agent: str) -> None:
    """Owner question 25: updating the harness the agent runs in is the human's moment."""
    station.set(codex={"version": "0.169.0"}, claude={"version": "2.1.300"})
    station.answers = [True, True]
    kwargs: dict[str, Any] = ({"interactive": False} if agent == "no-tty"
                              else {"environ": {**station.environ, "AI_AGENT": "1"}})
    report = station.run(**kwargs)
    assert station.asked == [] and not station.ran("npm") and not station.ran("claude", "install")
    text = actions(report)
    assert "Codex 0.169.0 is not the validated 0.170.0: the human installs it in their own terminal with `npm " \
           "install -g @openai/codex@0.170.0`" in text
    assert "`claude install 2.1.328`" in text and not report.ready


def test_continue_inside_an_agent_session_asks_for_a_harness_restart(station: Station) -> None:
    """``--continue`` runs from code a pull changed: the harness's b1500 server still runs the old code."""
    report = station.run(continued=True, environ={**station.environ, "CLAUDECODE": "1"})
    assert not report.ready and report.actions == [update.RESTART_ACTION]
    assert "restart the harness so the b1500 server loads the new code" in update.format_verdict(report)
    assert station.run(continued=True).ready  # the human's own terminal: no restart line
    assert station.run(environ={**station.environ, "CLAUDECODE": "1"}).ready  # nothing pulled: no restart line


def test_a_failed_installer_is_reported(station: Station) -> None:
    station.set(codex={"version": "0.169.0"}, npm={"install": "fail"})
    station.answers = [True]
    report = station.run()
    assert "the installer failed (npm error code EACCES)" in actions(report)
    assert "`npm install -g @openai/codex@0.170.0`" in actions(report)


def test_a_failed_installers_non_ascii_message_arrives_intact(station: Station) -> None:
    """The installer's own words (UTF-8 from the child) reach the action unchanged on every OS."""
    station.set(claude={"version": "2.1.320", "install": "fail"})
    station.answers = [True]
    report = station.run()
    assert "the installer failed (Installation failed — could not download “claude” ✗)" in actions(report)
    assert "�" not in actions(report)


def test_no_harness_installed_is_an_action(station: Station) -> None:
    station.environ["PATH"] = str(station.tmp / "bin")
    report = station.run()
    assert "no coding harness is installed: install Codex" in actions(report)
    assert "Codex not installed; Claude Code not installed (optional)" in step(report, "versions").detail


def test_only_codex_installed_is_fine(station: Station) -> None:
    station.environ["PATH"] = os.pathsep.join(p for p in station.environ["PATH"].split(os.pathsep)
                                              if ".local" not in p)
    (station.repo / ".mcp.json").unlink()
    report = station.run()
    assert report.ready and "Claude Code not installed (optional)" in step(report, "versions").detail


# -- the free checks --------------------------------------------------------------------------------------------


def test_not_signed_in_is_one_action_per_harness(station: Station) -> None:
    station.set(codex={"login": False}, claude={"login": False})
    report = station.run()
    assert report.actions == ["Codex is not signed in: run `codex login`",
                              "Claude Code is not signed in: run `claude auth login`"]


def test_approvals_off_in_the_user_configs_is_a_note_and_ready(station: Station) -> None:
    """Approvals on and off are both supported: a fully open user default is one note per harness naming the file,
    the setting and what it changes; the verdict stays ``Ready.``."""
    config = station.home / ".codex" / "config.toml"
    config.write_text('sandbox_mode = "danger-full-access"\napproval_policy = "never"\n'
                      + config.read_text(encoding="utf-8"), encoding="utf-8")
    (station.home / ".claude" / "settings.json").write_text('{"permissions": {"defaultMode": "bypassPermissions"}}',
                                                            encoding="utf-8")
    for check in (False, True):
        report = station.run(check=check)
        assert report.ready and report.actions == [], report.actions
        assert update.format_verdict(report).endswith("Ready.")
        detail = step(report, "checks").detail
        assert "Codex approvals off (noted)" in detail and "Claude Code approvals off (noted)" in detail
        codex = [n for n in report.notes if n.startswith("Codex approvals off (")]
        claude = [n for n in report.notes if n.startswith("Claude Code approvals off (")]
        assert len(codex) == 1 and len(claude) == 1
        assert str(config) in codex[0] and 'approval_policy = "never"' in codex[0]
        assert 'sandbox_mode = "danger-full-access"' in codex[0]
        assert "no Codex prompt for `run_confirmed_plan`" in codex[0] and "outside the sandbox" in codex[0]
        assert "forbidden rules still hold" in codex[0] and "deployment step 8.2" in codex[0]
        assert str(station.home / ".claude" / "settings.json") in claude[0] and "bypassPermissions" in claude[0]
        assert "still prompts for `run_confirmed_plan`" in claude[0] and "deny rules hold" in claude[0]
        assert "not verified (a supported mode" in claude[0] and "deployment step 9.3" in claude[0]
        assert not any(word in " ".join(report.notes).lower() for word in ("remove", "must not"))


def test_a_profile_and_the_personal_settings_name_their_own_mode(station: Station) -> None:
    """A Codex profile (``[profiles.*]`` or ``NAME.config.toml``) that turns approvals off is noted without changing
    the default; Claude Code's personal ``settings.local.json`` outranks the user settings; any other mode is
    approvals on, named."""
    config = station.home / ".codex" / "config.toml"
    config.write_text(config.read_text(encoding="utf-8") + '\n[profiles.fast]\napproval_policy = "never"\n',
                      encoding="utf-8")
    (station.home / ".codex" / "yolo.config.toml").write_text('sandbox_mode = "danger-full-access"\n',
                                                               encoding="utf-8")
    (station.home / ".claude" / "settings.json").write_text('{"permissions": {"defaultMode": "bypassPermissions"}}',
                                                            encoding="utf-8")
    local = station.repo / ".claude" / "settings.local.json"
    local.write_text('{"permissions": {"defaultMode": "acceptEdits"}}', encoding="utf-8")
    report = station.run()
    assert report.ready and report.actions == []
    detail = step(report, "checks").detail
    assert "Codex approvals on, off with a profile (noted)" in detail
    assert "Claude Code approvals on (acceptEdits mode)" in detail
    (codex,) = [n for n in report.notes if n.startswith("Codex approvals off with a profile (")]
    assert 'profiles.fast.approval_policy = "never"' in codex
    assert 'yolo.config.toml: sandbox_mode = "danger-full-access"' in codex
    assert not any(n.startswith("Claude Code approvals off") for n in report.notes)
    local.write_text('{"permissions": {"defaultMode": "bypassPermissions"}}', encoding="utf-8")
    (station.home / ".claude" / "settings.json").write_text('{"permissions": {"defaultMode": "plan"}}',
                                                            encoding="utf-8")
    report = station.run()
    assert report.ready and "Claude Code approvals off (noted)" in step(report, "checks").detail
    assert any(n.startswith("Claude Code approvals off (") and str(local) in n for n in report.notes)


def test_unreadable_output_is_a_note_never_a_block(station: Station) -> None:
    (station.home / ".claude" / "settings.json").write_text("{not json", encoding="utf-8")
    (station.home / ".codex" / "config.toml").write_text("not = [toml", encoding="utf-8")
    report = station.run()
    assert report.ready, report.actions
    joined = "\n".join(report.notes)
    for needle in ("settings.json (", "config.toml (", "the Codex approval mode it sets is unknown",
                   "the Claude Code permission mode it sets is unknown"):
        assert needle in joined, needle
    assert "approvals" not in step(report, "checks").detail  # an unknown mode is not named


def test_an_unreadable_version_is_a_note(station: Station) -> None:
    station.set(codex={"version_text": "codex (development build)"})
    report = station.run()
    assert report.ready and any("could not read `codex --version`" in n for n in report.notes)


def test_server_and_doctor_failures_are_actions(station: Station) -> None:
    station.smoke_ok = False
    station.doctor_checks = [DoctorCheck(name="state", status="FAIL", detail="fault latched"),
                             DoctorCheck(name="python", status="WARN", detail="x")]
    report = station.run(lab=True)
    text = actions(report)
    assert "the b1500 server does not start as .codex/config.toml says (timed out (startup))" in text
    assert "`uv run b1500 dev mcp-smoke --config .mcp.json --expect-backend visa`" in text
    assert "`uv run b1500 doctor` FAIL state: fault latched" in text


# -- the command ------------------------------------------------------------------------------------------------


runner = CliRunner()


def test_the_command_without_a_terminal_runs_as_the_agent(station: Station, monkeypatch: pytest.MonkeyPatch) -> None:
    """``is_interactive`` reaches the context; ``--with-fault`` reaches the idle step (a latch passes, the verdict
    is Not ready with the clear action)."""
    def default(**kwargs: Any) -> UpdateContext:
        ctx = station.ctx(interactive=kwargs["interactive"])
        ctx.say = kwargs["say"]
        return ctx

    monkeypatch.setattr(update.UpdateContext, "default", staticmethod(default))
    monkeypatch.setattr(cli, "is_interactive", lambda: False)
    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0, result.stdout
    assert "actor agent (no interactive terminal" in result.stdout and result.stdout.rstrip().endswith("Ready.")
    FaultLatch(station.tmp / "state", audit=NullAuditSink(), backend="sim").set("test latch", None)
    stopped = runner.invoke(app, ["update"])
    assert stopped.exit_code == 1 and "update --with-fault" in stopped.stdout
    passed = runner.invoke(app, ["update", "--with-fault"])
    assert passed.exit_code == 1 and update.FAULT_ACTION in passed.stdout and "repo " in passed.stdout


def test_the_command_check_prints_the_verdict(station: Station, monkeypatch: pytest.MonkeyPatch) -> None:
    def default(**kwargs: Any) -> UpdateContext:
        ctx = station.ctx()
        ctx.say = kwargs["say"]
        return ctx

    monkeypatch.setattr(update.UpdateContext, "default", staticmethod(default))
    result = runner.invoke(app, ["update", "--check"])
    assert result.exit_code == 0, result.stdout
    assert result.stdout.rstrip().endswith("Ready.") and "versions     ok" in result.stdout
    station.set(codex={"login": False})
    result = runner.invoke(app, ["update", "--check"])
    assert result.exit_code == 1 and "Not ready. Do this:\n1. Codex is not signed in: run `codex login`" in \
        result.stdout


def test_check_and_continue_exclude_each_other() -> None:
    result = runner.invoke(app, ["update", "--check", "--continue"])
    assert result.exit_code == 2
