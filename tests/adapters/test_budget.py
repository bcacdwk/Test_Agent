"""Token budget of the ten MCP tools as ``b1500 dev tool-budget`` measures it: total <= 2,000 tokens, each <= 700."""

from __future__ import annotations

import json
import warnings

from typer.testing import CliRunner

from b1500_test_agent.adapters.cli import app
from b1500_test_agent.devtools import budget
from b1500_test_agent.service import TOOL_NAMES
from tests.support.mcp_client import mcp_server
from tests.support.world import World

TOTAL_CAP = 2000
PER_TOOL_CAP = 700


def test_tool_budget(world: World) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # offline fallback chars/3.5 overestimates; still checked
        report = budget.measure_app(mcp_server(world), label="b1500")
    assert [row.name for row in report.tools] == list(TOOL_NAMES)
    assert report.total_tokens <= TOTAL_CAP, report.total_tokens
    assert max(row.tokens for row in report.tools) <= PER_TOOL_CAP


def test_budget_command_measures_the_b1500_server(cli_world: World) -> None:
    result = CliRunner().invoke(app, ["dev", "tool-budget", "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["tool_count"] == 10 and report["total_tokens"] <= TOTAL_CAP
    assert sorted(row["name"] for row in report["tools"]) == sorted(TOOL_NAMES)
