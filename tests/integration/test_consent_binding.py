"""The consent binds a plan through its summary (``catalog/admission.py``; the line ``rules/tiers.py`` builds).

``run_confirmed_plan`` must echo the summary the server computes afresh, and that line states what makes plans differ,
so a plan that differs from the approved one in what reaches the DUT never runs on the approved text (review-v3 T07,
T08). Regression test of repro r1b of review report R5: plan A (101 points, about 5 s) and plan B (1001 points, a
0.2 s delay per step and a 30 s hold, about 271 s) had the same summary, and ``run_confirmed_plan(B, summary of A)``
completed. The same for SMU pulse levels: -0.9 V alone and -0.9 V then +0.5 V read ``pulse 0->-0.9 V`` alike.

What the owner decided stays: the echo is not single-use (one plan serves a die batch; the harness asks the human to
approve every ``run_confirmed_plan`` call).
"""

from __future__ import annotations

from typing import Any

from b1500_test_agent.models.results import PlanValidation
from b1500_test_agent.service import B1500Service
from tests.integration.helpers import IDVG, World

PULSED = {"recipe_id": "basic.pulsed_spot", "pin_map": "resistor-2t", "dut_profile": "resistor-pulsed"}


def validate(service: B1500Service, request: dict[str, Any], **params: Any) -> PlanValidation:
    result = service.validate_plan(**request, params=params)
    assert result.ok and result.plan_id is not None and result.summary is not None, result.message
    return result


def test_plan_b_never_runs_on_the_summary_of_plan_a(world: World) -> None:
    service = world.service(adapter="mcp")
    a = validate(service, IDVG, vg_stop=4.0)
    b = validate(service, IDVG, vg_stop=4.0, vg_points=1001, delay_s=0.2, hold_s=30.0)
    assert a.tier == b.tier == "needs_confirmation" and a.confirm_reasons == b.confirm_reasons == ["dut_envelope"]
    assert a.summary != b.summary
    assert "| sim | ~5.04 s 101 pts | R-DUT-01 dut_envelope" in a.summary
    assert "| sim | ~271 s 1001 pts | R-DUT-01 dut_envelope" in b.summary
    before = world.io_marker()
    refused = service.run_confirmed_plan(b.plan_id, summary=a.summary)  # type: ignore[arg-type]
    assert (refused.ok, refused.status, refused.error_code, refused.outcome, refused.run_id) == \
        (False, "refused", "summary_mismatch", "refused", None)
    assert refused.summary == b.summary, "the refusal returns the summary of the plan asked for"
    assert world.io_marker() == before, "a refused consent touches nothing"
    ran = service.run_confirmed_plan(a.plan_id, summary=a.summary)  # type: ignore[arg-type]
    assert ran.ok and ran.outcome == "completed", ran.message


def test_a_second_pulse_level_of_the_other_sign_needs_its_own_consent(world: World) -> None:
    world.use_scenario("resistor_100k")
    service = world.service(adapter="mcp")
    one = validate(service, PULSED, levels=[-0.9])
    two = validate(service, PULSED, levels=[-0.9, 0.5])
    assert "a=SMU3(HRSMU) pulse 0->-0.9 V " in one.summary  # type: ignore[operator]
    assert "a=SMU3(HRSMU) pulse 0->-0.9..0.5 V " in two.summary  # type: ignore[operator]
    before = world.io_marker()
    refused = service.run_confirmed_plan(two.plan_id, summary=one.summary)  # type: ignore[arg-type]
    assert (refused.ok, refused.error_code, refused.run_id) == (False, "summary_mismatch", None)
    assert world.io_marker() == before


def test_one_plan_still_serves_a_die_batch_on_its_own_summary(world: World) -> None:
    """Not one confirmation per run: the same plan runs again on the same text (each call approved in the harness)."""
    service = world.service(adapter="mcp")
    plan = validate(service, IDVG, vg_stop=4.0)
    for die in ("D1", "D2"):
        result = service.run_confirmed_plan(plan.plan_id, summary=plan.summary,  # type: ignore[arg-type]
                                            dut_instance=die)
        assert result.ok and result.outcome == "completed", result.message
