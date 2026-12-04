"""Stepped-sweep rows of the fault matrix: the real ``smu_stepped`` kind runs ``mosfet.idvd`` (four gate steps, 11
drain points each) in one transaction on ``nmos_basic``; a flagged sweep stops the loop. Tampered programs asking
for 50 V never reach the simulator."""

from __future__ import annotations

from pathlib import Path

import pytest

from b1500_test_agent.catalog.kinds._smu_common import AcquisitionError
from b1500_test_agent.driver.guard import EnvelopeViolation
from b1500_test_agent.models.plan import PlanRecord
from b1500_test_agent.session import CleanupUnverified
from tests.support.matrix import assert_cleanup_outcome, assert_loop_counts, assert_raised, assert_setup_drain
from tests.support.safety_harness import assert_global_invariant, make_harness
from tests.support.stepped_matrix import FAULTS, GATE, HOOK, KIND, PLAN, POSITIONS, STEPPED, STEPS, run_stepped

pytestmark = pytest.mark.smu


def test_stepped_matrix_is_complete() -> None:
    assert set(STEPPED) == {(f, p) for f in FAULTS for p in POSITIONS}


@pytest.mark.parametrize("position", POSITIONS)
@pytest.mark.parametrize("fault", FAULTS)
def test_stepped_fault_matrix(fault: str, position: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = STEPPED[(fault, position)]
    h = make_harness(tmp_path, hook_type=HOOK)
    result, raised = run_stepped(h, case, PLAN, monkeypatch)
    assert_global_invariant(h, envelope=PLAN.envelope)
    assert_raised(h, raised, case.raises)
    assert_cleanup_outcome(h, h.tx, case)
    if case.raises is None or case.raises is CleanupUnverified:
        assert_loop_counts(h, result, case.blocks, STEPS, "steps")
        if case.blocks < STEPS:  # abort on compliance/oscillation: the flagged sweep is the last one
            assert "were not run" in str(result.kind_result["stop_reason"])
            assert len(KIND.to_table(result, PLAN)) == case.blocks * 11
    if isinstance(raised, AcquisitionError):
        assert_setup_drain(h, raised, position)


def test_clean_stepped_run_sends_exactly_the_flex_preview(tmp_path: Path) -> None:
    h = make_harness(tmp_path, hook_type=HOOK)
    with h.transaction(envelope=PLAN.envelope) as tx:
        result = KIND.acquire(tx, PLAN)
    assert_global_invariant(h, envelope=PLAN.envelope)
    writes = [r.command for r in h.log if not r.mnemonic.endswith("?") and r.outcome == "ok"]
    assert writes[:len(PLAN.flex_preview)] == PLAN.flex_preview
    assert writes[len(PLAN.flex_preview):] == ["DZ", "CL"]  # then the transaction's cleanup
    assert result.kind_result == {"steps_planned": 4, "steps_done": 4, "stopped_early": False, "stop_reason": ""}
    table = KIND.to_table(result, PLAN)
    assert table["gate_V"].unique().tolist() == [0.5, 0.7, 0.9, 1.1] and table["step"].tolist() == list(range(44))
    marks = [e.data["label"] for e in h.events() if e.ev == "checkpoint" and e.data]
    assert [m for m in marks if str(m).startswith("step ")] == [f"step {i}: gate = {v:g} V" for i, v in
                                                                enumerate([0.5, 0.7, 0.9, 1.1])]


def tampered(**program: object) -> PlanRecord:
    """``PLAN`` with parts of its stored program replaced (envelope unchanged): a buggy or tampered kind program."""
    data = dict(PLAN.program)
    data.update(program)
    return PLAN.model_copy(update={"program": data})


def test_tampered_step_value_of_50_v_never_reaches_the_simulator(tmp_path: Path) -> None:
    h = make_harness(tmp_path, hook_type=HOOK)
    plan = tampered(step_values=[0.5, 50.0, 0.9])
    with pytest.raises(EnvelopeViolation) as caught, h.transaction(envelope=plan.envelope) as tx:
        KIND.acquire(tx, plan)
    assert caught.value.reason == "level_exceeds_envelope" and caught.value.limit == 1.1
    assert_global_invariant(h, envelope=plan.envelope)
    assert [r.command for r in h.log if r.mnemonic == "DV" and r.args[0] == str(GATE)] == [f"DV {GATE},0,0.5,1E-06"]
    assert sum(r.mnemonic == "XE" for r in h.log) == 1  # the first sweep ran; nothing after the refusal
    assert not any(e.ev == "write" and e.cmd and "50" in e.cmd for e in h.events())
    assert tx.cleanup is not None and tx.cleanup.verified == "sim_state"


def test_tampered_sweep_of_50_v_is_refused_before_the_setup(tmp_path: Path) -> None:
    h = make_harness(tmp_path, hook_type=HOOK)
    staircase = dict(PLAN.program["staircase"])  # type: ignore[arg-type]
    staircase["sweep"] = {**staircase["sweep"], "stop": 50.0}  # type: ignore[dict-item]
    plan = tampered(staircase=staircase)
    with pytest.raises(EnvelopeViolation), h.transaction(envelope=plan.envelope) as tx:
        KIND.acquire(tx, plan)
    assert_global_invariant(h, envelope=plan.envelope)
    assert not any(r.mnemonic in {"MM", "WV", "WT", "WM", "XE"} for r in h.log)
    assert not any(r.source and "50" in r.command for r in h.log)
