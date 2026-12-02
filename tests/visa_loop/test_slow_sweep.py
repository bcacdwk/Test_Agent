"""A sweep slower than its estimate on backend visa through the real ``VisaTransport`` (review-v3 T27, R7-3).

The duration estimate counts integration time only, so the read timeout (``2 x estimate + 10 s``) left out the range
changes of auto-ranged channels ("cannot be specified", EX p363 (4-69)) and the high-speed ADC's instrument-set
averaging in auto mode (PG p358 (4-40)). The review's ``slow.py``: ``mosfet.idvg`` with ``integration: short`` and
1,001 points, estimated 1.3 s (timeout 12.6 s), on an instrument 70 times slower than the estimate (the simulator's
``slow`` fault: about 22 ms per step, the time of two auto-ranged readings on low ranges) swept the gate, then failed
with ``transport_error`` and no data. The read timeout now adds ``RANGING_ALLOWANCE_S`` per reading whose time the
estimate cannot know (``smu_staircase.read_timeout_s``; ``TODO(verify)[L2.A3, L4.A4]`` there), so that run completes
(on the parent commit it fails). A sweep slower still fails as before, and its cleanup's ``AB`` keeps the steps
measured before the abort in ``raw/`` (whole steps, read before any query; PG p352 (4-34)): staircase and QSCV.
"""

from __future__ import annotations

from typing import Any

import pandas as pd
import pytest

from b1500_test_agent.analysis.dataset import DATA_FILE, MANIFEST_FILE
from b1500_test_agent.catalog.kinds.smu_qscv import QscvProgram
from b1500_test_agent.catalog.kinds.smu_search import SearchProgram
from b1500_test_agent.catalog.kinds.smu_staircase import (
    RANGING_ALLOWANCE_S,
    READ_TIMEOUT_MARGIN_S,
    StaircaseProgram,
    read_timeout_s,
    unknown_time_channels,
)
from b1500_test_agent.catalog.planner import PlanStore
from b1500_test_agent.models.measurement import Integration
from b1500_test_agent.models.run import RunManifest
from b1500_test_agent.models.sim import Slow
from tests.visa_loop.helpers import VisaWorld
from tests.visa_loop.test_cv_visa import scuu_station
from tests.visa_loop.test_sampling_visa import run_to_end

pytestmark = pytest.mark.smu

SLOW_IDVG: dict[str, Any] = {"recipe_id": "mosfet.idvg", "request": {
    "params": {"integration": "short", "vg_points": 1001}, "pin_map": "mosfet-4t", "dut_profile": "nmos-generic"}}
"""The review's request: 1,001 points at the shortest integration (high-speed ADC, auto mode, N = 1)."""

QSCV: dict[str, Any] = {"recipe_id": "moscap.qscv", "request": {
    "params": {}, "pin_map": "moscap-scuu", "dut_profile": "moscap-generic"}}


@pytest.mark.parametrize(("integration", "fixed", "unknown"), [
    (Integration(adc="high_speed", mode="plc", n=1), [], 2),        # both auto-range
    (Integration(adc="high_speed", mode="plc", n=1), [301], 1),     # a fixed range (RI -c) is known; 3 = 301
    (Integration(adc="high_speed", mode="auto", n=1), [3, 4], 2),   # HS ADC auto: its averaging is the instrument's
    (Integration(adc="high_resolution", mode="auto", n=1), [3, 4], 0),
])
def test_which_readings_get_the_allowance(integration: Integration, fixed: list[int], unknown: int) -> None:
    assert unknown_time_channels(integration, [3, 4], fixed) == unknown
    assert read_timeout_s(1.5, 10 * unknown) == pytest.approx(13.0 + 10 * unknown * RANGING_ALLOWANCE_S)
    assert RANGING_ALLOWANCE_S == pytest.approx(0.02)  # one line cycle at 50 Hz (a host margin, see its docstring)


def stored_plan(world: VisaWorld, plan_id: str) -> Any:
    return PlanStore(world.state_dir).load(plan_id)


def test_the_slow_1001_point_sweep_of_the_review_completes(world: VisaWorld) -> None:
    bus = world.bus("nmos_basic", faults=[Slow(factor=70.0)])
    service = world.service(bus)
    validation, result = run_to_end(service, SLOW_IDVG)
    assert result.ok and result.outcome == "completed", result.message
    plan = stored_plan(world, str(validation.plan_id))
    program = StaircaseProgram.model_validate(plan.program)
    assert plan.estimate.duration_s < 2.0 and program.unknown_readings == 1001 * 2  # drain and gate auto-range
    assert read_timeout_s(plan.estimate.duration_s, program.unknown_readings) == pytest.approx(
        2.0 * plan.estimate.duration_s + READ_TIMEOUT_MARGIN_S + 2002 * RANGING_ALLOWANCE_S)
    folder = world.run_dir(str(result.run_id))
    assert len(pd.read_csv(folder / DATA_FILE)) == 1001
    manifest = RunManifest.model_validate_json((folder / MANIFEST_FILE).read_text(encoding="utf-8"))
    assert manifest.cleanup is not None and manifest.cleanup.verified == "lop"


def partial_elements(world: VisaWorld, run_id: str) -> list[str]:
    raw = sorted((world.run_dir(run_id) / "raw").glob("block-*.txt"))
    assert len(raw) == 1, raw  # the timed-out read got nothing; the cleanup's read after AB is the one block
    return raw[0].read_text(encoding="utf-8").strip().split(",")


def assert_failed_with_a_verified_first_attempt(world: VisaWorld, run_id: str) -> None:
    manifest = RunManifest.model_validate_json((world.run_dir(run_id) / MANIFEST_FILE).read_text(encoding="utf-8"))
    cleanup = manifest.cleanup
    assert cleanup is not None and cleanup.verified == "lop" and {s.attempt for s in cleanup.steps} == {1}
    assert not (world.run_dir(run_id) / DATA_FILE).exists()


def test_a_sweep_slower_than_its_allowance_fails_with_the_partial_block_in_raw(world: VisaWorld) -> None:
    bus = world.bus("nmos_basic", faults=[Slow(factor=5000.0)])
    service = world.service(bus)
    _, result = run_to_end(service, SLOW_IDVG)
    assert not result.ok and result.error_code == "transport_error", result.message
    elements = partial_elements(world, str(result.run_id))
    assert 0 < len(elements) < 1001 * 3 and len(elements) % 3 == 0  # whole steps: gate I, drain I, gate V (MM order)
    assert all(e[1:3] == "DI" for e in elements[0::3]) and all(e[0] in "WE" for e in elements[2::3])
    assert_failed_with_a_verified_first_attempt(world, str(result.run_id))


def test_a_qscv_sweep_that_times_out_keeps_its_measured_steps_in_raw(world: VisaWorld) -> None:
    world.write_local("station.yaml", scuu_station())
    bus = world.bus("moscap_dit", faults=[Slow(factor=10.0)])
    service = world.service(bus)
    validation, result = run_to_end(service, QSCV)
    program = QscvProgram.model_validate(stored_plan(world, str(validation.plan_id)).program)
    estimate = stored_plan(world, str(validation.plan_id)).estimate.duration_s
    assert program.read_timeout_s == read_timeout_s(estimate)  # QSR ranges are fixed: no ranging allowance
    assert not result.ok and result.error_code == "transport_error", result.message
    elements = partial_elements(world, str(result.run_id))
    width = program.qscv.elements_per_step
    assert 0 < len(elements) < program.qscv.points * width and len(elements) % width == 0
    assert_failed_with_a_verified_first_attempt(world, str(result.run_id))


@pytest.mark.parametrize(("recipe_id", "scenario", "request_", "readings"), [
    ("mosfet.vth_search", "nmos_basic", {"params": {}, "pin_map": "mosfet-4t", "dut_profile": "nmos-generic"},
     "points"),
    ("dielectric.bdv", "dielectric_thick", {"params": {"v_stop": 30.0}, "pin_map": "mosfet-4t",
                                            "dut_profile": "dielectric-thick"}, 1),
])
def test_a_search_read_timeout_has_an_allowance_per_monitor_reading(recipe_id: str, scenario: str,
                                                                    request_: dict[str, Any], readings: Any,
                                                                    world: VisaWorld) -> None:
    world.record_rsu_inputs(scenario)
    service = world.service(world.bus(scenario))
    validation = service.validate_plan(recipe_id=recipe_id, **request_)
    assert validation.plan_id is not None, validation.message
    plan = stored_plan(world, validation.plan_id)
    program = SearchProgram.model_validate(plan.program)
    expected = program.search.points if readings == "points" else readings  # type: ignore[union-attr]
    assert program.unknown_readings == expected and expected >= 1
    assert program.read_timeout_s == read_timeout_s(plan.estimate.duration_s, expected)
    assert program.read_timeout_s > 2.0 * plan.estimate.duration_s + READ_TIMEOUT_MARGIN_S
