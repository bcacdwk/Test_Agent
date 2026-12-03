"""The fit-window rule (``analysis/common.py``, "Limited rows in a fit window"; knowledge 06
``max_limited_fraction_in_fit``): every window method warns when more limited (``C``/``T``) rows lie inside its fit
window than the criteria allow, stays quiet at or below that fraction, and reads the fraction from the criteria.

Each case builds the method's analytic data twice, clean and with every other row of the analysed curve limited
(``T``: another channel in compliance), so that any fit window holds limited rows between its usable ones."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
import pandas as pd
import pytest

from b1500_test_agent.analysis import common
from b1500_test_agent.analysis.charge_pumping import charge_pumping
from b1500_test_agent.analysis.common import BOLTZMANN_OVER_Q, analysed_rows
from b1500_test_agent.analysis.dataset import RunData, with_trust
from b1500_test_agent.analysis.diode import diode_fit
from b1500_test_agent.analysis.model import CompactModel, compact_model_fit, export_spice_netlist
from b1500_test_agent.analysis.mosfet import (
    gm_max,
    output_metrics,
    subthreshold_swing,
    vth_linear_extrapolation,
    vth_max_gm,
)
from b1500_test_agent.analysis.reliability import sampling_summary
from b1500_test_agent.analysis.resistor import kelvin_resistance, resistance
from b1500_test_agent.models.analysis import ExtractionResult, Quantity, TrustPolicy
from b1500_test_agent.models.recipe import QualityCriteria
from tests.support.analysis_data import (
    VD,
    idvg_table,
    iv_table,
    linear_region_id,
    manifest,
    measured,
    output_family,
    run_of,
    subthreshold_id,
)

pytestmark = pytest.mark.smu

LIMITED = "max_limited_fraction_in_fit"
TOLERANT = QualityCriteria(max_limited_fraction_in_fit=0.9)
VG = np.linspace(-1.0, 3.0, 401)


def every_other(n: int) -> list[str]:
    """Status letters of a curve whose odd rows are limited (``T``)."""
    return ["T" if i % 2 else "N" for i in range(n)]


def statuses(n: int, limited: bool) -> list[str]:
    return every_other(n) if limited else ["N"] * n


def transfer(current: np.ndarray, limited: bool) -> RunData:
    return RunData(manifest(params={"vd": Quantity(value=VD, unit="V")}),
                   idvg_table(VG, current, drain_status=statuses(VG.size, limited)))


def output(limited: bool) -> RunData:
    base = output_family(np.linspace(0.0, 3.0, 301), [1.0, 1.5, 2.0])
    table = iv_table({"drain_V": base["drain_V"], "gate_V": base["gate_V"]}, {"drain_I": base["drain_I"]},
                     status={"drain_I": statuses(len(base), limited)})
    return run_of(table, "mosfet.idvd", kind="smu_stepped")


def contact(limited: bool) -> RunData:
    v = np.linspace(-0.1, 0.1, 21)
    current = v / 1e5 * (1 + 1e-6 * np.random.default_rng(1).standard_normal(v.size)) + 2e-12
    return run_of(iv_table({"a_V": v}, {"a_I": current}, status={"a_I": statuses(v.size, limited)}),
                  "basic.contact_resistor")


def four_wire(limited: bool) -> RunData:
    currents = np.repeat([-0.01, -0.005, 0.005, 0.01], 4)
    v = 1.25 * currents + 30e-6 + 1e-7 * np.random.default_rng(3).standard_normal(currents.size)
    return run_of(iv_table({"a_I": currents}, {"a_V": v}, status={"a_V": statuses(currents.size, limited)}),
                  "resistor.kelvin_4w", kind="smu_spot")


def diode(limited: bool) -> RunData:
    v = np.linspace(-5.0, 0.8, 291)
    ut = BOLTZMANN_OVER_Q * 300.0
    current = np.array([2e-14 * math.expm1(x / (1.08 * ut)) + 1e-11 * x for x in v])
    return run_of(iv_table({"anode_V": v}, {"anode_I": current}, status={"anode_I": statuses(v.size, limited)}),
                  "basic.diode_iv")


def pumping(limited: bool) -> RunData:
    freqs = np.repeat([1e4, 3e4, 1e5, 3e5, 1e6], 6)
    current = 1.6e-13 * freqs * (1 + 1e-3 * np.random.default_rng(5).standard_normal(freqs.size))
    table = iv_table({"freq_hz": freqs, "gate_V": np.full(freqs.size, -1.0)}, {"bulk_I": current},
                     status={"bulk_I": statuses(freqs.size, limited)})
    return run_of(table, "mosfet.charge_pumping", kind="pulse_read")


EKV = CompactModel("ekv", {"vt0": 0.42, "n": 1.3, "beta": 2.0e-3, "theta": 0.2, "lambda": 0.05, "rs": 20.0})


def model_idvg(limited: bool) -> RunData:
    vg = np.round(np.linspace(-1.0, 3.0, 101), 9)
    current = EKV.current(vg, 0.05, 0.0)
    current = current + np.random.default_rng(1).normal(0.0, 1.0, vg.size) * np.sqrt(
        1e-26 + (1e-3 * current) ** 2)
    table = iv_table({"gate_V": vg, "drain_V": np.full(vg.size, 0.05)}, {"drain_I": current},
                     status={"drain_I": statuses(vg.size, limited)})
    return run_of(table, "mosfet.idvg")


def relaxation(limited: bool) -> RunData:
    t = np.linspace(0.05, 40.0, 400)
    y = 1.27e-6 + (1.45e-6 - 1.27e-6) * np.exp(-np.power(t / 4.0, 0.5))
    table = pd.DataFrame({"step": np.arange(t.size), "t_s": t, "drain_I": y,
                          "drain_I_status": statuses(t.size, limited)})
    return RunData(manifest(recipe_id="mosfet.id_t_sampling", kind="smu_sampling", params={}), with_trust(table))


def as_list(found: ExtractionResult | list[ExtractionResult] | object) -> list[ExtractionResult]:
    if isinstance(found, ExtractionResult):
        return [found]
    if isinstance(found, list):
        return found
    return list(found.results)  # type: ignore[attr-defined]  # SpiceExport


@dataclass(frozen=True)
class Case:
    """One window method: its data, the call and the results that rest on a fit window (``fitted``); the others
    (``quiet``) are not window fits and never carry the warning."""

    method: str
    data: Callable[[bool], RunData]
    call: Callable[[RunData, TrustPolicy | None], object]
    fitted: tuple[str, ...]
    quiet: tuple[str, ...] = ()


CASES = (
    Case("vth_linear_extrapolation", lambda lim: transfer(measured(linear_region_id(VG)), lim),
         lambda d, c: vth_linear_extrapolation(d, criteria=c), ("vth",)),
    Case("vth_max_gm", lambda lim: transfer(measured(linear_region_id(VG)), lim),
         lambda d, c: vth_max_gm(d, criteria=c), ("vth",)),
    Case("subthreshold_swing", lambda lim: transfer(subthreshold_id(VG), lim),
         lambda d, c: subthreshold_swing(d, criteria=c), ("ss",)),
    Case("gm_max", lambda lim: transfer(measured(linear_region_id(VG)), lim), lambda d, c: gm_max(d, criteria=c),
         ("gm_max",)),
    Case("output_metrics", output, lambda d, c: output_metrics(d, criteria=c), ("ron", "gds"), ("vd_sat",)),
    Case("resistance", contact, lambda d, c: resistance(d, criteria=c),
         ("resistance", "linearity_r2", "offset_current")),
    Case("kelvin_resistance", four_wire, lambda d, c: kelvin_resistance(d, criteria=c),
         ("resistance", "offset_voltage", "linearity_r2")),
    Case("diode_fit", diode, lambda d, c: diode_fit(d, criteria=c), ("n", "is", "rs")),
    Case("charge_pumping", pumping, lambda d, c: charge_pumping(d, criteria=c), ("qcp", "icp_max")),
    Case("compact_model_fit", model_idvg, lambda d, c: compact_model_fit(d, criteria=c),
         ("vth", "n", "beta", "theta")),
    Case("export_spice_netlist", model_idvg, lambda d, c: export_spice_netlist(d, criteria=c),
         ("rms_rel", "rms_log")),
    Case("sampling_summary", relaxation, lambda d, c: sampling_summary(d, fit="stretched_exp", criteria=c),
         ("tau", "beta", "y_inf"), ("initial", "final", "mean", "std", "drift")),
)


def warned(result: ExtractionResult) -> bool:
    return any(LIMITED in w for w in result.warnings)


@pytest.mark.parametrize("case", CASES, ids=[c.method for c in CASES])
def test_a_window_method_warns_above_the_fraction_and_reads_it_from_the_criteria(case: Case) -> None:
    hits = {r.quantity: r for r in as_list(case.call(case.data(True), None))}
    for quantity in case.fitted:
        result = hits[quantity]
        assert result.outcome == "ok" and warned(result), (quantity, result.outcome, result.error, result.warnings)
        assert result.points_excluded.get("T", 0) > 0 and result.window is not None
        found = next(w for w in result.warnings if LIMITED in w)
        limited, total = (int(n) for n in re.match(r"(\d+) of (\d+) points inside the window", found).groups())
        assert 0.05 < limited / total <= 0.5 and found.endswith(f"{LIMITED} 0.05.")
    for quantity in case.quiet:
        assert not warned(hits[quantity]), (quantity, hits[quantity].warnings)
    tolerant = as_list(case.call(case.data(True), TOLERANT))
    assert {r.quantity for r in tolerant if r.outcome == "ok"} >= set(case.fitted)
    assert not any(warned(r) for r in tolerant)


@pytest.mark.parametrize("case", CASES, ids=[c.method for c in CASES])
def test_a_window_method_on_clean_data_does_not_warn(case: Case) -> None:
    results = as_list(case.call(case.data(False), None))
    assert {r.quantity for r in results if r.outcome == "ok"} >= set(case.fitted)
    assert not any(warned(r) for r in results)


def test_the_documented_window_methods_are_the_tested_ones() -> None:
    """The module docstring of ``common.py`` names the window methods; this suite covers exactly those."""
    paragraph = common.__doc__.split("**Limited rows in a fit window**")[1].split("\n\n")[0]
    listed = paragraph.split("The window\nmethods:")[1].split("Interpolated crossings")[0]
    named = set(re.findall(r"``([a-z_]+)``", listed)) - {"ron", "gds", "fit", "stretched_exp"}
    assert named == {c.method for c in CASES}


def rows_of(levels: list[str]) -> common.Rows:
    x = np.arange(len(levels), dtype=float)
    table = with_trust(pd.DataFrame({"step": np.arange(len(levels)), "a_V": x, "a_I": 1e-6 * (x + 1.0),
                                     "a_I_status": levels}))
    data = run_of(table, "basic.contact_resistor")
    return analysed_rows(data, "a_V", "a_I", QualityCriteria(max_limited_fraction_in_fit=0.25), segment=None)


def test_the_rule_counts_the_rows_inside_the_window_and_needs_more_than_the_fraction() -> None:
    rows = rows_of(["T", "N", "N", "T", "N", "N", "N", "T", "N", "C"])
    assert rows.max_limited == 0.25
    assert rows.limited_warning([1.0, 8.0]) == []  # rows 1..8: 2 of 8 limited = 0.25, not above the fraction
    assert rows.limited_warning(np.array([2.0, 3.0, 5.0])) == []  # rows 2..5: 1 of 4
    assert rows.limited_warning([9.0, 3.0]) == [
        "3 of 7 points inside the window are limited (C/T), above max_limited_fraction_in_fit 0.25."]
    assert rows.limited_warning([0.0, 9.0]) == [
        "4 of 10 points inside the window are limited (C/T), above max_limited_fraction_in_fit 0.25."]
    assert rows.limited_warning([]) == [] and rows.limited_warning([4.0]) == []
