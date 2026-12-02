"""Data-quality classification of a run (blueprint 2.8 ``assess_quality``; rules R-QUAL-*).

Status letters decide trust (``TrustPolicy``): ``N`` ok; ``C``/``T`` limited (excluded from fits); ``V X F D G S U``
and unknown letters untrusted (extraction refused unless forced). The verdict is the worst row level, with two
refinements:

- **Compliance stop**: the rows after the first compliance row (``C``/``T`` on any measured column) whose measured
  values are all ``V`` are the dummy data (``199.999E+99``) of the automatic abort (``WM 2``): they are counted as
  ``aborted`` (no data), not as untrusted, and make the verdict ``limited`` ("compliance stop").
- **Analysed response at the noise floor**: ``primary`` names the measured columns the run's analyses read as their
  response (``registry.primary_columns``: the response columns of the methods that refuse a noise-dominated
  response); when one of them is noise-dominated or its noise is not estimable, the verdict is at least ``limited``.

Noise: ``noise_sigma`` is a robust white-noise estimate from second differences in acquisition order,
``sigma = 1.4826 * median(|y[i+1] - 2 y[i] + y[i-1]|) / sqrt(6)`` (a smooth curve has near-zero second differences,
white noise of standard deviation sigma gives second differences of standard deviation sqrt(6) sigma). The
signal-to-noise ratio is the value range over that sigma; below ``MIN_SNR`` a column is at its noise floor. With
fewer than ``MIN_NOISE_POINTS`` points the estimate is not made (curvature would dominate it). On a curve that is not
constant the noise is **not estimable** when the estimate is zero (more than half of the second differences are
exactly zero) or the curve takes fewer than ``MIN_LEVELS`` distinct values: measured readings are then quantized
coarser than their noise (a fixed range far above the signal reads exact zeros and single-digit flickers), so a zero
estimate means "no information", never "noise-free". ``signal_to_noise`` returns 0 for such a curve, so every
noise gate refuses it like a noise-dominated one (``noise_problem`` says which of the two).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

import numpy as np
import pandas as pd
from pydantic import ConfigDict, validate_call

from b1500_test_agent.analysis.dataset import TRUST_LEVELS, RunData, status_column
from b1500_test_agent.models.analysis import QualityReport, TrustLevel, TrustPolicy

MIN_SNR = 10.0
"""Signal range below ten times the noise estimate counts as noise-dominated (pure white noise gives about 5)."""

MIN_NOISE_POINTS = 7
"""Fewest points (five second differences) for a noise estimate."""

MIN_LEVELS = MIN_NOISE_POINTS - 2
"""Fewest distinct values of a varying curve whose noise can be estimated: as many as the fewest second differences
of an estimate (``MIN_NOISE_POINTS`` - 2). Fewer distinct readings are a quantization pattern, not a noise
sample."""

COMPLIANCE_LETTERS = frozenset("CT")
"""Status letters of a compliance event (on the channel itself or on another channel of the step)."""

ABORT_LETTER = "V"
"""Status of the dummy data (``199.999E+99``) that follows an automatic abort (``WM 2``)."""

_MAD_TO_SIGMA = 1.4826
_CALL_CONFIG = ConfigDict(arbitrary_types_allowed=True)


def second_differences(values: np.ndarray) -> np.ndarray:
    """Second differences of the finite values of ``values`` in their given order."""
    finite = np.asarray(values, dtype=float)
    finite = finite[np.isfinite(finite)]
    return np.diff(finite, 2) if finite.size >= 3 else np.empty(0)


def noise_sigma(values: np.ndarray, *, second_diffs: np.ndarray | None = None) -> float | None:
    """Robust white-noise standard deviation of a curve sampled in order (``None`` with fewer than
    ``MIN_NOISE_POINTS`` points). ``second_diffs`` lets a caller pool second differences of several segments."""
    d2 = second_differences(values) if second_diffs is None else second_diffs
    if d2.size < MIN_NOISE_POINTS - 2:
        return None
    return float(_MAD_TO_SIGMA * np.median(np.abs(d2)) / np.sqrt(6.0))


def _finite(values: np.ndarray) -> np.ndarray:
    array = np.asarray(values, dtype=float)
    return array[np.isfinite(array)]


def not_estimable(values: np.ndarray, sigma: float | None) -> str | None:
    """Why the noise of the varying curve ``values`` cannot be estimated (module docstring), else ``None``; also
    ``None`` for a constant curve or one with fewer than ``MIN_NOISE_POINTS`` finite points (nothing to judge)."""
    finite = _finite(values)
    if finite.size < MIN_NOISE_POINTS or float(np.ptp(finite)) == 0.0:
        return None
    levels = int(np.unique(finite).size)
    if levels < MIN_LEVELS:
        return f"only {levels} distinct values in {finite.size} readings"
    if sigma is not None and sigma <= 0:
        return "a zero estimate: more than half of its second differences are exactly zero"
    return None


def signal_to_noise(values: np.ndarray, sigma: float | None) -> float | None:
    """Value range over ``sigma``; 0 when the noise of the varying curve is not estimable (``not_estimable``: a zero
    estimate is no evidence of a noise-free signal); ``None`` when ``sigma`` is unknown (too few points) or the curve
    is constant or empty."""
    finite = _finite(values)
    if sigma is None or finite.size == 0:
        return None
    spread = float(np.ptp(finite))
    if not_estimable(finite, sigma) is not None:
        return 0.0
    if spread == 0.0 or sigma <= 0:
        return None
    return float(spread / sigma)


def noise_problem(values: np.ndarray, sigma: float | None = None) -> str | None:
    """Why a response ``values`` (acquisition order) is not a signal above its noise: its noise is not estimable or
    its range is below ``MIN_SNR`` times the noise estimate (``sigma``, default ``noise_sigma(values)``); ``None``
    when it is a signal or cannot be judged (too few points, constant). The text follows the column name."""
    sigma = noise_sigma(values) if sigma is None else sigma
    reason = not_estimable(values, sigma)
    if reason is not None:
        return (f"has a noise level that is not estimable ({reason}; readings quantized coarser than the noise, e.g. "
                "a fixed range far above the current): no signal can be shown above it")
    ratio = signal_to_noise(values, sigma)
    if ratio is not None and ratio < MIN_SNR:
        return f"is noise-dominated (range {ratio:.1f}x the noise estimate, < {MIN_SNR:g})"
    return None


def column_noise(
    d: RunData, column: str, policy: TrustPolicy | None = None
) -> tuple[float | None, float | None]:
    """``(sigma, snr)`` of a measured column over its ``ok`` points, second differences taken within each segment
    in acquisition order (``snr`` 0 when the noise is not estimable, see ``signal_to_noise``)."""
    sigma, values = _column_values(d, column, policy)
    return sigma, signal_to_noise(values, sigma)


def _column_values(d: RunData, column: str, policy: TrustPolicy | None) -> tuple[float | None, np.ndarray]:
    policy = policy if policy is not None else TrustPolicy()
    pooled: list[np.ndarray] = []
    kept: list[np.ndarray] = []
    for segment in d.segments():
        rows = d.rows(segment)
        ok = rows[status_column(column)].map(lambda s: policy.classify(str(s)) == "ok").to_numpy(dtype=bool)
        values = rows[column].to_numpy(dtype=float)[ok]
        pooled.append(second_differences(values))
        kept.append(values)
    d2 = np.concatenate(pooled) if pooled else np.empty(0)
    sigma = noise_sigma(np.empty(0), second_diffs=d2)
    return sigma, np.concatenate(kept) if kept else np.empty(0)


def aborted_rows(rows: pd.DataFrame, measured: Sequence[str]) -> np.ndarray:
    """Rows (boolean mask over ``rows``, acquisition order) after the first compliance row whose measured values are
    all ``ABORT_LETTER``: the dummy data of an automatic abort, which carry no data."""
    if not measured or rows.empty:
        return np.zeros(len(rows), dtype=bool)
    letters = rows[[status_column(c) for c in measured]].astype(str)
    compliance = letters.isin(COMPLIANCE_LETTERS).any(axis=1).to_numpy()
    if not compliance.any():
        return np.zeros(len(rows), dtype=bool)
    first = int(np.argmax(compliance))
    dummy = (letters == ABORT_LETTER).all(axis=1).to_numpy()
    return dummy & (np.arange(len(rows)) > first)


_MEANING = {"limited": "limited, excluded from fits", "untrusted": "untrusted, extraction refused unless forced"}


@validate_call(config=_CALL_CONFIG)
def assess_quality(d: RunData, criteria: TrustPolicy | None = None, *,
                   primary: Sequence[str] = ()) -> QualityReport:
    """Classify every point of ``d`` under ``criteria`` (a recipe's ``QualityCriteria`` or any ``TrustPolicy``;
    default ``TrustPolicy()``, the recipe default classes): status counts overall and per measured column, row
    trust fractions (the dummy rows of a compliance stop count as ``limited`` and in ``aborted``), noise and SNR per
    measured column, verdict = worst row level (no points → ``untrusted``), at least ``limited`` when a ``primary``
    column (the analysed response) is at its noise floor (module docstring)."""
    policy = criteria if criteria is not None else TrustPolicy()
    table = d.table
    measured = d.measured_columns
    unknown = sorted(set(primary) - set(measured))
    if unknown:
        raise ValueError(f"primary columns {unknown} are not measured columns of run {d.run_id}: {measured}")
    dummy = aborted_rows(table, measured)
    counts: Counter[str] = Counter()
    per_column: dict[str, dict[str, int]] = {}
    warnings: list[str] = []
    for column in measured:
        column_counts = {str(k): int(v) for k, v in sorted(table[status_column(column)].value_counts().items())}
        per_column[column] = column_counts
        counts.update(column_counts)
        letters = table[status_column(column)].astype(str)
        for letter, count in column_counts.items():
            level = policy.classify(letter)
            stopped = int(((letters == letter).to_numpy() & dummy).sum())
            if stopped:
                warnings.append(f"{column}: {stopped} point(s) with status {letter} after the compliance stop "
                                "(dummy data of the automatic abort: no data).")
            if level != "ok" and count > stopped:
                warnings.append(f"{column}: {count - stopped} point(s) with status {letter} ({_MEANING[level]}).")

    levels = d.trust_levels(policy).to_numpy(dtype=object).copy()
    levels[dummy] = "limited"
    points = len(table)
    fractions: dict[TrustLevel, float] = {
        level: (float((levels == level).sum()) / points if points else 0.0) for level in TRUST_LEVELS
    }
    aborted = int(dummy.sum())
    if aborted:
        last = int(table["step"].iloc[int(np.argmax(dummy)) - 1])
        warnings.append(f"Compliance stop: the run aborted automatically after step {last} (WM 2); the {aborted} "
                        "row(s) after it carry no data.")
    noise: dict[str, float] = {}
    snr: dict[str, float] = {}
    floor_primary: list[str] = []
    for column in measured:
        sigma, values = _column_values(d, column, policy)
        if sigma is not None:
            noise[column] = sigma
        ratio = signal_to_noise(values, sigma)
        if ratio is not None:
            snr[column] = ratio
        reason = not_estimable(values, sigma)
        role = ("the analysed response: no value is extracted from it" if column in primary else
                "normal for leakage or bias currents, a red flag for the response being analysed")
        if reason is not None:
            warnings.append(f"{column}: the noise is not estimable ({reason}; readings quantized coarser than the "
                            f"noise, e.g. a fixed range far above the signal): no signal shows above it ({role}).")
        elif ratio is not None and ratio < MIN_SNR:
            warnings.append(f"{column}: signal range is only {ratio:.1f}x its noise estimate (< {MIN_SNR:g}): at the "
                            f"noise floor ({role}).")
        if column in primary and ratio is not None and ratio < MIN_SNR:
            floor_primary.append(column)
    if points == 0:
        verdict: TrustLevel = "untrusted"
        warnings.append("The run table has no points.")
    elif fractions["untrusted"] > 0:
        verdict = "untrusted"
    elif fractions["limited"] > 0 or floor_primary:
        verdict = "limited"
    else:
        verdict = "ok"
    return QualityReport(
        counts=dict(sorted(counts.items())),
        fractions=fractions,
        noise=noise,
        verdict=verdict,
        warnings=warnings,
        points=points,
        columns=per_column,
        snr=snr,
        aborted=aborted,
        noise_floor=floor_primary,
    )
