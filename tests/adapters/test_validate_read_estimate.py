"""``validate_plan`` shows the planner's estimate of one read's span (``resolved.read_est_s``, the program's
``read_estimate_s``) for the kinds that compute it, over MCP and in the CLI text, so a retention plan can pick
``first_read`` above it before its first run (a stress plan's read pauses the stress clock: there the estimate is the
relaxation time each read adds, not a bound on ``first_read``); other plans show ``None`` and no line."""

from __future__ import annotations

from typing import Any

import pytest

from b1500_test_agent.adapters.cli.core import plan_lines
from b1500_test_agent.catalog.planner import PlanStore
from tests.support.mcp_client import call_tool, mcp_server
from tests.support.world import IDVG, World

RETENTION = {"recipe_id": "fefet.retention", "pin_map": "fefet-sel", "dut_profile": "fefet-lab",
             "params": {"retention_time": 1000}}
BTI = {"recipe_id": "reliability.bti_sms", "pin_map": "mosfet-4t", "dut_profile": "nmos-generic",
       "params": {"vg_stress": 2.0, "stress_time": 30.0, "reads_per_decade": 1}}


def stored_estimate(world: World, plan_id: str | None) -> float:
    value = PlanStore(world.paths.state_dir).load(plan_id or "").program["read_estimate_s"]
    assert isinstance(value, float) and value > 0
    return value


@pytest.mark.parametrize(("scenario", "request_", "kind"), [
    pytest.param("fefet_lab", RETENTION, "pulse_read", marks=pytest.mark.spgu, id="pulse_read"),
    pytest.param("nmos_bti", BTI, "stress_measure", marks=pytest.mark.smu, id="stress_measure"),
])
def test_validate_shows_one_reads_estimate(scenario: str, request_: dict[str, Any], kind: str, world: World) -> None:
    world.use_scenario(scenario)
    plan = call_tool(mcp_server(world), "validate_plan", **request_)
    assert plan["tier"] != "blocked", plan["findings"]
    assert PlanStore(world.paths.state_dir).load(plan["plan_id"]).kind == kind
    estimate = stored_estimate(world, plan["plan_id"])
    assert plan["resolved"]["read_est_s"] == pytest.approx(round(estimate, 3))
    assert 0 < plan["resolved"]["read_est_s"] < plan["resolved"]["est_s"]
    lines = plan_lines(world.service().validate_plan(**request_))
    assert f"one read: ~{round(estimate, 3):g} s (estimate, not measured)" in lines


def test_plans_without_reads_between_phases_show_none(world: World) -> None:
    plan = call_tool(mcp_server(world), "validate_plan", **IDVG)
    assert plan["resolved"]["read_est_s"] is None
    assert not any(line.startswith("one read:") for line in plan_lines(world.service().validate_plan(**IDVG)))
