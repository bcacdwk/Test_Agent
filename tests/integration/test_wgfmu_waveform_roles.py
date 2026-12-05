"""Kind ``wgfmu_waveform`` reads its roles by name: the test-only two-terminal recipe
(``tests/fixtures/recipes/wgfmu/custom_waveform_2t.yaml``, roles ``a``/``b``) compiles to one Fast IV channel that
forces the file waveform and samples its own current, runs on ``resistor_100k`` (pin map ``resistor-wgfmu``) with a
verified cleanup and reads I = V/R, and its events file carries one range column per WGFMU role: none or one here,
two are refused."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from b1500_test_agent.analysis import load_run
from b1500_test_agent.archive.runfiles import read_program, read_wgfmu_raw
from b1500_test_agent.catalog.kinds.wgfmu_waveform import stored
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.models.sources import MeasureEvent
from b1500_test_agent.service import B1500Service
from tests.support.world import REPO_ROOT, World

pytestmark = pytest.mark.wgfmu

RECIPE = "wgfmu.custom_waveform_2t"
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "recipes" / "wgfmu" / "custom_waveform_2t.yaml"
REQUEST = {"recipe_id": RECIPE, "pin_map": "resistor-wgfmu", "dut_profile": "resistor-generic"}
EVENTS = "two_terminal_events.csv"
"""The fixture's ``events`` default, written into the test's copy of ``recipes/waveforms/``."""
HEADER = "t_s,points,interval_s,average_s,range1\n"
ONE_EVENT = "0,55200,1e-07,1e-07"
"""One event over the 5.52 ms of ``lwp_sample_drain.csv`` (0 -> 0.1 V in 10 us, held, back to 0 V in the last
10 us): 55,200 points every 100 ns, each averaged over 100 ns."""
POINTS = 55200
R_TRUE = 1.0e5  # scenario resistor_100k: resistor dut_wg on WGFMU 201, b on the GNDU
REASONS = {"unverified_topology"}  # the station example's RSUs are unverified


def with_fixture(world: World, events: str = f"{HEADER}{ONE_EVENT},2\n") -> World:
    """Point ``world`` at a copy of ``recipes/`` holding the fixture recipe and its events file (default: range code
    2, 10 uA, at time 0 as the one channel's initial range) on scenario ``resistor_100k``."""
    target = world.root / "recipes"
    if not target.exists():
        shutil.copytree(REPO_ROOT / "recipes", target)
    shutil.copy(FIXTURE, target / "wgfmu" / FIXTURE.name)
    (target / "waveforms" / EVENTS).write_text(events, encoding="utf-8")
    world.recipes = target
    world.use_scenario("resistor_100k")
    return world


def validate(service: B1500Service, **params: Any) -> Any:
    return service.validate_plan(**REQUEST, params=params)


def run_dir(world: World, run_id: str | None) -> Path:
    return next(p for p in world.runs_dir.rglob(str(run_id)) if p.is_dir())


def test_two_terminal_recipe_compiles_to_one_fast_iv_channel_by_role_name(world: World) -> None:
    """Roles bind by name: ``a`` on WGFMU 201 through RSU201.OUT forces the file waveform and measures its current in
    Fast IV on the events file's initial range; ``b`` returns on the GNDU and gets no channel or pattern."""
    with_fixture(world)
    assert RecipeRegistry.load(world.recipes, repo_root=REPO_ROOT).problems() == []
    service = world.service()
    validation = validate(service)
    assert validation.ok and validation.tier == "needs_confirmation", validation.message
    assert set(validation.confirm_reasons) == REASONS
    assert validation.resolved is not None and validation.resolved.points == POINTS
    assert validation.resolved.channels == {"a": "WGFMU1(WGFMU)", "b": "GNDU"}
    assert validation.summary.startswith(f"{RECIPE}@1 | a=WGFMU1:201 via RSU201.OUT table 0..0.1 V")
    plan = world.stored_plan(validation.plan_id)
    assert plan.binding.roles["a"].channel == 201 and plan.binding.roles["b"].gndu
    assert {name: f.path for name, f in plan.files.items()} == {
        "wave": "recipes/waveforms/lwp_sample_drain.csv", "events": f"recipes/waveforms/{EVENTS}"}
    _, waveform, _ = stored(plan)
    assert waveform.builder == "table" and list(waveform.channels) == [201]
    setup = waveform.channels[201]
    assert (setup.mode, setup.measure, setup.current_range, setup.measure_enabled) == ("fastiv", "current", "10ua",
                                                                                       True)
    assert list(waveform.patterns) == ["a"] and waveform.sequences == {201: [("a", 1)]}
    assert waveform.patterns["a"].levels() == [0.0, 0.1, 0.1, 0.0]
    assert waveform.events == [MeasureEvent(pattern="a", event="E1", t=0.0, points=POINTS, interval=1e-7,
                                            average=1e-7, raw=False)]
    service.close()


def test_two_terminal_recipe_runs_with_a_verified_cleanup_and_reads_v_over_r(world: World) -> None:
    """The confirmed run completes with a verified cleanup; the table has the ``a_`` columns only, every value on the
    10 uA range, and the sampled current follows the forced voltage over the 100 kOhm resistor."""
    service = with_fixture(world).service()
    validation = validate(service)
    result = service.run_confirmed_plan(validation.plan_id, summary=validation.summary)
    assert result.ok and result.outcome == "completed", result.message
    assert result.cleanup_verified == "sim_state" and result.quality_verdict == "ok"
    assert result.status_counts == {"N": POINTS}
    table = load_run(result.run_id or "", data_root=world.data).table
    assert list(table.columns) == ["step", "t_s", "event", "a_range", "a_V", "a_I", "a_I_status", "trust"]
    assert len(table) == POINTS and set(table["event"]) == {"E1"} and set(table["a_range"]) == {"10ua"}
    assert np.allclose(table["t_s"].to_numpy(), (np.arange(POINTS) + 0.5) * 1e-7, rtol=0, atol=1e-15)
    current, voltage = table["a_I"].to_numpy(), table["a_V"].to_numpy()
    assert current == pytest.approx(voltage / R_TRUE, rel=0.01, abs=1e-8)
    plateau = np.isclose(voltage, 0.1, rtol=0, atol=1e-12)
    assert plateau.sum() > 0.99 * POINTS
    assert float(np.median(current[plateau])) == pytest.approx(0.1 / R_TRUE, rel=0.01)
    folder = run_dir(world, result.run_id)
    program = read_program(folder)
    assert program is not None and program.kind == "wgfmu_waveform"
    assert program.programs["waveform"].channels == [201]
    raw = read_wgfmu_raw(folder / "raw" / "wgfmu-201-000.npz")
    assert raw.quantity == "I" and len(raw.time_s) == POINTS
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    assert "raw/wgfmu-201-000.npz" in manifest["files"]
    assert not any(name.startswith("raw/wgfmu-202") for name in manifest["files"])
    service.close()


@pytest.mark.parametrize(("codes", "irange", "expected"), [
    ("", "10ua", "10ua"),        # no range column: the recipe's irange
    ("", "100ua", "100ua"),
    (",0", "1ma", "1ma"),        # code 0: no range set, irange stays
    (",1", "10ua", "1ua"),       # a code at time 0 is the initial range, over irange
    (",5", "10ua", "10ma"),
])
def test_one_range_column_sets_the_initial_range(codes: str, irange: str, expected: str, world: World) -> None:
    """The events rows of a one-channel recipe take zero or one range column; a code at time 0 is the channel's
    initial range, else the recipe's ``irange`` applies."""
    service = with_fixture(world, f"{HEADER}{ONE_EVENT}{codes}\n").service()
    validation = validate(service, irange=irange)
    assert validation.ok and validation.tier == "needs_confirmation", validation.message
    _, waveform, _ = stored(world.stored_plan(validation.plan_id))
    assert waveform.channels[201].current_range == expected
    service.close()


def test_a_second_range_column_is_refused_for_one_channel(world: World) -> None:
    """The two-channel events layout of ``wgfmu.custom_waveform`` does not fit: two range columns for one WGFMU role
    stop the plan, and no plan is stored."""
    service = with_fixture(world, f"t_s,points,interval_s,average_s,range1,range2\n{ONE_EVENT},0,3\n").service()
    refused = validate(service)
    assert not refused.ok and refused.plan_id is None
    assert "2 range columns for 1 channels" in refused.message
    service.close()
