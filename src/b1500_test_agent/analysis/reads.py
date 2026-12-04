"""Per-read quantities of multi-read runs: program/read runs (``nvm.py``) and stress-measure runs (``stress.py``).

A read is the rows of one ``cycle`` that one staircase or spot measurement produced. Its quantity is the threshold of
a ``mosfet.py`` method (``read_vth``) or a current (``read_current``: a spot read's mean over its trusted samples, a
sweep's value at ``x = at_v``). Each read is judged like the method it uses: untrusted points refuse it unless
``force``, limited points never enter; a refused or failed read is a ``ReadValue`` without a value, with the reason.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Literal

import numpy as np
import pandas as pd

from b1500_test_agent.analysis.common import analysed_rows, interpolate
from b1500_test_agent.analysis.dataset import RunData
from b1500_test_agent.analysis.mosfet import vth_constant_current, vth_linear_extrapolation
from b1500_test_agent.errors import InvalidInputError
from b1500_test_agent.models.analysis import TrustPolicy

VthMethod = Literal["constant_current", "linear_extrapolation"]


@dataclass
class Read:
    """One read: its ``cycle``, ``state`` (program/read: ``initial``, ``program``, ``erase``; stress-measure:
    ``reference``, ``stress``, ``recovery``), its rows and its time ``t_s`` (stress-measure runs)."""

    cycle: int
    state: str
    rows: pd.DataFrame
    t_s: float = math.nan


@dataclass
class ReadValue:
    """A per-read quantity: ``value`` (``None`` when refused or failed: ``why``), forced, points used, the samples of
    a spot read, warnings."""

    value: float | None
    why: str = ""
    refused: bool = False
    forced: bool = False
    points: int = 0
    samples: list[float] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def sweeps(read: Read, x: str) -> bool:
    """True when ``read`` sweeps ``x`` (a staircase read)."""
    return x in read.rows.columns and read.rows[x].nunique(dropna=True) > 1


def read_vth(d: RunData, read: Read, *, method: VthMethod, i_crit_a: float, w_over_l: float | None, x: str, y: str,
             force: bool, policy: TrustPolicy, label: str, not_swept: str) -> ReadValue:
    """The threshold of one staircase read (linear extrapolation keeps the Vd/2 term: every read has the same bias);
    ``label`` prefixes the read's failure and warnings, ``not_swept`` says why a spot read has none."""
    if not sweeps(read, x):
        return ReadValue(None, why=not_swept)
    sub = d.subset(read.rows)
    if method == "constant_current":
        found = vth_constant_current(sub, i_crit_a=i_crit_a, w_over_l=w_over_l, force=force, x=x, y=y,
                                     criteria=policy)
    else:
        found = vth_linear_extrapolation(sub, subtract_half_vd=False, force=force, x=x, y=y, criteria=policy)
    if found.value is None:
        return ReadValue(None, why=label + (found.error or found.outcome), refused=found.outcome == "refused")
    return ReadValue(float(found.value), forced=found.forced_on_untrusted, points=found.points_used,
                     warnings=[label + w for w in found.warnings])


def read_current(d: RunData, read: Read, *, x: str, y: str, at_v: float | None, force: bool, policy: TrustPolicy,
                 where: str) -> ReadValue:
    """``y`` of one read: a spot read's mean over its trusted samples, or a sweep's value at ``x = at_v``; ``where``
    names the read in reasons and warnings.

    Raises:
        InvalidInputError: For a sweep read without ``at_v``.
    """
    sub = d.subset(read.rows)
    r = analysed_rows(sub, x if x in sub.table.columns else y, y, policy, segment=None)
    problems = r.problems(where, noise=False)
    if problems and not force:
        return ReadValue(None, why="refused: " + "; ".join(problems), refused=True)
    forced = bool(problems)
    warnings = [f"forced on untrusted data in {where}"] if forced else []
    if r.size == 0:
        return ReadValue(None, why=f"{where}: no trusted point of {y}")
    if not sweeps(read, x):
        return ReadValue(float(np.mean(r.ys)), forced=forced, points=int(r.size), samples=[float(v) for v in r.ys],
                         warnings=warnings)
    if at_v is None:
        raise InvalidInputError(f"{where} is a sweep of {x}: pass at_v=<volts> for the {y} value")
    found = interpolate(r.xs, r.ys, at_v)
    if found is None:
        return ReadValue(None, why=f"{where}: {x} = {at_v:g} V lies outside its trusted points")
    return ReadValue(found[0], forced=forced, points=int(r.size), warnings=warnings)
