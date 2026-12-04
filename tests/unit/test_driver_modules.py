"""Module specs of ``driver/modules.py`` against the manual tables: SMU limits and envelopes (R-LIM-01), range
codes, and the pulse, SPGU, WGFMU, MFCMU, SCUU and ASU rows with their per-train checks."""

from __future__ import annotations

import pytest

from b1500_test_agent.driver import flex
from b1500_test_agent.driver.modules import (
    ASU_SPEC,
    CMU_SPEC,
    I_RANGE_FULL_SCALE,
    MODULE_SPECS,
    SCUU_SPEC,
    SMU_PULSE_SPECS,
    SPGU_SPEC,
    V_RANGE_FULL_SCALE,
    WGFMU_SPEC,
    module_spec,
    ranging_code,
    violations,
)
from b1500_test_agent.models.measurement import Ranging
from b1500_test_agent.models.sources import PulseTrain
from b1500_test_agent.models.station import MODULE_TYPE_BY_MODEL, SMU_TYPES


def test_every_smu_type_and_the_gndu_have_a_spec() -> None:
    assert set(MODULE_SPECS) == set(SMU_TYPES) | {"GNDU"}
    for model, module_type in MODULE_TYPE_BY_MODEL.items():
        if module_type in SMU_TYPES:
            spec = module_spec(model)
            assert spec.module_type == module_type and model in spec.models
    assert module_spec("HRSMU") is module_spec("B1517A")
    for unknown in ("B1520A", "MFCMU", "WGFMU", "B1530A", "B1525A", "XYZ"):
        with pytest.raises(KeyError):
            module_spec(unknown)


@pytest.mark.parametrize(
    ("name", "max_v", "max_i", "power_w", "slots"),
    [
        ("HPSMU", 200, 1.0, 20, 2),  # UG PDF 60
        ("MPSMU", 100, 0.1, 2, 1),  # UG PDF 63
        ("HRSMU", 100, 0.1, 2, 1),  # UG PDF 69
        ("MCSMU", 30, 0.1, 3, 1),  # UG PDF 67 (DC)
        ("HCSMU", 40, 1.0, 40, 2),  # PG Table 4-9 (DC), Pcomp max 40 W (PDF 569)
        ("HVSMU", 3000, 0.008, 12, 2),  # PG Table 4-12
        ("GNDU", 0, 4.2, 0, 1),  # UG PDF 58
    ],
)
def test_headline_limits(name: str, max_v: float, max_i: float, power_w: float, slots: int) -> None:
    spec = MODULE_SPECS[name]
    assert (spec.max_abs_v, spec.max_abs_i, spec.slots) == (max_v, max_i, slots)
    assert spec.max_power_w == pytest.approx(power_w)
    assert max(v for v, _ in spec.v_source_envelope) == max_v
    assert max(i for _, i in spec.v_source_envelope) == max_i


def test_envelopes_are_monotonic_staircases() -> None:
    for spec in MODULE_SPECS.values():
        for envelope in (spec.v_source_envelope, spec.i_source_envelope):
            levels = [a for a, _ in envelope]
            others = [b for _, b in envelope]
            assert levels == sorted(levels) and others == sorted(others, reverse=True), spec.module_type


@pytest.mark.parametrize(
    ("name", "v", "i", "ok"),
    [
        ("HRSMU", 20, 0.1, True),  # PG Table 4-7: up to 20 V at 100 mA
        ("HRSMU", 20.5, 0.1, False),
        ("HRSMU", 40, 0.05, True),
        ("HRSMU", 40, 0.051, False),
        ("HRSMU", 100, 0.02, True),
        ("HRSMU", -100, -0.02, True),
        ("HRSMU", 100.1, 1e-6, False),
        ("MPSMU", 3.0, 0.02, True),  # the S4 scenario's 20 mA at 3 V is inside the module
        ("MPSMU", 0.0, 0.11, False),
        ("HPSMU", 20, 1.0, True),
        ("HPSMU", 100, 0.125, True),
        ("HPSMU", 150, 0.06, False),
        ("HPSMU", 200, 0.05, True),
        ("MCSMU", 30, 0.1, True),
        ("MCSMU", 31, 0.01, False),
        ("HCSMU", 40, 1.0, True),
        ("HCSMU", 10, 1.5, False),
        ("HVSMU", 1500, 0.008, True),
        ("HVSMU", 2000, 0.008, False),
        ("HVSMU", 3000, 0.004, True),
        ("GNDU", 0, 4.2, True),
        ("GNDU", 0, 4.3, False),
        ("GNDU", 0.1, 0.0, False),
    ],
)
def test_violations_voltage_source(name: str, v: float, i: float, ok: bool) -> None:
    found = violations(MODULE_SPECS[name], v, i)
    assert (found == []) == ok, found
    if not ok:
        assert all(msg.startswith(f"{name}:") for msg in found)


def test_violations_current_source_and_non_finite_values() -> None:
    hr = MODULE_SPECS["HRSMU"]
    assert violations(hr, 100, 0.02, source="I") == []  # PG Table 4-6: 20 mA with Vcomp 100 V
    assert violations(hr, 40, 0.05, source="I") == []
    assert violations(hr, 41, 0.05, source="I") != []
    assert violations(hr, float("nan"), 0.0) != []
    assert violations(hr, 1.0, float("inf")) != []


def test_range_tables_match_the_manual_codes() -> None:
    assert V_RANGE_FULL_SCALE[20] == V_RANGE_FULL_SCALE[11] == 2.0
    assert V_RANGE_FULL_SCALE[2000] == V_RANGE_FULL_SCALE[15] == 200.0
    assert I_RANGE_FULL_SCALE[8] == 1e-12 and I_RANGE_FULL_SCALE[14] == 1e-6 and I_RANGE_FULL_SCALE[19] == 0.1
    assert set(V_RANGE_FULL_SCALE) == flex.V_RANGE_CODES - {0}
    assert set(I_RANGE_FULL_SCALE) == flex.I_RANGE_CODES - {0}
    for spec in MODULE_SPECS.values():
        for rng in spec.v_ranges:
            assert rng.code in flex.V_RANGE_CODES
        for rng in spec.i_ranges:
            assert rng.code in flex.I_RANGE_CODES


@pytest.mark.parametrize(
    ("name", "quantity", "codes"),
    [
        ("HRSMU", "I", [8, *range(9, 20)]),
        ("MPSMU", "I", [8, 9, 10, *range(11, 20)]),
        ("HPSMU", "I", list(range(11, 21))),
        ("MCSMU", "I", list(range(15, 21))),
        ("HCSMU", "I", [*range(15, 21), 22]),
        ("HVSMU", "I", list(range(11, 19))),
        ("HRSMU", "V", [5, 20, 50, 200, 400, 1000]),
        ("HPSMU", "V", [20, 200, 400, 1000, 2000]),
        ("MCSMU", "V", [2, 20, 200, 400]),
        ("HVSMU", "V", [2000, 5000, 15000, 30000]),
    ],
)
def test_module_range_codes_follow_tables_4_2_to_4_5(name: str, quantity: str, codes: list[int]) -> None:
    spec = MODULE_SPECS[name]
    ranges = spec.v_ranges if quantity == "V" else spec.i_ranges
    assert [r.code for r in ranges] == codes


def test_ranging_code_mapping() -> None:
    hr, mp, mc = MODULE_SPECS["HRSMU"], MODULE_SPECS["MPSMU"], MODULE_SPECS["MCSMU"]
    assert ranging_code(hr, Ranging()) == 0
    assert ranging_code(hr, Ranging(quantity="I", mode="limited_auto", range_value=1e-9)) == 11
    assert ranging_code(hr, Ranging(quantity="I", mode="fixed", range_value=1e-11)) == -9
    assert ranging_code(hr, Ranging(quantity="I", mode="fixed", range_value=1e-12), asu=True) == -8
    assert ranging_code(hr, Ranging(quantity="V", mode="fixed", range_value=2.0)) == -20
    assert ranging_code(mp, Ranging(quantity="I", mode="fixed", range_value=0.1)) == -19
    with pytest.raises(ValueError, match="ASU"):
        ranging_code(hr, Ranging(quantity="I", mode="fixed", range_value=1e-12))
    with pytest.raises(ValueError, match="ASU"):
        ranging_code(mp, Ranging(quantity="I", mode="fixed", range_value=1e-11))
    with pytest.raises(ValueError, match="pulse only"):
        ranging_code(mc, Ranging(quantity="I", mode="fixed", range_value=1.0))
    with pytest.raises(ValueError, match="no 0.3 V range"):
        ranging_code(hr, Ranging(quantity="V", mode="fixed", range_value=0.3))
    with pytest.raises(ValueError):
        ranging_code(MODULE_SPECS["GNDU"], Ranging(quantity="I", mode="fixed", range_value=1e-3))


def test_capability_flags() -> None:
    assert {n for n, s in MODULE_SPECS.items() if s.high_resolution_adc} == {"HPSMU", "MPSMU", "HRSMU"}
    assert {n for n, s in MODULE_SPECS.items() if 4 in s.cmm_modes} == {"MCSMU", "HCSMU", "HVSMU"}
    assert all(spec.sources and spec.envelope_source for spec in MODULE_SPECS.values())


def spgu_train(**changes: object) -> PulseTrain:
    data: dict[str, object] = {"base_v": 0.0, "peak_v": 4.0, "width_s": 1e-6, "period_s": 1e-4, "count": 1000,
                               "load_ohm": 1e6}
    data.update(changes)
    return PulseTrain.model_validate(data)


def test_spec_values_from_the_manuals() -> None:
    assert (SPGU_SPEC.output_ohm, SPGU_SPEC.max_open_v, SPGU_SPEC.max_matched_v) == (50.0, 40.0, 20.0)
    assert SPGU_SPEC.period_s == (2e-8, 10.0) and SPGU_SPEC.transition_s == (8e-9, 0.4)
    assert SPGU_SPEC.load_ohm == (0.1, 1e6) and SPGU_SPEC.count == (1, 1_000_000)
    assert SMU_PULSE_SPECS["HRSMU"].width_s == (5e-4, 2.0) and SMU_PULSE_SPECS["MPSMU"].period_s == (5e-3, 5.0)
    assert (WGFMU_SPEC.max_vectors, WGFMU_SPEC.max_sequences, WGFMU_SPEC.max_points) == (2048, 512, 4_000_000)
    assert WGFMU_SPEC.grid_s == 1e-8 and WGFMU_SPEC.force_ranges["-10v"] == (-10.0, 0.0)
    assert sorted(WGFMU_SPEC.current_ranges.values()) == [1e-6, 1e-5, 1e-4, 1e-3, 1e-2]
    assert (CMU_SPEC.f_hz, CMU_SPEC.ac_vrms, CMU_SPEC.max_dc_v) == ((1e3, 5e6), (0.01, 0.25), 25.0)
    assert SCUU_SPEC.ssp_resets_smu and ASU_SPEC.lowest_range_a == 1e-12
    assert MODULE_SPECS["GNDU"].max_abs_i == 4.2


def test_module_spec_refuses_non_dc_modules() -> None:
    for name in ("MFCMU", "HVSPGU", "WGFMU", "B1525A"):
        with pytest.raises(KeyError):
            module_spec(name)


def test_every_row_cites_the_manual() -> None:
    for text in (*SPGU_SPEC.sources, *WGFMU_SPEC.sources, CMU_SPEC.source, SCUU_SPEC.source, ASU_SPEC.source,
                 *(s.source for s in SMU_PULSE_SPECS.values())):
        assert text.split()[0] in {"PG", "UG", "WG", "WG5"} and " p" in text


@pytest.mark.spgu
@pytest.mark.parametrize(
    ("changes", "fragment"),
    [
        ({}, None),
        ({"peak_v": 41.0}, "SPV range"),
        ({"peak_v": 4.0005}, "1 mV"),
        ({"period_s": 1.5e-8, "width_s": 1e-8}, "period"),
        ({"period_s": 1.000005e-4}, "10 ns resolution"),
        ({"width_s": 9.99999e-5}, "period - 10 ns"),
        ({"width_s": 1.001e-6}, "resolution"),
        ({"delay_s": 9.999e-5}, "delay"),
        ({"lead_s": 0.5}, "leading time"),
        ({"trail_s": 3e-9}, "trailing time"),
        ({"lead_s": 9e-9}, "resolution"),
        ({"width_s": 1e-8}, "error 2111"),
        ({"width_s": 9.99e-5, "trail_s": 2e-7}, "error 2112"),
        ({"count": None, "duration_s": 5e7}, "duration"),
        ({"count": None, "duration_s": 1.000000005e-3}, "duration"),
        ({"load_ohm": 0.05}, "SER load"),
    ],
)
def test_spgu_train_problems(changes: dict[str, object], fragment: str | None) -> None:
    problems = SPGU_SPEC.train_problems(spgu_train(**changes))
    if fragment is None:
        assert problems == []
    else:
        assert problems and any(fragment in p.message for p in problems), problems


@pytest.mark.parametrize(
    ("module", "changes", "fragment"),
    [
        ("HRSMU", {}, None),
        ("HRSMU", {"width_s": 4e-4}, "outside"),
        ("HRSMU", {"width_s": 1.05e-3}, "resolution"),
        ("MCSMU", {"width_s": 1e-5}, None),
        ("HRSMU", {"period_s": 6.0, "width_s": 1.0}, "outside"),
        ("HRSMU", {"width_s": 0.2, "period_s": 0.205}, "width + 10 ms"),
        ("HRSMU", {"lead_s": 1e-6}, "transition"),
        ("HRSMU", {"load_ohm": 50.0}, "SER"),
        ("HRSMU", {"delay_s": 2e-3}, "trigger delay"),
    ],
)
def test_smu_pulse_problems(module: str, changes: dict[str, object], fragment: str | None) -> None:
    data: dict[str, object] = {"base_v": 0.0, "peak_v": 1.0, "width_s": 1e-3, "period_s": 1e-2, "count": 10}
    data.update(changes)
    problems = SMU_PULSE_SPECS[module].train_problems(PulseTrain.model_validate(data))
    assert (problems == []) if fragment is None else any(fragment in p.message for p in problems), problems


@pytest.mark.wgfmu
def test_wgfmu_ranges_by_mode_and_train_grid() -> None:
    assert WGFMU_SPEC.range_bounds("fastiv", "10v") == (0.0, 10.0)
    assert WGFMU_SPEC.range_bounds("pg", "auto") == (-5.0, 5.0)
    assert WGFMU_SPEC.range_bounds("pg", "3v") == (-3.0, 3.0)
    ok = PulseTrain(base_v=0, peak_v=3, width_s=1e-7, period_s=1e-6, count=10)
    assert WGFMU_SPEC.train_problems(ok) == []
    bad = PulseTrain(base_v=0, peak_v=11, width_s=1.5e-8, period_s=1e-6, count=10, load_ohm=50)
    messages = " | ".join(p.message for p in WGFMU_SPEC.train_problems(bad))
    assert "10 V" in messages and "10 ns grid" in messages and "SER" in messages
