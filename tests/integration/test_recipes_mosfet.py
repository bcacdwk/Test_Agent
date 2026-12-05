"""``mosfet.idvd`` and ``mosfet.gate_leakage`` on ``nmos_basic`` (pin map ``mosfet-4t``) recover the model truth;
on the damaged scenarios ``open_drain_noisy`` (S7) and ``gd_short`` no Vth method reports a valid value and the
gate-leakage check flags the gate-drain short through the compliance."""

from __future__ import annotations

import itertools

import numpy as np
import pandas as pd
import pytest

from b1500_test_agent.analysis import load_run, run_method, with_trust
from b1500_test_agent.analysis.dataset import RunData
from b1500_test_agent.config import load_config
from b1500_test_agent.models.analysis import ExtractionResult
from b1500_test_agent.models.run import RunSummary
from b1500_test_agent.transport.sim.devices import Circuit
from b1500_test_agent.transport.sim.devices.mosfet import MosfetEkv
from tests.support.world import IDVG, World, plan, run

pytestmark = pytest.mark.smu

IDVD = {"recipe_id": "mosfet.idvd", "pin_map": "mosfet-4t", "dut_profile": "nmos-generic"}
LEAK = {"recipe_id": "mosfet.gate_leakage", "pin_map": "mosfet-4t", "dut_profile": "nmos-generic"}
VTH_METHODS = ("vth_linear_extrapolation", "vth_constant_current", "vth_max_gm")


def run_on(world: World, scenario: str, request: dict[str, str], **params: object) -> RunSummary:
    world.use_scenario(scenario)
    executor = world.executor()
    record = plan(executor, **request, params=params)
    assert record.tier == "ok", record.rules.findings
    return run(executor, record.plan_id)


def by_quantity(results: list[ExtractionResult]) -> dict[str, ExtractionResult]:
    return {r.quantity: r for r in results}


def model(world: World) -> MosfetEkv:
    device = Circuit(load_config(world.paths).sim_scenario).devices["dut"]  # type: ignore[arg-type]
    assert isinstance(device, MosfetEkv)
    return device


# -- mosfet.idvd -----------------------------------------------------------------------------------------------------


@pytest.mark.sim_truth("mosfet.idvd")
def test_idvd_output_metrics_match_the_model(world: World) -> None:
    result = run_on(world, "nmos_basic", IDVD)
    assert result.ok and result.outcome == "completed" and result.quality_verdict == "ok", result.message
    assert result.status_counts == {"N": 1010}  # 5 curves x 101 points x (drain, gate)
    data = load_run(result.run_id, data_root=world.data)
    levels = data.table["gate_V"].unique().tolist()
    assert levels == [0.5, 0.75, 1.0, 1.25, 1.5]
    found = by_quantity(result.analyses)
    assert set(found) == {"ron", "gds", "vd_sat"} and found["ron"].fit["step_v"] == 1.5  # the strongest drive

    device = model(world)
    vd = data.table["drain_V"].unique()
    noiseless = pd.DataFrame({
        "step": np.arange(vd.size * len(levels)),
        "drain_V": np.tile(vd, len(levels)),
        "gate_V": np.repeat(levels, vd.size),
        "drain_I": [device.channel_current(vg, v) for vg in levels for v in vd],
        "drain_I_status": "N",
    })
    reference = by_quantity(run_method("output_metrics", RunData(data.manifest, with_trust(noiseless))))
    step = float(vd[1] - vd[0])
    h = 1e-4
    for vg in levels:
        key = f"gate_V={vg:g}"
        ron, gds, vd_sat = (found[q].fit[key] for q in ("ron", "gds", "vd_sat"))
        assert ron == pytest.approx(reference["ron"].fit[key], rel=0.01), vg
        assert gds == pytest.approx(reference["gds"].fit[key], rel=0.15), vg
        assert vd_sat == pytest.approx(reference["vd_sat"].fit[key], abs=step), vg
        if vg >= 1.0:  # strong inversion: the extractors agree with the analytic model quantities
            g0 = (device.channel_current(vg, h) - device.channel_current(vg, -h)) / (2 * h)
            centre = 3.0 - 0.1 * 3.0
            g_sat = (device.channel_current(vg, centre + h) - device.channel_current(vg, centre - h)) / (2 * h)
            dense = np.linspace(0.0, 3.0, 3001)
            gd = np.gradient([device.channel_current(vg, v) for v in dense], dense)
            onset = float(dense[int(np.argmax(gd <= 0.1 * gd[0]))])
            assert ron == pytest.approx(1 / g0, rel=0.02), vg
            assert gds == pytest.approx(g_sat, rel=0.15), vg
            assert vd_sat == pytest.approx(onset, abs=0.03), vg
    family = [found["ron"].fit[f"gate_V={v:g}"] for v in levels]
    assert all(b < a for a, b in itertools.pairwise(family))  # more gate drive, lower on-resistance


# -- mosfet.gate_leakage ---------------------------------------------------------------------------------------------


@pytest.mark.sim_truth("mosfet.gate_leakage")
def test_gate_leakage_matches_the_model_and_passes(world: World) -> None:
    result = run_on(world, "nmos_basic", LEAK)
    assert result.ok and result.outcome == "completed" and result.quality_verdict == "ok", result.message
    assert result.status_counts == {"N": 62}
    [leakage] = result.analyses
    g = model(world).params.gate_leak_s
    assert leakage.quantity == "leakage" and leakage.fit["v"] == 1.5 and leakage.bound == "exact"
    assert leakage.value == pytest.approx(g * 1.5, rel=0.10)  # D and S at 0 V: Ig = g/2 Vg + g/2 Vg
    assert leakage.classification == "pass" and leakage.fit["limit_a"] == 1e-9
    data = load_run(result.run_id, data_root=world.data)
    assert data.measured_columns == ["gate_I", "drain_I"] and data.source_columns == ["gate_V"]
    plan_record = data.manifest.plan
    assert plan_record.binding.roles["gate"].module_type == "HRSMU"  # R-PIN-01 low_current
    assert plan_record.binding.roles["drain"].channel == 3 and plan_record.binding.roles["gate"].channel == 4


def test_gate_leakage_flags_the_gate_drain_short_by_compliance(world: World) -> None:
    result = run_on(world, "gd_short", LEAK)
    # a compliance stop: the dummy rows after the automatic abort carry no data (verdict limited, not untrusted)
    assert result.ok and result.outcome == "completed_with_flags" and result.quality_verdict == "limited"
    assert result.status_counts["C"] == 1
    [leakage] = result.analyses
    assert (leakage.outcome, leakage.bound, leakage.classification) == ("ok", "lower", "fail")
    assert leakage.value == pytest.approx(1e-7, rel=0.01) and leakage.fit["v_compliance"] == pytest.approx(0.1)
    assert leakage.points_excluded.get("aborted", 0) > 0


def test_gate_leakage_on_an_mpsmu_gate_is_blocked(world: World) -> None:
    """R-PIN-01 low_current: a pin map that puts the gate on an MPSMU cannot run the gate-leakage recipe."""
    world.write_config("pinmaps/mosfet-mp.yaml", {"certainty": "verified", "terminals": {
        "gate": 1, "drain": 3, "source": "GNDU", "bulk": "GNDU"}})
    executor = world.executor()
    record = plan(executor, **{**LEAK, "pin_map": "mosfet-mp"})
    assert record.tier == "blocked"
    assert any(f.rule_id == "R-PIN-01" and "low_current" in f.message for f in record.rules.findings)


# -- damaged devices: never a valid Vth ------------------------------------------------------------------------------


@pytest.mark.parametrize("scenario", ["open_drain_noisy", "gd_short"])
def test_no_vth_method_reports_a_value_on_a_damaged_device(world: World, scenario: str) -> None:
    result = run_on(world, scenario, IDVG)
    assert result.outcome == "completed_with_flags"
    assert [a.outcome for a in result.analyses] == ["refused"]
    data = load_run(result.run_id, data_root=world.data)
    criteria = world.executor().registry().get("mosfet.idvg").quality
    for method in (*VTH_METHODS, "subthreshold_swing", "gm_max"):
        [extracted] = run_method(method, data, criteria=criteria)
        assert extracted.outcome == "refused" and extracted.value is None, method
        expected = "noise-dominated" if scenario == "open_drain_noisy" else "untrusted"
        assert expected in extracted.error, method


# -- irange: limited auto ranging from a recipe enum (PG p337 (4-19) Table 4-3) ---------------------------------------


def test_irange_auto_is_the_plain_plan_and_a_range_token_sets_limited_auto(world: World) -> None:
    """``auto`` (the default) sends no ``RI``, exactly as a recipe without ``irange``; ``1na`` on the drain sends
    ``RI 3,11`` (1 nA limited auto) and leaves the gate auto-ranged; the run completes with every point ``N``."""
    world.use_scenario("nmos_basic")
    executor = world.executor()
    plain = plan(executor, **IDVG)
    auto = plan(executor, **IDVG, params={"irange_drain": "auto", "irange_gate": "auto"})
    assert plain.tier == auto.tier == "ok"
    assert auto.flex_preview == plain.flex_preview and not any(line.startswith("RI ") for line in plain.flex_preview)
    limited = plan(executor, **IDVG, params={"irange_drain": "1na"})
    assert limited.tier == "ok", limited.rules.findings
    assert [line for line in limited.flex_preview if line.startswith("RI ")] == ["RI 3,11"]
    result = run(executor, limited.plan_id)
    assert result.ok and result.outcome == "completed", result.message
    assert [r.command for r in world.sim_log("nmos_basic") if r.mnemonic == "RI"] == ["RI 3,11"]
    assert result.status_counts == {"N": 202}  # 101 points x (gate, drain)


def test_irange_on_the_stepped_family_and_the_asu_range_without_an_asu(world: World) -> None:
    """``mosfet.idvd`` takes the same tokens (``1ua`` on the drain = ``RI 3,14``); the 1 pA token on the gate SMU,
    whose ASU4 has no recorded presence, is blocked by R-ASU-01 as ``asu_1pa`` is."""
    world.use_scenario("nmos_basic")
    executor = world.executor()
    family = plan(executor, **IDVD, params={"irange_drain": "1ua"})
    assert family.tier == "ok", family.rules.findings
    assert [line for line in family.flex_preview if line.startswith("RI ")] == ["RI 3,14"]
    blocked = plan(executor, **IDVG, params={"irange_gate": "1pa"})
    assert blocked.tier == "blocked"
    found = [f for f in blocked.rules.findings if f.rule_id == "R-ASU-01" and f.severity == "block"]
    assert len(found) == 1 and "ASU4" in found[0].message and "unknown presence" in found[0].message
