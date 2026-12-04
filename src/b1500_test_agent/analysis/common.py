"""Shared machinery of the extraction methods (blueprint 2.8): the analysed rows with their per-row trust, the
refusal gate, default column choice, interpolation, the noise-floor test and result assembly.

The rules every method follows are written once, in the ``mosfet.py`` module docstring ("Trust and refusal"); this
module implements them so that every method applies them identically.

**Limited rows in a fit window** (knowledge ``06``: ``max_limited_fraction_in_fit``, recipe default 0.05). A method
that fits its value over a window of its analysed rows (a least-squares line or model, a derivative stencil) reports
that window and warns, through ``Rows.limited_warning``, when more of the rows whose x lies inside it are limited
(``C``/``T``) than the trust policy's ``max_limited_fraction_in_fit`` allows. The limited rows never entered the fit,
so the value stands, but it rests on fewer points than the window held (typically a compliance stretch). The window
methods: ``vth_linear_extrapolation``, ``vth_max_gm``, ``subthreshold_swing``, ``gm_max``, ``output_metrics``
(``ron``, ``gds``), ``resistance`` and ``kelvin_resistance`` (their fitted line), ``diode_fit``, ``charge_pumping``,
``compact_model_fit``, ``export_spice_netlist`` (a fitted model) and ``sampling_summary`` (``fit: stretched_exp``).
Interpolated crossings (constant-current Vth, Vf, Vd_sat), spot readings and fits over per-read or per-cycle values
(stress, NVM, PUND) have no fit window of rows; their per-read values carry the warnings of the method that made them.
MFCMU readings carry no compliance letter (``C``/``T`` never occur) and the QSCV recipe treats them as untrusted, so
the capacitance methods have no limited rows to count.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from b1500_test_agent.analysis.dataset import (
    RunData,
    Segment,
    parse_value_column,
    row_reasons,
    status_column,
    trust_levels,
)
from b1500_test_agent.analysis.quality import (
    COMPLIANCE_LETTERS,
    MIN_NOISE_POINTS,
    aborted_rows,
    noise_problem,
    noise_sigma,
    signal_to_noise,
)
from b1500_test_agent.errors import InvalidInputError
from b1500_test_agent.models.analysis import (
    Bound,
    ExtractionOutcome,
    ExtractionResult,
    MethodRecord,
    QuantityRange,
    TrustPolicy,
    Unit,
)
from b1500_test_agent.models.recipe import QualityCriteria

METHOD_VERSION = "1"
"""Version of the M2 method implementations (recorded in every ``MethodRecord``)."""

REFUSAL_HINT = ("Re-check the data (quality report); force=True extracts from the trusted points anyway and flags "
                "the result.")

FLOOR_SIGMAS = 3.0
"""A current at the noise floor is reported as an upper bound of this many noise standard deviations."""

LOG_ROUGHNESS = 0.3
"""Median |second difference| of log10|I| (decades) above which a local stretch of a current curve is noise."""

FLOOR_HALF_WINDOW = 4
"""Neighbours on each side of a point used by the local noise-floor test (window shifted inward at the ends)."""

BOLTZMANN_OVER_Q = 8.617333262e-5
"""k/q in V/K (CODATA, exact in the 2019 SI)."""

ROOM_TEMPERATURE_K = 300.0
"""Default device temperature of the temperature-dependent bounds (the usual room-temperature convention)."""

SIGNIFICANT_DIGITS = 7
"""Derived numbers of the M2 methods are rounded to this many significant digits (keeps results compact)."""

_TINY = 1e-300


def sig(value: float, digits: int = SIGNIFICANT_DIGITS) -> float:
    """``value`` rounded to ``digits`` significant digits."""
    return float(f"{value:.{digits}g}")


def trust_policy(criteria: TrustPolicy | None) -> TrustPolicy:
    """The caller's trust policy (the recipe's ``QualityCriteria``) or the default ``QualityCriteria()``."""
    return criteria if criteria is not None else QualityCriteria()


def max_limited_fraction(policy: TrustPolicy) -> float:
    """``max_limited_fraction_in_fit`` of a ``QualityCriteria`` (the default for a plain ``TrustPolicy``)."""
    return float(getattr(policy, "max_limited_fraction_in_fit", QualityCriteria().max_limited_fraction_in_fit))


def excluded_counts(reasons: pd.Series) -> dict[str, int]:
    """Counts of the non-``N`` reasons, sorted by reason."""
    counts = reasons[reasons != "N"].value_counts()
    return {str(k): int(v) for k, v in sorted(counts.items())}


def finite(values: dict[str, float | None]) -> dict[str, float]:
    """Rounds (``sig``) and drops non-finite entries so that a ``fit`` dictionary always validates."""
    return {k: sig(float(v)) for k, v in values.items() if v is not None and np.isfinite(v)}


# -- columns ---------------------------------------------------------------------------------------------------------


def require_iv(d: RunData, x: str, y: str, method: str) -> None:
    """``x`` must be a voltage and ``y`` a current column of the run (``InvalidInputError`` otherwise)."""
    if d.unit(x) != "V" or d.unit(y) != "A":
        raise InvalidInputError(f"{method} needs a voltage x and a current y; got {x}, {y}.")


def varying_sources(rows: pd.DataFrame, d: RunData) -> list[str]:
    """Source voltage columns that take more than one value in ``rows`` (table order)."""
    return [c for c in d.source_columns if c.endswith("_V") and rows[c].nunique(dropna=True) > 1]


def sweep_columns(d: RunData, x: str | None, y: str | None, method: str) -> tuple[str, str]:
    """Default columns of a single-terminal I-V: ``x`` = the source voltage column with the most distinct values
    (the swept terminal), ``y`` = the measured current of the same role, else the only measured current."""
    if x is None:
        candidates = [c for c in d.source_columns if c.endswith("_V")]
        if not candidates:
            raise InvalidInputError(f"{method}: run {d.run_id} has no source voltage column; pass x=<column>.")
        x = max(candidates, key=lambda c: int(d.table[c].nunique()))
    if y is None:
        parsed = parse_value_column(x)
        same = f"{parsed[0]}_I" if parsed else ""
        currents = [c for c in d.measured_columns if c.endswith("_I")]
        if same in currents:
            y = same
        elif len(currents) == 1:
            y = currents[0]
        else:
            raise InvalidInputError(f"{method}: cannot choose the current column of run {d.run_id} among "
                                    f"{currents}; pass y=<column>.")
    require_iv(d, x, y, method)
    return x, y


# -- analysed rows ---------------------------------------------------------------------------------------------------


@dataclass
class Rows:
    """The analysed rows of ``x``/``y`` (one segment or one curve) with per-row trust.

    ``reasons`` holds ``N`` for usable rows, the deciding status letter of limited and untrusted rows, ``missing``
    for rows without a finite x or y, ``aborted`` for the dummy rows after an automatic abort (only when built with
    ``abort_aware=True``) and, once a method calls ``use``, ``outside_window`` for usable rows it did not use.
    ``ok`` marks the usable rows (trusted and finite).
    """

    rows: pd.DataFrame
    x: str
    y: str
    levels: pd.Series
    reasons: pd.Series
    ok: np.ndarray
    compliance_at: int | None = None
    """Position (in ``rows``) of the first row with a compliance letter on any measured column, if any."""
    max_limited: float = QualityCriteria().max_limited_fraction_in_fit
    """``max_limited_fraction_in_fit`` of the trust policy the rows were judged with (``max_limited_fraction``)."""

    @property
    def xs(self) -> np.ndarray:
        """``x`` of the usable rows, acquisition order."""
        return self.rows[self.x].to_numpy(dtype=float)[self.ok]

    @property
    def ys(self) -> np.ndarray:
        """``y`` of the usable rows, acquisition order."""
        return self.rows[self.y].to_numpy(dtype=float)[self.ok]

    @property
    def size(self) -> int:
        return int(self.ok.sum())

    def untrusted(self) -> pd.Series:
        """Reasons of the untrusted rows (``aborted`` rows are not untrusted: they carry no data)."""
        mask = (self.levels == "untrusted").to_numpy() & (self.reasons != "aborted").to_numpy()
        return self.reasons[mask]

    def problems(self, where: str, *, noise: bool = True) -> list[str]:
        """Why an extraction from these rows must be refused: untrusted rows, or (``noise``) a ``y`` that is no
        signal above its noise (``quality.noise_problem``: noise-dominated, or a noise level that is not
        estimable)."""
        out: list[str] = []
        untrusted = self.untrusted()
        if len(untrusted):
            letters = ", ".join(f"{k}: {v}" for k, v in excluded_counts(untrusted).items())
            out.append(f"{len(untrusted)} untrusted point(s) in {where} ({letters})")
        if noise:
            problem = noise_problem(self.ys)
            if problem is not None:
                out.append(f"{self.y} in {where} {problem}")
        return out

    def snr(self) -> float | None:
        """Signal range of the usable ``y`` over its noise estimate (``quality.signal_to_noise``: 0 when the noise
        is not estimable, ``None`` when it cannot be judged)."""
        ys = self.ys
        return signal_to_noise(ys, noise_sigma(ys))

    def use(self, positions: Sequence[int] | np.ndarray) -> None:
        """Mark the usable rows that are not at ``positions`` (indices into ``xs``) as ``outside_window``."""
        usable = self.rows.index[self.ok]
        used = usable[np.asarray(positions, dtype=int)] if len(positions) else usable[:0]
        mask = self.ok & ~self.rows.index.isin(used)
        self.reasons = self.reasons.copy()
        self.reasons[mask] = "outside_window"

    def excluded(self) -> dict[str, int]:
        return excluded_counts(self.reasons)

    def limited_warning(self, window: Sequence[float] | np.ndarray) -> list[str]:
        """The fit-window rule (module docstring): ``[warning]`` when more of the rows whose ``x`` lies inside
        ``[min(window), max(window)]`` (``window``: the x values a fit used) are limited (``C``/``T``) than
        ``max_limited`` allows, else ``[]``."""
        values = np.asarray(window, dtype=float)
        if values.size == 0:
            return []
        inside = self.rows[self.x].between(float(np.min(values)), float(np.max(values))).to_numpy()
        total = int(inside.sum())
        limited = int(((self.levels == "limited").to_numpy() & inside).sum())
        if total and limited / total > self.max_limited:
            return [(f"{limited} of {total} points inside the window are limited (C/T), above "
                     f"max_limited_fraction_in_fit {self.max_limited:g}.")]
        return []


def analysed_rows(d: RunData, x: str, y: str, policy: TrustPolicy, *, segment: Segment | None = "fwd",
                  rows: pd.DataFrame | None = None, abort_aware: bool = False) -> Rows:
    """The rows of ``segment`` (or the given ``rows``) with trust under ``policy``.

    ``abort_aware``: rows after the first compliance row whose measured values are all ``V`` are the dummy data of
    the automatic abort; they get reason ``aborted`` and do not count as untrusted (classifying methods only).
    """
    rows = d.rows(segment) if rows is None else rows
    levels = trust_levels(rows, policy)
    reasons = row_reasons(rows, policy)
    xv = rows[x].to_numpy(dtype=float)
    yv = rows[y].to_numpy(dtype=float)
    finite_xy = np.isfinite(xv) & np.isfinite(yv)
    reasons = reasons.where(~((reasons == "N").to_numpy() & ~finite_xy), "missing")
    measured = d.measured_columns
    letters = rows[[status_column(c) for c in measured]].astype(str) if measured else pd.DataFrame(index=rows.index)
    compliance = letters.isin(COMPLIANCE_LETTERS).any(axis=1).to_numpy() if measured else np.zeros(len(rows), bool)
    first = int(np.argmax(compliance)) if compliance.any() else None
    if abort_aware:
        reasons = reasons.where(~aborted_rows(rows, measured), "aborted")
    ok = (levels == "ok").to_numpy() & finite_xy
    return Rows(rows=rows, x=x, y=y, levels=levels, reasons=reasons, ok=ok, compliance_at=first,
                max_limited=max_limited_fraction(policy))


def first_compliance(r: Rows) -> tuple[float, float] | None:
    """``(x, y)`` of the first row whose ``y`` value itself reports compliance (``C``), if any."""
    status = r.rows[status_column(r.y)].astype(str).to_numpy()
    hits = np.flatnonzero(status == "C")
    if not hits.size:
        return None
    row = r.rows.iloc[int(hits[0])]
    return float(row[r.x]), float(row[r.y])


# -- numerics --------------------------------------------------------------------------------------------------------


PEAK_TIE_REL = 1e-9
"""Values within this fraction of the maximum count as equal to it in ``peak_index``: far below any measured noise,
far above floating-point rounding."""


def peak_index(values: np.ndarray) -> int:
    """Index of the maximum of ``values`` (NaN ignored), the first one when several are equal within
    ``PEAK_TIE_REL``. A flat top (ideal analytic curves: constant gm above threshold) then gives the same index on
    every platform; a plain ``argmax`` picked whichever value rounding made largest, which differs between the
    numpy builds of macOS and Windows (WP6.5)."""
    finite_values = np.where(np.isfinite(values), values, -np.inf)
    top = float(np.max(finite_values))
    if not np.isfinite(top):
        return int(np.argmax(finite_values))
    return int(np.flatnonzero(finite_values >= top - PEAK_TIE_REL * abs(top))[0])


def strictly_monotonic(x: np.ndarray) -> bool:
    steps = np.diff(x)
    return bool(np.all(steps > 0) or np.all(steps < 0))


def increasing_with_x(xs: np.ndarray, ys: np.ndarray, ends: int = 3) -> bool:
    """True when |y| grows with x (an n-type transfer curve): median |y| at the high-x end above the low-x end."""
    order = np.argsort(xs)
    a = np.abs(ys[order])
    k = max(1, min(ends, a.size // 2))
    return bool(np.median(a[-k:]) >= np.median(a[:k]))


def interpolate(xs: np.ndarray, ys: np.ndarray, v: float, tol: float = 1e-9) -> tuple[float, int] | None:
    """``y`` at ``x = v`` by linear interpolation between the bracketing points of the x-sorted data, and the
    position (in the sorted data) of the point nearest to ``v``; ``None`` when ``v`` lies outside the data."""
    order = np.argsort(xs, kind="stable")
    sx, sy = xs[order], ys[order]
    if sx.size == 0 or v < sx[0] - tol or v > sx[-1] + tol:
        return None
    nearest = int(np.argmin(np.abs(sx - v)))
    if abs(sx[nearest] - v) <= tol:
        return float(sy[nearest]), nearest
    return float(np.interp(v, sx, sy)), nearest


def floor_limit(xs: np.ndarray, ys: np.ndarray, position: int) -> float | None:
    """Detection limit (``FLOOR_SIGMAS`` x the local noise) when the current around ``position`` of the x-sorted data
    is at the noise floor, else ``None``. A stretch is at the floor when log10|I| is rough there (median |second
    difference| above ``LOG_ROUGHNESS`` decades): a real current, even an exponential one, is smooth in log10|I|."""
    order = np.argsort(xs, kind="stable")
    sy = ys[order]
    width = min(2 * FLOOR_HALF_WINDOW + 1, sy.size)
    lo = min(max(0, position - FLOOR_HALF_WINDOW), sy.size - width)
    window = sy[lo:lo + width]
    if window.size < 5:
        return None
    logs = np.log10(np.maximum(np.abs(window), _TINY))
    if float(np.median(np.abs(np.diff(logs, 2)))) < LOG_ROUGHNESS:
        return None
    sigma = float(1.4826 * np.median(np.abs(np.diff(window, 2))) / np.sqrt(6.0))
    return FLOOR_SIGMAS * sigma if sigma > 0 else None


# -- transfer curves: off branch, dynamic range, settling ------------------------------------------------------------

MIN_TRANSFER_DECADES = 2.0
"""Decades of |I| a transfer curve must rise above its noise floor before a threshold, swing, transconductance or
on/off value is extracted from it (knowledge 01: two or more decades of trusted current above the noise floor)."""

FLOOR_WINDOW = 2 * FLOOR_HALF_WINDOW + 1
"""Points at the low-current end of a transfer curve that start the search for its off branch (as many as the local
noise-floor test ``floor_limit`` judges)."""


@dataclass(frozen=True)
class OffBranch:
    """The off branch of a transfer curve (``off_branch``): ``member`` marks its points (a mask over the given
    points), ``sigma`` is the noise over the whole branch and ``limit`` = ``FLOOR_SIGMAS`` x ``sigma`` its detection
    limit."""

    member: np.ndarray
    sigma: float

    @property
    def limit(self) -> float:
        return FLOOR_SIGMAS * self.sigma

    @property
    def size(self) -> int:
        return int(self.member.sum())


def _low_current_first(xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
    """Indices of the points in x order, starting at the low-current end of the transfer curve."""
    order = np.argsort(xs, kind="stable")
    return order if increasing_with_x(xs, ys) else order[::-1]


def off_branch(xs: np.ndarray, ys: np.ndarray) -> OffBranch | None:
    """The off branch of the transfer curve ``(xs, ys)``: the points from its low-current end up to the last point
    whose |y| lies within ``FLOOR_SIGMAS`` noise standard deviations of zero, the noise estimated (``noise_sigma``)
    over the branch itself. The search starts with the ``FLOOR_WINDOW`` points at that end and repeats until the
    branch no longer changes, so the floor is judged on every point of the branch, not on a few around one bias.
    ``None`` when fewer than ``MIN_NOISE_POINTS`` points lie on it (the curve does not reach a zero-centred floor) or
    its noise estimate is zero."""
    order = _low_current_first(xs, ys)
    ordered = ys[order]
    size = min(FLOOR_WINDOW, ordered.size)
    seen: set[int] = set()
    while size >= MIN_NOISE_POINTS and size not in seen:
        seen.add(size)
        sigma = noise_sigma(ordered[:size])
        if sigma is None or sigma <= 0:
            return None
        hits = np.flatnonzero(np.abs(ordered) <= FLOOR_SIGMAS * sigma)
        size = int(hits[-1]) + 1 if hits.size else 0
    sigma = noise_sigma(ordered[:size]) if size >= MIN_NOISE_POINTS else None
    if sigma is None or sigma <= 0:
        return None
    member = np.zeros(ys.size, dtype=bool)
    member[order[:size]] = True
    return OffBranch(member=member, sigma=sigma)


def decades_above_floor(ys: np.ndarray, branch: OffBranch | None) -> tuple[float, float] | None:
    """``(decades, floor)``: how far the largest |y| of a transfer curve rises above its noise floor, in decades
    (log10), and that floor, the detection limit of its off branch (``branch``). ``None`` when the curve has no off
    branch: it never reaches its floor, so its |y| rises above the floor by more than its own span, a lower bound no
    test can turn into a refusal (an open device is then refused by the noise gate)."""
    if branch is None:
        return None
    top = float(np.max(np.abs(ys))) if ys.size else 0.0
    floor = branch.limit
    return (math.log10(top / floor) if top > 0 else -math.inf), floor


def transfer_checks(xs: np.ndarray, ys: np.ndarray, x: str, y: str, where: str) -> tuple[list[str], list[str]]:
    """``(problems, warnings)`` of a transfer curve's usable points ``(xs, ys)`` in acquisition order, beyond the
    trust and noise gate (``Rows.problems``): a problem when |y| rises less than ``MIN_TRANSFER_DECADES`` above the
    noise floor of its off branch (``decades_above_floor``: no device response to extract from); a warning when the
    sweep starts on the off branch and |y| decays monotonically from the first point over at least the next two
    points, the first point above the branch's detection limit (a settling transient: the off current read before
    the terminal settled, not the device's off current)."""
    if xs.size == 0 or noise_problem(ys) is not None:
        return [], []
    branch = off_branch(xs, ys)
    problems: list[str] = []
    found = decades_above_floor(ys, branch)
    if found is not None and found[0] < MIN_TRANSFER_DECADES:
        decades, floor = found
        problems.append(f"|{y}| rises only {max(decades, 0.0):.1f} decade(s) above its noise floor ({floor:.3g} A) in "
                        f"{where}, < {MIN_TRANSFER_DECADES:g} (no device response: check the landing, the pin map "
                        "and the range)")
    warnings: list[str] = []
    a = np.abs(ys)
    falls = 0
    while falls + 1 < a.size and a[falls + 1] < a[falls]:
        falls += 1
    if branch is not None and branch.member[0] and falls >= 2 and a[0] > branch.limit:
        warnings.append(f"|{y}| decays monotonically over the first {falls + 1} points from {a[0]:.3g} A at {x} = "
                        f"{xs[0]:g} V: a settling transient at the sweep start (raise hold_s/delay_s), not the off "
                        "current.")
    return problems, warnings


def line_fit(x: np.ndarray, y: np.ndarray) -> tuple[float, float, float]:
    """Least-squares ``y = intercept + slope x``: ``(slope, intercept, r2)``."""
    slope, intercept = (float(c) for c in np.polyfit(x, y, 1))
    residual = y - (intercept + slope * x)
    spread = float(np.sum((y - y.mean()) ** 2))
    r2 = 1.0 - float(np.sum(residual**2)) / spread if spread > 0 else 1.0
    return slope, intercept, r2


def window_of(x: np.ndarray, unit: Unit) -> QuantityRange | None:
    """The ``[min, max]`` window of ``x`` (``None`` for a single value), rounded with ``sig``."""
    raw_low, raw_high = float(np.min(x)), float(np.max(x))
    if not raw_low < raw_high:
        return None
    low, high = sig(raw_low), sig(raw_high)
    return QuantityRange(low=low, high=high, unit=unit) if low < high else QuantityRange(low=raw_low, high=raw_high,
                                                                                         unit=unit)


# -- results ---------------------------------------------------------------------------------------------------------


@dataclass
class Results:
    """Builds the ``ExtractionResult``s of one method call (shared record, warnings and the forced flag)."""

    method: str
    params: dict[str, Any]
    warnings: list[str] = field(default_factory=list)
    forced: bool = False

    @property
    def record(self) -> MethodRecord:
        return MethodRecord(name=self.method, version=METHOD_VERSION, params=self.params)

    def flag(self, problems: list[str]) -> None:
        """Record that the call proceeds despite ``problems`` (``force=True``)."""
        if problems:
            self.warnings.append("Forced on untrusted data: " + "; ".join(problems) + ".")
            self.forced = True

    def ok(self, quantity: str, value: float, unit: Unit, *, excluded: dict[str, int], points_used: int,
           window: QuantityRange | None = None, fit: dict[str, float] | None = None,
           warnings: Iterable[str] = (), bound: Bound = "exact", classification: str | None = None
           ) -> ExtractionResult:
        return ExtractionResult(
            method=self.method, quantity=quantity, value=sig(float(value)), unit=unit, method_record=self.record,
            window=window, points_used=points_used, points_excluded=excluded, fit=finite(dict(fit or {})),
            warnings=[*self.warnings, *warnings], forced_on_untrusted=self.forced, bound=bound,
            classification=classification,
        )

    def not_ok(self, quantity: str, unit: Unit, outcome: ExtractionOutcome, error: str, *, excluded: dict[str, int],
               fit: dict[str, float] | None = None) -> ExtractionResult:
        return ExtractionResult(
            method=self.method, quantity=quantity, value=None, unit=unit, method_record=self.record, window=None,
            points_used=0, points_excluded=excluded, fit=finite(dict(fit or {})), warnings=list(self.warnings),
            forced_on_untrusted=self.forced, outcome=outcome, error=error,
        )

    def refused(self, quantity: str, unit: Unit, problems: list[str], *, excluded: dict[str, int],
                fit: dict[str, float] | None = None) -> ExtractionResult:
        return self.not_ok(quantity, unit, "refused", "Refused: " + "; ".join(problems) + ". " + REFUSAL_HINT,
                           excluded=excluded, fit=fit)

    def failed(self, quantity: str, unit: Unit, error: str, *, excluded: dict[str, int],
               fit: dict[str, float] | None = None) -> ExtractionResult:
        return self.not_ok(quantity, unit, "failed", error, excluded=excluded, fit=fit)

    def all_not_ok(self, names: Sequence[tuple[str, Unit]], why: str | list[str], *, refused: bool,
                   excluded: dict[str, int], fit: dict[str, float] | None = None) -> list[ExtractionResult]:
        """A refused (``refused``) or failed result for every ``(quantity, unit)`` of ``names``."""
        if refused:
            problems = why if isinstance(why, list) else [why]
            return [self.refused(q, u, problems, excluded=excluded, fit=fit) for q, u in names]
        return [self.failed(q, u, str(why), excluded=excluded, fit=fit) for q, u in names]


# -- two-run methods -------------------------------------------------------------------------------------------------


def reference_check(method: str, d: RunData, reference: RunData) -> list[str]:
    """Provenance check of a two-run method (the run ``d`` against its ``reference``).

    Raises ``InvalidInputError`` (the call cannot be served) when the runs come from different backends (a simulated
    run never serves as the reference of a hardware run, nor the other way round: the result would be neither) or
    record different DUT geometries (two devices, or a profile edited between the runs: an area-based result would
    mix them). Returns the warnings of a weaker mismatch: different DUT profiles, an edited DUT profile, a geometry
    recorded by one run only, different pin maps (expected for an MFCMU and an SMU run of one device) or different DUT
    instances.
    """
    a, b = d.manifest, reference.manifest
    if a.backend != b.backend or a.simulated != b.simulated:
        raise InvalidInputError(
            f"{method}: run {d.run_id} (backend {a.backend}) and the reference run {reference.run_id} (backend "
            f"{b.backend}) come from different backends; compare runs of one backend (simulated data never serve "
            "as the reference of hardware data, nor the other way round)."
        )
    if a.dut_geometry is not None and b.dut_geometry is not None and a.dut_geometry != b.dut_geometry:
        raise InvalidInputError(
            f"{method}: run {d.run_id} and the reference run {reference.run_id} record different DUT geometries "
            f"({a.dut_geometry.model_dump(exclude_none=True)} vs {b.dut_geometry.model_dump(exclude_none=True)}): "
            "not one device; compare runs of the same device and profile."
        )
    warnings: list[str] = []
    profile, other = a.plan.request.dut_profile, b.plan.request.dut_profile
    if profile != other:
        warnings.append(f"different DUT profiles: {profile!r} (run {d.run_id}) vs {other!r} (reference "
                        f"{reference.run_id}); check that both runs measured the same device.")
    elif a.hashes.get("dut_profile") != b.hashes.get("dut_profile"):
        warnings.append(f"DUT profile {profile!r} changed between run {d.run_id} and the reference "
                        f"{reference.run_id}.")
    if (a.dut_geometry is None) != (b.dut_geometry is None):
        warnings.append("only one of the two runs records a DUT geometry; an area-based value takes the one it has.")
    if a.plan.request.pin_map != b.plan.request.pin_map:
        warnings.append(f"different pin maps: {a.plan.request.pin_map!r} vs {b.plan.request.pin_map!r} (expected "
                        "for an MFCMU and an SMU run of one device; otherwise check that they land the same pads).")
    if a.dut_instance != b.dut_instance:
        warnings.append(f"different DUT instances: {a.dut_instance!r} vs {b.dut_instance!r}")
    return warnings


def policy_params(policy: TrustPolicy) -> dict[str, Any]:
    """The trust policy as recorded in ``MethodRecord.params``."""
    return policy.model_dump()
