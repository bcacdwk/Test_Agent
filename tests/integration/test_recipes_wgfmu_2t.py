"""Recipe ``wgfmu.custom_waveform_2t`` (bring-up L8 on the 100 kOhm standard): its committed defaults (the
``lwp_sample_drain.csv`` waveform, the one-column events file) compile to one Fast IV channel on terminal ``a`` (one
pattern named after the role, one measure event) with ``b`` on the GNDU; the confirmed simulator run completes with a
verified cleanup, archives one raw file (channel 201), the sampled current follows the forced voltage over the
scenario's resistor, and the ``resistance`` method on the archived run reads that resistor.
Its events file carries one range column for the one WGFMU role: none or one, two are refused (an ad hoc events file
in the test's ``work/waveforms/``)."""

from __future__ import annotations

import json

import numpy as np
import pytest

from b1500_test_agent.analysis import load_run, resistance
from b1500_test_agent.archive.runfiles import read_program, read_wgfmu_raw
from b1500_test_agent.catalog.kinds.wgfmu_waveform import stored
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.models.sources import MeasureEvent
from tests.support.world import REPO_ROOT, World

pytestmark = pytest.mark.wgfmu

RECIPE = "wgfmu.custom_waveform_2t"
REQUEST = {"recipe_id": RECIPE, "pin_map": "resistor-wgfmu", "dut_profile": "resistor-generic"}
POINTS = 55200
"""One event over the 5.52 ms of ``lwp_sample_drain.csv``: 55,200 points every 100 ns, each averaged over 100 ns."""
R_TRUE = 1.0e5  # scenario resistor_100k: the resistor on WGFMU 201 (RSU201.OUT), b on the GNDU
EVENTS = "work/waveforms/range_events.csv"
"""An ad hoc events file in the test's ``work/waveforms/`` (``work_events``)."""
HEADER = "t_s,points,interval_s,average_s,range1\n"
ONE_EVENT = "0,55200,1e-07,1e-07"
"""The committed events row without its range code: one event over the whole waveform, every 100 ns."""


def test_the_committed_defaults_compile_to_one_fast_iv_channel(world: World) -> None:
    """The registry loads the recipe with its file defaults; the plan binds ``a`` by role name to WGFMU 201 through
    RSU201.OUT (Fast IV, current on the events file's 10 uA) and ``b`` to the GNDU, and needs confirmation only for
    the example station's unverified RSUs. ``a`` forces the file waveform as one pattern named after the role and
    measures in the events file's one event; ``b`` gets no channel or pattern."""
    registry = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)
    assert [p for p in registry.problems() if RECIPE in p] == []
    world.use_scenario("resistor_100k")
    service = world.service()
    validation = service.validate_plan(**REQUEST, params={})
    assert validation.ok and validation.tier == "needs_confirmation", validation.message
    assert set(validation.confirm_reasons) == {"unverified_topology"}
    assert validation.resolved is not None and validation.resolved.points == POINTS
    assert validation.resolved.channels == {"a": "WGFMU1(WGFMU)", "b": "GNDU"}
    assert validation.summary.startswith(f"{RECIPE}@1 | a=WGFMU1:201 via RSU201.OUT table 0..0.1 V")
    plan = world.stored_plan(validation.plan_id)
    assert plan.binding.roles["a"].channel == 201 and plan.binding.roles["b"].gndu
    assert {name: f.path for name, f in plan.files.items()} == {
        "wave": "recipes/waveforms/lwp_sample_drain.csv", "events": "recipes/waveforms/two_terminal_events.csv"}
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


@pytest.mark.sim_truth("wgfmu.custom_waveform_2t")
def test_the_run_reads_the_resistor_with_a_verified_cleanup(world: World) -> None:
    """Model truth: I = V/R on every sampled point (``resistor_100k``), and ``resistance`` of the run (a_V against
    a_I over the ramp and the plateau) gives the scenario's 100 kOhm, as L8 compares it with ``r_wgfmu``. The run
    folder archives one program channel (201) and its sampled current as ``raw/wgfmu-201-000.npz``; ``b`` on the
    GNDU leaves no raw file."""
    world.use_scenario("resistor_100k")
    service = world.service()
    validation = service.validate_plan(**REQUEST, params={})
    result = service.run_confirmed_plan(validation.plan_id, summary=validation.summary)
    assert result.ok and result.outcome == "completed", result.message
    assert result.cleanup_verified == "sim_state" and result.quality_verdict == "ok"
    assert result.status_counts == {"N": POINTS} and result.analyses == []
    table = load_run(result.run_id or "", data_root=world.data).table
    assert list(table.columns) == ["step", "t_s", "event", "a_range", "a_V", "a_I", "a_I_status", "trust"]
    assert len(table) == POINTS and set(table["a_range"]) == {"10ua"}
    voltage, current = table["a_V"].to_numpy(), table["a_I"].to_numpy()
    assert float(voltage.min()) < 1e-3 and float(voltage.max()) == pytest.approx(0.1)  # averaged over 100 ns
    assert current == pytest.approx(voltage / R_TRUE, rel=0.01, abs=1e-8)
    plateau = np.isclose(voltage, 0.1, rtol=0, atol=1e-12)
    assert plateau.sum() > 0.99 * POINTS
    assert float(np.median(current[plateau])) == pytest.approx(0.1 / R_TRUE, rel=0.01)
    (folder,) = world.run_dirs()
    assert folder.name == result.run_id
    program = read_program(folder)
    assert program is not None and program.kind == "wgfmu_waveform"
    assert program.programs["waveform"].channels == [201]
    raw = read_wgfmu_raw(folder / "raw" / "wgfmu-201-000.npz")
    assert raw.quantity == "I" and len(raw.time_s) == POINTS
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    assert "raw/wgfmu-201-000.npz" in manifest["files"]
    assert not any(name.startswith("raw/wgfmu-202") for name in manifest["files"])
    found = {r.quantity: r for r in resistance(load_run(result.run_id or "", data_root=world.data))}
    assert found["resistance"].value == pytest.approx(R_TRUE, rel=0.03)
    assert found["resistance"].classification == "in_range"
    assert np.isfinite(found["offset_current"].value)
    analysis = service.analyze_run(result.run_id or "", "resistance")  # through the method registry, as L8 asks
    assert analysis.ok, analysis.message
    assert [r.value for r in analysis.results if r.quantity == "resistance"] == [found["resistance"].value]
    service.close()


def work_events(world: World, text: str) -> dict[str, str]:
    """Write ``text`` as the ad hoc events file ``EVENTS`` in the world's ``work/waveforms/`` on scenario
    ``resistor_100k``; returns the ``events`` parameter."""
    path = world.root.joinpath(*EVENTS.split("/"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    world.use_scenario("resistor_100k")
    return {"events": EVENTS}


@pytest.mark.parametrize(("codes", "irange", "expected"), [
    ("", "10ua", "10ua"),        # no range column: the recipe's irange
    ("", "100ua", "100ua"),
    (",0", "1ma", "1ma"),        # code 0: no range set, irange stays
    (",1", "10ua", "1ua"),       # a code at time 0 is the initial range, over irange
    (",5", "10ua", "10ma"),
])
def test_one_range_column_sets_the_initial_range(codes: str, irange: str, expected: str, world: World) -> None:
    """The events rows of the one-channel recipe take zero or one range column; a code at time 0 is the channel's
    initial range, else the recipe's ``irange`` applies."""
    params = work_events(world, f"{HEADER}{ONE_EVENT}{codes}\n")
    service = world.service()
    validation = service.validate_plan(**REQUEST, params={**params, "irange": irange})
    assert validation.ok and validation.tier == "needs_confirmation", validation.message
    _, waveform, _ = stored(world.stored_plan(validation.plan_id))
    assert waveform.channels[201].current_range == expected
    service.close()


def test_a_second_range_column_is_refused_for_one_channel(world: World) -> None:
    """The two-channel events layout of ``wgfmu.custom_waveform`` does not fit: two range columns for one WGFMU role
    stop the plan, and no plan is stored."""
    params = work_events(world, f"t_s,points,interval_s,average_s,range1,range2\n{ONE_EVENT},0,3\n")
    service = world.service()
    refused = service.validate_plan(**REQUEST, params=params)
    assert not refused.ok and refused.plan_id is None
    assert "2 range columns for 1 channels" in refused.message
    service.close()
