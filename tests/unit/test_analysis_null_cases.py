"""Null cases of the analysis gates: data from which a method must not report a confident value (review items T04,
T05, T31, T32, T33, T47, T48, T95; reviewer R4's repros). Every method is tested where it must refuse, not only where
it works: a noise-floor oxide reads no breakdown, an open device gives no threshold, a fine noisy sweep gives no
sub-thermionic swing without a warning, a compliance stop is "limited" (not "untrusted"), a floor Ioff is never
exact, an open probe with few points is open, and the HCI read shifts by linear extrapolation need no drain bias.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from b1500_test_agent.analysis import mosfet
from b1500_test_agent.analysis.dataset import RunData, with_trust
from b1500_test_agent.analysis.quality import assess_quality
from b1500_test_agent.analysis.registry import primary_columns, run_method
from b1500_test_agent.analysis.reliability import JUMP_PERSIST, time_to_breakdown
from b1500_test_agent.models.analysis import ExtractionResult, QualityReport, Quantity
from tests.support.analysis_data import ekv_like_id, idvg_table, iv_table, linear_region_id, manifest, run_of
from tests.support.lab_fixtures import lwp_dir, real_idvg_run

TRANSFER = ("vth_linear_extrapolation", "vth_max_gm", "vth_constant_current", "subthreshold_swing", "gm_max",
            "ion_ioff")
VG61 = np.round(np.linspace(-2.0, 2.0, 61), 3)


def first(results: ExtractionResult | list[ExtractionResult]) -> ExtractionResult:
    return results[0] if isinstance(results, list) else results


def transfer_run(vg: np.ndarray, drain_i: np.ndarray, vd: float = 0.1) -> RunData:
    return RunData(manifest(params={"vd": Quantity(value=vd, unit="V")}), idvg_table(vg, drain_i))


def tddb_run(currents: np.ndarray, *, status: list[str] | None = None, dt: float = 0.5) -> RunData:
    t = np.arange(1, currents.size + 1) * dt
    table = pd.DataFrame({"step": np.arange(t.size), "t_s": t, "gate_V": 3.0, "gate_I": currents,
                          "gate_I_status": status or ["N"] * t.size})
    return RunData(manifest(recipe_id="reliability.tddb_cvs", kind="smu_sampling", params={}), with_trust(table))


# -- T04: time_to_breakdown on a noise floor ------------------------------------------------------------------------


def test_a_healthy_oxide_at_the_noise_floor_reads_no_breakdown() -> None:
    """R4 tbd.py: 2,000-sample constant-voltage stress records of a film whose leakage sits at the SMU floor (mean
    20 fA, sigma 50 fA) gave 50/50 false breakdowns (a median of five |noise| samples far below sigma made a 2-3 sigma
    sample a "10x jump"). Now none, each a right-censored life with the reason named."""
    for seed in range(50):
        rng = np.random.default_rng(seed)
        result = time_to_breakdown(tddb_run(rng.normal(2e-14, 5e-14, 2000)))
        assert result.outcome == "ok" and result.classification == "no_breakdown" and result.bound == "lower", seed
        assert any("noise floor over the whole record" in w for w in result.warnings), seed


@pytest.mark.parametrize(("sigma", "lsb"), [(1e-13, 5e-14), (3e-15, 1e-15), (5e-15, 1e-15), (1e-14, 1e-15)])
def test_a_quantized_noise_floor_reads_no_breakdown(sigma: float, lsb: float) -> None:
    """The same on a fixed range (readings quantized to ``lsb``; R4: 24/50 and 50/50 false breakdowns)."""
    for seed in range(50):
        rng = np.random.default_rng(seed)
        readings = np.round(rng.normal(0.0, sigma, 2000) / lsb) * lsb
        assert time_to_breakdown(tddb_run(readings)).classification == "no_breakdown", seed


def test_a_hard_breakdown_below_the_compliance_is_still_found() -> None:
    """A noisy floor, then a persistent jump to 1 nA at sample 1,200: breakdown there (criterion 2), with the
    reference level and the noise scale it was judged against."""
    rng = np.random.default_rng(4)
    currents = rng.normal(2e-14, 5e-14, 2000)
    currents[1200:] = 1e-9 + rng.normal(0.0, 1e-11, 800)
    result = time_to_breakdown(tddb_run(currents))
    assert result.classification == "breakdown" and result.fit["criterion"] == 2.0
    assert result.value == pytest.approx(1201 * 0.5) and result.fit["noise_a"] == pytest.approx(5e-14, rel=0.3)
    assert result.fit["i_ref_a"] < 1e-13


def test_a_spike_is_no_breakdown_and_a_jump_needs_to_persist() -> None:
    """A leaking film (a clear current, not noise-dominated) with a single 100x spike: no breakdown; the same jump
    held for ``JUMP_PERSIST`` samples is one."""
    rng = np.random.default_rng(5)
    base = 1e-10 * (1 + 0.5 * np.linspace(0, 1, 400)) + rng.normal(0.0, 1e-13, 400)
    spike = base.copy()
    spike[200] = 1e-8
    assert time_to_breakdown(tddb_run(spike)).classification == "no_breakdown"
    held = base.copy()
    held[200:200 + JUMP_PERSIST] = 1e-8
    found = time_to_breakdown(tddb_run(held))
    assert found.classification == "breakdown" and found.value == pytest.approx(201 * 0.5)
    late = base.copy()
    late[-1] = 1e-8  # the record ends before the jump can persist
    unconfirmed = time_to_breakdown(tddb_run(late))
    assert unconfirmed.classification == "no_breakdown" and any("not confirmed" in w for w in unconfirmed.warnings)


def test_a_fixed_range_record_of_exact_zeros_works_like_an_auto_ranged_one() -> None:
    """Fixed ranging: exact zeros with single-digit flickers is no breakdown, even a flicker held for three samples
    (judged against the reading resolution); a jump from exact zeros to a persistent current is one."""
    lsb = 1e-12
    zeros = np.zeros(1000)
    zeros[[100, 400, 401, 402, 700]] = [lsb, lsb, lsb, 2 * lsb, -lsb]
    assert time_to_breakdown(tddb_run(zeros)).classification == "no_breakdown"
    broken = np.zeros(1000)
    broken[600:] = 5e-9 + np.round(np.random.default_rng(6).normal(0.0, 3e-11, 400) / lsb) * lsb
    result = time_to_breakdown(tddb_run(broken))
    assert result.classification == "breakdown" and result.value == pytest.approx(601 * 0.5)


# -- T05: an open device gives no threshold -------------------------------------------------------------------------


def test_an_open_device_read_as_exact_zeros_gives_no_threshold() -> None:
    """R4 zero.py: a 61-point open device on a coarse fixed range (exact zeros, three one-digit flickers) gave Vth
    0.957 V ok (sigma = 0 was "noise-free"). Now every transfer method refuses: the noise is not estimable."""
    current = np.zeros(61)
    current[[20, 41, 42]] = [1e-11, 1e-11, 2e-11]
    data = transfer_run(VG61, current)
    for name in TRANSFER:
        result = first(run_method(name, data))
        assert result.outcome == "refused" and result.value is None, name
        assert "not estimable" in (result.error or ""), name
    report = run_method("quality_report", data)
    assert isinstance(report, QualityReport) and report.verdict == "limited" and report.noise_floor == ["drain_I"]


def test_an_open_device_with_a_settling_transient_gives_no_threshold() -> None:
    """R4 synth_transfer.py: the same open device with a 3 pA transient at the sweep start (the real lab curve starts
    2.35, 0.8, 0.25 pA) passed the SNR test (53) and gave Vth -0.61 V ok. Its |Id| rises only about one decade above
    the floor of its off branch: no Vth, no gm, no Ion/Ioff."""
    rng = np.random.default_rng(1)
    k = np.arange(61)
    current = 3e-12 * np.exp(-k / 2.0) + np.round(rng.normal(0.0, 7e-14, 61) / 5e-14) * 5e-14
    data = transfer_run(VG61, current)
    for name in TRANSFER:
        result = first(run_method(name, data))
        assert result.outcome == "refused" and "decade(s) above its noise floor" in (result.error or ""), name
    assert first(mosfet.vth_constant_current(data, i_crit_a=1e-12)).outcome == "refused"


def test_a_settling_transient_on_a_real_device_is_warned_and_its_ioff_is_a_bound() -> None:
    """The lab curve (2.35 pA at the first point, decaying into the 0.1 pA floor): Vth unchanged, every transfer
    result warns about the transient, Ioff is an upper bound (was 2.35 pA exact, ratio 1.8e5 exact)."""
    data = real_idvg_run()
    vth = first(mosfet.vth_linear_extrapolation(data))
    assert vth.outcome == "ok" and vth.value == pytest.approx(0.3489, abs=2e-3)
    assert any("settling transient" in w for w in vth.warnings)
    _, ioff, ratio = mosfet.ion_ioff(data)
    assert ioff.bound == "upper" and ioff.value == pytest.approx(2.35e-12) and ratio.bound == "lower"
    assert any("noise floor" in w for w in ioff.warnings)


# -- T31: subthreshold swing ----------------------------------------------------------------------------------------


def test_the_subthreshold_swing_is_unbiased_on_a_fine_noisy_sweep() -> None:
    """R4 ss_mc.py: truth 70 mV/dec, 2 mV steps, 2 % noise: the minimum over 5-point windows had median 57.0 and
    33/40 seeds below the 59.5 mV/dec thermionic limit, silently. The decade window: median within 10 % of the
    truth, and no value below the limit without a warning."""
    vg = np.arange(-0.5, 1.5, 0.002)
    truth = 1e-12 * 10 ** ((vg + 0.5) / 0.070)
    truth = 1 / (1 / truth + 1 / 1e-5)
    values = []
    for seed in range(40):
        rng = np.random.default_rng(seed)
        noisy = truth * (1 + rng.normal(0.0, 0.02, truth.size)) + rng.normal(0.0, 2e-14, truth.size)
        result = mosfet.subthreshold_swing(transfer_run(vg, noisy, vd=0.05))
        assert result.outcome == "ok" and result.fit["decades"] >= 1.0, seed
        assert result.value >= 59.5 or any("thermionic limit" in w for w in result.warnings), seed
        values.append(result.value)
    assert float(np.median(values)) == pytest.approx(70.0, rel=0.10)


def test_a_sub_thermionic_swing_is_warned_about() -> None:
    """An ideal 40 mV/dec curve (impossible for a thermionic MOSFET at 300 K): reported with the warning and the
    limit in ``fit``; at 77 K the limit is 15.3 mV/dec and the same value is plausible."""
    vg = np.linspace(-0.5, 1.5, 401)
    current = 1 / (1 / (1e-12 * 10 ** ((vg + 0.5) / 0.040)) + 1 / 1e-5)
    data = transfer_run(vg, current + np.random.default_rng(2).normal(0.0, 1e-15, vg.size), vd=0.05)
    room = mosfet.subthreshold_swing(data)
    assert room.value == pytest.approx(40.0, rel=0.02)
    assert room.fit["thermionic_limit_mv"] == pytest.approx(59.52, abs=0.01)
    assert any("below the thermionic limit" in w for w in room.warnings)
    cold = mosfet.subthreshold_swing(data, temperature_k=77.0)
    assert cold.fit["thermionic_limit_mv"] == pytest.approx(15.28, abs=0.01) and not cold.warnings


# -- T32 / T95: the quality verdict ---------------------------------------------------------------------------------


def test_a_compliance_stop_is_limited_and_the_short_is_a_result() -> None:
    """R4 short.py: a 10 Ohm contact check aborting at its first point: quality said "untrusted (95 %)" while
    ``resistance`` classified the short. Now: verdict ``limited`` ("compliance stop"), the 20 dummy rows counted as
    aborted, and ``resistance`` ok, short."""
    v = np.linspace(-0.1, 0.1, 21)
    i = np.full(21, 199.999e99)
    i[0] = 1e-3
    status = ["C"] + ["V"] * 20
    data = run_of(iv_table({"a_V": v}, {"a_I": i}, status={"a_I": status}), "basic.contact_resistor")
    report = run_method("quality_report", data)
    assert isinstance(report, QualityReport) and report.verdict == "limited" and report.aborted == 20
    assert report.fractions["untrusted"] == 0.0 and any("Compliance stop" in w for w in report.warnings)
    [short] = run_method("resistance", data)
    assert (short.outcome, short.bound, short.classification) == ("ok", "upper", "short")
    genuine = run_of(iv_table({"a_V": v}, {"a_I": v / 10.0}, status={"a_I": ["N"] * 10 + ["V"] + ["N"] * 10}),
                     "basic.contact_resistor")
    assert assess_quality(genuine).verdict == "untrusted"  # an overflow without a compliance stop stays untrusted


def test_a_pure_noise_response_is_not_quality_ok() -> None:
    """R4-9: the analysed response at its noise floor (an open drain) read "quality ok" next to refused
    extractions. The run's analysed response (``primary_columns``) at the floor makes it ``limited``."""
    noise = 1e-11 * np.random.default_rng(11).standard_normal(VG61.size)
    data = transfer_run(VG61, noise)
    report = run_method("quality_report", data)
    assert isinstance(report, QualityReport) and report.verdict == "limited" and report.noise_floor == ["drain_I"]
    healthy = transfer_run(VG61, ekv_like_id(VG61) + 1e-13 * np.random.default_rng(3).standard_normal(61))
    assert run_method("quality_report", healthy).verdict == "ok"  # type: ignore[union-attr]


@pytest.mark.parametrize(("recipe_id", "kind", "expected"), [
    ("mosfet.idvg", "smu_staircase", ["drain_I"]),
    ("mosfet.gate_leakage", "smu_staircase", []),  # leakage at the floor is a result, not a red flag
    ("generic.smu_staircase", "smu_staircase", []),  # a generic run has no defined response
    ("mosfet.id_t_sampling", "smu_sampling", []),
])
def test_the_analysed_response_follows_the_recipe(recipe_id: str, kind: str, expected: list[str]) -> None:
    data = RunData(manifest(recipe_id=recipe_id, kind=kind), idvg_table(VG61, ekv_like_id(VG61)))
    assert primary_columns(data) == expected


# -- T33: HCI reads by linear extrapolation -------------------------------------------------------------------------


def test_hci_threshold_shifts_by_linear_extrapolation_need_no_drain_bias() -> None:
    """R4 hci.py: ``degradation_vs_time`` with ``vth_method: linear_extrapolation`` on a ``reliability.hci`` run (read
    bias parameter ``vd_read``) raised "pass vd=" for an option that does not exist. The reads now keep their Vd/2,
    which cancels in the shift: the power law of the shifts 10, 20, 40, 80 mV comes out."""
    rows: list[dict[str, object]] = []
    step = 0
    vg = np.linspace(-0.2, 1.5, 35)
    for cycle, (t, shift) in enumerate([(0, 0.0), (10, 0.01), (100, 0.02), (1000, 0.04), (10000, 0.08)]):
        if cycle:
            rows.append({"step": step, "t_s": float(t), "cycle": cycle, "phase": "stress", "gate_V": 2.0,
                         "drain_I": 1e-3, "drain_I_status": "N"})
            step += 1
        for v, i in zip(vg, linear_region_id(vg, vth=0.4 + shift, vd=0.05), strict=True):
            rows.append({"step": step, "t_s": float(t), "cycle": cycle, "phase": "read", "gate_V": float(v),
                         "drain_I": float(i), "drain_I_status": "N"})
            step += 1
    params = {"vd_read": Quantity(value=0.05, unit="V"), "vg_read": Quantity(value=1.5, unit="V")}
    data = RunData(manifest(recipe_id="reliability.hci", kind="stress_measure", params=params),
                   with_trust(pd.DataFrame(rows)))
    found = {r.quantity: r for r in run_method("degradation_vs_time", data,
                                               {"quantity": "vth", "vth_method": "linear_extrapolation"})}
    assert found["delta"].outcome == "ok" and found["delta"].value == pytest.approx(0.08, abs=1e-6)
    assert found["m"].value == pytest.approx(np.log10(2.0), abs=1e-3)


# -- T47: Ioff at the end of a floor --------------------------------------------------------------------------------


def test_an_ioff_on_the_noise_floor_is_never_exact() -> None:
    """R4 floor_dbg.py: a 0.1 pA Gaussian floor at ``v_off`` (200 seeds): 29 Ioff were "exact" (a 9-point window
    smooth by chance, or a noise estimate from 7 samples), some at 0.3 sigma. The whole off branch decides now."""
    vg = np.linspace(-1.0, 3.0, 101)
    for seed in range(200):
        rng = np.random.default_rng(seed)
        data = transfer_run(vg, ekv_like_id(vg, vth=0.42, vd=0.05) + rng.normal(0.0, 1e-13, vg.size), vd=0.05)
        ion, ioff, ratio = mosfet.ion_ioff(data)
        assert ioff.bound == "upper" and ioff.value >= 1e-13 and ratio.bound == "lower", seed
        assert ion.bound == "exact", seed


# -- T48: an open probe with few points -----------------------------------------------------------------------------


@pytest.mark.parametrize("points", [5, 6])
def test_an_open_probe_with_few_points_is_open(points: int) -> None:
    """R4: a 5-point open probe (+-0.1 V, 50 fA noise) "failed: not a resistor (check the wiring)", a 6-point one was
    an exact 1.6 TOhm. Without a noise estimate (fewer than 7 points) the slope is judged against its standard error:
    open, with a lower bound."""
    rng = np.random.default_rng(3)
    v = np.linspace(-0.1, 0.1, points)
    data = run_of(iv_table({"a_V": v}, {"a_I": rng.normal(0.0, 5e-14, points)}), "basic.contact_resistor")
    result = run_method("resistance", data)[0]
    assert (result.outcome, result.bound, result.classification) == ("ok", "lower", "open")
    assert result.value > 1e9
    resistor = run_of(iv_table({"a_V": v}, {"a_I": v / 1e3 + rng.normal(0.0, 5e-14, points)}), "basic.contact_resistor")
    found = run_method("resistance", resistor)[0]
    assert found.classification == "in_range" and found.value == pytest.approx(1e3, rel=1e-6)


# -- the lab's own curves -------------------------------------------------------------------------------------------


def test_the_lab_curves_keep_their_threshold_and_the_open_probes_stay_refused() -> None:
    """R4's six lab CSVs (read-only ``lwp/``, present on the developer machine only): the two device curves keep Vth
    0.349/0.382 V and 0.396/0.428 V (linear extrapolation / maximum gm change), the four open probes stay refused."""
    files = sorted(lwp_dir().glob("*IdVg*.csv")) if lwp_dir().is_dir() else []
    if len(files) != 6:
        pytest.skip("the lab's lwp/matlab_B1500 CSVs are not on this machine")
    device = {"IdVg_test_20251001_163657.csv": (0.3489, 0.3821), "IdVg_test_20251001_163736.csv": (0.3955, 0.4278)}
    for path in files:
        table = pd.read_csv(path, comment="%")
        data = transfer_run(table["V_G"].to_numpy(), table["I_D"].to_numpy())
        lin = mosfet.vth_linear_extrapolation(data)
        max_gm = mosfet.vth_max_gm(data)
        if path.name in device:
            assert (lin.value, max_gm.value) == pytest.approx(device[path.name], abs=1e-3), path.name
        else:
            assert lin.outcome == max_gm.outcome == "refused", path.name
