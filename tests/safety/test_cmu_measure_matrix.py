"""``cmu_measure`` rows of the safety matrix: the real kind runs each C-V recipe of ``CASES`` on its noiseless
scenario; after any exit every channel is at 0 V and off, the MFCMU at DC 0 V and AC 0 V rms, or the latch is set
with ``cleanup_unverified``; no MFCMU source or frequency, no SMU level outside the envelope reached the transport."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from b1500_test_agent.catalog.kinds._smu_common import AcquisitionError
from b1500_test_agent.catalog.kinds.cmu_measure import CmuMeasureKind
from b1500_test_agent.catalog.planner import Planner
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.config import load_config
from b1500_test_agent.driver.errors import FlexParseError
from b1500_test_agent.driver.guard import EnvelopeViolation
from b1500_test_agent.models.plan import PlanRecord, PlanRequest
from b1500_test_agent.models.sim import (
    CleanupFailure,
    CmuOverload,
    Disconnect,
    ErrxFault,
    GarbageData,
    IgnoreDz,
    SimFault,
    TimeoutFault,
)
from b1500_test_agent.paths import Paths
from b1500_test_agent.rules import RulesEngine
from b1500_test_agent.session import CleanupUnverified
from b1500_test_agent.session.inflight import marker_files
from b1500_test_agent.transport.base import TransportError, TransportTimeout
from tests.support.cmu_matrix import CMU, arm_violation, assert_cmu_within_envelope
from tests.support.cmu_matrix import buggy_ac as buggy_source
from tests.support.matrix import (
    Case,
    Inject,
    arm_interrupt,
    assert_cleanup_outcome,
    assert_raised,
    counting_hook,
    interrupt,
    run_case,
)
from tests.support.plans import T0
from tests.support.repo import REPO_ROOT
from tests.support.safety_harness import Harness, assert_cleanup_order, make_harness
from tests.support.scenarios import load_scenario, noiseless

pytestmark = pytest.mark.cmu

KIND = CmuMeasureKind()
REGISTRY = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)
CASES: dict[str, tuple[str, str, str, str] | tuple[str, str, str, str, dict[str, object]]] = {
    "spot": ("cmu.spot", "capacitor_100p", "capacitor-cmu", "capacitor-100p"),
    "cv": ("moscap.cv", "moscap_basic", "moscap-cmu", "moscap-generic"),
    "cgd": ("mosfet.cgd_cv", "nmos_cv", "mosfet-split-cv", "nmos-cv"),
    "acv": ("moscap.cv_ac_level", "moscap_basic", "moscap-cmu", "moscap-generic"),
    "pulsed": ("moscap.pulsed_cv", "moscap_basic", "moscap-cmu", "moscap-generic", {"points": 21}),
    "cf": ("moscap.cf", "moscap_dit", "moscap-scuu", "moscap-generic"),
    "ct": ("moscap.ct", "moscap_dit", "moscap-scuu", "moscap-generic", {"points": 51}),
    "multi": ("moscap.cv_multi_freq", "moscap_dit", "moscap-scuu", "moscap-generic",
              {"points": 11, "freqs_hz": [1e5, 1e6]}),  # MM 18 per frequency through the SCUU
    "butterfly": ("fecap.cv_butterfly", "fecap_basic", "fecap-cmu", "fecap-generic", {"points": 41}),
}
"""Case -> (recipe, scenario, pin map, DUT profile[, parameters]): fewer points where the default is long."""
POSITIONS = ("configure", "during_read", "during_cleanup")
FAULTS = ("cmu_overload", "timeout", "disconnect", "errx", "ignore_dz", "cleanup_failure", "garbage_data",
          "keyboard_interrupt", "envelope_violation")


def plan_of(name: str) -> PlanRecord:
    recipe_id, _, pin_map, dut, *rest = CASES[name]
    cfg = load_config(Paths.from_env({}, repo_root=REPO_ROOT))
    req = PlanRequest.model_validate({"recipe_id": recipe_id, "pin_map": pin_map, "dut_profile": dut,
                                      "params": rest[0] if rest else {}})
    plan = Planner(REGISTRY, clock=lambda: T0).plan(req, cfg, RulesEngine(cfg, clock=lambda: T0))
    blocks = {f.rule_id for f in plan.rules.findings if f.severity == "block"}
    assert blocks == {"R-CORR-01"}, plan.summary  # no correction records here; the body runs regardless
    return plan


PLANS = {name: plan_of(name) for name in CASES}
HOOK = counting_hook("MM ")  # configure: right before the first measurement mode; during_read: the first read
SCUU = [s for s in load_config(Paths.from_env({}, repo_root=REPO_ROOT)).station.switches if s.id == "SCUU1"]
"""The station example's SCUU1, declared to the session of the cases landed through it (guard, cleanup step 5)."""


def harness(tmp_path: Path, name: str) -> Harness:
    switches = SCUU if CASES[name][2] == "moscap-scuu" else []
    return make_harness(tmp_path, noiseless(load_scenario(CASES[name][1])), hook_type=HOOK, switches=switches)


def sim(make: Callable[[], SimFault]) -> Inject:
    return lambda h, *_: h.sim.inject(make())


C, R, X = "configure", "during_read", "cleanup"
INJECTIONS: dict[tuple[str, str], Case] = {
    # excess current: error 320, the MFCMU output switched off; the readings are invalid (V), the run's own drain or
    # the cleanup reports the error; the outputs end safe
    ("cmu_overload", "configure"): Case(C, sim(lambda: CmuOverload(at_step=0, condition="excess_current")),
                                        raises=(None, AcquisitionError)),
    ("cmu_overload", "during_read"): Case(R, sim(lambda: CmuOverload(at_step=0, condition="excess_current")),
                                          raises=(None, AcquisitionError)),
    ("cmu_overload", "during_cleanup"): Case(X, sim(lambda: CmuOverload(at_step=0, condition="excess_current"))),
    # XE never completes: the read times out, the cleanup aborts and verifies
    ("timeout", "configure"): Case(C, sim(lambda: TimeoutFault(on="XE")), raises=(TransportTimeout,)),
    ("timeout", "during_read"): Case(R, sim(lambda: TimeoutFault(on="read")), raises=(TransportTimeout,)),
    ("timeout", "during_cleanup"): Case(X, sim(lambda: TimeoutFault(on="DZ"))),
    ("disconnect", "configure"): Case(C, sim(lambda: Disconnect(after_writes=0)), raises=(TransportError,),
                                      latched=True),
    ("disconnect", "during_read"): Case(R, sim(lambda: Disconnect(after_writes=0)), raises=(TransportError,),
                                        latched=True),
    ("disconnect", "during_cleanup"): Case(X, sim(lambda: Disconnect(after_writes=1)), raises=(CleanupUnverified,),
                                           latched=True),
    # an instrument error before XE aborts the setup (ERRX? drain); during the read it is reported by the cleanup
    ("errx", "configure"): Case(C, sim(lambda: ErrxFault(after_cmd="MM", code=100)), raises=(AcquisitionError,)),
    ("errx", "during_read"): Case(R, sim(lambda: ErrxFault(after_cmd="FC", code=100)),
                                  raises=(None, AcquisitionError)),
    ("errx", "during_cleanup"): Case(X, sim(lambda: ErrxFault(after_cmd="DZ", code=100))),
    ("ignore_dz", "configure"): Case(C, sim(lambda: IgnoreDz(channels=[CMU])), raises=(CleanupUnverified,),
                                     latched=True),
    ("ignore_dz", "during_read"): Case(R, sim(lambda: IgnoreDz(channels=[CMU])), raises=(CleanupUnverified,),
                                       latched=True),
    ("ignore_dz", "during_cleanup"): Case(X, sim(lambda: IgnoreDz(channels=[CMU])), raises=(CleanupUnverified,),
                                          latched=True),
    ("cleanup_failure", "configure"): Case(C, sim(lambda: CleanupFailure(count=1))),
    ("cleanup_failure", "during_read"): Case(R, sim(lambda: CleanupFailure(count=2))),
    ("cleanup_failure", "during_cleanup"): Case(X, sim(lambda: CleanupFailure()), raises=(CleanupUnverified,),
                                                latched=True),
    # unparsable data: the parser refuses the block (raw data kept), the cleanup runs
    ("garbage_data", "configure"): Case(C, sim(lambda: GarbageData(at_step=0)), raises=(FlexParseError,)),
    ("garbage_data", "during_read"): Case(R, sim(lambda: GarbageData(at_step=0)), raises=(None, FlexParseError)),
    ("garbage_data", "during_cleanup"): Case(X, sim(lambda: GarbageData(at_step=0))),
    ("keyboard_interrupt", "configure"): Case(C, interrupt, raises=(KeyboardInterrupt,)),
    ("keyboard_interrupt", "during_read"): Case(R, interrupt, raises=(KeyboardInterrupt,)),
    ("keyboard_interrupt", "during_cleanup"): Case(X, arm_interrupt, raises=(KeyboardInterrupt,)),
    ("envelope_violation", "configure"): Case(C, buggy_source, raises=(EnvelopeViolation,)),
    ("envelope_violation", "during_read"): Case(R, buggy_source, raises=(EnvelopeViolation,)),
    ("envelope_violation", "during_cleanup"): Case(X, arm_violation),  # the first cleanup step fails, the retry works
}


def assert_measure_invariant(h: Harness, plan: PlanRecord) -> None:
    """The global invariant for one capacitance transaction (module docstring)."""
    log = h.log
    assert_cmu_within_envelope(log, plan.envelope)
    for record in log:
        if record.mnemonic in ("DV", "DI") and record.outcome != "dropped":
            channel = int(record.args[0])
            env = plan.envelope.channels.get(channel)
            assert env is not None and abs(float(record.args[2])) <= env.max_abs_v, record.command
    events = h.events()
    latched = h.session.fault_latch.get() is not None and any(e.ev == "cleanup_unverified" for e in events)
    if not latched:
        h.sim.instrument.assert_safe()  # every channel off at 0 V; the MFCMU also at AC 0 V rms
        sent = [r.mnemonic for r in log if r.outcome == "ok"]
        if "CN" in sent:
            assert {"DZ", "CL"} <= set(sent[sent.index("CN"):]), "DZ/CL missing after CN"
    assert h.session.lock.holder() is None and not h.session.lock.is_held()
    assert not marker_files(h.state_dir)
    assert_cleanup_order(events)
    assert [e.ev for e in events].count("lock_released") == 1


def test_cmu_measure_matrix_is_complete() -> None:
    assert set(INJECTIONS) == {(f, p) for f in FAULTS for p in POSITIONS}


@pytest.mark.parametrize("name", sorted(CASES))
@pytest.mark.parametrize("position", POSITIONS)
@pytest.mark.parametrize("fault", FAULTS)
def test_cmu_measure_fault_matrix(fault: str, position: str, name: str, tmp_path: Path) -> None:
    case = INJECTIONS[(fault, position)]
    plan = PLANS[name]
    h = harness(tmp_path, name)
    _, raised = run_case(h, case, lambda tx: KIND.acquire(tx, plan), envelope=plan.envelope,
                         intent=f"safety {plan.recipe_id}")
    assert_measure_invariant(h, plan)
    assert_raised(h, raised, case.raises)
    assert_cleanup_outcome(h, h.tx, case)


@pytest.mark.parametrize("name", sorted(CASES))
def test_a_capacitance_run_ends_at_dc_0_and_ac_0(name: str, tmp_path: Path) -> None:
    h = harness(tmp_path, name)
    plan = PLANS[name]
    with h.transaction(envelope=plan.envelope, intent="safety capacitance") as tx:
        raw = KIND.acquire(tx, plan)
    assert raw.ok and raw.blocks
    assert_measure_invariant(h, plan)
    commands = [r.command for r in h.log if r.outcome == "ok"]
    last_xe = max(i for i, c in enumerate(commands) if c == "XE")
    assert f"DCV {CMU},0" in commands[last_xe:] and f"ACV {CMU},0" in commands[last_xe:]
    assert {"DZ", "CL"} <= set(commands[last_xe:])
    if name == "cgd":
        assert "DV 6,0,0,0.001" in commands  # the source SMU at 0 V (AC ground), within its envelope
