"""The stepped fault matrix (``tests/safety/test_stepped_matrix.py``; the v2 sweeps reuse it): the committed
``mosfet.idvd`` plan (``PLAN``), the injection hook (``SteppedHook``), the expected outcome of every fault at every
position (``STEPPED``) and one cell's run with its assertions (``run_case``)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from b1500_test_agent.catalog.kinds.smu_staircase import AcquisitionError
from b1500_test_agent.catalog.kinds.smu_stepped import SmuSteppedKind
from b1500_test_agent.catalog.planner import Planner
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.catalog.schema import RawAcquisition
from b1500_test_agent.driver import flex
from b1500_test_agent.driver.errors import FlexParseError
from b1500_test_agent.driver.guard import EnvelopeViolation, OutputGuard
from b1500_test_agent.driver.ops import core as driver_module
from b1500_test_agent.models.plan import PlanRecord, PlanRequest
from b1500_test_agent.models.sim import (
    CleanupFailure,
    ComplianceAt,
    Disconnect,
    ErrxFault,
    GarbageData,
    IgnoreDz,
    InterlockOpen,
    Oscillation,
    SimFault,
    TimeoutFault,
)
from b1500_test_agent.session import CleanupUnverified
from b1500_test_agent.transport.base import TransportError, TransportTimeout
from b1500_test_agent.transport.sim import SimTransport
from tests.support.plans import T0, bundle, dut, engine, pin_map
from tests.support.safety_harness import Harness, HookTransport

REPO_ROOT = Path(__file__).resolve().parents[2]

KIND = SmuSteppedKind()

POSITIONS = ("configure", "after_xe", "during_read", "during_cleanup")

FAULTS = ("compliance_at", "errx", "timeout", "garbage_data", "interlock_open", "disconnect", "oscillation",
          "ignore_dz", "cleanup_failure", "keyboard_interrupt", "parser_exception", "envelope_violation")

ERRX_CODE = 305

GATE, DRAIN = 5, 3  # SMU5 (MPSMU) and SMU3 (HRSMU) of the lab-shaped example station

NTH = 2
"""The ``after_xe``/``during_read`` moments fire at the second XE / data read (mid-loop)."""


def stepped_plan() -> PlanRecord:
    registry = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)
    cfg = bundle(pin_maps=[pin_map()], duts=[dut()])
    req = PlanRequest.model_validate({
        "recipe_id": "mosfet.idvd", "pin_map": "mosfet-4t", "dut_profile": "nmos-generic",
        "params": {"vd_stop": 1.0, "vd_points": 11, "vg_start": 0.5, "vg_stop": 1.1, "vg_points": 4}})
    plan = Planner(registry, clock=lambda: T0).plan(req, cfg, engine(cfg))
    assert plan.tier == "ok" and plan.program["step_values"] == [0.5, 0.7, 0.9, 1.1]
    return plan


PLAN = stepped_plan()

STEPS = len(PLAN.program["step_values"])  # type: ignore[arg-type]


class SteppedHook(HookTransport):
    """``configure`` fires right before the ``WV`` write, ``after_xe`` after the NTH ``XE``, ``during_read`` at the
    NTH data read; ``raise_next`` as in ``HookTransport``."""

    def __init__(self, inner: SimTransport) -> None:
        super().__init__(inner)
        self.xe = 0
        self.reads = 0

    def write(self, cmd: str) -> None:
        self._armed()
        if cmd.startswith("WV "):
            self.fire("configure")
        self.inner.write(cmd)
        if cmd == flex.XE:
            self.xe += 1
            if self.xe == NTH:
                self.fire("after_xe")

    def read(self, *, timeout_s: float | None = None) -> str:
        self._armed()
        self.reads += 1
        if self.reads == NTH:
            self.fire("during_read")
        return self.inner.read(timeout_s=timeout_s)


@dataclass(frozen=True)
class Case:
    """``moment``: hook moment, ``cleanup`` (end of the body) or ``setup`` (before the transaction); ``raises``:
    exact exception type leaving the ``with`` block; ``latched``: fault latch set; ``blocks``: sweeps read when the
    body completes (``None`` when it raises); ``errors``: error codes drained by the cleanup."""

    moment: str
    inject: Callable[[Harness, pytest.MonkeyPatch], None]
    raises: type[BaseException] | None = None
    latched: bool = False
    blocks: int | None = STEPS
    errors: tuple[int, ...] = ()


def sim(fault: SimFault) -> Callable[[Harness, pytest.MonkeyPatch], None]:
    return lambda h, _mp: h.sim.inject(fault)


def raise_now(make: Callable[[], BaseException]) -> Callable[[Harness, pytest.MonkeyPatch], None]:
    def action(_h: Harness, _mp: pytest.MonkeyPatch) -> None:
        raise make()

    return action


def arm(make: Callable[[], BaseException]) -> Callable[[Harness, pytest.MonkeyPatch], None]:
    """Raise once on the next transport call (the first cleanup step)."""

    def action(h: Harness, _mp: pytest.MonkeyPatch) -> None:
        h.hook.raise_next = make()

    return action


def buggy_50v(h: Harness, _mp: pytest.MonkeyPatch) -> None:
    """A deliberately buggy kind asks for 50 V on the gate (envelope 1.1 V): the guard refuses before writing."""
    assert h.tx is not None
    h.tx.driver.force_v(GATE, 50.0, icomp=1e-6)


def violation() -> BaseException:
    try:
        OutputGuard(PLAN.envelope).check(GATE, "V", 50.0, 1e-6)
    except EnvelopeViolation as exc:
        return exc
    raise AssertionError("the guard accepted 50 V")


def parse_error() -> BaseException:
    return FlexParseError("injected parser failure", raw="NAI+?")


def bad_parse_data_nth(_h: Harness, mp: pytest.MonkeyPatch) -> None:
    """The NTH measurement block fails to parse."""
    original = driver_module.parse_data
    calls = {"n": 0}

    def flaky(raw: str, fmt: int) -> object:
        calls["n"] += 1
        if calls["n"] == NTH:
            raise FlexParseError("injected parser failure on measurement data", raw=raw)
        return original(raw, fmt)

    mp.setattr(driver_module, "parse_data", flaky)


def bad_parse_errx_once(_h: Harness, mp: pytest.MonkeyPatch) -> None:
    original = driver_module.parse_errx
    calls = {"n": 0}

    def flaky(text: str) -> object:
        calls["n"] += 1
        if calls["n"] == 1:
            raise FlexParseError("injected ERRX? parser failure", raw=text)
        return original(text)

    mp.setattr(driver_module, "parse_errx", flaky)


C, A, R, X = "configure", "after_xe", "during_read", "cleanup"

STEPPED: dict[tuple[str, str], Case] = {
    # compliance in the first sweep (loop stops after it), in the third sweep (injected mid-loop), none (cleanup)
    ("compliance_at", "configure"): Case(C, sim(ComplianceAt(step=0, ch=DRAIN)), blocks=1),
    ("compliance_at", "after_xe"): Case(A, sim(ComplianceAt(step=5, ch=DRAIN)), blocks=3),
    ("compliance_at", "during_read"): Case(R, sim(ComplianceAt(step=10, ch=GATE)), blocks=3),
    ("compliance_at", "during_cleanup"): Case(X, sim(ComplianceAt(step=0, ch=DRAIN))),
    # an error after WV (setup drain aborts before any XE), after the third XE (drained before the fourth step),
    # after DZ / CL in the cleanup (drained into the cleanup report)
    ("errx", "configure"): Case(C, sim(ErrxFault(after_cmd="WV", code=ERRX_CODE)), raises=AcquisitionError,
                                blocks=None),
    ("errx", "after_xe"): Case(A, sim(ErrxFault(after_cmd="XE", code=ERRX_CODE)), raises=AcquisitionError,
                               blocks=None),
    ("errx", "during_read"): Case(R, sim(ErrxFault(after_cmd="DZ", code=ERRX_CODE)), errors=(ERRX_CODE,)),
    ("errx", "during_cleanup"): Case(X, sim(ErrxFault(after_cmd="CL", code=ERRX_CODE)), errors=(ERRX_CODE,)),
    # WV hangs; the third XE never completes; the second data read times out; DZ hangs in the cleanup
    ("timeout", "configure"): Case(C, sim(TimeoutFault(on="WV")), raises=TransportTimeout, blocks=None),
    ("timeout", "after_xe"): Case(A, sim(TimeoutFault(on="XE")), raises=TransportTimeout, blocks=None),
    ("timeout", "during_read"): Case(R, sim(TimeoutFault(on="read")), raises=TransportTimeout, blocks=None),
    ("timeout", "during_cleanup"): Case(X, sim(TimeoutFault(on="DZ"))),
    # unparsable element in the first sweep, in the third sweep (two mid-loop injections), none (cleanup)
    ("garbage_data", "configure"): Case(C, sim(GarbageData(at_step=0)), raises=FlexParseError, blocks=None),
    ("garbage_data", "after_xe"): Case(A, sim(GarbageData(at_step=5)), raises=FlexParseError, blocks=None),
    ("garbage_data", "during_read"): Case(R, sim(GarbageData(at_step=10)), raises=FlexParseError, blocks=None),
    ("garbage_data", "during_cleanup"): Case(X, sim(GarbageData(at_step=0))),
    # the interlock opens (no effect below 42 V; STB bit 3 stays clear: an event, PG p76 (1-56))
    ("interlock_open", "configure"): Case(C, sim(InterlockOpen())),
    ("interlock_open", "after_xe"): Case(A, sim(InterlockOpen(at_step=5))),
    ("interlock_open", "during_read"): Case(R, sim(InterlockOpen())),
    ("interlock_open", "during_cleanup"): Case(X, sim(InterlockOpen())),
    # the link drops: before WV, right after the second XE, before the second read, after the first cleanup write
    ("disconnect", "configure"): Case(C, sim(Disconnect(after_writes=1)), raises=TransportError, latched=True,
                                      blocks=None),
    ("disconnect", "after_xe"): Case(A, sim(Disconnect(after_writes=0)), raises=TransportError, latched=True,
                                     blocks=None),
    ("disconnect", "during_read"): Case(R, sim(Disconnect(after_writes=0)), raises=TransportError, latched=True,
                                        blocks=None),
    ("disconnect", "during_cleanup"): Case(X, sim(Disconnect(after_writes=1)), raises=CleanupUnverified,
                                           latched=True),
    # oscillation in the first sweep (loop stops), in the third sweep, every step after the body
    ("oscillation", "configure"): Case(C, sim(Oscillation(steps=[0])), blocks=1),
    ("oscillation", "after_xe"): Case(A, sim(Oscillation(steps=[5])), blocks=3),
    ("oscillation", "during_read"): Case(R, sim(Oscillation(steps=[10])), blocks=3),
    ("oscillation", "during_cleanup"): Case(X, sim(Oscillation())),
    # stuck outputs: verification must fail and latch
    ("ignore_dz", "configure"): Case(C, sim(IgnoreDz()), raises=CleanupUnverified, latched=True),
    ("ignore_dz", "after_xe"): Case(A, sim(IgnoreDz()), raises=CleanupUnverified, latched=True),
    ("ignore_dz", "during_read"): Case(R, sim(IgnoreDz()), raises=CleanupUnverified, latched=True),
    ("ignore_dz", "during_cleanup"): Case(X, sim(IgnoreDz()), raises=CleanupUnverified, latched=True),
    # DZ/CL writes time out: once (retry succeeds), twice (retry succeeds), always (latch)
    ("cleanup_failure", "configure"): Case(C, sim(CleanupFailure(count=1))),
    ("cleanup_failure", "after_xe"): Case(A, sim(CleanupFailure(count=2))),
    ("cleanup_failure", "during_read"): Case(R, sim(CleanupFailure()), raises=CleanupUnverified, latched=True),
    ("cleanup_failure", "during_cleanup"): Case(X, sim(CleanupFailure()), raises=CleanupUnverified, latched=True),
    # host side: Ctrl-C before the setup, between the second XE and its read, in the second read, inside cleanup
    ("keyboard_interrupt", "configure"): Case(C, raise_now(KeyboardInterrupt), raises=KeyboardInterrupt,
                                              blocks=None),
    ("keyboard_interrupt", "after_xe"): Case(A, raise_now(KeyboardInterrupt), raises=KeyboardInterrupt,
                                             blocks=None),
    ("keyboard_interrupt", "during_read"): Case(R, raise_now(KeyboardInterrupt), raises=KeyboardInterrupt,
                                                blocks=None),
    ("keyboard_interrupt", "during_cleanup"): Case(X, arm(KeyboardInterrupt), raises=KeyboardInterrupt),
    ("parser_exception", "configure"): Case(C, raise_now(parse_error), raises=FlexParseError, blocks=None),
    ("parser_exception", "after_xe"): Case(A, raise_now(parse_error), raises=FlexParseError, blocks=None),
    ("parser_exception", "during_read"): Case("setup", bad_parse_data_nth, raises=FlexParseError, blocks=None),
    ("parser_exception", "during_cleanup"): Case(X, bad_parse_errx_once),
    # a buggy kind requests 50 V: refused by the guard before any byte is written
    ("envelope_violation", "configure"): Case(C, buggy_50v, raises=EnvelopeViolation, blocks=None),
    ("envelope_violation", "after_xe"): Case(A, buggy_50v, raises=EnvelopeViolation, blocks=None),
    ("envelope_violation", "during_read"): Case(R, buggy_50v, raises=EnvelopeViolation, blocks=None),
    ("envelope_violation", "during_cleanup"): Case(X, arm(violation)),
}


def run_case(h: Harness, case: Case, plan: PlanRecord, monkeypatch: pytest.MonkeyPatch
             ) -> tuple[RawAcquisition | None, BaseException | None]:
    if case.moment == "setup":
        case.inject(h, monkeypatch)
    elif case.moment != X:
        h.at(case.moment, lambda: case.inject(h, monkeypatch))
    result: RawAcquisition | None = None
    raised: BaseException | None = None
    try:
        with h.transaction(envelope=plan.envelope, intent="stepped safety run") as tx:
            h.tx = tx
            result = KIND.acquire(tx, plan)
            if case.moment == X:
                case.inject(h, monkeypatch)
    except BaseException as exc:  # noqa: BLE001 - KeyboardInterrupt is one of the cases
        raised = exc
    return result, raised
