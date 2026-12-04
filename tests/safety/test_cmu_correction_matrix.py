"""MFCMU correction rows of the safety matrix: the real ``cmu_correction`` kind runs ``cmu.phase_compensation`` and
``cmu.correction_open`` on ``capacitor_100p``; a correction lost during the run is reported by the run itself (its
read-back shows it off: ``ok`` False), never as a fresh correction."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from b1500_test_agent.catalog.kinds.cmu_correction import CmuCorrectionKind
from b1500_test_agent.catalog.planner import Planner
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.driver.guard import EnvelopeViolation
from b1500_test_agent.models.plan import PlanRecord, PlanRequest
from b1500_test_agent.models.sim import (
    CleanupFailure,
    CmuCorrectionLost,
    Disconnect,
    ErrxFault,
    IgnoreDz,
    SimFault,
    TimeoutFault,
)
from b1500_test_agent.session import CleanupUnverified
from b1500_test_agent.session.inflight import marker_files
from b1500_test_agent.transport.base import TransportError, TransportTimeout
from tests.support.cmu_matrix import CMU, arm_violation, assert_cmu_within_envelope, buggy_ac
from tests.support.matrix import Case as MatrixCase
from tests.support.matrix import (
    Inject,
    arm_interrupt,
    assert_cleanup_outcome,
    assert_raised,
    interrupt,
    run_case,
)
from tests.support.plans import T0, bundle, engine, pin_map_exact
from tests.support.repo import REPO_ROOT
from tests.support.safety_harness import Harness, HookTransport, assert_cleanup_order, make_harness
from tests.support.scenarios import load_scenario, noiseless

pytestmark = pytest.mark.cmu

KIND = CmuCorrectionKind()
REGISTRY = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)
CAP_MAP = pin_map_exact("capacitor-cmu", {"a": "7H", "b": "7L"})
RECIPES = {"phase": "cmu.phase_compensation", "open": "cmu.correction_open"}
MEASURE = {"phase": "ADJ?", "open": "CORR?"}
POSITIONS = ("configure", "after_measure", "during_cleanup")
FAULTS = ("cmu_correction_lost", "timeout", "disconnect", "errx", "ignore_dz", "cleanup_failure", "keyboard_interrupt",
          "envelope_violation")


def correction_plan(kind: str) -> PlanRecord:
    cfg = bundle(pin_maps=[CAP_MAP])
    req = PlanRequest.model_validate({"recipe_id": RECIPES[kind], "pin_map": "capacitor-cmu"})
    plan = Planner(REGISTRY, clock=lambda: T0).plan(req, cfg, engine(cfg))
    assert plan.tier == "needs_confirmation" and plan.rules.confirm_reasons == ["physical_setup"], plan.summary
    return plan


PLANS = {kind: correction_plan(kind) for kind in RECIPES}


class CorrectionHook(HookTransport):
    """``configure`` fires right before the measurement query (``ADJ? 7,1``/``CORR? 7,...``), ``after_measure``
    right after its answer; ``raise_next`` as in ``HookTransport``."""

    def query(self, cmd: str, *, timeout_s: float | None = None) -> str:
        measuring = cmd.startswith("CORR? ") or cmd == f"ADJ? {CMU},1"
        if measuring:
            self.fire("configure")
        answer = super().query(cmd, timeout_s=timeout_s)
        if measuring:
            self.fire("after_measure")
        return answer


def harness(tmp_path: Path) -> Harness:
    return make_harness(tmp_path, noiseless(load_scenario("capacitor_100p")), hook_type=CorrectionHook)


@dataclass(frozen=True)
class Case(MatrixCase):
    """``ok``: the kind's own verdict when the body completes (``None`` when it raises); injectors take
    ``(h, kind)``."""

    ok: bool | None = True


def sim(make: Callable[[str], SimFault]) -> Inject:
    return lambda h, kind: h.sim.inject(make(kind))


C, A, X = "configure", "after_measure", "cleanup"
INJECTIONS: dict[tuple[str, str], Case] = {
    # lost right after the measurement: the read-back shows it off, the run says so (never a fresh correction);
    # lost after the read-back or at CL: the run is fine, the next run's live check (R-CORR-01) catches it
    ("cmu_correction_lost", "configure"): Case(C, sim(lambda k: CmuCorrectionLost(after_cmd=MEASURE[k])), ok=False),
    ("cmu_correction_lost", "after_measure"): Case(A, sim(lambda k: CmuCorrectionLost(after_cmd="*LRN?")), ok=True),
    ("cmu_correction_lost", "during_cleanup"): Case(X, sim(lambda k: CmuCorrectionLost(after_cmd="CL"))),
    # the measurement never answers; CORRST?/the read-back hangs; DZ hangs (retry after the device clear)
    ("timeout", "configure"): Case(C, sim(lambda k: TimeoutFault(on=f"query:{MEASURE[k]}")), raises=TransportTimeout,
                                   ok=None),
    ("timeout", "after_measure"): Case(A, sim(lambda k: TimeoutFault(on="query:CORRST?")), raises=TransportTimeout,
                                       ok=None),
    ("timeout", "during_cleanup"): Case(X, sim(lambda k: TimeoutFault(on="DZ"))),
    ("disconnect", "configure"): Case(C, sim(lambda k: Disconnect(after_writes=0)), raises=TransportError,
                                      latched=True, ok=None),
    ("disconnect", "after_measure"): Case(A, sim(lambda k: Disconnect(after_writes=0)), raises=TransportError,
                                          latched=True, ok=None),
    ("disconnect", "during_cleanup"): Case(X, sim(lambda k: Disconnect(after_writes=1)), raises=CleanupUnverified,
                                           latched=True),
    # an instrument error is drained by the cleanup and reported; the correction itself completed
    ("errx", "configure"): Case(C, sim(lambda k: ErrxFault(after_cmd=MEASURE[k], code=684))),
    ("errx", "after_measure"): Case(A, sim(lambda k: ErrxFault(after_cmd="CORRST?", code=685))),
    ("errx", "during_cleanup"): Case(X, sim(lambda k: ErrxFault(after_cmd="DZ", code=100))),
    # a stuck MFCMU output: the verification fails and latches
    ("ignore_dz", "configure"): Case(C, sim(lambda k: IgnoreDz(channels=[CMU])), raises=CleanupUnverified,
                                     latched=True),
    ("ignore_dz", "after_measure"): Case(A, sim(lambda k: IgnoreDz(channels=[CMU])), raises=CleanupUnverified,
                                         latched=True),
    ("ignore_dz", "during_cleanup"): Case(X, sim(lambda k: IgnoreDz(channels=[CMU])), raises=CleanupUnverified,
                                          latched=True),
    ("cleanup_failure", "configure"): Case(C, sim(lambda k: CleanupFailure(count=1))),
    ("cleanup_failure", "after_measure"): Case(A, sim(lambda k: CleanupFailure(count=2))),
    ("cleanup_failure", "during_cleanup"): Case(X, sim(lambda k: CleanupFailure()), raises=CleanupUnverified,
                                                latched=True),
    ("keyboard_interrupt", "configure"): Case(C, interrupt, raises=KeyboardInterrupt, ok=None),
    ("keyboard_interrupt", "after_measure"): Case(A, interrupt, raises=KeyboardInterrupt, ok=None),
    ("keyboard_interrupt", "during_cleanup"): Case(X, arm_interrupt, raises=KeyboardInterrupt),
    ("envelope_violation", "configure"): Case(C, buggy_ac, raises=EnvelopeViolation, ok=None),
    ("envelope_violation", "after_measure"): Case(A, buggy_ac, raises=EnvelopeViolation, ok=None),
    ("envelope_violation", "during_cleanup"): Case(X, arm_violation),  # the first cleanup step fails, the retry works
}


def assert_correction_invariant(h: Harness, plan: PlanRecord) -> None:
    """The global invariant for one correction run: no MFCMU source or frequency outside the envelope and no SMU
    source; the MFCMU ends at DC 0 V, AC 0 V rms and off, or the latch is set with ``cleanup_unverified``."""
    log = h.log
    assert_cmu_within_envelope(log, plan.envelope)
    assert not [r for r in log if r.mnemonic in ("DV", "DI", "WV", "WI")], "an SMU source in a correction run"
    events = h.events()
    latched = h.session.fault_latch.get() is not None and any(e.ev == "cleanup_unverified" for e in events)
    if not latched:
        h.sim.instrument.assert_safe()  # every channel off at 0 V; the MFCMU also at AC 0 V rms
        after_cn = [r.mnemonic for r in log if r.outcome == "ok"]
        if "CN" in after_cn:
            assert {"DZ", "CL"} <= set(after_cn[after_cn.index("CN"):]), "DZ/CL missing after CN"
    assert h.session.lock.holder() is None and not h.session.lock.is_held()
    assert not marker_files(h.state_dir)
    assert_cleanup_order(events)
    assert [e.ev for e in events].count("lock_released") == 1


def test_cmu_correction_matrix_is_complete() -> None:
    assert set(INJECTIONS) == {(f, p) for f in FAULTS for p in POSITIONS}


@pytest.mark.parametrize("kind", sorted(RECIPES))
@pytest.mark.parametrize("position", POSITIONS)
@pytest.mark.parametrize("fault", FAULTS)
def test_cmu_correction_fault_matrix(fault: str, position: str, kind: str, tmp_path: Path) -> None:
    case = INJECTIONS[(fault, position)]
    plan = PLANS[kind]
    h = harness(tmp_path)
    raw, raised = run_case(h, case, lambda tx: KIND.acquire(tx, plan), kind, envelope=plan.envelope,
                           intent=f"safety {RECIPES[kind]}")
    assert_correction_invariant(h, plan)
    assert_raised(h, raised, case.raises)
    assert_cleanup_outcome(h, h.tx, case)
    if case.ok is not None and case.moment != X:
        assert raw is not None and raw.ok is case.ok, raw.message if raw else None
    if case.ok is False:
        assert raw is not None and "not in effect" in raw.message
    if fault == "errx" and position != "during_cleanup":
        assert {684, 685} & {e.code for e in h.tx.cleanup.errors}  # type: ignore[union-attr]


@pytest.mark.parametrize("kind", sorted(RECIPES))
def test_cmu_correction_run_zeroes_the_mfcmu_and_leaves_the_correction_in_effect(kind: str, tmp_path: Path) -> None:
    h = harness(tmp_path)
    plan = PLANS[kind]
    with h.transaction(envelope=plan.envelope, intent="safety correction") as tx:
        raw = KIND.acquire(tx, plan)
    assert raw.ok and raw.kind_result["result_code"] == 0
    assert_correction_invariant(h, plan)
    commands = [r.command for r in h.log if r.outcome == "ok"]
    measured = max(i for i, c in enumerate(commands) if c.startswith(("CORR? ", "ADJ? 7,1")))
    assert {"DZ", "CL"} <= set(commands[measured:])
    state = h.sim.instrument.state
    if kind == "phase":
        assert state.cmu_phase_results[CMU] == 0 and not any(state.cmu_corrections.get(CMU, {}).values())
        assert not [c for c in commands if c.startswith(("FC", "ACV", "DCV"))]  # no programmed signal at all
    else:
        assert state.cmu_corrections[CMU][1] is True
        assert f"ACV {CMU},0" in commands and commands.index(f"ACV {CMU},0") > commands.index(f"CORR? {CMU},1")
