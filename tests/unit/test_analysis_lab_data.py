"""MOSFET extraction on the lab's real Id-Vg curve (``tests/fixtures/lab/idvg_real.csv``): every Vth method runs
without refusal and the three definitions agree within a stated spread."""

from __future__ import annotations

import numpy as np
import pytest

from b1500_test_agent.analysis import mosfet
from b1500_test_agent.models.analysis import ExtractionResult
from tests.support.lab_fixtures import I_CRIT_A, real_idvg, real_idvg_run

pytestmark = pytest.mark.smu

VTH_SPREAD_V = 0.10
"""Stated agreement of the three Vth methods on the lab curve (max - min; measured 0.086 V)."""


EXPECTED = {"vth_linear_extrapolation": 0.3489, "vth_max_gm": 0.3821, "vth_constant_current": 0.2964}
"""Values on the lab curve (V), pinned to 2 mV: a regression guard of the extraction code on real data."""


def single(result: ExtractionResult | list[ExtractionResult]) -> ExtractionResult:
    return result[0] if isinstance(result, list) else result


def vth_by_method() -> dict[str, ExtractionResult]:
    data = real_idvg_run()
    return {
        "vth_linear_extrapolation": single(mosfet.vth_linear_extrapolation(data)),
        "vth_max_gm": single(mosfet.vth_max_gm(data)),
        "vth_constant_current": single(mosfet.vth_constant_current(data, i_crit_a=I_CRIT_A)),
    }


def test_every_vth_method_runs_on_the_real_curve_without_refusal() -> None:
    for name, result in vth_by_method().items():
        assert result.outcome == "ok" and result.value is not None and result.unit == "V", (name, result.error)
        assert not result.forced_on_untrusted and result.derived, name
        assert result.points_used >= 2, name


def test_real_data_vth_is_stable_across_the_three_methods() -> None:
    values = {name: float(result.value) for name, result in vth_by_method().items()}  # type: ignore[arg-type]
    assert max(values.values()) - min(values.values()) <= VTH_SPREAD_V, values
    for name, expected in EXPECTED.items():
        assert values[name] == pytest.approx(expected, abs=2e-3), name


def test_the_constant_current_criterion_sits_at_the_current_at_threshold() -> None:
    """10 nA is the current at the extrapolated Vth; the 100 nA default reads far into the linear region."""
    table = real_idvg()
    vth = float(vth_by_method()["vth_linear_extrapolation"].value)  # type: ignore[arg-type]
    id_at_vth = float(np.exp(np.interp(vth, table["V_G"], np.log(table["I_D"].clip(lower=1e-15)))))
    assert 1e-8 <= id_at_vth <= 2e-8
    default = single(mosfet.vth_constant_current(real_idvg_run()))
    assert default.outcome == "ok" and float(default.value) > vth + 0.3  # type: ignore[arg-type]


def test_subthreshold_swing_and_gm_max_of_the_real_curve() -> None:
    data = real_idvg_run()
    ss = single(mosfet.subthreshold_swing(data))
    assert ss.outcome == "ok" and ss.unit == "mV/dec" and float(ss.value) == pytest.approx(212.2, abs=1.0)  # type: ignore[arg-type]
    gm = single(mosfet.gm_max(data))
    assert gm.outcome == "ok" and float(gm.value) == pytest.approx(3.558e-7, rel=0.01)  # type: ignore[arg-type]
