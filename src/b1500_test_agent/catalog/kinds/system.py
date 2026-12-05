"""``system``: instrument self-test (``*TST?``) and self-calibration (``*CAL?``), and the same through the WGFMU
instrument library, as recipes.

The single-choice enum parameter ``operation`` (``self_test``, ``self_cal``, ``wgfmu_self_test``, ``wgfmu_self_cal``)
selects the operation, so the agent cannot switch it. No DUT roles and no source commands: the envelope is empty, so
the ``OutputGuard`` refuses every source operation, and the fault latch still gates the run. The FLEX operations leave
the modules in the ``CL`` state (PG p540 (4-222), PG p376 (4-58)); the human confirms each run (``always_confirm``:
the measurement terminals open, PG p377 (4-59); for the WGFMU the RSU outputs too, WG p36 (2-14)). One query with a
``2 x estimate + 10 s`` timeout, then the transaction's verified cleanup; no output switch is turned on, so there is
no ``LOP?`` positive control. ``*RST`` is not sent: it would also drop the MFCMU corrections, set the SPGU to free-run
and reset the switch paths (PG p179-180 (2-91), Tables 2-12 and 2-13).

WGFMU operations run inside ``tx.wgfmu_phase()`` (``WGFMU_doSelfTest``/``WGFMU_doSelfCalibration``, WG p91-92 (4-21,
4-22); the library times the call out after 600 s, WG p129 (4-59)); the source plan says ``library: true``, so R-WG-01
needs a loadable library that lists a WGFMU channel. The result bitmask is the ``*TST?`` one (``2^(N-1)`` slot N, 1024
mainframe); a failed module stays disabled until ``RCV`` (PG p541 (4-223)): the run fails and names the slots. No
``data.csv``: ``kind_result`` keeps the result code and the failed units, and for a library operation the library's
own ``detail`` string (the ``WGFMU_doSelfTest``/``WGFMU_doSelfCalibration`` output, also in the ``wgfmu_call`` audit
event; empty on the simulator).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, Literal

from b1500_test_agent.catalog.kinds._smu_common import apply_plan_settings
from b1500_test_agent.catalog.kinds.base import MeasurementKind
from b1500_test_agent.catalog.schema import CompiledKindPlan, CompileError, RawAcquisition, choice, param_value
from b1500_test_agent.driver import flex
from b1500_test_agent.driver.errors import failed_units
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.plan import ChannelBinding, CompiledEnvelope, Estimate, PlanRecord
from b1500_test_agent.models.recipe import Recipe
from b1500_test_agent.models.sources import SOURCE_PLAN_KEY, SourcePlan
from b1500_test_agent.models.station import StationProfile

if TYPE_CHECKING:
    from b1500_test_agent.session.transaction import Transaction

OPERATION_PARAM: Final = "operation"

OPERATIONS: dict[str, tuple[str, float]] = {
    "self_test": (flex.TST_Q, 120.0),
    "self_cal": (flex.CAL_Q, 60.0),
    "wgfmu_self_test": ("library self_test", 120.0),
    "wgfmu_self_cal": ("library self_calibration", 60.0),
}
"""Operation -> (FLEX query or ``WgfmuApi`` method, estimated duration in s). The durations are conservative
placeholders, TODO(verify)[L1.A3, L8.A2] (FLEX at L1, WGFMU library at L8); the FLEX read timeout is ``2 x estimate
+ 10 s`` (250 s for ``*TST?``, 130 s for ``*CAL?``); the library times its calls out after 600 s by itself."""

LIBRARY_OPERATIONS: Final[dict[str, Literal["self_test", "self_calibration"]]] = {
    "wgfmu_self_test": "self_test", "wgfmu_self_cal": "self_calibration"}
"""The operations that run through the WGFMU instrument library (``WgfmuDriver.maintenance``)."""


class SystemKind(MeasurementKind):
    """Self-test / self-calibration, FLEX or WGFMU library (no DUT, no source commands)."""

    kind_id = "system"

    def compile(self, recipe: Recipe, params: dict[str, Quantity], binding: ChannelBinding,
                station: StationProfile) -> CompiledKindPlan:
        if recipe.roles:
            raise CompileError(f"{self.kind_id} recipes have no DUT roles; {recipe.id} declares {sorted(recipe.roles)}")
        operation = choice(param_value(params, OPERATION_PARAM), sorted(OPERATIONS), OPERATION_PARAM)
        query, duration = OPERATIONS[operation]
        program: dict[str, object] = {"operation": operation}
        preview = [query]
        if operation in LIBRARY_OPERATIONS:
            program[SOURCE_PLAN_KEY] = SourcePlan(library=True).model_dump(mode="json")
            preview = []  # a library call is no FLEX command (the summary and the audit name it)
        return CompiledKindPlan(envelope=CompiledEnvelope(channels={}),
                                estimate=Estimate(points=0, duration_s=duration), flex_preview=preview,
                                program=program)

    def acquire(self, tx: Transaction, plan: PlanRecord) -> RawAcquisition:
        operation = plan.program.get("operation")
        if operation not in OPERATIONS:  # never fall through to a self-calibration
            raise CompileError(f"plan {plan.plan_id} has no {self.kind_id} operation")
        apply_plan_settings(tx, plan)
        timeout = 2.0 * plan.estimate.duration_s + 10.0
        tx.mark(f"{operation} started")
        detail = ""
        if operation in LIBRARY_OPERATIONS:
            with tx.wgfmu_phase() as wg:
                result = wg.maintenance(LIBRARY_OPERATIONS[operation])
                detail = str(getattr(wg.api, "last_detail", ""))  # read only: the call above is the library call
        elif operation == "self_test":
            result = tx.driver.self_test(timeout_s=timeout)
        else:
            result = tx.driver.self_calibrate(timeout_s=timeout)
        failed = failed_units(result)
        tx.mark(f"{operation} result {result}")
        message = "" if result == 0 else f"{operation} failed: {', '.join(failed)} (result {result})"
        facts: dict[str, object] = {"operation": operation, "result": result, "failed_units": ", ".join(failed)}
        if operation in LIBRARY_OPERATIONS:
            facts["via"] = "WGFMU instrument library"
            facts["detail"] = detail
        return RawAcquisition(kind_result=facts, ok=result == 0, message=message)

    def to_table(self, raw: RawAcquisition, plan: PlanRecord) -> None:
        return None
