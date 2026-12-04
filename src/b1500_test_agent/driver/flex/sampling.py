"""SMU sampling FLEX builders (``MM 10``): ``MCC``, ``ML``, ``MT``, ``MSC``, ``MV``, ``MI``.

On ``XE`` the ``MV``/``MI`` sources force their base value, after ``h_base`` their bias value (time origin ``t``) and
``h_bias`` later the first sample is taken, then one per ``interval`` until ``number`` results: ``time = t + h_bias +
(index - 1) x interval`` (PG PDF 112-114; ``MT`` PDF 475-476). ``DV``/``DI`` sources keep their output; after an
automatic abort (``MSC``) the sources force their base value and the remaining data read ``199.999E+99``. Time stamps
(``TSC``/``TSR``) and the conventions: ``core.py``.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

from b1500_test_agent.driver.flex.core import _channel, _channels, _choice, _int, _num, _with_channels
from b1500_test_agent.driver.flex.smu import I_RANGE_CODES, V_RANGE_CODES

# -- Parameter domains -------------------------------------------------------------------------------------------

SAMPLING_MODE = 10
"""``MM`` mode of the sampling measurement (Table 4-28, PDF 471)."""

LINEAR_SAMPLING = 1
"""``ML`` mode 1: linear sampling, the initial setting (PDF 469)."""

LOG_SAMPLING_DENSITY: dict[int, int] = {2: 10, 3: 25, 4: 50, 5: 100, 6: 250, 7: 500}
"""``ML`` modes 2-7: logarithmic sampling with that many data per decade (PDF 470)."""

LOG_SAMPLING_DECADES = 11
"""Log sampling holds at most ``1 + density x 11`` results (``MT`` number, PDF 475)."""

MT_MIN_INTERVAL_S = 0.0001
MT_MAX_INTERVAL_S = 65.535
MT_FAST_INTERVAL_S = 0.002
"""Below 2 ms: linear only, ``interval >= 0.0001 + 0.00002 x (channels - 1)``, a negative ``h_bias``
allowed, no SPGU (PDF 474-475)."""

MT_MAX_HOLD_S = 655.35
MT_HOLD_RESOLUTION_S = 0.01
MT_NEGATIVE_HOLD_S = (-0.09, -0.0001)
"""``h_bias`` range for intervals below 2 ms, 0.1 ms resolution (PDF 475)."""

MT_MAX_NUMBER = 100001
"""``MT`` number upper bound for one measurement channel (linear: 100001 / channels; PDF 475)."""

MAX_CHANNELS_MCC = 15
"""``MCC`` takes at most 15 channels (PDF 461)."""

SAMPLING_ABORT = {False: 1, True: 2}
"""``MSC`` abort parameter: 1 disables, 2 enables the automatic abort (PDF 473)."""

SAMPLING_POST = {"base": 1, "bias": 2}
"""``MSC`` post parameter: output after a normal end, 1 base value, 2 bias value (initial setting; PDF 473)."""


def _finite(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return float(value)


def _on_grid(value: float, step: float) -> bool:
    return abs(value / step - round(value / step)) < 1e-6


# -- Builders ------------------------------------------------------------------------------------------------------


def mcc(chs: Sequence[int] = ()) -> str:
    """``MCC [chnum...]``: clear the ``MV``/``MI``/``MSP`` sampling sources, all without channels (PG PDF 461)."""
    return _with_channels("MCC", _channels(chs, limit=MAX_CHANNELS_MCC, required=False))


def ml(mode: int) -> str:
    """``ML mode``: sampling mode, 1 linear (initial), 2-7 logarithmic (``LOG_SAMPLING_DENSITY``) (PG PDF 469-470)."""
    return f"ML {_choice(mode, (LINEAR_SAMPLING, *LOG_SAMPLING_DENSITY), 'ML mode')}"


def mt(h_bias: float, interval: float, number: int, h_base: float = 0.0) -> str:
    """``MT h_bias,interval,number,h_base``: sampling timing in seconds (PG PDF 474-476, printed 4-156).

    Holds 0-655.35 s on a 10 ms grid (a negative ``h_bias`` needs ``interval`` < 2 ms); ``interval`` 0.0001-65.535 s
    on a 1 ms grid (10 us below 2 ms). Off-grid values are refused: the instrument would round them, so the preview
    would not be what runs. ``h_base`` is always sent.
    """
    h_bias, interval, h_base = (_finite(v, n) for v, n in ((h_bias, "MT h_bias"), (interval, "MT interval"),
                                                             (h_base, "MT h_base")))
    if not MT_MIN_INTERVAL_S <= interval <= MT_MAX_INTERVAL_S:
        raise ValueError(f"MT interval must be {MT_MIN_INTERVAL_S} to {MT_MAX_INTERVAL_S} s, got {interval}")
    fast = interval < MT_FAST_INTERVAL_S
    if not _on_grid(interval, 0.00001 if fast else 0.001):
        raise ValueError(f"MT interval {interval} s is off its resolution ({'10 us' if fast else '1 ms'})")
    if h_bias < 0:
        low, high = MT_NEGATIVE_HOLD_S
        if not fast or not low <= h_bias <= high or not _on_grid(h_bias, 0.0001):
            raise ValueError(f"a negative MT h_bias ({h_bias} s) needs interval < 2 ms and -0.09 to -0.0001 s in "
                             "0.1 ms steps")
    elif h_bias > MT_MAX_HOLD_S or not _on_grid(h_bias, MT_HOLD_RESOLUTION_S):
        raise ValueError(f"MT h_bias must be 0 to {MT_MAX_HOLD_S} s in 10 ms steps, got {h_bias}")
    if not 0 <= h_base <= MT_MAX_HOLD_S or not _on_grid(h_base, MT_HOLD_RESOLUTION_S):
        raise ValueError(f"MT h_base must be 0 to {MT_MAX_HOLD_S} s in 10 ms steps, got {h_base}")
    if not 1 <= _int(number, "MT number") <= MT_MAX_NUMBER:
        raise ValueError(f"MT number must be 1 to {MT_MAX_NUMBER}, got {number}")
    return f"MT {_num(h_bias)},{_num(interval)},{number},{_num(h_base)}"


def msc(abort: bool, post: str | None = None) -> str:
    """``MSC abort[,post]``: auto-abort (compliance, oscillation, ADC overflow) and the ``MV``/``MI`` output after a
    normal end, ``base`` or ``bias`` (omitted: bias) (PG PDF 472-473)."""
    if not isinstance(abort, bool):
        raise TypeError(f"MSC abort must be a bool, got {abort!r}")
    if post is None:
        return f"MSC {SAMPLING_ABORT[abort]}"
    if post not in SAMPLING_POST:
        raise ValueError(f"MSC post must be one of {sorted(SAMPLING_POST)}, got {post!r}")
    return f"MSC {SAMPLING_ABORT[abort]},{SAMPLING_POST[post]}"


def mv(ch: int, vrange: int, base: float, bias: float, icomp: float) -> str:
    """``MV chnum,vrange,base,bias,Icomp``: SMU voltage source synchronized with the sampling (PG PDF 477-478);
    clears and is cleared by ``MI``."""
    _choice(vrange, V_RANGE_CODES, "MV vrange")
    _finite(base, "MV base")
    _finite(bias, "MV bias")
    if _finite(icomp, "MV Icomp") == 0:
        raise ValueError("MV Icomp must not be 0 A (PG PDF 478)")
    return f"MV {_channel(ch)},{vrange},{_num(base)},{_num(bias)},{_num(icomp)}"


def mi(ch: int, irange: int, base: float, bias: float, vcomp: float) -> str:
    """``MI chnum,irange,base,bias,Vcomp``: SMU current source synchronized with the sampling, base and bias of one
    polarity (PG PDF 468-469); clears and is cleared by ``MV``."""
    _choice(irange, frozenset(I_RANGE_CODES), "MI irange")
    base, bias = _finite(base, "MI base"), _finite(bias, "MI bias")
    if base * bias < 0:
        raise ValueError(f"MI base and bias must have the same polarity (PG PDF 469), got {base} and {bias}")
    _finite(vcomp, "MI Vcomp")
    return f"MI {_channel(ch)},{irange},{_num(base)},{_num(bias)},{_num(vcomp)}"
