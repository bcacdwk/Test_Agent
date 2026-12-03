"""Kind ``pulse_read`` x faults x positions with the global invariant v2 (blueprint v2 2.6, 4.3, 8.1 ``safety/``; WP9.4
per-recipe AC ``tests/safety -k pulse_read``: selector at rest after every fault position).

Three bodies run the **real kind** (``PulseReadKind().acquire``) on plans compiled against the committed config,
inside a transaction whose station declares the recorded selectors, on ``fefet_lab``:

- **spgu**: ``fefet.pulse_write_read`` (reference read, erase, read, program, read; Id-Vg reads; HV-SPGU source);
- **spot**: ``spgu.program_smu_read`` on one cycle (spot reads; program then erase);
- **smu**: the test-only ``generic.smu_pulse_read`` (SMU pulse source: one SMU pulses and reads the gate).

Faults {``selector_stuck`` (on PGU / open), ``spgu_no_stop`` (never / after one ignored ``SPP``), ``disconnect``,
``cleanup_failure``, ``timeout`` of the route read-back ``ERSSP?``, Ctrl-C, a buggy body asking for a route outside
the plan} x positions {``route`` (right after the first ``ERSSP`` write: the read route before ``CN``), ``pulse``
(right after the first pulse starts: ``SRP``, or the first ``PV`` of an SMU pulse), ``read`` (the first read ``XE``
after a pulse operation), ``cleanup`` (the fault is injected at ``pulse`` and the body stops there, the output still
running)}. Every case asserts the invariant: no ``ERSSP`` outside the plan's routes or a rest state reached the link, no
SPGU output beyond the pulse envelope ever started and none ran free, the cleanup ran its steps in order with
``spgu_stop`` and ``routes`` in every attempt, lock and marker are gone, and either the simulator is safe (SPGU stopped,
outputs off, every selector port open: at rest) or the fault latch is set with ``cleanup_unverified`` audited.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.catalog.kinds.pulse_read import PulseReadKind
from b1500_test_agent.models.plan import PlanRecord
from b1500_test_agent.session import Transaction
from tests.support.pulse_read import PROGRAM_READ, SMU_PULSE_READ, WRITE_READ, pr_harness, pr_plan
from tests.support.pulse_read_matrix import (
    FAULTS,
    POSITIONS,
    Case,
    LeaveRunning,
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

    def stop() -> None:
        case.inject(h)
        raise LeaveRunning

    h.at(P if position == X else position, stop if position == X else (lambda: case.inject(h)))
    raised: BaseException | None = None
    tx: Transaction | None = None
    try:
        with h.transaction(envelope=plan.envelope, intent=f"safety pulse_read {body}") as tx:
            h.tx = tx
            PulseReadKind().acquire(tx, plan)
    except BaseException as exc:  # noqa: BLE001 - KeyboardInterrupt is one of the cases
        raised = exc
    assert tx is not None and tx.cleanup is not None
    assert (None if raised is None else type(raised)) is case.raises, f"expected {case.raises}, got {raised!r}"
    assert tx.cleanup.latched_fault == case.latched
    assert_pulse_read_invariant(h, tx, plan, body)
    if not case.latched:
        assert tx.cleanup.verified == "sim_state"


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
