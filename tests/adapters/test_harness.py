"""Harness wiring: ``b1500 harness init --codex|--claude [--check]``, the committed harness files (in place) and the
doctor check; generated configs are rendered into clones whose path has spaces and non-ASCII characters."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tomllib
from collections.abc import Callable
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import pytest
import typer
from typer.testing import CliRunner

from b1500_test_agent.adapters.cli import app
from b1500_test_agent.deploy import doctor, harness
from b1500_test_agent.deploy.harness_versions import PROFILES
from b1500_test_agent.paths import ENV_HOME
from b1500_test_agent.service import TOOL_NAMES
from tests.adapters.stations import commit_clone

ROOT = Path(__file__).resolve().parents[2]
COMMITTED = ("config/harness", ".codex/config.example.toml", ".codex/rules", ".mcp.example.json",
             ".claude/settings.json", "scripts/hooks", "pyproject.toml")
runner = CliRunner()
ALLOWED_CLI = frozenset({
    "status", "recipes", "plan", "runs", "show", "analyze", "note", "shutdown", "lock status", "doctor", "config check",
    "config init", "update", "harness init", "bringup propose-station", "bringup status", "bringup capture",
    "bringup record", "bringup next", "bringup done", "bringup check", "manual search", "manual page", "manual toc",
    "manual status",
})  # fmt: skip
"""The ``b1500`` command paths Claude Code runs without asking (the owner's decision); every other path asks."""


def make_clone(tmp_path: Path) -> Path:
    """A temporary git clone holding the committed harness files, under a path with spaces and non-ASCII characters
    (committed: the guard hook is checked against ``HEAD``)."""
    root = tmp_path / "Lab Clone 测试 µ" / "test_agent"
    for rel in COMMITTED:
        source = ROOT / rel
        if source.is_dir():
            shutil.copytree(source, root / rel, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, root / rel)
    commit_clone(root)
    return root


def template(name: harness.HarnessName) -> str:
    return (ROOT / PROFILES[name].config_template).read_text(encoding="utf-8")


# -- committed files ---------------------------------------------------------------------------------------------------


def test_committed_harness_files_are_wired_and_examples_match_templates() -> None:
    checked, problems = harness.committed_problems(ROOT, PROFILES)
    assert problems == []
    assert {".claude/settings.json", ".codex/rules/b1500.rules", ".mcp.example.json", ".codex/config.example.toml",
            "scripts/hooks/b1500_guard.py"} <= set(checked)


def test_examples_carry_the_placeholder_not_a_local_path() -> None:
    for profile in PROFILES.values():
        text = (ROOT / profile.example_config).read_text(encoding="utf-8")
        assert harness.EXAMPLE_REPO in text
        assert str(ROOT) not in text and ROOT.as_posix() not in text
        assert harness.REPO_TOKEN not in text and harness.NOTE_TOKEN not in text


def test_claude_settings_have_confirm_tool_in_ask_only_and_the_deny_rules() -> None:
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    perms = settings["permissions"]
    assert sorted(perms["ask"]) == sorted(harness.CLAUDE_ASK) == [
        "Bash(b1500 run --confirm *)", "Bash(uv run b1500 run --confirm *)", "mcp__b1500__run_confirmed_plan"]
    tools = sorted(f"mcp__b1500__{t}" for t in TOOL_NAMES if t != "run_confirmed_plan")
    assert sorted(perms["allow"]) == sorted([*tools, *harness.CLAUDE_ALLOW_COMMANDS])
    assert sorted(harness.CLAUDE_ALLOW_COMMANDS) == sorted(f"Bash(uv run b1500 {rule})" for rule in (
        "status*", "recipes*", "plan *", "runs*", "show *", "analyze *", "note *", "shutdown*", "lock status*",
        "doctor*", "config check*", "config init*", "update*", "harness init*", "bringup *", "manual search *",
        "manual page *", "manual toc*", "manual status*"))
    assert "defaultMode" not in perms
    assert set(perms["deny"]) == harness.CLAUDE_DENY
    assert all(rule.startswith("Edit(") for rule in perms["deny"])  # the admin commands are not denied
    assert all("run_confirmed_plan" not in rule and "--confirm" not in rule for rule in perms["allow"] + perms["deny"])


def claude_bash_rule(rule: str) -> re.Pattern[str]:
    """Claude Code's matching of a ``Bash(...)`` rule against one command (after it splits compound commands and
    strips wrappers): a ``*`` stands for any text, the rest is literal; a trailing `` *`` that is the rule's only
    wildcard also matches the bare command."""
    body = rule.removeprefix("Bash(").removesuffix(")")
    if body.endswith(" *") and body.count("*") == 1:
        return re.compile(re.escape(body[:-2]) + "(?: .*)?", re.DOTALL)
    return re.compile(".*".join(re.escape(part) for part in body.split("*")), re.DOTALL)


def cli_paths() -> list[str]:
    """Every ``b1500`` command path (``config adopt``), asked through ``get_command`` as the CLI does (the lazy
    ``dev`` group loads its commands)."""
    def walk(command: Any, path: list[str]) -> list[str]:
        if not isinstance(getattr(command, "commands", None), dict):
            return [" ".join(path)]
        ctx = typer.Context(command)
        return [found for name in command.list_commands(ctx)
                for found in walk(command.get_command(ctx, name), [*path, name])]
    return walk(typer.main.get_command(app), [])


def test_allow_rules_reach_only_their_commands() -> None:
    """No allow rule matches ``run`` (with or without ``--confirm``), ``config adopt``, ``fault clear`` or any other
    command path than its own: no other ``b1500`` command starts with an allowed prefix; ask still wins for
    ``run --confirm``."""
    rules = {rule: claude_bash_rule(rule) for rule in harness.CLAUDE_ALLOW_COMMANDS}
    assert all(rule.startswith("Bash(uv run b1500 ") for rule in rules)

    def allowed(command: str) -> list[str]:
        return sorted(rule for rule, pattern in rules.items() if pattern.fullmatch(command))

    paths = cli_paths()
    assert ALLOWED_CLI <= set(paths) and {"run", "config adopt", "fault clear", "manual build", "mcp"} <= set(paths)
    for path in paths:
        for command in (f"uv run b1500 {path}", f"uv run b1500 {path} --json", f"uv run b1500 {path} X --by Alex"):
            assert bool(allowed(command)) == (path in ALLOWED_CLI), (command, allowed(command))
    for command in ("uv run b1500 run P-X", "uv run b1500 run P-X --confirm", "uv run b1500 run --confirm P-X",
                    "uv run b1500 run --confirm P-X --summary 'S' --json", "b1500 run --confirm P-X",
                    "uv run b1500 config adopt work/bringup/station.proposed.yaml --as station --by Alex",
                    "uv run b1500 config adopt x --as policy --by Alex",
                    "uv run b1500 fault clear --by Alex --reason checked", "uv run b1500 manual build",
                    "uv run b1500 dev gate", "claude install 2.1.0", "npm install -g @openai/codex@0.170.0"):
        assert allowed(command) == [], (command, allowed(command))
    asked = [claude_bash_rule(rule) for rule in harness.CLAUDE_ASK if rule.startswith("Bash(")]
    for command in ("uv run b1500 run --confirm P-X --summary 'S'", "b1500 run --confirm P-X"):
        assert any(pattern.fullmatch(command) for pattern in asked), command


@pytest.mark.parametrize(
    ("mutate", "fragment"),
    [
        (lambda s: s["permissions"]["allow"].append("mcp__b1500__run_confirmed_plan"), "allow must be exactly"),
        (lambda s: s["permissions"]["allow"].append("mcp__b1500"), "allow must be exactly"),
        (lambda s: s["permissions"].update(ask=[]), "ask must be exactly"),
        (lambda s: s["permissions"]["ask"].remove("Bash(uv run b1500 run --confirm *)"), "ask must be exactly"),
        (lambda s: s["permissions"]["deny"].append("Bash(b1500 run --confirm *)"), "must be asked, not denied"),
        (lambda s: s["permissions"]["deny"].remove("Edit(data/**)"), "deny lacks"),
        (lambda s: s["permissions"]["deny"].append("mcp__b1500__run_confirmed_plan"), "must be asked, not denied"),
        (lambda s: s["permissions"].update(defaultMode="bypassPermissions"), "bypassPermissions"),
        (lambda s: s.pop("hooks"), "does not cover"),
        (lambda s: s["hooks"]["PreToolUse"][0].update(matcher="Bash"), "does not cover"),
        (lambda s: s["permissions"]["deny"].remove("Edit(scripts/hooks/**)"), "deny lacks"),
        (lambda s: s["permissions"]["deny"].remove("Edit(validation/hw/**)"), "deny lacks"),
        (lambda s: s["permissions"]["allow"].append("Bash(uv run b1500 manual *)"), "allow must be exactly"),
        (lambda s: s["permissions"]["allow"].append("Bash(uv run b1500 run *)"), "allow must be exactly"),
        (lambda s: s["permissions"]["allow"].append("Bash(uv run b1500 config *)"), "allow must be exactly"),
        (lambda s: s["permissions"]["allow"].append("Bash(uv run b1500 fault clear *)"), "allow must be exactly"),
        (lambda s: s["hooks"]["PreToolUse"][0]["hooks"][0]["args"].remove("-I"), "must run as python -I -B -S"),
        (lambda s: s["hooks"]["PreToolUse"][0]["hooks"][0]["args"].remove("-B"), "must run as python -I -B -S"),
        (lambda s: s["hooks"]["PreToolUse"][0]["hooks"][0]["args"].remove("-S"), "must run as python -I -B -S"),
        (lambda s: s["hooks"]["PreToolUse"][0]["hooks"][0].update(
            command="python", args=["-B", "${CLAUDE_PROJECT_DIR}/scripts/hooks/b1500_guard.py", "-I"]),
         "must run as python -I -B -S"),
    ],
)
def test_settings_check_detects_weakening(mutate: Callable[[dict], object], fragment: str) -> None:
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    mutate(settings)
    problems = harness.claude_settings_problems(json.dumps(settings))
    assert any(fragment in p for p in problems), problems


def test_rules_check_detects_a_missing_or_weakened_rule() -> None:
    text = (ROOT / ".codex" / "rules" / "b1500.rules").read_text(encoding="utf-8")
    assert harness.codex_rules_problems(text) == []
    assert harness.decision_prefixes(text, "prompt") == set(harness.PROMPT_PREFIXES)
    assert harness.decision_prefixes(text, "forbidden") == set()  # no admin command is forbidden
    weakened = text.replace('decision = "prompt"', 'decision = "allow"')
    assert harness.codex_rules_problems(weakened) != []
    # one rule weakened: the `uv run --frozen ... run --confirm` rule is the only one that asks for those four
    # prefixes (the plain launchers also sit in the alternative lists, so one of their rules weakened leaves them asked)
    chunks = text.split("prefix_rule(")
    (index,) = [i for i, c in enumerate(chunks)
                if '"run", "--frozen", ["b1500", "b1500.exe"], "run", "--confirm"]' in c]
    chunks[index] = chunks[index].replace('decision = "prompt"', 'decision = "allow"')
    problems = harness.codex_rules_problems("prefix_rule(".join(chunks))
    assert len(problems) == 1 and "uv run --frozen b1500 run --confirm" in problems[0]
    # a spelling dropped from an alternative list (the .exe of the first rule with alternatives)
    narrowed = text.replace('pattern = [["b1500", "b1500.exe"], "run", "--confirm"]',
                            'pattern = [["b1500"], "run", "--confirm"]', 1)
    assert narrowed != text and "b1500.exe run --confirm" in harness.codex_rules_problems(narrowed)[0]


def test_rule_patterns_expand_their_alternatives() -> None:
    assert harness.rule_prefixes([["uv", "uv.exe"], "run", ["b1500", "b1500.exe"], "run", "--confirm"]) == {
        ("uv", "run", "b1500", "run", "--confirm"), ("uv", "run", "b1500.exe", "run", "--confirm"),
        ("uv.exe", "run", "b1500", "run", "--confirm"), ("uv.exe", "run", "b1500.exe", "run", "--confirm")}
    assert harness.rule_prefixes(["b1500", 3]) == set()
    assert harness.PROMPT_PREFIXES == tuple(launcher + ("run", "--confirm") for launcher in harness.LAUNCHERS)
    assert len(harness.PROMPT_PREFIXES) == len(set(harness.PROMPT_PREFIXES)) == 12


@pytest.mark.skipif(shutil.which("codex") is None, reason="codex CLI not installed")
@pytest.mark.parametrize(
    ("argv", "decision"),
    [
        # the admin commands match no rule; `run --confirm` asks in every spelling
        (["b1500", "fault", "clear"], None),
        (["uv", "run", "b1500", "fault", "clear", "--by", "Alex", "--reason", "x"], None),
        (["b1500", "run", "--confirm", "P-X"], "prompt"),
        (["uv", "run", "b1500", "run", "--confirm", "P-X"], "prompt"),
        (["uv", "run", "b1500", "run", "P-X"], None),
        (["b1500", "status"], None),
        (["b1500", "config", "init"], None),
        (["uv", "run", "b1500", "config", "init", "--visa"], None),
        (["b1500", "config", "adopt", "x"], None),
        (["uv", "run", "b1500", "config", "adopt", "x", "--as", "station", "--by", "Alex"], None),
        (["uv", "run", "b1500", "update", "--with-fault"], None),
        (["uv", "run", "b1500", "config", "check"], None),
        (["uv", "run", "b1500", "manual", "search", "x"], None),
        # the .exe, `uv run --frozen` and `env` spellings
        (["b1500.exe", "fault", "clear"], None),
        (["b1500.exe", "run", "--confirm", "P-X"], "prompt"),
        (["uv.exe", "run", "--frozen", "b1500.exe", "run", "--confirm", "P-X"], "prompt"),
        (["uv", "run", "b1500.exe", "run", "--confirm", "P-X"], "prompt"),
        (["env", "b1500", "run", "--confirm", "P-X"], "prompt"),
        (["uv", "run", "--frozen", "b1500", "config", "adopt", "x", "--as", "policy"], None),
        (["env", "b1500", "config", "init"], None),
        (["uv", "run", "--frozen", "b1500", "status"], None),
        (["env", "b1500.exe", "manual", "search", "x"], None),
    ],
)
def test_codex_parses_and_applies_the_rules(argv: list[str], decision: str | None) -> None:
    """``codex execpolicy check`` loads the rules file (its match/not_match examples are verified at load time)."""
    result = subprocess.run(["codex", "execpolicy", "check", "--rules", str(ROOT / ".codex/rules/b1500.rules"), *argv],
                            capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout).get("decision") == decision


# -- rendering -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "repo",
    [
        PureWindowsPath(r"C:\Users\张 三\05 Manuals\test_agent"),
        PurePosixPath("/Users/x/OneDrive-个人/Files/05 Manuals/test_agent"),
        PurePosixPath('/tmp/odd "quoted" back\\slash\ttab/test_agent'),
    ],
)
def test_rendered_paths_survive_toml_and_json(repo: PurePosixPath | PureWindowsPath) -> None:
    expected = repo.as_posix()
    codex = tomllib.loads(harness.render(PROFILES["codex"], template("codex"), repo))["mcp_servers"]["b1500"]
    claude = json.loads(harness.render(PROFILES["claude"], template("claude"), repo))["mcpServers"]["b1500"]
    assert codex["args"] == claude["args"] == ["run", "--frozen", "--project", expected, "b1500-mcp"]
    assert codex["cwd"] == expected
    if isinstance(repo, PureWindowsPath):
        assert expected == "C:/Users/张 三/05 Manuals/test_agent"


def test_rendered_codex_config_has_the_per_tool_approval_modes() -> None:
    text = harness.render(PROFILES["codex"], template("codex"), PurePosixPath("/lab/test_agent"))
    server = tomllib.loads(text)["mcp_servers"]["b1500"]
    assert server["default_tools_approval_mode"] == "auto"
    assert {tool: cfg["approval_mode"] for tool, cfg in server["tools"].items()} == {
        "station_status": "approve", "list_recipes": "approve", "validate_plan": "approve", "run_plan": "approve",
        "run_confirmed_plan": "prompt", "list_runs": "approve", "get_run": "approve", "analyze_run": "approve",
        "annotate_run": "approve", "safe_shutdown": "approve"}
    assert harness.CODEX_TOOL_MODES == {tool: "prompt" if tool == "run_confirmed_plan" else "approve"
                                        for tool in TOOL_NAMES}
    assert (server["command"], server["startup_timeout_sec"], server["tool_timeout_sec"]) == ("uv", 30, 600)
    assert server["env"] == {"PYTHONUTF8": "1"}
    assert harness.codex_config_problems(text, "/lab/test_agent") == []
    weakened = text.replace('approval_mode = "prompt"', 'approval_mode = "approve"')
    assert any("run_confirmed_plan" in p for p in harness.codex_config_problems(weakened, "/lab/test_agent"))


# -- init / check in a temporary clone ------------------------------------------------------------------------------


def test_init_renders_both_configs_and_check_passes(tmp_path: Path) -> None:
    root = make_clone(tmp_path)
    report = harness.init(root, ["codex", "claude"])
    assert report.ok, report.problems
    assert report.written == [".codex/config.toml", ".mcp.json"]
    repo = root.resolve().as_posix()
    codex = tomllib.loads((root / ".codex" / "config.toml").read_text(encoding="utf-8"))["mcp_servers"]["b1500"]
    claude = json.loads((root / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["b1500"]
    assert codex["args"][3] == claude["args"][3] == repo
    assert "测试 µ" in repo and " " in repo
    assert harness.check(root, ["codex", "claude"]).ok
    again = harness.init(root, ["codex", "claude"])
    assert again.ok and again.written == [] and again.unchanged == [".codex/config.toml", ".mcp.json"]


def test_check_fails_on_drift_and_on_missing_generated_configs(tmp_path: Path) -> None:
    root = make_clone(tmp_path)
    missing = harness.check(root, ["codex", "claude"])
    assert not missing.ok
    assert any(".codex/config.toml: missing" in p for p in missing.problems)
    harness.init(root, ["codex", "claude"])
    config = root / ".codex" / "config.toml"
    config.write_text(config.read_text(encoding="utf-8").replace('"prompt"', '"approve"'), encoding="utf-8")
    drift = harness.check(root, ["codex"])
    assert not drift.ok
    assert any("differs from config/harness/codex.config.toml" in p for p in drift.problems)
    assert any("run_confirmed_plan.approval_mode" in p for p in drift.problems)
    assert harness.init(root, ["codex"]).ok  # a config written by init is re-rendered
    assert harness.check(root, ["codex"]).ok


def test_check_fails_when_a_template_changes_without_the_example(tmp_path: Path) -> None:
    root = make_clone(tmp_path)
    tpl = root / "config" / "harness" / "mcp.json"
    tpl.write_text(tpl.read_text(encoding="utf-8").replace('"1"', '"0"'), encoding="utf-8")
    problems = harness.check(root, ["claude"]).problems
    assert any(".mcp.example.json: differs" in p for p in problems)
    assert any("PYTHONUTF8" in p for p in problems)


def test_init_keeps_a_foreign_config_unless_forced(tmp_path: Path) -> None:
    root = make_clone(tmp_path)
    foreign = {"mcpServers": {"other": {"command": "x"}, "b1500": {"command": "python"}}}
    (root / ".mcp.json").write_text(json.dumps(foreign), encoding="utf-8")
    refused = harness.init(root, ["claude"])
    assert not refused.ok and refused.written == []
    assert json.loads((root / ".mcp.json").read_text(encoding="utf-8")) == foreign
    assert harness.init(root, ["claude"], force=True).ok


# -- CLI -----------------------------------------------------------------------------------------------------------


def test_cli_harness_init_and_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = make_clone(tmp_path)
    monkeypatch.setenv(ENV_HOME, str(root))
    assert runner.invoke(app, ["harness", "init"]).exit_code == 2
    checked = runner.invoke(app, ["harness", "init", "--codex", "--check"])
    assert checked.exit_code == 1 and ".codex/config.toml: missing" in checked.output
    written = runner.invoke(app, ["harness", "init", "--codex", "--claude"])
    assert written.exit_code == 0, written.output
    assert "wrote      .codex/config.toml" in written.output
    result = runner.invoke(app, ["harness", "init", "--codex", "--claude", "--check", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["ok"] is True
    assert not (root / ".codex" / "config.example.toml").read_text(encoding="utf-8").count(str(root))


# -- doctor ----------------------------------------------------------------------------------------------------------


def test_doctor_harness_check(tmp_path: Path) -> None:
    root = make_clone(tmp_path)
    assert doctor.check_harness_files(root).status == "WARN"
    harness.init(root, ["codex"])
    passed = doctor.check_harness_files(root)
    assert passed.status == "PASS", passed.detail
    assert "run_confirmed_plan prompt" in passed.detail and "claude: not generated" in passed.detail
    harness.init(root, ["claude"])
    both = doctor.check_harness_files(root)
    assert both.status == "PASS" and "run_confirmed_plan ask" in both.detail
    (root / ".claude" / "settings.json").write_text("{}", encoding="utf-8")
    assert doctor.check_harness_files(root).status == "FAIL"
