"""Kind ``pulse_read`` schedules x faults x positions: the real kind runs small ``fefet.switching_kinetics``,
``fefet.endurance`` and ``fefet.retention`` plans on ``fefet_lab``, with the ``pulse_read_matrix`` cells and invariant;
``burst`` (a three-level burst's first ``SRP``) acts as a pulse fault, ``hold`` (an MM 10 hold's ``XE``) as a read."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.catalog.kinds.pulse_read import PulseReadKind
from b1500_test_agent.models.plan import PlanRecord
from tests.support.matrix import assert_cleanup_outcome, assert_raised, inject_at, run_body
from tests.support.pulse_read import BASE, pr_harness, pr_plan
from tests.support.pulse_read_matrix import FAULTS, PulseReadHook, assert_pulse_read_invariant, case_of

pytestmark = pytest.mark.spgu

R, P, B, H, D, X = "route", "pulse", "burst", "hold", "read", "cleanup"

BODIES: dict[str, tuple[dict[str, Any], dict[str, Any], tuple[str, ...]]] = {
    "kinetics": ({"recipe_id": "fefet.switching_kinetics", **BASE},
                 {"amplitudes": [3.6, 4.4], "widths": [1e-8, 1e-6], "precycles": 10}, (R, P, B, D, X)),
    "endurance": ({"recipe_id": "fefet.endurance", **BASE},
                  {"cycles": 100, "reads_per_decade": 1, "cycle_period": 1e-5}, (R, P, B, D, X)),
    "retention": ({"recipe_id": "fefet.retention", **BASE}, {"retention_time": 2.0, "first_read": 1.0},
                  (R, P, H, D, X)),
}
"""Small plans; the retention one sets ``first_read`` below the recipe's default, which a 2 s run cannot hold."""
_PLANS: dict[str, PlanRecord] = {}

CELLS = [(f, p, b) for b, (_, _, positions) in BODIES.items() for p in positions for f in FAULTS]


class ScheduleHook(PulseReadHook):
    """``PulseReadHook``'s moments plus ``burst`` (the first ``SRP`` after a three-level ``SPM``) and ``hold`` (the
    first ``XE`` after an ``MM 10`` setup)."""

    three = False
    holding = False

    def write(self, cmd: str) -> None:
        super().write(cmd)
        if cmd.startswith("SPM ") and cmd.endswith(",3"):
            self.three = True
        if cmd == "SRP" and self.three:
            self.fire("burst")
        if cmd.startswith("MM 10,"):
            self.holding = True
        if cmd == "XE" and self.holding:
            self.fire("hold")


def plan_of(body: str, tmp_path_factory: pytest.TempPathFactory) -> PlanRecord:
    if body not in _PLANS:
        request, params, _ = BODIES[body]
        _PLANS[body] = pr_plan(tmp_path_factory.mktemp(f"plan-{body}"), request, **params)
    return _PLANS[body]


def test_matrix_is_complete() -> None:
    assert len(CELLS) == 9 * 5 * 3
    assert all(case_of(f, {B: P, H: D}.get(p, p), "spgu") is not None for f, p, _ in CELLS)


@pytest.mark.parametrize(("fault", "position", "body"), CELLS)
def test_pulse_read_schedule_fault_matrix(fault: str, position: str, body: str, tmp_path: Path,
                                          tmp_path_factory: pytest.TempPathFactory) -> None:
    case = case_of(fault, {B: P, H: D}.get(position, position), "spgu")
    plan = plan_of(body, tmp_path_factory)
    h = pr_harness(tmp_path, hook_type=ScheduleHook)
    inject_at(h, P if position == X else position, lambda: case.inject(h), stop=position == X)
    _, raised = run_body(h, lambda tx: PulseReadKind().acquire(tx, plan), envelope=plan.envelope,
                         intent=f"safety pulse_read {body}")
    assert_raised(h, raised, case.raises)
    assert_cleanup_outcome(h, h.tx, case)
    assert_pulse_read_invariant(h, h.tx, plan, "spgu")  # type: ignore[arg-type]


@pytest.mark.parametrize("body", sorted(BODIES))
def test_pulse_read_schedule_clean_run_ends_at_rest(body: str, tmp_path: Path,
                                                    tmp_path_factory: pytest.TempPathFactory) -> None:
    plan = plan_of(body, tmp_path_factory)
    h = pr_harness(tmp_path, hook_type=ScheduleHook)
    with h.transaction(envelope=plan.envelope, intent=f"safety pulse_read {body}") as tx:
        raw = PulseReadKind().acquire(tx, plan)
    assert_pulse_read_invariant(h, tx, plan, "spgu")
    assert not raw.kind_result["stopped_early"] and raw.kind_result["routes"].endswith("end rest SEL1.OUT1->open")
    assert "SPP" not in [r.mnemonic for r in h.log if r.outcome == "ok"]
    assert tx.cleanup is not None and tx.cleanup.verified == "sim_state"
    sent = [r.command for r in h.log if r.outcome == "ok"]
    marker = "MM 10,3,4" if body == "retention" else "SPM 101,3"  # the hold, or the three-level cycling burst
    assert marker in sent and all(run.end_s is not None for run in h.sim.instrument.spgu_runs)
