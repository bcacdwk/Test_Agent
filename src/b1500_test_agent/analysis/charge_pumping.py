"""Charge-pumping analysis (``charge_pumping``) of ``spgu_pulse`` runs whose SMU read the bulk current while gate
pulse trains ran (``mosfet.charge_pumping``).

Definitions: knowledge 05 §Charge pumping (Groeseneken et al., IEEE TED 31, 42, 1984, not page-checked). Rows: the
pulse frequency ``freq_hz``, the gate base level ``x`` and the current ``y`` (default the ``bulk`` role's, else the
only measured current). ``Icp`` per frequency is the maximum over the base levels of the mean ``|y|``; ``plateau``
(``fit``) = the base levels with ``Icp`` >= ``plateau_fraction`` (0.9) x that maximum, at the frequency with the most
levels.
``qcp`` from the line ``Icp = Qcp f + I0`` (one frequency: ``Icp / f``, flagged), ``fit`` ``offset_a`` and
``max_deviation`` = the largest ``|Icp - Qcp f - I0| / Icp``. ``delta_e_ev`` is the caller's stated assumption.
"""

from __future__ import annotations

from typing import Annotated

import numpy as np
from pydantic import ConfigDict, Field, validate_call

from b1500_test_agent.analysis.common import Results, analysed_rows, line_fit, policy_params, trust_policy, window_of
from b1500_test_agent.analysis.dataset import FREQ_HZ, RunData, parse_value_column
from b1500_test_agent.errors import InvalidInputError
from b1500_test_agent.models.analysis import ExtractionResult, TrustPolicy

Q_E = 1.602176634e-19
"""Elementary charge (C)."""

UM2_TO_CM2 = 1.0e-8

DEFAULT_LINEARITY_TOL = 0.1
"""Largest relative deviation of an ``Icp`` from the fitted line for ``linear`` (+-10 %)."""

DEFAULT_PLATEAU_FRACTION = 0.9

_CALL_CONFIG = ConfigDict(arbitrary_types_allowed=True)
Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Fraction = Annotated[float, Field(gt=0, lt=1, allow_inf_nan=False)]


def _current_column(d: RunData, y: str | None) -> str:
    measured = [c for c in d.measured_columns if (p := parse_value_column(c)) is not None and p[1] == "I"]
    if y is not None:
        if y not in measured:
            raise InvalidInputError(f"charge_pumping: {y!r} is not a measured current column of run {d.run_id}; "
                                    f"measured currents: {measured}.")
        return y
    if "bulk_I" in measured:
        return "bulk_I"
    if len(measured) == 1:
        return measured[0]
    raise InvalidInputError(f"charge_pumping: run {d.run_id} measures {measured}; name the substrate current with "
                            "option y.")


def _base_column(d: RunData, x: str | None) -> str | None:
    """The gate's programmed base level: ``x``, else the one source ``<role>_V`` column (no status) whose values vary
    (a base-level sweep); ``None`` when none varies (one base level: nothing to group by)."""
    sources = [c for c in d.source_columns if c.endswith("_V")]
    if x is not None:
        if x not in sources:
            raise InvalidInputError(f"charge_pumping: {x!r} is not a source voltage column of run {d.run_id}; "
                                    f"source voltages: {sources}.")
        return x
    varying = [c for c in sources if d.table[c].nunique(dropna=True) > 1]
    if len(varying) > 1:
        raise InvalidInputError(f"charge_pumping: several source voltages vary in run {d.run_id} ({varying}); name "
                                "the gate base level with option x.")
    return varying[0] if varying else None


@validate_call(config=_CALL_CONFIG)
def charge_pumping(
    d: RunData,
    *,
    y: str | None = None,
    x: str | None = None,
    area_um2: Positive | None = None,
    delta_e_ev: Positive | None = None,
    linearity_tol: Fraction = DEFAULT_LINEARITY_TOL,
    plateau_fraction: Fraction = DEFAULT_PLATEAU_FRACTION,
    force: bool = False,
    criteria: TrustPolicy | None = None,
) -> list[ExtractionResult]:
    """Charge per cycle with its linearity in frequency, the largest ``Icp`` and the trap density: ``qcp`` and
    ``icp_max`` (+ ``nit``/``dit`` when ``area_um2``/``delta_e_ev`` are given); one non-ok ``qcp`` result on refusal
    or failure."""
    if FREQ_HZ not in d.table.columns:
        raise InvalidInputError(f"charge_pumping: run {d.run_id} has no {FREQ_HZ} column (not a pulse-train read).")
    policy = trust_policy(criteria)
    y = _current_column(d, y)
    base = _base_column(d, x)
    rows = d.rows(None)
    r = analysed_rows(d, FREQ_HZ, y, policy, segment=None, rows=rows)
    out = Results("charge_pumping", {"y": y, "x": base, "area_um2": area_um2, "delta_e_ev": delta_e_ev,
                                     "linearity_tol": linearity_tol, "plateau_fraction": plateau_fraction,
                                     "force": force, "trust_policy": policy_params(policy)})
    problems = r.problems("the readings", noise=False)
    if problems and not force:
        return [out.refused("qcp", "C", problems, excluded=r.excluded())]
    out.flag(problems)
    used = r.rows[r.ok]
    if used.empty:
        return [out.failed("qcp", "C", "No trusted reading.", excluded=r.excluded())]
    keys = [FREQ_HZ, base] if base is not None else [FREQ_HZ]
    means = used.assign(_abs=used[y].abs()).groupby(keys)["_abs"].mean()
    per_f = means.groupby(level=0).max() if base is not None else means
    freqs = per_f.index.to_numpy(dtype=float)
    icp = per_f.to_numpy(dtype=float)
    fit: dict[str, float] = {"frequencies": float(freqs.size)}
    warnings: list[str] = []
    if base is not None:
        counts = means.groupby(level=0).size()
        f_most = float(counts.idxmax())
        curve = means.xs(f_most, level=0)
        top = float(curve.max())
        plateau = curve[curve >= plateau_fraction * top].index.to_numpy(dtype=float)
        if curve.size > 1 and plateau.size:
            fit.update(plateau_low_v=float(plateau.min()), plateau_high_v=float(plateau.max()), plateau_freq_hz=f_most)
    if freqs.size >= 2:
        slope, offset, r2 = line_fit(freqs, icp)
        deviation = float(np.max(np.abs(icp - (slope * freqs + offset)) / np.maximum(icp, 1e-300)))
        fit.update(offset_a=offset, r2=r2, max_deviation=deviation)
        classification = "linear" if deviation <= linearity_tol else "nonlinear"
        if classification == "nonlinear":
            warnings.append(f"Icp deviates from Qcp*f + I0 by up to {deviation:.1%} (> {linearity_tol:.0%}): "
                            "incomplete pumping at high frequency, a geometric component or leakage (see the card).")
    else:
        slope, classification = float(icp[0] / freqs[0]), None
        warnings.append("One frequency only: Qcp = Icp/f without a linearity check (add frequencies).")
    if slope <= 0:
        return [out.failed("qcp", "C", f"Icp does not grow with the frequency (slope {slope:.3g} C): no charge "
                           "pumping (check that the base reaches accumulation and the top inversion).",
                           excluded=r.excluded(), fit=fit)]
    window = window_of(freqs, "Hz")
    out.warnings += r.limited_warning(freqs)
    excluded = r.excluded()
    results = [out.ok("qcp", slope, "C", excluded=excluded, points_used=len(used), window=window, fit=fit,
                      warnings=warnings, classification=classification),
               out.ok("icp_max", float(icp.max()), "A", excluded=excluded, points_used=len(used), window=window,
                      fit={"freq_hz": float(freqs[int(np.argmax(icp))])})]
    if area_um2 is not None:
        nit = slope / (Q_E * area_um2 * UM2_TO_CM2)
        results.append(out.ok("nit", nit, "cm^-2", excluded=excluded, points_used=len(used), window=window,
                              fit={"area_um2": area_um2}))
        if delta_e_ev is not None:
            results.append(out.ok("dit", nit / delta_e_ev, "cm^-2 eV^-1", excluded=excluded, points_used=len(used),
                                  window=window, fit={"area_um2": area_um2, "delta_e_ev": delta_e_ev},
                                  warnings=[f"Dit assumes the energy window dE = {delta_e_ev:g} eV (caller)."]))
    return results
