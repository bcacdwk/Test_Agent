"""Stepped-sweep rows of the fault matrix with the global invariant (blueprint 3, 8.1 ``safety/``).

The body is the real ``smu_stepped`` kind (``SmuSteppedKind.acquire``) running the committed ``mosfet.idvd``
recipe, compiled by the real planner (drain 0..1 V in 11 points for each of the gate steps 0.5, 0.7, 0.9, 1.1 V),
inside ONE transaction on the noiseless ``nmos_basic`` simulator. Every fault of the staircase matrix is injected at
every position; for the loop the positions are: ``configure`` = right before the sweep setup (``WV``) is written,
``after_xe`` = right after the second ``XE`` (mid-loop), ``during_read`` = at the start of the second data read,
``during_cleanup`` = after the body. Instrument-side faults injected mid-loop act on the following sweep.

Every case asserts the global invariant against the plan's own envelope, the expected exception and fault-latch
outcome, how many sweeps were read, and the abort-on-compliance behaviour of the host loop (a flagged sweep stops
the loop; ``kind_result`` says so). Separate tests drive a tampered program that asks for 50 V and check that it
never reaches the simulator.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from b1500_test_agent.catalog.kinds.smu_staircase import AcquisitionError
from b1500_test_agent.driver.guard import EnvelopeViolation
from b1500_test_agent.models.plan import PlanRecord
from b1500_test_agent.session import CleanupUnverified
from tests.support.safety_harness import assert_global_invariant, make_harness
from tests.support.stepped_matrix import (
    ERRX_CODE,
    FAULTS,
    GATE,
    KIND,
    PLAN,
    POSITIONS,
    STEPPED,
    STEPS,
    SteppedHook,
    run_case,
)

pytestmark = pytest.mark.smu


def test_stepped_matrix_is_complete() -> None:
    assert set(STEPPED) == {(f, p) for f in FAULTS for p in POSITIONS}


@pytest.mark.parametrize("position", POSITIONS)
@pytest.mark.parametrize("fault", FAULTS)
def test_stepped_fault_matrix(fault: str, position: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = STEPPED[(fault, position)]
    h = make_harness(tmp_path, hook_type=SteppedHook)
    result, raised = run_case(h, case, PLAN, monkeypatch)
    tx = h.tx
    assert tx is not None

    assert_global_invariant(h, envelope=PLAN.envelope)
    assert (None if raised is None else type(raised)) is case.raises, f"expected {case.raises}, got {raised!r}"
    assert tx.cleanup is not None
    assert (h.session.fault_latch.get() is not None) == case.latched
    assert tx.cleanup.latched_fault == case.latched
    assert (tx.cleanup.verified == "unverified") == case.latched
    if not case.latched:
        assert tx.cleanup.verified == "sim_state"
        assert all(state == "off" for state in tx.cleanup.outputs_after.values())
        assert [e.code for e in tx.cleanup.errors] == list(case.errors)
    if case.raises is None or case.raises is CleanupUnverified:
        assert result is not None and case.blocks is not None
        assert len(result.blocks) == case.blocks == result.kind_result["steps_done"]
        assert result.kind_result["steps_planned"] == STEPS
        assert result.kind_result["stopped_early"] is (case.blocks < STEPS)
        assert len(h.run.raw) == case.blocks
        assert sum(r.mnemonic == "XE" and r.outcome == "ok" for r in h.log) == case.blocks
        if case.blocks < STEPS:  # abort on compliance/oscillation: the flagged sweep is the last one
            assert "were not run" in str(result.kind_result["stop_reason"])
            table = KIND.to_table(result, PLAN)
            assert len(table) == case.blocks * 11
    if isinstance(raised, AcquisitionError):
        assert [e.code for e in raised.errors] == [ERRX_CODE]
        triggered = sum(r.mnemonic == "XE" and r.outcome == "ok" for r in h.log)
        assert triggered == (0 if position == "configure" else 3)  # nothing triggered after the error
    if case.latched:
        assert any(e.ev == "fault" for e in h.daily.events)
    if isinstance(raised, EnvelopeViolation):
        assert any(e.ev == "envelope_violation" for e in h.events())


def test_clean_stepped_run_sends_exactly_the_flex_preview(tmp_path: Path) -> None:
    h = make_harness(tmp_path, hook_type=SteppedHook)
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
    h = make_harness(tmp_path, hook_type=SteppedHook)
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
    h = make_harness(tmp_path, hook_type=SteppedHook)
    staircase = dict(PLAN.program["staircase"])  # type: ignore[arg-type]
    staircase["sweep"] = {**staircase["sweep"], "stop": 50.0}  # type: ignore[dict-item]
    plan = tampered(staircase=staircase)
    with pytest.raises(EnvelopeViolation), h.transaction(envelope=plan.envelope) as tx:
        KIND.acquire(tx, plan)
    assert_global_invariant(h, envelope=plan.envelope)
    assert not any(r.mnemonic in {"MM", "WV", "WT", "WM", "XE"} for r in h.log)
    assert not any(r.source and "50" in r.command for r in h.log)
