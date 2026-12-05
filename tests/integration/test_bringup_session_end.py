"""Bring-up L10 agent step 2, the session end during a long run: its zero check (``SESSION_END_ZERO``, the params
``steps.yaml`` pins for L10.A2) runs asynchronously on one SMU and on the lab-shaped four, so the agent can end its
turn while the run goes on and the human closes the harness session inside it; with four SMUs the plan also
confirms `long_run`, with one it does not."""

from __future__ import annotations

import pytest

from tests.support.rehearsal import OVERRIDES, SESSION_END_ZERO, STEPS
from tests.support.world import World

ONE_SMU = {"certainty": "verified", "terminals": {"smu3": 3}}


def test_the_session_end_step_pins_the_rehearsed_params() -> None:
    spec = STEPS.get("L10.A2")
    assert spec is not None and spec.pin_map == "open-smus" and spec.params == SESSION_END_ZERO
    assert OVERRIDES[("L10.A2", "system.zero_check")].params == SESSION_END_ZERO


@pytest.mark.parametrize("pin_map", ["open-smus", "open-smu3"])
def test_the_session_end_zero_check_runs_asynchronously_from_one_smu_up(world: World, pin_map: str) -> None:
    world.write_config("pinmaps/open-smu3.yaml", ONE_SMU)
    service = world.service(adapter="mcp")
    plan = service.validate_plan(recipe_id="system.zero_check", params=SESSION_END_ZERO, pin_map=pin_map,
                                 dut_profile="open-circuit")
    assert plan.plan_id is not None and plan.tier != "blocked", plan.message
    assert plan.resolved is not None and plan.resolved.mode == "async", plan.message
    assert any(f.rule_id == "R-RUN-02" and f.message.startswith("runs asynchronously") for f in plan.findings)
    assert ("long_run" in plan.confirm_reasons) == (pin_map == "open-smus"), plan.summary
