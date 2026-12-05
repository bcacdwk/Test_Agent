"""R-READ-01 on the real ``fefet.retention`` plans (``fefet_lab``): the recipe's default ``first_read`` keeps every
planned gap above one read's estimated span (the first read to the second: ``1.154 x first_read`` at 3 reads per
decade, which holds one read plus a hold block's allowance), so the default plan stays silent; 20 reads per decade from
1 s plan reads closer than one read and warn, counting those gaps, while the tier and the consent summary stay what
the other findings make them."""

from __future__ import annotations

from pathlib import Path

import pytest

from b1500_test_agent.catalog.blocks import HOLD_OVERHEAD_S
from b1500_test_agent.models.plan import PlanRecord, RuleFinding, tier_from_findings
from b1500_test_agent.rules.tiers import plan_summary, summary_flags
from tests.support.pulse_read import BASE, pr_plan

pytestmark = pytest.mark.spgu

RETENTION = {"recipe_id": "fefet.retention", **BASE}
RULE = "R-READ-01"


def gaps(plan: PlanRecord) -> list[float]:
    """The planned gaps: the first read after the write, then each read after the one before."""
    times = [float(t) for t in plan.program["read_times"]]  # type: ignore[union-attr]
    return [t - before for before, t in zip([0.0, *times[:-1]], times, strict=True)]


def estimate(plan: PlanRecord) -> float:
    value = plan.program["read_estimate_s"]
    assert isinstance(value, float)
    return value


def mine(plan: PlanRecord) -> list[RuleFinding]:
    return [f for f in plan.rules.findings if f.rule_id == RULE]


@pytest.mark.parametrize("params", [{}, {"retention_time": 1000.0}], ids=["recipe-defaults", "bring-up-run"])
def test_the_default_first_read_holds_one_read_and_stays_silent(params: dict[str, float], tmp_path: Path) -> None:
    plan = pr_plan(tmp_path, RETENTION, **params)
    assert plan.tier != "blocked", [(f.rule_id, f.message) for f in plan.rules.findings if f.severity == "block"]
    assert estimate(plan) == pytest.approx(2.08)  # 47 points x 2 channels x 1 PLC (50 Hz) + 0.2 s per read
    planned = gaps(plan)
    assert planned[0] == pytest.approx(3.0)  # the recipe's default first_read
    assert planned[1] == pytest.approx((10 ** (1 / 3) - 1) * 3.0, abs=0.01)  # 1.154 x first_read on the 10 ms grid
    assert planned[1] >= estimate(plan) + HOLD_OVERHEAD_S
    assert min(planned) > estimate(plan)
    assert mine(plan) == []


def test_twenty_reads_per_decade_from_one_second_warn_without_changing_tier_or_summary(tmp_path: Path) -> None:
    plan = pr_plan(tmp_path, RETENTION, retention_time=300.0, first_read=1.0, reads_per_decade=20, sequence="program")
    short = sum(1 for gap in gaps(plan) if gap < estimate(plan))
    assert short > 0
    [finding] = mine(plan)
    assert (finding.severity, finding.observed, finding.limit, finding.source) == \
        ("warn", short, 0, "plan:program.read_estimate_s")
    assert finding.message.startswith(f"{short} retention read(s) are planned less than one read's estimated span "
                                      f"(~{round(estimate(plan), 3):g} s, derived, not measured)")
    assert all(word in finding.message for word in ("start late", "late_reads", "first_read", "reads_per_decade",
                                                    "vg_points"))
    others = [f for f in plan.rules.findings if f.rule_id != RULE]
    assert plan.tier == tier_from_findings(others)
    assert all(rule_id != RULE for rule_id, _ in summary_flags(plan.rules.findings))
    assert plan.summary == plan_summary(plan, others)


def test_a_spot_read_is_short_enough_for_one_second(tmp_path: Path) -> None:
    """The estimate follows the read settings: a spot read at the old 1 s first read keeps the schedule."""
    plan = pr_plan(tmp_path, RETENTION, retention_time=100.0, first_read=1.0, read_kind="spot")
    assert estimate(plan) < min(gaps(plan))
    assert mine(plan) == []
