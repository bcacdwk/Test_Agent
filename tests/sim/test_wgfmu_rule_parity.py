"""R-WG-02 live (blueprint v2 2.8; WP10.3): the plan rule against what the guarded driver and the simulated library
do with the same program, so a WGFMU plan that validates does not fail, or lose data, on the instrument for a limit
the plan could have shown.

- ``CASES`` (program edits): every program R-WG-02 lets through loads, runs, stores every value the program counts
  and leaves no severe library warning (an overwritten event); every program the guard or the library refuses, or
  that loses values, is one R-WG-02 blocks. R-WG-02 is stricter in places (an off-grid event time is rounded by the
  library but blocked by the rule; range events on a pattern a sequence repeats). The envelope here is deliberately
  wide (10 V, 10,000 vectors, 10 s) so that the library's own limits are reached; the guard's envelope checks have
  their own tests.
- Generated from the simulator's own code table (``transport/sim/wgfmu_checks.FIRMWARE_CODES``): every firmware code
  the simulated library raises has a case in ``CODE_CASES`` that reaches exactly that code (on an envelope wide
  enough for the guard to let the program through) and that R-WG-02 blocks for that reason, or a named exemption in
  ``EXEMPT``; a code the simulator raises outside its table fails the source scan.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.driver.guard import EnvelopeViolation, OutputGuard
from b1500_test_agent.driver.wgfmu import WgfmuDriver
from b1500_test_agent.models.plan import ChannelEnvelope, CompiledEnvelope, WaveformLimits
from b1500_test_agent.models.sources import WaveformProgram
from b1500_test_agent.transport.sim import wgfmu as sim_wgfmu
from b1500_test_agent.transport.sim import wgfmu_checks
from b1500_test_agent.transport.sim.wgfmu_checks import FIRMWARE_CODES
from b1500_test_agent.transport.wgfmu.api import WgfmuError
from tests.safety.wgfmu_helpers import BOTTOM, TOP, wg_scenario
from tests.sim.wgfmu_examples import ADDRESS, station
from tests.unit import rules_factory_v2 as v2
from tests.unit.rules_factory import engine
from tests.unit.rules_factory_v2 import RSU201, RSU202, lab_station, wave

pytestmark = pytest.mark.wgfmu


def envelope(limits: WaveformLimits) -> CompiledEnvelope:
    return CompiledEnvelope(
        channels={ch: ChannelEnvelope(role=role, max_abs_v=10.0, max_abs_i=None, function="wgfmu")
                  for ch, role in ((TOP, "top"), (BOTTOM, "bottom"))},
        routes=frozenset({RSU201, RSU202}), waveform={TOP: limits, BOTTOM: limits})


WIDE_ENVELOPE = envelope(WaveformLimits(max_vectors=10_000, max_points=4_000_000, total_time_s=10.0))
WIDEST_ENVELOPE = envelope(WaveformLimits(max_vectors=10_000, max_points=10_000_000, total_time_s=1e7))
"""The code cases' envelope: wide enough that the library's limit is reached before the guard's (more than 4,000,000
values, a 2^40 count, an 11,000 s vector)."""


def put(path: tuple[Any, ...], value: Any) -> Callable[[dict[str, Any]], None]:
    def edit(data: dict[str, Any]) -> None:
        target = data
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
    return edit


def event(index: int, **changes: Any) -> Callable[[dict[str, Any]], None]:
    return lambda data: data["events"][index].update(changes)


def add_event(**item: Any) -> Callable[[dict[str, Any]], None]:
    return lambda data: data["events"].append(item)


def chain(*edits: Callable[[dict[str, Any]], None]) -> Callable[[dict[str, Any]], None]:
    def edit(data: dict[str, Any]) -> None:
        for item in edits:
            item(data)
    return edit


def drop_events(pattern: str) -> Callable[[dict[str, Any]], None]:
    def edit(data: dict[str, Any]) -> None:
        data["events"] = [e for e in data["events"] if e["pattern"] != pattern]
    return edit


def sense_events(*events: dict[str, Any]) -> Callable[[dict[str, Any]], None]:
    """Channel 202's pattern ``sense`` (4 us, output once) with exactly ``events``."""
    return chain(drop_events("sense"), put(("sequences", "202"), [["sense", 1]]),
                 *(add_event(kind="measure", pattern="sense", **e) for e in events))


def dc_program(level: float) -> Callable[[dict[str, Any]], None]:
    """Both channels in DC mode on the 3 V range: 201 forces ``level`` (``dc_spot``), 202 holds 0 V and measures."""
    def edit(data: dict[str, Any]) -> None:
        data.clear()
        data.update({"builder": "dc_spot",
                     "channels": {"201": {"mode": "dc", "force_range": "3v", "measure": "voltage",
                                          "voltage_range": "5v"},
                                  "202": {"mode": "dc", "force_range": "3v", "measure": "current",
                                          "current_range": "1ma"}},
                     "dc": {"201": [level], "202": [0.0]}})
    return edit


ONCE_202 = put(("sequences", "202"), [["sense", 1]])
RANGE = {"kind": "range", "pattern": "sense", "range": "10ma"}

CASES: dict[str, Callable[[dict[str, Any]], None] | None] = {
    "default": None,
    "pg_10v_range_3302": put(("channels", "201"), {"mode": "pg", "force_range": "10v"}),
    "pg_current_3303": put(("channels", "202", "mode"), "pg"),
    "2049_vectors": chain(put(("patterns", "drive", "vectors"), [[1e-8, 0.0]] * 2049), event(0, points=2048)),
    "2048_vectors": chain(put(("patterns", "drive", "vectors"), [[1e-8, 0.0]] * 2048), event(0, points=2047)),
    "level_outside_range_3310": put(("channels", "201", "force_range"), "-10v"),
    "513_sequences_3305": put(("sequences", "201"), [["drive", 1]] * 513),
    "512_sequences": put(("sequences", "201"), [["drive", 1]] * 512),
    "count_0": put(("sequences", "201"), [["drive", 0]]),
    "count_above_2_40_3309": chain(drop_events("drive"), put(("sequences", "201"), [["drive", 2**40 + 1]])),
    "vector_above_10995_s_3311": put(("patterns", "drive", "vectors", 0), [11000.0, 3.0]),
    "empty_pattern_3306": chain(put(("patterns", "idle"), {"v0": 0.0, "vectors": []}),
                                put(("sequences", "201"), [["drive", 10], ["idle", 1]])),
    "interval_3312": event(0, points=1, interval=2.0),
    "average_3315": chain(event(1, points=1, interval=0.05, average=0.03),
                          put(("patterns", "sense", "vectors"), [[0.04, 0.0]])),
    "average_above_interval_3316": event(1, points=10, interval=1e-8, average=2e-8),
    "event_after_pattern_3313": event(0, points=1000),
    "values_above_memory_3050": put(("sequences", "202"), [["sense", 10_001]]),
    "dc_level_outside_range_3301": dc_program(3.5),
    "dc_level_inside_range": dc_program(2.5),
    "range_event_on_voltage_3314": add_event(kind="range", pattern="drive", event="r", t=1e-6, range="10ma"),
    "range_event_ok": chain(event(1, average=0.0), ONCE_202, add_event(**RANGE, event="r", t=1e-6)),
    "range_events_too_close_3052": chain(event(1, average=0.0), ONCE_202,
                                         *(add_event(**RANGE, event=f"r{i}", t=i * 1e-6) for i in range(3))),
    "range_event_inside_averaging_3314": chain(event(1, points=40, interval=1e-7, average=5e-8), ONCE_202,
                                               add_event(**RANGE, event="r", t=1.2e-7)),
    "range_events_at_one_time": chain(event(1, average=0.0), ONCE_202, add_event(**RANGE, event="r1", t=1e-6),
                                      add_event(**RANGE, event="r2", t=1e-6)),
    "range_event_on_a_repeated_pattern": chain(event(1, average=0.0), add_event(**RANGE, event="r", t=1e-6)),
    "averaging_change_50ns_3051": sense_events(
        {"event": "E1", "t": 1e-6, "points": 1, "interval": 1e-7, "average": 2e-8},
        {"event": "E2", "t": 1.05e-6, "points": 1, "interval": 1e-7, "average": 4e-8}),
    "averaging_change_150ns": sense_events(
        {"event": "E1", "t": 1e-6, "points": 1, "interval": 1e-7, "average": 2e-8},
        {"event": "E2", "t": 1.15e-6, "points": 1, "interval": 1e-7, "average": 4e-8}),
    "overlapping_measure_events": sense_events(
        {"event": "E1", "t": 1e-6, "points": 10, "interval": 1e-7, "average": 1e-7},
        {"event": "E2", "t": 1.2e-6, "points": 10, "interval": 1e-7, "average": 1e-7}),
    "adjacent_measure_events": sense_events(
        {"event": "E1", "t": 1e-6, "points": 10, "interval": 1e-7, "average": 1e-7},
        {"event": "E2", "t": 2e-6, "points": 10, "interval": 1e-7, "average": 1e-7}),
    "off_grid_vector": put(("patterns", "drive", "vectors", 3), [1.0015e-6, 0.0]),
    "off_grid_event_time": event(0, t=5e-9, points=300),
}
"""Program edits of ``rules_factory_v2.wave`` (201 drives and measures its voltage, 202 holds 0 V and measures its
current; the averaging-change and overlap cases are R3 review repros B and C on the 4 us ``sense`` pattern)."""

CODE_CASES: dict[int, tuple[str, str]] = {
    3050: ("values_above_memory_3050", "stored values exceed 4000000"),
    3051: ("averaging_change_50ns_3051", "change the averaging"),
    3052: ("range_events_too_close_3052", "three or more need more than 2 us"),
    3301: ("dc_level_outside_range_3301", "DC level 3.5 V is outside the 3v range"),
    3302: ("pg_10v_range_3302", "error 3302"),
    3303: ("pg_current_3303", "error 3303"),
    3304: ("2049_vectors", "2049 vectors exceed 2048"),
    3305: ("513_sequences_3305", "error 3305"),
    3306: ("empty_pattern_3306", "error 3306"),
    3309: ("count_above_2_40_3309", "error 3309"),
    3310: ("level_outside_range_3310", "error 3310"),
    3311: ("vector_above_10995_s_3311", "error 3311"),
    3312: ("interval_3312", "error 3312"),
    3313: ("event_after_pattern_3313", "after its pattern"),
    3314: ("range_event_on_voltage_3314", "range events need Fast IV current measurement"),
    3315: ("average_3315", "error 3315"),
    3316: ("average_above_interval_3316", "error 3316"),
}
"""Firmware code of the simulator's table -> the case that reaches it and a fragment of R-WG-02's block for it."""

EXEMPT: dict[int, str] = {
    3201: ("a connected Fast IV/PG channel without a sequence: WgfmuDriver.run connects only the channels that have a "
           "sequence, so no plan reaches it (tests/sim/test_sim_wgfmu.py raises it on the bare library)"),
}
"""Firmware codes of the table that no plan can reach, with the reason."""


def rule_blocks(mutate: Callable[[dict[str, Any]], None] | None) -> list[str]:
    cfg, ctx = v2.wgfmu(mutate=mutate) if mutate is not None else v2.wgfmu()
    report = engine(cfg).evaluate(ctx, "plan")
    return [f.message for f in report.findings if f.rule_id == "R-WG-02" and f.severity == "block"]


def instrument_outcome(mutate: Callable[[dict[str, Any]], None] | None, guard_envelope: CompiledEnvelope = WIDE_ENVELOPE
                       ) -> str:
    """``runs``, ``guard: <reason>``, ``library: <code>``, ``values: <ch> <n> of <m>`` (a channel stored fewer values
    than the program counts) or ``warning: <line>`` (a severe library warning) for the program on the simulated
    B1500A."""
    data = wave()
    if mutate is not None:
        mutate(data)
    try:
        program = WaveformProgram.model_validate(data)
    except ValueError as exc:  # the program model itself refuses it (no library call possible)
        return f"model: {exc}"
    st = station(wg_scenario())
    wg = WgfmuDriver(st.wg, OutputGuard(guard_envelope, switches=lab_station().switches), wait=lambda _s: None)
    st.wg.open_session(ADDRESS)
    try:
        wg.load(program)
        if program.dc:
            for ch in sorted(program.dc):
                wg.connect(ch)
            for step in range(program.dc_steps):
                for ch, levels in sorted(program.dc.items()):
                    wg.force_dc(ch, levels[step])
                wg.measure_dc(BOTTOM)
            return "runs"
        block = wg.run()
        assert block.status == "completed"
        severe = [line for line in block.warnings if line.startswith("[severe]")]
        if severe:
            return f"warning: {severe[0]}"
        for ch, trace in sorted(block.traces.items()):
            if len(trace) != program.points(ch):
                return f"values: {ch} {len(trace)} of {program.points(ch)}"
        return "runs"
    except EnvelopeViolation as exc:
        return f"guard: {exc.reason}"
    except WgfmuError as exc:
        return f"library: {exc.wgfmu_code}"
    finally:
        wg.safe_state()
        st.wg.close_session()


@pytest.mark.parametrize("name", sorted(CASES))
def test_r_wg_02_agrees_with_the_guarded_library(name: str) -> None:
    blocks = rule_blocks(CASES[name])
    outcome = instrument_outcome(CASES[name])
    if not blocks:
        assert outcome == "runs", f"R-WG-02 passes {name}, but on the instrument: {outcome}"
    if outcome != "runs":
        assert blocks, f"{name} fails on the instrument ({outcome}) although R-WG-02 lets it through"


def test_the_cases_cover_both_sides() -> None:
    outcomes = {name: instrument_outcome(mutate) for name, mutate in CASES.items()}
    library = {name for name, outcome in outcomes.items() if outcome.startswith("library")}
    assert {"pg_10v_range_3302", "pg_current_3303", "513_sequences_3305", "empty_pattern_3306",
            "level_outside_range_3310", "interval_3312", "event_after_pattern_3313", "average_3315",
            "average_above_interval_3316", "range_events_too_close_3052", "averaging_change_50ns_3051",
            "dc_level_outside_range_3301"} <= library, outcomes
    assert outcomes["overlapping_measure_events"].startswith("warning: [severe]")
    assert outcomes["range_events_at_one_time"].startswith("warning: [severe]")
    assert {name for name, outcome in outcomes.items() if outcome == "runs"} >= {
        "default", "2048_vectors", "512_sequences", "range_event_ok", "averaging_change_150ns",
        "adjacent_measure_events", "dc_level_inside_range", "range_event_on_a_repeated_pattern"}


# -- generated from the simulator's code table ------------------------------------------------------------------------


def test_every_simulator_code_has_a_parity_case_or_a_named_exemption() -> None:
    assert not set(CODE_CASES) & set(EXEMPT)
    assert set(CODE_CASES) | set(EXEMPT) == set(FIRMWARE_CODES), "a code of the simulator's table has no case"
    assert all(len(reason) > 40 for reason in EXEMPT.values())


def raised_codes(module: Any) -> set[int]:
    """Firmware codes (3000-3999) written as integers in ``module``'s source, outside its ``FIRMWARE_CODES`` table."""
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    table = {id(node) for item in ast.walk(tree) if isinstance(item, ast.AnnAssign | ast.Assign)
             and "FIRMWARE_CODES" in ast.unparse(item.targets[0] if isinstance(item, ast.Assign) else item.target)
             for node in ast.walk(item)}
    return {node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and id(node) not in table
            and isinstance(node.value, int) and not isinstance(node.value, bool) and 3000 <= node.value <= 3999}


def test_the_simulator_raises_only_its_tabled_codes() -> None:
    found = raised_codes(sim_wgfmu) | raised_codes(wgfmu_checks)
    assert found and found <= set(FIRMWARE_CODES), sorted(found - set(FIRMWARE_CODES))
    assert {3050, 3201, 3301, 3302, 3311} <= found  # the scan sees both modules


@pytest.mark.parametrize("code", sorted(CODE_CASES))
def test_each_simulator_code_is_reached_by_its_case_and_blocked_by_r_wg_02(code: int) -> None:
    name, fragment = CODE_CASES[code]
    assert instrument_outcome(CASES[name], WIDEST_ENVELOPE) == f"library: {code}"
    blocks = rule_blocks(CASES[name])
    assert any(fragment in message for message in blocks), blocks
