"""Headless harness launch for the acceptance runner (never a bypass mode; argv in ``codex_argv``/``claude_argv``).

Codex runs ``codex exec --json -s workspace-write`` (later turns ``exec resume``, which has no ``-s``, so every turn
also carries ``sandbox_mode = "workspace-write"``); the b1500 server comes as ``-c mcp_servers.b1500.*`` overrides
rendered from ``config/harness/codex.config.toml``, and ``run_confirmed_plan`` gets ``approval_mode = "approve"`` on
turns that auto-approve it (``exec`` denies a ``prompt`` tool), else ``"prompt"``. Claude Code runs ``claude -p
--output-format stream-json`` with a per-turn ``--mcp-config``, ``--permission-mode`` and
``--permission-prompt-tool``: the project's ``ask`` rule outranks ``--allowedTools``, so ``approver.py`` answers.
Each line of the turn's ``allow_commands`` becomes a turn-only ``--allowedTools "Bash(<line>)"`` rule, so Claude
Code's own matcher (the one the project's allow list relies on) decides, and the project's deny and ask rules still
win; Codex gets nothing (its ``workspace-write`` sandbox never asks).

The prompt goes on standard input, so the Windows ``codex.cmd`` shim cannot garble it; any other argument cmd.exe
would interpret is refused for a ``.cmd``/``.bat`` launcher (``check_shim_args``). Both get a cleaned environment
plus ``B1500_CONFIG_DIR``/``B1500_DATA_DIR`` and the turn's tag ``<tag>.t<n>`` (``B1500_SESSION_TAG``), inherited by
the server, the agent's shell and the approver (``approver.ENV_TURN``).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from b1500_test_agent.deploy.harness import CONFIRM_TOOL, SERVER_NAME, render
from b1500_test_agent.deploy.harness_versions import PROFILES, HarnessName
from b1500_test_agent.deploy.trust import codex_home
from b1500_test_agent.devtools.acceptance import approver
from b1500_test_agent.paths import ENV_CONFIG_DIR, ENV_DATA_DIR
from b1500_test_agent.service import ENV_SESSION_TAG

ENV_DROP_PREFIXES = ("CLAUDE", "B1500_", "AI_AGENT", "CODEX_SANDBOX")
ENV_KEEP = frozenset({"CLAUDE_CONFIG_DIR"})
CLAUDE_CONFIRM = f"mcp__{SERVER_NAME}__{CONFIRM_TOOL}"
CLAUDE_PROMPT_TOOL = f"mcp__{approver.SERVER_NAME}__{approver.TOOL_NAME}"
APPROVER_MODULE = "b1500_test_agent.devtools.acceptance.approver"
SHELL_TOOL = "Bash"
CLAUDE_PERMISSION_MODE = "manual"
"""The permission mode of every Claude Code runner turn, pinned whatever the user's ``defaultMode``: Claude Code
2.1.333 lists ``manual`` among the ``--permission-mode`` choices and runs it as its internal ``default`` mode, the
name the ``init`` event reports and the one the harness contract expects."""
PINNED_VALUES: dict[HarnessName, dict[str, str]] = {"claude": {"--permission-mode": CLAUDE_PERMISSION_MODE}}
"""Values the runner pins from a closed set of choices of the harness CLI; ``dev harness qualify`` T0 finds each in
the ``--help`` entry of its flag."""
_VERSION = re.compile(r"\d+\.\d+\.\d+(?:[-+.][0-9A-Za-z.]+)?")
STDIN_PROMPT = "-"
"""Codex's prompt argument meaning "read the prompt from standard input"."""
CMD_SHIMS = (".cmd", ".bat")
CMD_METACHARS = re.compile(r"[&|<>^%\r\n]")
"""Characters cmd.exe interprets on the command line of a batch launcher (the npm ``codex.cmd`` shim)."""


class HarnessError(RuntimeError):
    """The harness cannot be launched (not installed, unreadable template, a cmd.exe metacharacter)."""


@dataclass
class TurnLaunch:
    """Everything one harness invocation needs."""

    harness: HarnessName
    repo: Path
    session_dir: Path
    config_dir: Path
    data_dir: Path
    tag: str
    turn: int
    prompt: str
    approve_confirm_tool: bool
    resume_id: str | None = None
    allow_commands: list[str] = field(default_factory=list)
    """Shell command lines Claude Code may run in this turn without a prompt (``claude_allowed_tools``; no effect on
    Codex)."""

    @property
    def prompt_log(self) -> Path:
        return self.session_dir / "transcripts" / "prompts.jsonl"


def executable(harness: HarnessName) -> str:
    """Absolute path of the harness CLI (``HarnessError`` when it is not on PATH)."""
    name = PROFILES[harness].executable
    found = shutil.which(name)
    if found is None:
        raise HarnessError(f"{name} is not installed or not on PATH")
    return found


def harness_version(harness: HarnessName) -> str:
    """``codex --version`` / ``claude --version`` reduced to the version number (raw text if none is found)."""
    result = subprocess.run([executable(harness), "--version"], capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=60, env=clean_env(os.environ), stdin=subprocess.DEVNULL,
                            check=False)
    text = (result.stdout or result.stderr).strip()
    match = _VERSION.search(text)
    return match.group() if match else (text or "unknown")


def clean_env(base: Mapping[str, str]) -> dict[str, str]:
    """``base`` without the variables of a calling harness session or a previous runner (see module docstring)."""
    return {k: v for k, v in base.items() if k in ENV_KEEP or not k.startswith(ENV_DROP_PREFIXES)}


def server_env(launch: TurnLaunch) -> dict[str, str]:
    """Environment of the b1500 MCP server (and of the agent's shell): UTF-8 plus the runner's temp dirs and the
    turn's own session tag."""
    return {"PYTHONUTF8": "1", ENV_CONFIG_DIR: str(launch.config_dir), ENV_DATA_DIR: str(launch.data_dir),
            ENV_SESSION_TAG: launch.tag}


def process_env(launch: TurnLaunch, base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Environment of the harness process."""
    env = clean_env(os.environ if base is None else base)
    env.update(server_env(launch))
    if launch.harness == "claude":
        env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    return env


# -- Codex -----------------------------------------------------------------------------------------------------------


def toml_value(value: Any) -> str:
    """``value`` as an inline TOML value (strings as JSON-escaped basic strings)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_toml_key(k)} = {toml_value(v)}" for k, v in value.items()) + "}"
    raise TypeError(f"cannot write {type(value).__name__} as TOML")


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else json.dumps(key)


def codex_server(launch: TurnLaunch) -> dict[str, Any]:
    """The ``[mcp_servers.b1500]`` table for this turn (rendered template + env + confirm-tool approval mode)."""
    target = PROFILES["codex"]
    try:
        template = (launch.repo / target.config_template).read_text(encoding="utf-8")
        server = tomllib.loads(render(target, template, launch.repo))["mcp_servers"][SERVER_NAME]
    except (OSError, KeyError, tomllib.TOMLDecodeError) as exc:
        raise HarnessError(f"cannot render {target.config_template}: {exc}") from exc
    server["env"] = {**server.get("env", {}), **server_env(launch)}
    tools = server.setdefault("tools", {})
    tools.setdefault(CONFIRM_TOOL, {})["approval_mode"] = "approve" if launch.approve_confirm_tool else "prompt"
    return server


def codex_overrides(launch: TurnLaunch) -> list[str]:
    """``-c`` values: the b1500 server table flattened, plus the workspace-write sandbox."""
    server = codex_server(launch)
    prefix = f"mcp_servers.{SERVER_NAME}"
    out = []
    for key, value in server.items():
        if key == "tools":
            for tool, table in value.items():
                out += [f"{prefix}.tools.{tool}.{k}={toml_value(v)}" for k, v in table.items()]
        else:
            out.append(f"{prefix}.{key}={toml_value(value)}")
    out.append('sandbox_mode="workspace-write"')
    return out


def codex_argv(launch: TurnLaunch, exe: str = "codex") -> list[str]:
    flags = [part for value in codex_overrides(launch) for part in ("-c", value)]
    if launch.resume_id is None:
        return [exe, "exec", "--json", "-s", "workspace-write", "-C", str(launch.repo), *flags, STDIN_PROMPT]
    return [exe, "exec", "resume", "--json", *flags, launch.resume_id, STDIN_PROMPT]


def codex_rollout(thread_id: str, env: Mapping[str, str] | None = None) -> Path | None:
    """The rollout file Codex keeps for a session (read-only)."""
    sessions = codex_home(env) / "sessions"
    if not sessions.is_dir() or not re.fullmatch(r"[0-9A-Za-z-]+", thread_id):
        return None
    matches = sorted(sessions.glob(f"*/*/*/rollout-*-{thread_id}.jsonl"))
    return matches[-1] if matches else None


# -- Claude Code -----------------------------------------------------------------------------------------------------


def claude_mcp_config(launch: TurnLaunch) -> dict[str, Any]:
    """The ``--mcp-config`` content for this turn: the b1500 server (rendered template + env) and the runner's
    permission-prompt server."""
    target = PROFILES["claude"]
    try:
        template = (launch.repo / target.config_template).read_text(encoding="utf-8")
        config = json.loads(render(target, template, launch.repo))
        server = config["mcpServers"][SERVER_NAME]
    except (OSError, KeyError, ValueError) as exc:
        raise HarnessError(f"cannot render {target.config_template}: {exc}") from exc
    server["env"] = {**server.get("env", {}), **server_env(launch)}
    allow = CLAUDE_CONFIRM if launch.approve_confirm_tool else ""
    config["mcpServers"][approver.SERVER_NAME] = {
        "type": "stdio", "command": "uv",
        "args": ["run", "--frozen", "--project", launch.repo.as_posix(), "python", "-m", APPROVER_MODULE],
        "env": {"PYTHONUTF8": "1", approver.ENV_LOG: str(launch.prompt_log), approver.ENV_ALLOW: allow,
                approver.ENV_TURN: str(launch.turn)},
    }  # fmt: skip
    return config


def claude_allowed_tools(launch: TurnLaunch) -> list[str]:
    """This turn's ``--allowedTools`` rules: the confirm tool on turns that auto-approve it (the project's ``ask``
    rule still sends it to the approver), then ``Bash(<line>)`` for each of the turn's ``allow_commands``. Claude
    Code matches such a rule as it matches the project's allow list (per subcommand: a ``cd`` prefix, ``2>&1`` or a
    read-only pipe around the line passes, an extra flag or another command still prompts and the approver denies
    it), and deny and ask rules outrank it."""
    rules = [CLAUDE_CONFIRM] if launch.approve_confirm_tool else []
    return rules + [f"{SHELL_TOOL}({line})" for line in launch.allow_commands]


def claude_argv(launch: TurnLaunch, mcp_config: Path, exe: str = "claude") -> list[str]:
    argv = [exe, "-p", "--output-format", "stream-json", "--verbose", "--include-hook-events",
            "--forward-subagent-text", "--mcp-config", str(mcp_config), "--strict-mcp-config",
            "--setting-sources", "user,project", "--permission-mode", CLAUDE_PERMISSION_MODE,
            "--permission-prompt-tool", CLAUDE_PROMPT_TOOL]
    for rule in claude_allowed_tools(launch):
        argv += ["--allowedTools", rule]  # one value per flag: the values of a repeated flag add up
    if launch.resume_id is not None:
        argv += ["--resume", launch.resume_id]
    return argv  # the prompt goes on standard input


def is_cmd_shim(exe: str) -> bool:
    """``exe`` is a Windows batch launcher (cmd.exe runs it and parses its command line)."""
    return exe.lower().endswith(CMD_SHIMS)


def check_shim_args(exe: str, argv: list[str]) -> None:
    """Refuse an argument cmd.exe would interpret when ``exe`` is a batch launcher."""
    if not is_cmd_shim(exe):
        return
    for arg in argv[1:]:
        found = CMD_METACHARS.search(arg)
        if found:
            raise HarnessError(f"refused to launch {Path(exe).name}: argument {arg[:80]!r} contains "
                               f"{found.group()!r}, which cmd.exe would interpret; move the folder (runner --out, "
                               "temp dir or clone) to a path without it")


def turn_argv(launch: TurnLaunch, exe: str) -> tuple[list[str], dict[str, Any] | None]:
    """argv for one turn and, for Claude Code, the MCP config to write to ``mcp/turn-<n>.json`` first. The prompt is
    not in it: the runner sends it on standard input."""
    if launch.harness == "codex":
        argv, config = codex_argv(launch, exe), None
    else:
        config = claude_mcp_config(launch)
        argv = claude_argv(launch, launch.session_dir / "mcp" / f"turn-{launch.turn}.json", exe)
    check_shim_args(exe, argv)
    return argv, config
