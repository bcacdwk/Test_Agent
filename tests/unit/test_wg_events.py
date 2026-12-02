"""WGFMU events, windows and run totals (R-WG-02, the ``table`` builder, the simulator's saturation):

- R-WG-02 blocks what the library would refuse or silently change after the waveform started: adjacent measure events
  that change the averaging less than 100 ns apart (run-time error 3051, WG p126 (4-56) NOTE), events of one type that
  overlap on a pattern (a measure event spans ``t`` to its end, a range event 10 ns; the later overwrites the earlier,
  WG p138 (4-68) Table 4-4), and range events on a pattern a sequence repeats (the range a repeat starts in is not
  documented, WG p128 (4-58)). The R3 review repros B (averaging 50 ns apart) and C (overlapping events) are blocked at
  ``validate_plan`` instead of failing the confirmed run after the waveform was applied.
- ``policy.run_limits.max_points.wgfmu`` counts the values of the whole run: a ``pulse_read`` plan runs its catalog in
  several executions, and every execution's values count (``SourcePlan.runs``).
- ``table`` (``wgfmu.custom_waveform``): a first level other than 0 V gets a lead from 0 V (and a last one a tail back),
  so the RSU relay connects at 0 V (ramp ``TABLE_EDGE_S``, WG5 p25 (1-15)).
- The simulator clips each 5 ns sample before averaging: a window that holds a clipped sample reads full scale, and the
  kinds flag it ``V`` like a fully saturated one (the threshold is unchanged).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from b1500_test_agent.analysis import load_run
from b1500_test_agent.catalog import waveforms as wf
from b1500_test_agent.catalog.planner import Planner
from b1500_test_agent.driver.guard import OutputGuard
from b1500_test_agent.driver.wgfmu import WgfmuDriver
from b1500_test_agent.models.plan import PlanRequest
from b1500_test_agent.models.policy import Policy
from b1500_test_agent.models.sources import SOURCE_PLAN_KEY, WaveformProgram, source_plan
from b1500_test_agent.rules import RulesEngine
from tests.integration.helpers import World, make_world
from tests.safety.wgfmu_helpers import BOTTOM, R_WG_OHM, TOP, wg_scenario
from tests.sim.spgu_pulse_helpers import REGISTRY, repo_bundle
from tests.sim.test_wgfmu_rule_parity import WIDE_ENVELOPE
from tests.sim.wgfmu_examples import ADDRESS, station
from tests.unit import rules_factory_v2 as v2
from tests.unit.rules_factory import T0, engine
from tests.unit.rules_factory_v2 import lab_station

pytestmark = pytest.mark.wgfmu

MOSFET = {"pin_map": "mosfet-wgfmu", "dut_profile": "nmos-wgfmu"}


def wg2(mutate: Callable[[dict[str, Any]], None]) -> list[str]:
    """R-WG-02's block messages for ``rules_factory_v2.wave()`` edited by ``mutate``."""
    cfg, ctx = v2.wgfmu(mutate=mutate)
    report = engine(cfg).evaluate(ctx, "plan")
    return [f.message for f in report.findings if f.rule_id == "R-WG-02" and f.severity == "block"]


def sense(*events: dict[str, Any], count: int = 1, ranges: tuple[dict[str, Any], ...] = ()
          ) -> Callable[[dict[str, Any]], None]:
    """Channel 202's 4 us pattern ``sense`` output ``count`` times with exactly ``events`` and range events."""
    def edit(data: dict[str, Any]) -> None:
        data["events"] = [e for e in data["events"] if e["pattern"] != "sense"]
        data["events"] += [{"kind": "measure", "pattern": "sense", **e} for e in events]
        data["events"] += [{"kind": "range", "pattern": "sense", "range": "10ma", **r} for r in ranges]
        data["sequences"]["202"] = [["sense", count]]
    return edit


def point(name: str, t: float, average: float, points: int = 1, interval: float = 1e-7) -> dict[str, Any]:
    return {"event": name, "t": t, "points": points, "interval": interval, "average": average}


# -- R-WG-02: the event rules -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(("events", "fragment"), [
    ((point("E1", 1e-6, 2e-8), point("E2", 1.05e-6, 4e-8)), "change the averaging (2e-08 s -> 4e-08 s) 5e-08 s apart"),
    ((point("E1", 1e-6, 2e-8), point("E2", 1.09e-6, 0.0)), "change the averaging"),
    ((point("E1", 1e-6, 1e-7, 10), point("E2", 1.2e-6, 1e-7, 10)), "measure events E1 and E2 overlap"),
    ((point("E1", 1e-6, 0.0, 10), point("E2", 1.9e-6, 0.0, 10)), "measure events E1 and E2 overlap"),
])  # fmt: skip
def test_events_the_library_would_refuse_or_overwrite_are_blocked(events: tuple[dict[str, Any], ...],
                                                                  fragment: str) -> None:
    blocks = wg2(sense(*events))
    assert any(fragment in b for b in blocks), blocks


@pytest.mark.parametrize("events", [
    (point("E1", 1e-6, 2e-8), point("E2", 1.1e-6, 4e-8)),  # an averaging change 100 ns apart
    (point("E1", 1e-6, 2e-8), point("E2", 1.05e-6, 2e-8)),  # 50 ns apart with the same averaging
    (point("E1", 1e-6, 1e-7, 10), point("E2", 2e-6, 1e-7, 10)),  # E2 starts where E1 ends
    (point("E1", 1e-6, 0.0, 10), point("E2", 1.91e-6, 0.0, 10)),  # 10 ns sample windows that touch
])  # fmt: skip
def test_events_the_library_takes_as_they_are_pass(events: tuple[dict[str, Any], ...]) -> None:
    assert wg2(sense(*events)) == []


def test_range_events_of_one_pattern_must_not_share_their_10_ns() -> None:
    raw = point("i", 0.0, 0.0, 400, 1e-8)
    blocks = wg2(sense(raw, ranges=({"event": "r1", "t": 1e-6}, {"event": "r2", "t": 1e-6})))
    assert any("range events r1 and r2 overlap" in b for b in blocks), blocks
    assert wg2(sense(raw, ranges=({"event": "r1", "t": 1e-6}, {"event": "r2", "t": 1.01e-6}))) == []


def test_range_events_on_a_pattern_a_sequence_repeats_are_blocked() -> None:
    raw = point("i", 0.0, 0.0, 400, 1e-8)
    assert wg2(sense(raw, count=1, ranges=({"event": "r", "t": 1e-6},))) == []
    blocks = wg2(sense(raw, count=10, ranges=({"event": "r", "t": 1e-6},)))
    assert blocks == [("channel 202: pattern sense has range events and a sequence repeats it; the range a repeat "
                       "starts in is not documented (WG p128 (4-58)): give each range-changing pattern count 1")]


# -- the R3 repros at validate_plan -----------------------------------------------------------------------------------


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    w = make_world(tmp_path)
    yield w
    for service in w.services:
        service.close()


def custom(world: World, events: str, *, gate: str | None = None, drain: str | None = None) -> dict[str, str]:
    """``wgfmu.custom_waveform`` parameters with ``events`` (and the waveforms, default the library sample) written to
    ``work/waveforms/``."""
    folder = world.paths.work_dir / "waveforms"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "events.csv").write_text(events, encoding="utf-8")
    params = {"events": "work/waveforms/events.csv"}
    for name, text in (("gate_wave", gate), ("drain_wave", drain)):
        if text is not None:
            (folder / f"{name}.csv").write_text(text, encoding="utf-8")
            params[name] = f"work/waveforms/{name}.csv"
    return params


@pytest.mark.parametrize(("events", "fragment"), [
    ("1e-05,1,1e-07,2e-08,0,0\n1.005e-05,1,1e-07,4e-08,0,0\n", "change the averaging"),  # repro B
    ("1e-05,10,1e-07,1e-07,0,0\n1.02e-05,10,1e-07,1e-07,0,0\n", "measure events E1 and E2 overlap"),  # repro C
])  # fmt: skip
def test_review_repros_b_and_c_are_blocked_at_validation(world: World, events: str, fragment: str) -> None:
    world.use_scenario("nmos_wgfmu")
    service = world.service()
    validation = service.validate_plan(recipe_id="wgfmu.custom_waveform", **MOSFET, params=custom(world, events))
    assert validation.tier == "blocked", validation.summary
    assert any(f.rule_id == "R-WG-02" and fragment in f.message for f in validation.findings), validation.findings
    assert world.run_dirs() == []


# -- the run's stored values (pulse_read on the WGFMU) ----------------------------------------------------------------


def endurance(tmp: Path, max_points: int | None = None) -> Any:
    """``fecap.endurance_pund`` (three PUND reads, one catalog read pattern) planned with ``max_points.wgfmu``."""
    bundle = repo_bundle(tmp, "fecap_basic")
    if max_points is not None:
        data = bundle.policy.model_dump(mode="json")
        data["run_limits"]["max_points"]["wgfmu"] = max_points
        bundle = bundle.model_copy(update={"policy": Policy.model_validate(data)})
    req = PlanRequest.model_validate({"recipe_id": "fecap.endurance_pund", "pin_map": "fecap-wgfmu",
                                      "dut_profile": "fecap-generic", "params": {"cycles": 100,
                                                                                 "reads_per_decade": 1}})
    return Planner(REGISTRY, clock=lambda: T0).plan(req, bundle, RulesEngine(bundle, clock=lambda: T0))


def test_the_policy_limit_counts_every_execution_of_a_catalog(tmp_path: Path) -> None:
    plan = endurance(tmp_path / "a")
    sources = source_plan(plan.program)
    assert sources.waveform is not None and sources.runs["bottom_read"] == 3  # one catalog read, three executions
    assert (sources.waveform.points(202), sources.run_points(202)) == (800, 2400)
    blocked = endurance(tmp_path / "b", max_points=1000)  # one execution fits, the run does not
    messages = [f.message for f in blocked.rules.findings if f.rule_id == "R-WG-02" and f.severity == "block"]
    assert blocked.tier == "blocked" and messages == [
        ("channel 202: 2400 stored values exceed 1000 per channel over the run (every execution's values count; "
         "fewer reads, points or RAW data)")]
    assert endurance(tmp_path / "c", max_points=2400).tier != "blocked"


def test_a_program_run_as_a_whole_stores_its_source_plan_as_before(tmp_path: Path) -> None:
    from tests.sim.spgu_pulse_helpers import compile_plan

    plan = compile_plan(tmp_path, "nmos_wgfmu", {"recipe_id": "wgfmu.pulsed_iv", **MOSFET})
    stored = plan.program[SOURCE_PLAN_KEY]
    assert "runs" not in stored  # the plan's bytes (and so its id) do not change
    sources = source_plan(plan.program)
    assert sources.waveform is not None
    assert all(sources.run_points(ch) == sources.waveform.points(ch) for ch in sources.waveform.sequences)


# -- the table builder's lead and tail --------------------------------------------------------------------------------


def roles() -> tuple[wf.WgRole, wf.WgRole]:
    return (wf.WgRole(role="gate", channel=TOP, measure="V"),
            wf.WgRole(role="drain", channel=BOTTOM, measure="I", current_range="1ma"))


def test_a_table_starting_at_1_v_gets_a_lead_from_0_v_and_a_tail_back() -> None:
    gate, drain = roles()
    built = wf.table([(gate, wf.parse_wave_csv(b"0,1\n1e-6,1\n2e-6,0.5\n", name="g")),
                      (drain, wf.parse_wave_csv(b"0,0\n2e-6,0\n", name="d"))],
                     wf.parse_events_csv(b"0,10,1e-7,1e-7,0,0\n", name="e", channels=2))
    program = built.program
    assert program.sequences == {TOP: [("gate_lead", 1.0), ("gate", 1.0), ("gate_tail", 1.0)],
                                 BOTTOM: [("drain_lead", 1.0), ("drain", 1.0), ("drain_tail", 1.0)]}
    assert program.patterns["gate_lead"].model_dump() == {"v0": 0.0, "vectors": [(7e-8, 1.0)]}
    assert program.patterns["gate_tail"].model_dump() == {"v0": 0.5, "vectors": [(7e-8, 0.0)]}
    assert program.patterns["drain_lead"].model_dump() == {"v0": 0.0, "vectors": [(7e-8, 0.0)]}  # aligned
    assert wf.TABLE_EDGE_S == 7e-8
    layout = wf.point_layout(program, BOTTOM)  # the file's times now start after the lead and the 50 ns gap
    assert layout.start_s[0] == pytest.approx(7e-8 + 5e-8)
    tail = (7 + 5 + 200 + 5) * 1e-8  # lead, gap, the file's 2 us, gap
    levels = wf.program_levels(program, TOP, np.asarray([0.0, 3.5e-8, 1.2e-7, tail + 3.5e-8]))
    assert levels.tolist() == pytest.approx([0.0, 0.5, 1.0, 0.25])


def test_a_table_that_starts_and_ends_at_0_v_is_unchanged() -> None:
    gate, drain = roles()
    built = wf.table([(gate, wf.parse_wave_csv(b"0,0\n1e-6,1\n2e-6,0\n", name="g")),
                      (drain, wf.parse_wave_csv(b"0,0\n2e-6,0\n", name="d"))],
                     wf.parse_events_csv(b"0,10,1e-7,1e-7,0,0\n", name="e", channels=2))
    assert built.program.sequences == {TOP: [("gate", 1.0)], BOTTOM: [("drain", 1.0)]}


def test_the_rsu_connects_at_0_v_when_the_table_starts_at_1_v() -> None:
    gate, drain = roles()
    program = wf.table([(gate, wf.parse_wave_csv(b"0,1\n1e-6,1\n2e-6,0\n", name="g")),
                        (drain, wf.parse_wave_csv(b"0,0\n2e-6,0\n", name="d"))],
                       wf.parse_events_csv(b"0,10,1e-7,1e-7,0,0\n", name="e", channels=2)).program
    st = station(wg_scenario())
    st.wg.open_session(ADDRESS)
    wg = WgfmuDriver(st.wg, OutputGuard(WIDE_ENVELOPE, switches=lab_station().switches), wait=lambda _s: None)
    levels: list[float] = []
    original = st.sim.connect

    def connect(ch: int) -> None:
        levels.append(st.flex.instrument.state.wgfmu[ch].voltage)  # the output the relay switches onto the pad
        original(ch)

    st.sim.connect = connect  # type: ignore[method-assign]
    wg.load(program)
    block = wg.run()
    assert levels == [0.0, 0.0] and block.status == "completed"
    assert block.traces[TOP].time_s[0] == pytest.approx(1.2e-7 + 5e-8)  # the file's t = 0 point, window centre
    wg.safe_state()
    st.wg.close_session()


# -- saturation per 5 ns sample ---------------------------------------------------------------------------------------


def ramp_run(average: float, start: float) -> float:
    """201 ramps 0 -> 2 V in 2 us into 10 kOhm to 202 (0 V, 100 uA range): one point of 202's current averaged over
    ``average`` from ``start``; returns the reading."""
    data = v2.wave()
    data["channels"]["202"]["current_range"] = "100ua"
    data["patterns"] = {"drive": {"v0": 0.0, "vectors": [[2e-6, 2.0], [2e-6, 2.0]]},
                        "sense": {"v0": 0.0, "vectors": [[4e-6, 0.0]]}}
    data["events"] = [{"kind": "measure", "pattern": "sense", "event": "i", "t": start, "points": 1,
                       "interval": average, "average": average}]
    data["sequences"] = {"201": [["drive", 1]], "202": [["sense", 1]]}
    st = station(wg_scenario())
    st.wg.open_session(ADDRESS)
    wg = WgfmuDriver(st.wg, OutputGuard(WIDE_ENVELOPE, switches=lab_station().switches), wait=lambda _s: None)
    wg.load(WaveformProgram.model_validate(data))
    value = float(wg.run().traces[BOTTOM].value[0])
    wg.safe_state()
    st.wg.close_session()
    return value


def test_a_window_holding_a_clipped_sample_reads_full_scale() -> None:
    full = 1e-4
    below = ramp_run(2e-7, 1e-7)  # 0.1 .. 0.3 V: 10 .. 30 uA, no sample clipped
    assert abs(below) == pytest.approx(0.2 / R_WG_OHM, rel=1e-6)
    partly = ramp_run(1e-6, 4e-7)  # 0.4 .. 1.4 V: the mean 90 uA, the samples after 1 us beyond 100 uA
    assert abs(partly) == full
    assert abs(ramp_run(1e-6, 2.5e-6)) == full  # every sample beyond the range


def test_a_partly_clipped_window_is_flagged_v_in_the_run_table(world: World) -> None:
    """``wgfmu.custom_waveform`` on a 10 kOhm resistor between the WGFMU channels: the drain point whose window
    reaches beyond 100 uA reads full scale and is flagged ``V``; the one below stays ``N``."""
    scenario = wg_scenario().model_dump(mode="json") | {"name": "wg_res"}
    world.write_config("sim/scenarios/wg_res.yaml", scenario)
    world.use_scenario("wg_res")
    params = custom(world, "1e-07,1,1e-06,2e-07,0,0\n4e-07,1,1e-06,1e-06,0,0\n5e-06,1,1e-06,1e-06,0,0\n",
                    gate="0,0\n2e-06,2\n1e-05,2\n1.2e-05,0\n", drain="0,0\n1.2e-05,0\n")
    service = world.service()
    validation = service.validate_plan(recipe_id="wgfmu.custom_waveform", **MOSFET, params=params)
    assert validation.plan_id and validation.summary and validation.tier == "needs_confirmation", validation.message
    result = service.run_confirmed_plan(validation.plan_id, summary=validation.summary)
    assert result.ok and result.cleanup_verified == "sim_state", result.message
    table = load_run(result.run_id or "", data_root=world.data).table
    assert table["drain_I_status"].tolist() == ["N", "V", "V"]
    assert np.abs(table["drain_I"].to_numpy()[1:]).tolist() == [1e-4, 1e-4]
    assert abs(float(table["drain_I"].iloc[0])) == pytest.approx(0.2 / R_WG_OHM, rel=1e-3)


def test_the_saturation_threshold_is_unchanged() -> None:
    from b1500_test_agent.catalog.kinds import pulse_wgfmu, stress_wgfmu, wgfmu_waveform

    assert {m.OVERRANGE_FRACTION for m in (wgfmu_waveform, stress_wgfmu, pulse_wgfmu)} == {1.0 - 1e-9}
