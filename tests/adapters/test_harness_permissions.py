"""The owner-authorized harness permission change sets, each applied once by the orchestrator: OD-5 (blueprint v2
§12 OD-5, §0 row 32, §10.0 guardrail 5; WP6.1) to ``.claude/settings.json`` and ``.codex/rules/b1500.rules``, and
OD21-6 (v2.1 plan §9; WP21.5: the three step-ledger commands ``bringup next|done|check``) to ``.claude/settings.json``,
the owner decision of 2026-11-27 (WP21.9: the four exact read-only ``doctor`` lines; ``--wgfmu-session`` still
asks) to ``.claude/settings.json``, and OD30-7 (plan-v3 §8; committed by WP30.25) to both: the guard hook run as
``python -I -B -S``, edits of ``scripts/hooks/``, ``validation/hw/`` and ``tests/fixtures/hw/`` and ``bringup check
--repair-tail`` denied, OD-5's ``manual *`` narrowed to ``search|page|toc|status``, and the ``.exe``, ``uv run
--frozen`` and ``env`` spellings of the human-only commands forbidden for Codex.

The change sets are written in ``docs/deployment-windows.md`` §"Harness permissions"; these tests assert the applied
files carry exactly those lines, that the document and ``devtools/harness.py`` agree, and (with the Codex CLI
installed) that ``codex execpolicy check`` forbids the configuration bootstrap with and without ``uv run`` while
read-only manual queries and the bring-up commands stay unmatched. Command strings are lists of argv words, never
shell text.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from b1500_test_agent.devtools import harness

ROOT = Path(__file__).resolve().parents[2]
SETTINGS = ROOT / ".claude" / "settings.json"
RULES = ROOT / ".codex" / "rules" / "b1500.rules"
DEPLOYMENT = ROOT / "docs" / "deployment-windows.md"

B1500 = "b1500"
MANUAL_ALLOW = [
    f"Bash(uv run {B1500} manual search *)",
    f"Bash(uv run {B1500} manual page *)",
    f"Bash(uv run {B1500} manual toc*)",
    f"Bash(uv run {B1500} manual status*)",
]
"""OD-5's manual line as OD30-7 (3) narrowed it (``manual build`` rewrites the committed corpus: it asks)."""
OD5_ALLOW = [
    *MANUAL_ALLOW,
    f"Bash(uv run {B1500} bringup status*)",
    f"Bash(uv run {B1500} bringup propose-station*)",
    f"Bash(uv run {B1500} bringup capture*)",
    f"Bash(uv run {B1500} bringup record*)",
]
OD21_6_ALLOW = [
    f"Bash(uv run {B1500} bringup next*)",
    f"Bash(uv run {B1500} bringup done*)",
    f"Bash(uv run {B1500} bringup check*)",
]
DOCTOR_ALLOW = [
    f"Bash(uv run {B1500} doctor)",
    f"Bash(uv run {B1500} doctor --json)",
    f"Bash(uv run {B1500} doctor --probe)",
    f"Bash(uv run {B1500} doctor --probe --json)",
]
OD5_DENY = [
    f"Bash({B1500} config init*)",
    f"Bash(uv run {B1500} config init*)",
    f"Bash({B1500} config adopt*)",
    f"Bash(uv run {B1500} config adopt*)",
]
OD5_FORBIDDEN = [
    [B1500, "config", "init"],
    ["uv", "run", B1500, "config", "init"],
    [B1500, "config", "adopt"],
    ["uv", "run", B1500, "config", "adopt"],
]
OD30_7_DENY = [
    "Edit(scripts/hooks/**)",
    "Edit(validation/hw/**)",
    "Edit(tests/fixtures/hw/**)",
    f"Bash({B1500} bringup check --repair-tail*)",
    f"Bash(uv run {B1500} bringup check --repair-tail*)",
]
EXE = f"{B1500}.exe"
OD30_7_FORBIDDEN = [
    [EXE, "fault"],
    ["uv", "run", "--frozen", B1500, "fault"],
    ["uv.exe", "run", EXE, "fault"],
    ["env", B1500, "fault"],
    [EXE, "run", "--confirm"],
    ["uv", "run", "--frozen", EXE, "run", "--confirm"],
    ["uv.exe", "run", B1500, "run", "--confirm"],
    ["env", EXE, "run", "--confirm"],
    [EXE, "config", "init"],
    ["uv.exe", "run", "--frozen", B1500, "config", "init"],
    ["uv", "run", EXE, "config", "init"],
    ["env", B1500, "config", "init"],
    [EXE, "config", "adopt"],
    ["uv", "run", "--frozen", B1500, "config", "adopt"],
    ["uv.exe", "run", "--frozen", EXE, "config", "adopt"],
    ["env", EXE, "config", "adopt"],
]
"""A sample of every launcher spelling of OD30-7 (6) with each human-only command (all 40 new prefixes are in
``harness.FORBIDDEN_PREFIXES``, checked against the file by ``codex_rules_problems``)."""


def harness_section() -> str:
    text = DEPLOYMENT.read_text(encoding="utf-8")
    match = re.search(r"^## Harness permissions\b.*?(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    assert match is not None, "docs/deployment-windows.md has no '## Harness permissions' section"
    return match.group(0)


def test_claude_settings_carry_the_od5_lines() -> None:
    perms = json.loads(SETTINGS.read_text(encoding="utf-8"))["permissions"]
    assert set(OD5_ALLOW) <= set(perms["allow"]) and set(OD5_DENY) <= set(perms["deny"])
    assert not set(OD5_ALLOW) & set(perms["deny"]) and not set(OD5_DENY) & set(perms["allow"])
    assert perms["ask"] == ["mcp__b1500__run_confirmed_plan"]
    assert harness.claude_settings_problems(SETTINGS.read_text(encoding="utf-8")) == []


def test_claude_settings_carry_the_od21_6_lines() -> None:
    """WP21.5: the three step-ledger commands are allowed, nothing else changed (allow = OD-5 + OD21-6 + the nine
    tools; WP21.9 adds the doctor lines, next test), and ``uv run b1500 harness init --claude --check`` accepts the
    file."""
    perms = json.loads(SETTINGS.read_text(encoding="utf-8"))["permissions"]
    assert set(OD21_6_ALLOW) <= set(perms["allow"]) and not set(OD21_6_ALLOW) & set(perms["deny"])
    tools = {f"mcp__b1500__{tool}" for tool in harness.TOOL_NAMES if tool != harness.CONFIRM_TOOL}
    assert set(perms["allow"]) == tools | set(OD5_ALLOW) | set(OD21_6_ALLOW) | set(DOCTOR_ALLOW)
    assert len(perms["allow"]) == len(set(perms["allow"])) == 24
    assert harness.claude_settings_problems(SETTINGS.read_text(encoding="utf-8")) == []


def test_claude_settings_carry_the_four_exact_doctor_lines() -> None:
    """WP21.9 (owner decision 2026-11-27): ``doctor`` and ``doctor --probe``, each also with ``--json``, are allowed as
    exact lines (no wildcard), so ``--wgfmu-session`` (it opens the WGFMU library session) and any other option or
    argument still ask."""
    perms = json.loads(SETTINGS.read_text(encoding="utf-8"))["permissions"]
    assert set(DOCTOR_ALLOW) <= set(perms["allow"]) and not set(DOCTOR_ALLOW) & set(perms["deny"])
    doctor = [rule for rule in perms["allow"] if "doctor" in rule]
    assert sorted(doctor) == sorted(DOCTOR_ALLOW) and not any("*" in rule for rule in doctor)
    assert not any("wgfmu-session" in rule for rule in perms["allow"])


@pytest.mark.parametrize("lines", [OD21_6_ALLOW, DOCTOR_ALLOW], ids=["od21_6", "doctor"])
def test_a_settings_file_without_a_change_set_is_a_problem(lines: list[str]) -> None:
    data = json.loads(SETTINGS.read_text(encoding="utf-8"))
    data["permissions"]["allow"] = [rule for rule in data["permissions"]["allow"] if rule not in lines]
    problems = harness.claude_settings_problems(json.dumps(data))
    assert problems and all(line in problems[0] for line in lines)


def test_a_settings_file_with_a_doctor_wildcard_is_a_problem() -> None:
    data = json.loads(SETTINGS.read_text(encoding="utf-8"))
    data["permissions"]["allow"] = [*data["permissions"]["allow"], f"Bash(uv run {B1500} doctor*)"]
    assert harness.claude_settings_problems(json.dumps(data))


def test_claude_settings_carry_the_od30_7_lines() -> None:
    """OD30-7 (1)-(4): the hook isolated, four deny lines and the narrowed manual allow; nothing else changed."""
    settings = json.loads(SETTINGS.read_text(encoding="utf-8"))
    perms = settings["permissions"]
    assert set(OD30_7_DENY) <= set(perms["deny"]) and not set(OD30_7_DENY) & set(perms["allow"])
    assert set(perms["deny"]) == harness.CLAUDE_DENY and harness.CLAUDE_DENY_OD30_7 == frozenset(OD30_7_DENY)
    assert f"Bash(uv run {B1500} manual *)" not in perms["allow"]
    assert sorted(rule for rule in perms["allow"] if " manual " in rule) == sorted(MANUAL_ALLOW)
    (hook,) = [h for entry in settings["hooks"]["PreToolUse"] for h in entry["hooks"]]
    script = next(i for i, arg in enumerate(hook["args"]) if arg.endswith("b1500_guard.py"))
    assert hook["args"][:script] == ["run", "--no-project", "python", "-I", "-B", "-S"]


def test_codex_rules_forbid_the_configuration_bootstrap() -> None:
    text = RULES.read_text(encoding="utf-8")
    assert harness.codex_rules_problems(text) == []
    for prefix in OD5_FORBIDDEN:
        assert json.dumps(prefix) in text, prefix
    # every rule carries match / not_match examples (Codex verifies them when it loads the file)
    rules = re.findall(r"prefix_rule\((.*?)\n\)", text, re.DOTALL)
    assert len(rules) == 8 + 16 and all("match = [" in r and "not_match = [" in r for r in rules)


def test_codex_rules_forbid_the_od30_7_spellings() -> None:
    forbidden = harness.forbidden_prefixes(RULES.read_text(encoding="utf-8"))
    assert {tuple(p) for p in OD30_7_FORBIDDEN} <= forbidden
    assert forbidden == set(harness.FORBIDDEN_PREFIXES) and len(forbidden) == 48


def test_the_code_expects_exactly_the_documented_change_set() -> None:
    assert harness.CLAUDE_ALLOW_OD5 == frozenset(OD5_ALLOW)
    assert harness.CLAUDE_ALLOW_OD21_6 == frozenset(OD21_6_ALLOW)
    assert harness.CLAUDE_ALLOW_DOCTOR == frozenset(DOCTOR_ALLOW)
    assert harness.CLAUDE_ALLOW_COMMANDS == frozenset(OD5_ALLOW + OD21_6_ALLOW + DOCTOR_ALLOW)
    assert set(OD5_DENY) <= harness.CLAUDE_DENY and set(OD30_7_DENY) <= harness.CLAUDE_DENY
    assert {tuple(p) for p in OD5_FORBIDDEN + OD30_7_FORBIDDEN} <= set(harness.FORBIDDEN_PREFIXES)
    section = harness_section()
    for line in [*OD5_ALLOW, *OD21_6_ALLOW, *DOCTOR_ALLOW, *OD5_DENY, *OD30_7_DENY]:
        assert f'"{line}"' in section, line
    assert "OD21-6" in section and "2026-11-27" in section and "--wgfmu-session" in section
    assert "OD30-7" in section and '"-I", "-B", "-S"' in section
    for prefix in OD5_FORBIDDEN:
        assert json.dumps(prefix) in section, prefix
    for launcher in ('["b1500", "b1500.exe"]', '["uv", "uv.exe"], "run", "--frozen"', '"env", ["b1500", "b1500.exe"]'):
        assert launcher in section, launcher


@pytest.mark.skipif(shutil.which("codex") is None, reason="codex CLI not installed")
@pytest.mark.parametrize(
    ("argv", "decision"),
    [
        *[(prefix, "forbidden") for prefix in OD5_FORBIDDEN],
        (["uv", "run", B1500, "config", "adopt", "work/bringup/station.proposed.yaml", "--as", "station"],
         "forbidden"),
        *[(prefix, "forbidden") for prefix in OD30_7_FORBIDDEN],
        (["uv", "run", "--frozen", B1500, "config", "check"], None),
        (["env", EXE, "bringup", "next"], None),
        (["uv", "run", B1500, "manual", "search", "x"], None),
        (["uv", "run", B1500, "bringup", "propose-station"], None),
        (["uv", "run", B1500, "bringup", "next"], None),
        (["uv", "run", B1500, "bringup", "done", "L1.A4", "--run", "H20261201T093012Z-1a2b"], None),
        (["uv", "run", B1500, "bringup", "check", "--all"], None),
        (["uv", "run", B1500, "config", "check"], None),
    ],
)
def test_codex_execpolicy_applies_the_od5_rules(argv: list[str], decision: str | None) -> None:
    result = subprocess.run(["codex", "execpolicy", "check", "--rules", str(RULES), *argv], capture_output=True,
                            text=True, encoding="utf-8", timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout).get("decision") == decision
