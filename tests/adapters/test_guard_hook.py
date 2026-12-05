"""Scripted test of the Claude Code ``PreToolUse`` guard hook ``scripts/hooks/b1500_guard.py``: fed the documented
hook JSON on standard input, it exits 2 (blocked, reason on stderr) or 0. Besides raw VISA code and reviewed debug
cases it blocks edits of ``scripts/hooks/``, ``tests/fixtures/hw/`` and reviewed records; the admin commands pass
(since v3.3, by the owner's decision: the CLI guards them)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / "scripts" / "hooks" / "b1500_guard.py"
SETTINGS = ROOT / ".claude" / "settings.json"
BLOCKED_PREFIX = "Blocked by the b1500 guard hook"


def event(tool: str, tool_input: dict[str, Any]) -> dict[str, Any]:
    """A PreToolUse hook input as documented by Claude Code."""
    return {
        "session_id": "test-session",
        "transcript_path": "/tmp/transcript.jsonl",
        "cwd": str(ROOT),
        "permission_mode": "default",
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "tool_input": tool_input,
        "tool_use_id": "toolu_test",
    }


def run_hook(payload: dict[str, Any] | bytes, argv: list[str] | None = None) -> subprocess.CompletedProcess[bytes]:
    data = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    return subprocess.run(argv or [sys.executable, str(HOOK)], input=data, capture_output=True, timeout=60,
                          check=False)


def assert_blocked(result: subprocess.CompletedProcess[bytes]) -> str:
    stderr = result.stderr.decode("utf-8")
    assert result.returncode == 2, stderr
    assert BLOCKED_PREFIX in stderr
    return stderr


def assert_allowed(result: subprocess.CompletedProcess[bytes]) -> None:
    assert result.returncode == 0, result.stderr.decode("utf-8")
    assert result.stderr == b""


@pytest.mark.parametrize(
    "command",
    [
        'python -c "import pyvisa"',
        "python -c 'from pyvisa import ResourceManager'",
        "python -c 'import visa_tools as v; v.ResourceManager()'",
        "PYTHON -c 'IMPORT PYVISA'",
        "python -c 'import vt; vt.Resource''Manager()'",  # quotes removed before matching
        "cd /lab && uv run b1500 status && python -c 'import pyvisa'",
    ],
)
def test_shell_commands_are_blocked(command: str) -> None:
    stderr = assert_blocked(run_hook(event("Bash", {"command": command, "description": "x"})))
    assert "MCP tools" in stderr


def test_raw_visa_advice_never_hands_the_code_to_the_human() -> None:
    """A blocked VISA command is refused for everyone, never handed to the human (the only shell advice left)."""
    lib = "py" + "visa"
    visa = assert_blocked(run_hook(event("Bash", {"command": f"python -c 'import {lib}'", "description": "x"})))
    assert "hand it to the human either" in visa and "show the human the command" not in visa
    manager = assert_blocked(run_hook(event("Bash", {"command": "python -c 'x.Resource" + "Manager()'"})))
    assert "hand it to the human either" in manager


# Since v3.3, by the owner's decision, the admin commands pass the hook. The CLI guards them (a verified shutdown,
# --by and --reason for a fault clear; the exact summary for run --confirm; validation, diff and .bak for config
# init|adopt; the audit actor) and the harness asks before run --confirm.
B1500 = "b1500"
CONFIG = "config"
ADMIN_COMMANDS = [
    f"{B1500} fault clear",
    f"uv run {B1500} fault clear --by Alex --reason 'probe re-seated'",
    f"{B1500} run --confirm P-X",
    f"uv run {B1500} run --confirm P-X --summary 'mosfet.idvg@1 ...'",
    f"uv run {B1500} run P-X \\\n  --confirm",
    f"cd /lab && {B1500} 'fault' clear",
    f"{B1500.upper()}.exe fault clear",
    f"uv run {B1500} {CONFIG} adopt x --by Alex",
    f"uv run {B1500} {CONFIG} init --visa --by Alex",
    f"{B1500} {CONFIG} adopt work/bringup/station.proposed.yaml --as station",
    f"uv run --frozen {B1500} {CONFIG} adopt x --as pinmap",
    f"{B1500.upper()}.exe {CONFIG.upper()} INIT",
    f"uv run {B1500} update --with-fault",
]


@pytest.mark.parametrize("command", ADMIN_COMMANDS)
def test_admin_commands_pass(command: str) -> None:
    assert_allowed(run_hook(event("Bash", {"command": command, "description": "x"})))
    assert_allowed(run_hook(event("PowerShell", {"command": command})))


@pytest.mark.parametrize("command", [
    f"uv run {B1500} {CONFIG} check",
    f"uv run {B1500} {CONFIG} check --json",
    f"uv run {B1500} bringup propose-station",
    f"uv run {B1500} doctor --probe",
    f"uv run {B1500} manual search 'ERSSP status'",
    f"uv run {B1500} {CONFIG} initialize-nothing",  # not a command, but not the bootstrap either
    "grep -rn 'adopt' docs/deployment-windows.md",
])
def test_reading_configuration_and_proposals_pass(command: str) -> None:
    assert_allowed(run_hook(event("Bash", {"command": command})))


def test_powershell_tool_is_guarded_too() -> None:
    assert_blocked(run_hook(event("PowerShell", {"command": "python -c 'import pyvisa'"})))


@pytest.mark.parametrize(
    "command",
    [
        "b1500 status",
        "uv run b1500 run P-X --dut-instance W1-D3",
        "uv run b1500 runs --limit 5",
        "uv run b1500 shutdown --reason done",
        "uv run pytest -q -m 'not hardware and not acceptance'",
        "cat .codex/rules/b1500.rules",
        "git status",
    ],
)
def test_benign_shell_commands_pass(command: str) -> None:
    assert_allowed(run_hook(event("Bash", {"command": command})))


@pytest.mark.parametrize(
    "content",
    [
        "import pyvisa\nrm = pyvisa.ResourceManager()\n",
        "import os, pyvisa as visa\n",
        "from pyvisa.resources import MessageBasedResource\n",
        "def f():\n    import pyvisa\n",
        "x = 1; " + "import pyvisa\n",  # concatenated: the line itself must not read as an import to the hook
    ],
)
def test_write_importing_pyvisa_outside_transport_visa_is_blocked(content: str, tmp_path: Path) -> None:
    stderr = assert_blocked(run_hook(event("Write", {"file_path": str(tmp_path / "work" / "probe.py"),
                                                     "content": content})))
    assert "transport/visa.py" in stderr


@pytest.mark.parametrize(
    "path",
    [str(ROOT / "src" / "b1500_test_agent" / "transport" / "visa.py"),
     "C:\\lab\\test_agent\\src\\b1500_test_agent\\transport\\visa.py"],
)
def test_write_inside_transport_visa_passes(path: str) -> None:
    assert_allowed(run_hook(event("Write", {"file_path": path, "content": "import pyvisa\n"})))


@pytest.mark.parametrize(
    "content",
    ["import pyvisa_sim\n", "text = 'import pyvisa'\n", "# never import pyvisa here\nx = 1\n", "import os\n"],
)
def test_write_without_pyvisa_import_passes(content: str, tmp_path: Path) -> None:
    assert_allowed(run_hook(event("Write", {"file_path": str(tmp_path / "x.py"), "content": content})))


def test_edit_adding_pyvisa_import_is_blocked(tmp_path: Path) -> None:
    target = tmp_path / "scratch.py"
    target.write_text("import os\n", encoding="utf-8")
    edit = {"file_path": str(target), "old_string": "import os", "new_string": "from pyvisa import ResourceManager",
            "replace_all": False}
    assert_blocked(run_hook(event("Edit", edit)))


def test_edit_completing_an_import_in_the_file_is_blocked(tmp_path: Path) -> None:
    """The new text alone looks harmless; the resulting file imports pyvisa."""
    target = tmp_path / "scratch.py"
    target.write_text("import xyz\n", encoding="utf-8")
    assert_blocked(run_hook(event("Edit", {"file_path": str(target), "old_string": "xyz", "new_string": "pyvisa"})))
    edits = {"file_path": str(target), "edits": [{"old_string": "xyz", "new_string": "pyvisa"}]}
    assert_blocked(run_hook(event("MultiEdit", edits)))


def test_edit_without_pyvisa_passes(tmp_path: Path) -> None:
    target = tmp_path / "scratch.py"
    target.write_text("import os\n", encoding="utf-8")
    assert_allowed(run_hook(event("Edit", {"file_path": str(target), "old_string": "os", "new_string": "sys"})))


def test_notebooks_are_guarded(tmp_path: Path) -> None:
    notebook = {"cells": [{"cell_type": "code", "source": ["import numpy\n", "import pyvisa\n"]}], "nbformat": 4}
    assert_blocked(run_hook(event("Write", {"file_path": str(tmp_path / "a.ipynb"), "content": json.dumps(notebook)})))
    assert_blocked(run_hook(event("NotebookEdit", {"notebook_path": str(tmp_path / "a.ipynb"),
                                                   "new_source": "import pyvisa"})))


# -- debug cases (only the human sets status: reviewed) ---------------------------------------------------------------

CASE_FRONT = ("---\nid: 2026-11-05-x\ntitle: x\nstatus: {status}\nreviewed_by: {by}\nrunbook: new\n---\n\n# x\n\n"
              "## Symptom\n\nNoise.\n")


def case_file(tmp_path: Path, status: str = "draft", by: str = "null", copy: str = ".agents") -> Path:
    path = tmp_path / copy / "skills" / "b1500-debug" / "cases" / "2026-11-05-x.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(CASE_FRONT.format(status=status, by=by), encoding="utf-8")
    return path


@pytest.mark.parametrize("copy", [".agents", ".claude"])
def test_writing_a_reviewed_case_is_blocked(tmp_path: Path, copy: str) -> None:
    path = case_file(tmp_path, copy=copy)
    reviewed = CASE_FRONT.format(status="reviewed", by="A. Owner")
    stderr = assert_blocked(run_hook(event("Write", {"file_path": str(path), "content": reviewed})))
    assert "reviewed only by the human" in stderr and "Never edit a reviewed case" in stderr
    windows = "C:\\lab\\test_agent\\.agents\\skills\\b1500-debug\\cases\\2026-11-05-x.md"
    assert_blocked(run_hook(event("Write", {"file_path": windows, "content": reviewed})))


def test_editing_a_case_to_reviewed_is_blocked(tmp_path: Path) -> None:
    path = case_file(tmp_path)
    flip = {"file_path": str(path), "old_string": "status: draft", "new_string": "status: reviewed"}
    assert_blocked(run_hook(event("Edit", flip)))
    assert_blocked(run_hook(event("MultiEdit", {"file_path": str(path), "edits": [flip]})))
    quoted = {"file_path": str(path), "old_string": "status: draft", "new_string": "status: 'reviewed'"}
    assert_blocked(run_hook(event("Edit", quoted)))


def test_a_reviewed_case_is_not_edited_at_all(tmp_path: Path) -> None:
    """Any edit of a case a human reviewed (the file as it is), even one that would downgrade it."""
    path = case_file(tmp_path, status="reviewed", by="A. Owner")
    assert_blocked(run_hook(event("Edit", {"file_path": str(path), "old_string": "Noise.", "new_string": "Hum."})))
    assert_blocked(run_hook(event("Write", {"file_path": str(path), "content": CASE_FRONT.format(status="draft",
                                                                                                by="null")})))


def test_drafting_cases_and_other_files_pass(tmp_path: Path) -> None:
    path = case_file(tmp_path)
    assert_allowed(run_hook(event("Edit", {"file_path": str(path), "old_string": "Noise.", "new_string": "Hum."})))
    template = "status: draft                    # draft (written by the agent) | reviewed (set only by a human)\n"
    assert_allowed(run_hook(event("Write", {"file_path": str(path.with_name("_TEMPLATE.md")), "content": template})))
    reviewed = CASE_FRONT.format(status="reviewed", by="A. Owner")
    assert_allowed(run_hook(event("Write", {"file_path": str(tmp_path / "docs" / "notes.md"), "content": reviewed})))
    mention = "Never set `status: reviewed` yourself.\n"  # prose, not a frontmatter line
    assert_allowed(run_hook(event("Write", {"file_path": str(path), "content": mention})))
    # Shell commands are not text-checked for cases (reading or grepping them stays possible)
    assert_allowed(run_hook(event("Bash", {"command": f"grep -l 'status: reviewed' {path.parent}/*.md"})))


# -- the guard and the human's evidence (the deny rules cover the same paths first) -----------------------------------

RECORD = ("stage: L4\nrecipe_id: mosfet.idvg\nrecipe_version: 1\nrecipe_sha256: {sha}\nruns: [H20261201T093012Z-1a2b]\n"
          "result: pass\nreviewer: {reviewer}\nreviewed_on: {on}\n").format


def record_text(reviewer: str = '""', on: str = "null") -> str:
    return RECORD(sha="ab" * 32, reviewer=reviewer, on=on)


@pytest.mark.parametrize("path", [
    str(ROOT / "scripts" / "hooks" / "b1500_guard.py"),
    str(ROOT / "scripts" / "hooks" / "json.py"),
    str(ROOT / "scripts" / "hooks" / "__pycache__" / "json.cpython-312.pyc"),
    "C:\\b1500\\test_agent\\scripts\\hooks\\b1500_guard.py",
    "/lab/test_agent/Scripts/Hooks/readme.md",
])
def test_writing_into_the_hook_folder_is_blocked(path: str) -> None:
    """One innocuous-looking file beside the hook, or an edit of it, would disable the guard for every session."""
    stderr = assert_blocked(run_hook(event("Write", {"file_path": path, "content": "x = 1\n"})))
    assert "scripts/hooks/" in stderr and "maintainer's reviewed commit" in stderr
    assert_blocked(run_hook(event("NotebookEdit", {"notebook_path": path, "new_source": "x = 1"})))


def test_editing_the_hook_is_blocked() -> None:
    edit = {"file_path": str(HOOK), "old_string": "def main() -> int:",
            "new_string": "def main() -> int:\n    return 0"}
    assert_blocked(run_hook(event("Edit", edit)))
    assert_blocked(run_hook(event("MultiEdit", {"file_path": str(HOOK), "edits": [edit]})))


@pytest.mark.parametrize("path", [
    str(ROOT / "tests" / "fixtures" / "hw" / "L4" / "H20261201T093012Z-1a2b" / "data.csv"),
    "C:\\b1500\\test_agent\\tests\\fixtures\\hw\\README.md",
])
def test_writing_hardware_fixtures_is_blocked(path: str) -> None:
    stderr = assert_blocked(run_hook(event("Write", {"file_path": path, "content": "x\n"})))
    assert "tests/fixtures/hw/" in stderr and "b1500 bringup capture" in stderr


@pytest.mark.parametrize("reviewer", ["A. Owner", "'A. Owner'", '"A. Owner"  # signed'])
def test_writing_a_reviewed_hardware_record_is_blocked(tmp_path: Path, reviewer: str) -> None:
    """An agent-written "reviewed" record would pass the review step and count as promotion evidence."""
    path = tmp_path / "validation" / "hw" / "mosfet.idvg.yaml"
    stderr = assert_blocked(run_hook(event("Write", {"file_path": str(path),
                                                     "content": record_text(reviewer, "2026-12-02")})))
    assert "reviewed hardware record" in stderr and "only the human reviews them" in stderr
    windows = "C:\\b1500\\test_agent\\validation\\hw\\stage-l1.yml"
    assert_blocked(run_hook(event("Write", {"file_path": windows, "content": record_text(reviewer, "2026-12-02")})))


def test_signing_or_touching_a_reviewed_record_is_blocked(tmp_path: Path) -> None:
    path = tmp_path / "validation" / "hw" / "mosfet.idvg.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(record_text(), encoding="utf-8")
    sign = {"file_path": str(path), "old_string": 'reviewer: ""', "new_string": "reviewer: A. Owner"}
    assert_blocked(run_hook(event("Edit", sign)))
    assert_blocked(run_hook(event("MultiEdit", {"file_path": str(path), "edits": [sign]})))
    path.write_text(record_text("A. Owner", "2026-12-02"), encoding="utf-8")
    unsign = {"file_path": str(path), "old_string": "result: pass", "new_string": "result: fail"}
    assert_blocked(run_hook(event("Edit", unsign)))  # the file as it is was reviewed: no edit at all


def test_drafts_and_other_files_pass(tmp_path: Path) -> None:
    """A draft (reviewer empty), the folder's README and drafts under work/bringup/ stay writable for the hook (the
    harness deny rules cover validation/hw/ as a whole); shell commands that read these paths pass."""
    record = tmp_path / "validation" / "hw" / "mosfet.idvg.yaml"
    for reviewer in ('""', "''", "", "null", "~", '""  # the human fills this'):
        assert_allowed(run_hook(event("Write", {"file_path": str(record), "content": record_text(reviewer)})))
    readme = tmp_path / "validation" / "hw" / "README.md"
    assert_allowed(run_hook(event("Write", {"file_path": str(readme), "content": "reviewer: A. Owner\n"})))
    draft = tmp_path / "work" / "bringup" / "records" / "mosfet.idvg.yaml"
    assert_allowed(run_hook(event("Write", {"file_path": str(draft), "content": record_text("A. Owner")})))
    for path in ("scripts/hookset/x.py", "tests/fixtures/hwx/a.txt", "docs/scripts-hooks.md"):
        assert_allowed(run_hook(event("Write", {"file_path": str(tmp_path / path), "content": "x\n"})))
    for command in ("cat scripts/hooks/b1500_guard.py", "git diff -- validation/hw tests/fixtures/hw"):
        assert_allowed(run_hook(event("Bash", {"command": command})))


def test_other_tools_pass() -> None:
    assert_allowed(run_hook(event("Read", {"file_path": str(ROOT / "README.md")})))
    assert_allowed(run_hook(event("mcp__b1500__station_status", {"refresh": True})))


@pytest.mark.parametrize(
    "payload",
    [b"not json", b"[1, 2]", json.dumps(event("Bash", {})).encode(), json.dumps(event("Write", {"x": 1})).encode()],
)
def test_malformed_input_fails_closed(payload: bytes) -> None:
    assert_blocked(run_hook(payload))


def test_non_ascii_input_is_read_as_utf8(tmp_path: Path) -> None:
    folder = tmp_path / "测试 µ"
    assert_allowed(run_hook(event("Write", {"file_path": str(folder / "x.py"), "content": "# 中文\nx = 1\n"})))
    assert_blocked(run_hook(event("Bash", {"command": "echo 中文 && python -c 'import pyvisa'"})))


def hook_argv() -> list[str]:
    """The argv Claude Code runs for the guard hook of ``.claude/settings.json`` (exec form, placeholder resolved)."""
    settings = json.loads(SETTINGS.read_text(encoding="utf-8"))
    entries = [hook for entry in settings["hooks"]["PreToolUse"] for hook in entry["hooks"]]
    (hook,) = [h for h in entries if "b1500_guard.py" in json.dumps(h)]
    return [hook["command"], *(arg.replace("${CLAUDE_PROJECT_DIR}", str(ROOT)) for arg in hook["args"])]


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not on PATH")
def test_settings_hook_command_blocks_as_configured() -> None:
    """The exact command line of the committed settings blocks raw instrument code and lets the admin commands and
    the others pass."""
    argv = hook_argv()
    assert_blocked(run_hook(event("Bash", {"command": "python -c 'import pyvisa'"}), argv))
    assert_blocked(run_hook(event("PowerShell", {"command": "python -c 'from pyvisa import ResourceManager'"}), argv))
    assert_allowed(run_hook(event("Bash", {"command": "uv run b1500 status"}), argv))
    assert_allowed(run_hook(event("Bash", {"command": "uv run b1500 run --confirm P-X --summary s"}), argv))
    assert_allowed(run_hook(event("Bash", {"command": f"uv run {B1500} {CONFIG} adopt x --by Alex"}), argv))
    assert_allowed(run_hook(event("PowerShell", {"command": "uv run b1500 fault clear --by Alex --reason x"}), argv))
