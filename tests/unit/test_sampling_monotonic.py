"""SMU sampling: the host-time fallback on the monotonic clock, and sampling faster than 2 ms (review-v3 T74 R8-6,
T71 R7-4).

- Without usable time stamps (ATV-22 fallback, ``time_source: host``) ``t_s`` between blocks comes from the host's
  trigger times. They were wall-clock times, so a clock step during an hours-long chain (time sync, daylight saving,
  a human setting the clock) shifted every later ``t_s``; each ``RawBlock`` now carries ``xe_monotonic`` and the
  offsets are monotonic differences. On the parent commit ``RawBlock`` has no such field.
- Below 2 ms the instrument measures every channel with the high-speed ADC on the smallest range that covers its
  compliance, fixed (PG p474 (4-156) ``MT`` NOTE). The plan said nothing and the simulator returned auto-ranged fA
  data; now rule R-ASU-01 warns with the range, and the simulator rounds such readings to that range's resolution
  (its stand-in: range / 50000, PG p57 (1-37)). On the parent commit neither happens.
"""

from __future__ import annotations

import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from b1500_test_agent.analysis.dataset import DATA_FILE
from b1500_test_agent.catalog.kinds.smu_sampling import host_gap_s
from b1500_test_agent.catalog.schema import RawAcquisition
from b1500_test_agent.driver.b1500 import B1500Driver, RawBlock
from b1500_test_agent.driver.parser import parse_fmt1
from b1500_test_agent.models.plan import PlanRecord
from tests.integration.helpers import make_world
from tests.unit.driver_helpers import SpyTransport
from tests.unit.test_catalog_sampling import KIND, XE_AT, chain_program, element
from tests.visa_loop.test_sampling_visa import GENERIC_CONFIG, run_to_end

pytestmark = pytest.mark.smu


def block(body: str, *, wall_offset_s: float, monotonic: float | None) -> RawBlock:
    at = XE_AT + timedelta(seconds=wall_offset_s)
    return RawBlock(raw=body, points=tuple(parse_fmt1(body)), fmt=1, expected_points=3, xe_at=at, read_at=at,
                    duration_s=0.0, xe_monotonic=monotonic)


def chain_without_stamps(second_wall_s: float, monotonic: tuple[float | None, float | None]) -> pd.DataFrame:
    program = chain_program()  # 12 samples per block, block 2 from 2 s after its trigger
    first, second = program.blocks[0], program.blocks[1]
    b1 = ",".join(element(k, None, 1e-9) for k in range(1, first.number + 1))
    b2 = ",".join(element(k, None, 1e-9) for k in range(1, second.number + 1))
    raw = RawAcquisition(blocks=[block(b1, wall_offset_s=0.0, monotonic=monotonic[0]),
                                 block(b2, wall_offset_s=second_wall_s, monotonic=monotonic[1])])
    return KIND.to_table(raw, PlanRecord.model_construct(program=program.model_dump(mode="json")))


# -- host-time fallback ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("clock_step_s", [3600.0, -3600.0, 0.0], ids=["forward-1h", "back-1h", "none"])
def test_a_clock_step_between_blocks_leaves_t_s(clock_step_s: float) -> None:
    """The host triggered block 2 24.5 s after block 1 (monotonic clock); the wall clock was set by
    ``clock_step_s`` in between."""
    table = chain_without_stamps(24.5 + clock_step_s, (1000.0, 1024.5))
    first_number = chain_program().blocks[0].number
    assert table["t_s"].iloc[1] == pytest.approx(2.0)
    assert table["t_s"].iloc[first_number] == pytest.approx(24.5 + 2.0)  # host gap + h_bias of block 2
    assert table["t_s"].is_monotonic_increasing


def test_blocks_without_a_monotonic_time_use_their_wall_clock_times() -> None:
    table = chain_without_stamps(24.5, (None, None))
    assert table["t_s"].iloc[chain_program().blocks[0].number] == pytest.approx(26.5)
    mixed = block("", wall_offset_s=30.0, monotonic=5.0)
    assert host_gap_s(block("", wall_offset_s=0.0, monotonic=None), mixed) == pytest.approx(30.0)
    assert host_gap_s(block("", wall_offset_s=0.0, monotonic=1.0), mixed) == pytest.approx(4.0)


def test_the_driver_records_the_monotonic_time_of_the_trigger() -> None:
    spy = SpyTransport(reads=["NAI+1.00000E-06"])
    before = time.monotonic()
    raw = B1500Driver(spy).execute_and_read(expected_points=1, timeout_s=5.0)  # type: ignore[arg-type]
    assert raw.xe_monotonic is not None and before <= raw.xe_monotonic <= time.monotonic()


# -- below 2 ms ----------------------------------------------------------------------------------------------------


def fast_case(interval: float, icomp: float) -> dict[str, Any]:
    return {"recipe_id": "generic.smu_sampling", "request": {
        "params": {"bias": 1.0, "points": 200, "interval": interval, "icomp": icomp},
        "pin_map": "generic-sampling-2t", "dut_profile": "generic-sampling-2t"}}


def fast_world(tmp_path: Path) -> Any:
    world = make_world(tmp_path)
    world.use_scenario("dielectric_thick")
    for rel, data in GENERIC_CONFIG.items():
        world.write_config(rel, data)
    return world


@pytest.mark.parametrize(("interval", "icomp", "named"), [
    (0.0005, 1e-4, "100 uA"), (0.0001, 1e-6, "1 uA"), (0.0019, 1e-3, "1 mA"), (0.002, 1e-4, None),
    (0.01, 1e-4, None)])
def test_sampling_below_2_ms_warns_with_the_forced_range(interval: float, icomp: float, named: str | None,
                                                          tmp_path: Path) -> None:
    service = fast_world(tmp_path).service()
    try:
        validation = service.validate_plan(recipe_id="generic.smu_sampling", **fast_case(interval, icomp)["request"])
    finally:
        service.close()
    assert validation.ok, validation.message
    warned = [f for f in validation.findings if f.rule_id == "R-ASU-01" and f.severity == "warn"]
    if named is None:
        assert warned == []
        return
    assert len(warned) == 1 and warned[0].subject == "stress"
    text = warned[0].message
    assert f"on the {named} range, fixed" in text and "high-speed ADC" in text and "PG p474 (4-156)" in text


def test_the_simulator_reads_at_the_forced_range_below_2_ms(tmp_path: Path) -> None:
    """A thick dielectric at 1 V draws femtoamperes; at 0.5 ms the instrument reads it on the 100 uA range."""
    tables: dict[float, pd.Series] = {}
    for interval in (0.0005, 0.01):
        world = fast_world(tmp_path / f"i{interval}")
        service = world.service()
        try:
            _, result = run_to_end(service, fast_case(interval, 1e-4))
        finally:
            service.close()
        assert result.ok, result.message
        folder = next(p for p in world.runs_dir.rglob(str(result.run_id)) if p.is_dir())
        tables[interval] = pd.read_csv(folder / DATA_FILE)["stress_I"]
    quantum = 100e-6 / 50000
    fast = tables[0.0005]
    assert ((fast / quantum).round() * quantum - fast).abs().max() < quantum * 1e-6  # multiples of range / 50000
    assert fast.abs().max() < quantum  # femtoamperes on the 100 uA range read 0
    assert tables[0.01].nunique() > 100 and tables[0.01].abs().max() < quantum  # auto ranging resolves them
