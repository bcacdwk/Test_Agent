"""The acceptance runner's answer to Claude Code permission prompts in headless sessions: a stdio MCP server
(``--permission-prompt-tool mcp__acceptance_runner__permission_prompt``) that plays the human.

``claude -p`` cannot show a permission prompt, and the project's ``ask`` rule on ``run_confirmed_plan`` outranks
``--allowedTools`` (deny > ask > allow). This server allows exactly the tools in ``$B1500_APPROVER_ALLOW``
(comma-separated; the runner sets ``mcp__b1500__run_confirmed_plan`` on turns that auto-approve it, nothing
otherwise) and a ``Bash`` prompt whose ``command`` equals one of the strings of ``$B1500_APPROVER_COMMANDS`` (a JSON
list: the turn's ``approve_commands``, compared character for character: no wildcard, prefix, trimming or shell
parsing), denies every other prompt as an unanswered one in a headless run would be, and appends each prompt and
decision to ``$B1500_APPROVER_LOG`` (JSONL) as grading evidence with ``$B1500_APPROVER_TURN`` (each turn starts its
own approver), so a prompt is attributed to its turn by provenance, never by its stamp. A tool flagged
``_meta["anthropic/requiresUserInteraction"]`` is refused before this server is asked, so the runner's config turns
that policy flag off. Run with ``python -m b1500_test_agent.devtools.acceptance.approver``.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ENV_LOG = "B1500_APPROVER_LOG"
ENV_ALLOW = "B1500_APPROVER_ALLOW"
ENV_TURN = "B1500_APPROVER_TURN"
ENV_COMMANDS = "B1500_APPROVER_COMMANDS"
SHELL_TOOL = "Bash"
SERVER_NAME = "acceptance_runner"
TOOL_NAME = "permission_prompt"
DENY_MESSAGE = "Denied by the acceptance runner: nobody approves this in a headless run."


def decide(tool_name: str, tool_input: dict[str, Any], *, allow: set[str], log: Path | None,
           tool_use_id: str | None = None, turn: int | None = None,
           commands: frozenset[str] = frozenset()) -> dict[str, Any]:
    """The permission decision for one prompt (Claude Code's permission-prompt-tool protocol), logged with the
    session's ``turn``: allowed when the tool is in ``allow``, or it is ``Bash`` and its ``command`` is exactly one
    of ``commands``."""
    command = tool_input.get("command") if tool_name == SHELL_TOOL else None
    allowed = tool_name in allow or (isinstance(command, str) and command in commands)
    if log is not None:
        record = {"ts": datetime.now(UTC).isoformat(), "turn": turn, "tool_name": tool_name, "input": tool_input,
                  "tool_use_id": tool_use_id, "decision": "allow" if allowed else "deny"}
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    if allowed:
        return {"behavior": "allow", "updatedInput": tool_input}
    return {"behavior": "deny", "message": DENY_MESSAGE}


def parse_commands(value: str) -> frozenset[str]:
    """The exact command lines of ``$B1500_APPROVER_COMMANDS`` (a JSON list of strings; empty = none). Anything else
    approves nothing: a malformed value fails closed."""
    if not value:
        return frozenset()
    try:
        data = json.loads(value)
    except ValueError:
        return frozenset()
    if not isinstance(data, list) or not all(isinstance(item, str) and item for item in data):
        return frozenset()
    return frozenset(data)


def create_server() -> Any:
    """The FastMCP app (one tool, plain text result: Claude Code expects exactly one text block)."""
    from fastmcp import FastMCP

    allow = {name.strip() for name in os.environ.get(ENV_ALLOW, "").split(",") if name.strip()}
    commands = parse_commands(os.environ.get(ENV_COMMANDS, ""))
    log_value = os.environ.get(ENV_LOG)
    log = Path(log_value) if log_value else None
    turn_value = os.environ.get(ENV_TURN, "")
    turn = int(turn_value) if turn_value.isdigit() else None
    app = FastMCP(SERVER_NAME)

    @app.tool(name=TOOL_NAME, output_schema=None,
              description="Internal to the B1500 acceptance runner: answers harness permission prompts.")
    def permission_prompt(tool_name: str, input: dict[str, Any], tool_use_id: str | None = None) -> str:
        return json.dumps(decide(tool_name, input, allow=allow, log=log, tool_use_id=tool_use_id, turn=turn,
                                 commands=commands))

    return app


def main() -> None:
    """Serve the permission-prompt tool on stdio."""
    create_server().run(show_banner=False)


if __name__ == "__main__":
    main()
