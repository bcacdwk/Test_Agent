"""MOSFET threshold families: transfer curves (Id-Vg) at several drain biases (``dibl``) or body biases
(``body_effect``), as recorded by kind ``smu_stepped`` (``mosfet.idvg_family``, ``mosfet.body_effect``).

Definitions: knowledge 06 §DIBL and body effect (the weak-inversion drain factor at small Vd: knowledge 01). Both
default to ``x="gate_V"``, ``y="drain_I"`` and one ``segment`` (default ``fwd``) of every curve; the curves are the
rows grouped by the step column in acquisition order, each with the constant-current Vth of ``mosfet.py``. A curve
that the transfer gate refuses or that has no crossing is left out with a warning; each method needs two curves with
a Vth (two different |Vd| for DIBL). Vsb = V_source - V_bulk takes a constant ``source_V`` column when the run has
one, else ``source_v`` (default 0 V).
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd
from pydantic import validate_call

from b1500_test_agent.analysis.common import (
    Results,
    analysed_rows,
    increasing_with_x,
    line_fit,
    require_iv,
    strictly_monotonic,
    trust_policy,
    varying_sources,
    window_of,
)
from b1500_test_agent.analysis.dataset import RunData, Segment
from b1500_test_agent.analysis.mosfet import (
    _CALL_CONFIG,
    DEFAULT_I_CRIT_A,
    MIN_R2,
    PositiveFloat,
    _base_params,
    _cc_crossing,
    transfer_gate,
)
from b1500_test_agent.errors import InvalidInputError
from b1500_test_agent.models.analysis import ExtractionResult, TrustPolicy, Unit

# -- the threshold families --------------------------------------------------------------------------


def _family_step(d: RunData, rows: pd.DataFrame, x: str, step: str | None, method: str) -> str:
    """The step column of a transfer family: ``step``, else the only other varying source voltage column, else (a
    family of one curve) the only other source voltage column."""
    if step is None:
        others = [c for c in varying_sources(rows, d) if c != x]
        if not others:
            others = [c for c in d.source_columns if c.endswith("_V") and c != x]
        if len(others) != 1:
            raise InvalidInputError(f"{method}: cannot choose the step column of run {d.run_id} among {others}; "
                                    "pass step=<column>.")
        return others[0]
    if step not in d.source_columns:
        raise InvalidInputError(f"{method}: step {step!r} is not a source column of run {d.run_id} "
                                f"({d.source_columns}).")
    return step


@dataclass(frozen=True)
class _Curve:
    """One curve of a threshold family: its step level, Vth (``None`` when refused or failed, ``why``) and the
    excluded-point counts."""

    level: float
    vth: float | None
    why: str
    excluded: dict[str, int]

    @property
    def refused(self) -> bool:
        return self.why.startswith("refused")


def _family_vths(d: RunData, rows: pd.DataFrame, x: str, y: str, step: str, i_crit: float, force: bool,
                 policy: TrustPolicy, out: Results) -> list[_Curve]:
    """Constant-current Vth per curve, in acquisition order."""
    found = []
    for level, curve in rows.groupby(step, sort=False):
        where = f"curve {step} = {float(level):g}"
        r = analysed_rows(d, x, y, policy, rows=curve)
        if r.size >= 2 and not strictly_monotonic(r.xs):
            raise InvalidInputError(f"{x} is not strictly monotonic within {where}.")
        problems, notes = transfer_gate(r, where)
        if problems and not force:
            found.append(_Curve(float(level), None, "refused: " + "; ".join(problems), r.excluded()))
            continue
        out.flag(problems)
        out.warnings.extend(notes)
        crossing = _cc_crossing(r, i_crit, y, where)
        if isinstance(crossing, str):
            found.append(_Curve(float(level), None, crossing, r.excluded()))
            continue
        value, (i0, i1), _, warnings = crossing
        out.warnings.extend(warnings)
        r.use([i0, i1])
        found.append(_Curve(float(level), value, "", r.excluded()))
    return found


def _vth(curve: _Curve) -> float:
    if curve.vth is None:
        raise ValueError(f"curve {curve.level:g} has no Vth")
    return curve.vth


def _merge_excluded(curves: list[_Curve]) -> dict[str, int]:
    total: dict[str, int] = {}
    for curve in curves:
        for key, count in curve.excluded.items():
            total[key] = total.get(key, 0) + count
    return dict(sorted(total.items()))


def _n_type(rows: pd.DataFrame, x: str, y: str) -> bool:
    """True when |y| grows with x over the finite rows of the family (n-type transfer curves)."""
    xs, ys = rows[x].to_numpy(dtype=float), rows[y].to_numpy(dtype=float)
    keep = np.isfinite(xs) & np.isfinite(ys)
    return increasing_with_x(xs[keep], ys[keep]) if keep.sum() >= 2 else True


DIBL_QUANTITIES: tuple[tuple[str, Unit], ...] = (("dibl", "mV/V"), ("vth_lin", "V"), ("vth_sat", "V"))


@validate_call(config=_CALL_CONFIG)
def dibl(
    d: RunData,
    *,
    step: str | None = None,
    x: str = "gate_V",
    y: str = "drain_I",
    i_crit_a: PositiveFloat = DEFAULT_I_CRIT_A,
    w_over_l: PositiveFloat | None = None,
    segment: Segment = "fwd",
    force: bool = False,
    criteria: TrustPolicy | None = None,
) -> list[ExtractionResult]:
    """Drain-induced barrier lowering of a transfer family: ``dibl`` (mV/V), ``vth_lin`` and
    ``vth_sat`` (V) of the lowest- and highest-|Vd| curves; a refused or failed end curve makes all three non-ok."""
    policy = trust_policy(criteria)
    require_iv(d, x, y, "dibl")
    rows = d.rows(segment)
    step = _family_step(d, rows, x, step, "dibl")
    i_crit = i_crit_a * (w_over_l if w_over_l is not None else 1.0)
    out = Results("dibl", _base_params(policy, step=step, x=x, y=y, i_crit_a=i_crit_a, w_over_l=w_over_l,
                                       i_crit=i_crit, segment=segment, force=force))
    curves = _family_vths(d, rows, x, y, step, i_crit, force, policy, out)
    excluded = _merge_excluded(curves)
    fit = {f"{step}={c.level:g}": c.vth for c in curves if c.vth is not None}
    if len({abs(c.level) for c in curves}) < 2:
        why = f"dibl needs curves at two different |{step}|; run {d.run_id} has {[c.level for c in curves]}."
        return out.all_not_ok(DIBL_QUANTITIES, why, refused=False, excluded=excluded, fit=fit)
    low = min(curves, key=lambda c: abs(c.level))
    high = max(curves, key=lambda c: abs(c.level))
    for end in (low, high):
        if end.vth is None:
            why = f"Vth of the end curve {step} = {end.level:g} V: {end.why}"
            return out.all_not_ok(DIBL_QUANTITIES, why, refused=end.refused, excluded=excluded, fit=fit)
    vth_lo, vth_hi = _vth(low), _vth(high)
    sign = 1.0 if _n_type(rows, x, y) else -1.0
    value = sign * (vth_lo - vth_hi) / (abs(high.level) - abs(low.level)) * 1000.0
    valid = [c for c in curves if c.vth is not None]
    fit.update(vd_lo=low.level, vd_hi=high.level, vth_lo=vth_lo, vth_hi=vth_hi)
    if len(valid) >= 3:
        slope, _, r2 = line_fit(np.array([abs(c.level) for c in valid]), np.array([c.vth for c in valid]))
        fit.update(slope_mv_per_v=-sign * slope * 1000.0, slope_r2=r2)
    warnings = [f"{step} = {c.level:g} V: {c.why}" for c in curves if c.vth is None]
    window = window_of(np.array([abs(low.level), abs(high.level)]), "V")
    return [
        out.ok("dibl", value, "mV/V", excluded=excluded, points_used=2 * len(valid), window=window, fit=fit,
               warnings=warnings),
        out.ok("vth_lin", vth_lo, "V", excluded=excluded, points_used=2, fit={"vd": low.level}),
        out.ok("vth_sat", vth_hi, "V", excluded=excluded, points_used=2, fit={"vd": high.level}),
    ]


BODY_QUANTITIES: tuple[tuple[str, Unit], ...] = (("body_effect", "1"), ("vth_vsb0", "V"))
SOURCE_COLUMN = "source_V"
"""A run's source-terminal voltage column, when the source is on an SMU (Vsb = V_source - V_bulk)."""


@validate_call(config=_CALL_CONFIG)
def body_effect(
    d: RunData,
    *,
    step: str | None = None,
    x: str = "gate_V",
    y: str = "drain_I",
    source_v: float | None = None,
    i_crit_a: PositiveFloat = DEFAULT_I_CRIT_A,
    w_over_l: PositiveFloat | None = None,
    segment: Segment = "fwd",
    force: bool = False,
    criteria: TrustPolicy | None = None,
) -> list[ExtractionResult]:
    """Body-effect coefficient of a transfer family over body biases: ``body_effect`` = dVth/dVsb (V/V, least
    squares over the curves) and ``vth_vsb0`` (V), the fitted Vth at Vsb = 0."""
    policy = trust_policy(criteria)
    require_iv(d, x, y, "body_effect")
    rows = d.rows(segment)
    step = _family_step(d, rows, x, step, "body_effect")
    i_crit = i_crit_a * (w_over_l if w_over_l is not None else 1.0)
    if source_v is not None:
        vs, vs_source = float(source_v), "argument"
    elif SOURCE_COLUMN in d.source_columns and step != SOURCE_COLUMN:
        values = rows[SOURCE_COLUMN].dropna().unique()
        if len(values) != 1:
            raise InvalidInputError(f"body_effect: {SOURCE_COLUMN} varies in run {d.run_id}; pass source_v=<volts>.")
        vs, vs_source = float(values[0]), SOURCE_COLUMN
    else:
        vs, vs_source = 0.0, "default (source on the GNDU)"
    out = Results("body_effect", _base_params(policy, step=step, x=x, y=y, source_v=vs, source_v_from=vs_source,
                                              i_crit_a=i_crit_a, w_over_l=w_over_l, i_crit=i_crit, segment=segment,
                                              force=force))
    curves = _family_vths(d, rows, x, y, step, i_crit, force, policy, out)
    excluded = _merge_excluded(curves)
    valid = [c for c in curves if c.vth is not None]
    fit = {f"{step}={c.level:g}": c.vth for c in valid}
    warnings = [f"{step} = {c.level:g} V: {c.why}" for c in curves if c.vth is None]
    if len({c.level for c in valid}) < 2:
        why = f"body_effect needs a valid Vth at two body biases ({'; '.join(warnings) or 'one curve'})."
        return out.all_not_ok(BODY_QUANTITIES, why, refused=any(c.refused for c in curves), excluded=excluded, fit=fit)
    vsb = np.array([vs - c.level for c in valid])
    vth = np.array([c.vth for c in valid], dtype=float)
    slope, intercept, r2 = line_fit(vsb, vth)
    fit.update(r2=r2, vsb_min=float(vsb.min()), vsb_max=float(vsb.max()))
    if r2 < MIN_R2 and len(valid) > 2:
        warnings.append(f"Vth against Vsb is not linear (r2 {r2:.4f}): the square-root law bends over this range; "
                        "the slope is an average coefficient.")
    window = window_of(vsb, "V")
    used = 2 * len(valid)
    return [
        out.ok("body_effect", slope, "1", excluded=excluded, points_used=used, window=window, fit=fit,
               warnings=warnings),
        out.ok("vth_vsb0", intercept, "V", excluded=excluded, points_used=used, window=window, fit={"r2": r2}),
    ]


__all__ = ["body_effect", "dibl"]
