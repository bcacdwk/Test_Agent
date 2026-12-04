"""Kind ``pulse_read`` x faults x positions on ``fefet_lab`` with the recorded selectors declared: the real kind runs
``fefet.pulse_write_read`` (HV-SPGU), ``spgu.program_smu_read`` (spot reads) and the test-only
``generic.smu_pulse_read`` (SMU pulse); the cells and the invariant are ``tests/support/pulse_read_matrix.py``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.catalog.kinds.pulse_read import PulseReadKind
from b1500_test_agent.models.plan import PlanRecord
from tests.support.matrix import assert_cleanup_outcome, assert_raised, inject_at, run_body
from tests.support.pulse_read import PROGRAM_READ, SMU_PULSE_READ, WRITE_READ, pr_harness, pr_plan
from tests.support.pulse_read_matrix import (
    FAULTS,
    POSITIONS,
    Case,
    P,
    PulseReadHook,
    X,
    assert_pulse_read_invariant,
    case_of,
)

pytestmark = pytest.mark.spgu


BODIES: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "spgu": (WRITE_READ, {}),
    "spot": (PROGRAM_READ, {"cycles": 1}),
    "smu": (SMU_PULSE_READ, {}),
}
_PLANS: dict[str, PlanRecord] = {}


def plan_of(body: str, tmp_path_factory: pytest.TempPathFactory) -> PlanRecord:
    if body not in _PLANS:
        request, params = BODIES[body]
        _PLANS[body] = pr_plan(tmp_path_factory.mktemp(f"plan-{body}"), request, **params)
    return _PLANS[body]


def test_matrix_is_complete() -> None:
    cells = {(f, p, b) for f in FAULTS for p in POSITIONS for b in BODIES}
    assert len(cells) == 108 and all(isinstance(case_of(f, p, b), Case) for f, p, b in cells)


@pytest.mark.parametrize("body", sorted(BODIES))
@pytest.mark.parametrize("position", POSITIONS)
@pytest.mark.parametrize("fault", FAULTS)
def test_pulse_read_kind_fault_matrix(fault: str, position: str, body: str, tmp_path: Path,
                                      tmp_path_factory: pytest.TempPathFactory) -> None:
    case = case_of(fault, position, body)
    plan = plan_of(body, tmp_path_factory)
    h = pr_harness(tmp_path, hook_type=PulseReadHook)
    inject_at(h, P if position == X else position, lambda: case.inject(h), stop=position == X)
    _, raised = run_body(h, lambda tx: PulseReadKind().acquire(tx, plan), envelope=plan.envelope,
                         intent=f"safety pulse_read {body}")
    assert_raised(h, raised, case.raises)
    assert_cleanup_outcome(h, h.tx, case)
    assert_pulse_read_invariant(h, h.tx, plan, body)  # type: ignore[arg-type]


@pytest.mark.parametrize("body", sorted(BODIES))
def test_pulse_read_kind_clean_run_ends_at_rest(body: str, tmp_path: Path,
                                                tmp_path_factory: pytest.TempPathFactory) -> None:
    plan = plan_of(body, tmp_path_factory)
    h = pr_harness(tmp_path, hook_type=PulseReadHook)
    with h.transaction(envelope=plan.envelope, intent=f"safety pulse_read {body}") as tx:
        raw = PulseReadKind().acquire(tx, plan)
    assert_pulse_read_invariant(h, tx, plan, body)
    assert raw.kind_result["reads_done"] == 3 and raw.kind_result["routes"].endswith("end rest SEL1.OUT1->open")
    assert "SPP" not in [r.mnemonic for r in h.log if r.outcome == "ok"]
    assert tx.cleanup is not None and tx.cleanup.verified == "sim_state"
