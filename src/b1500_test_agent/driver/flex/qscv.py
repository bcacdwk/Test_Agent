"""SMU quasi-static C-V FLEX builders (``MM 13``): ``QSV``, ``QST``, ``QSM``, ``QSL``, ``QSO``, ``QSC``, ``QSR``,
``QSZ``.

The ``QSV`` source sweeps start to stop (and back in mode 3) and measures at every step but start and stop: it steps
from ``V_N - cvoltage/2`` to ``V_N + cvoltage/2``, integrates the charge current over ``cinteg`` and measures the
leakage over ``linteg`` before and after (PG p115-117 (2-27 to 2-29)). Data per step: ``[DataL,] DataC
[,Source_data]`` (PG p49 (1-29)). ``QSZ 2`` measures the path's capacitance offset (terminals open at the device end),
``QSZ 1`` subtracts it. Errors 240-247: PG p580-581 (5-8 to 5-9). Conventions: ``core.py``.
"""

from __future__ import annotations

import math
from typing import Final

from b1500_test_agent.driver.flex.core import _channel, _choice, _num
from b1500_test_agent.driver.flex.smu import V_RANGE_CODES

QSCV_MODE: Final = 13
"""``MM 13[,chnum]``: quasi-static C-V; without a channel the ``QSV`` channel measures (PG PDF 471, p497)."""

QSCV_SWEEP_MODES: Final[dict[str, int]] = {"single": 1, "double": 3}
"""``QSV`` mode: 1 linear single stair, 3 linear double stair (PG p498 (4-180); else error 246)."""

QSCV_MAX_STEPS: Final = 1001
"""``QSV`` step = ``|start - stop| / |sweep step voltage| - 1``, 1 to 1001 (PG p498 (4-180))."""

QSCV_MAX_V: Final = 100.0
"""``QSV`` start/stop syntax domain, +/-100 V for MP/HRSMU (PG p498 (4-180)); module limits: ``modules.py``."""

QSCV_MAX_CVOLTAGE_V: Final = 10.0
"""``QSV`` cvoltage at most 10 V; the instrument cuts it to ``|sweep step voltage|`` (PG p498)."""

QSCV_RANGE_CODES: Final[dict[int, float]] = {-9: 1e-11, -10: 1e-10, -11: 1e-9, -12: 1e-8, -13: 1e-7, -14: 1e-6}
"""``QSR`` fixed current range code -> full scale (A), 10 pA to 1 uA, initial -11 (PG p496 (4-178))."""

QSCV_POST: Final[dict[str, int]] = {"start": 1, "stop": 2}
"""``QSM`` post: source value after a normal end, 1 start (initial), 2 stop (PG p494-495 (4-176))."""

QSCV_ABORT: Final[dict[bool, int]] = {False: 1, True: 2}
"""``QSM`` abort: 1 disabled (initial), 2 enabled (compliance, ADC overflow, oscillation) (PG p494 (4-176))."""

QSCV_OPERATION: Final[dict[str, int]] = {"normal": 0, "compatible": 1}
"""``QSC`` mode: 0 normal (initial), 1 4155C/4156C compatible (PG p493 (4-175))."""

QSZ_OFF: Final = 0
QSZ_ON: Final = 1
QSZ_MEASURE: Final = 2
"""``QSZ`` mode: 0 offset cancel off (initial), 1 on, 2 measure and return the offset (PG p499-500)."""


QST_CINTEG_S: Final = (1.0 / 60.0, 400.0)
"""``QST`` cinteg bounds in s, rounded to ``n / f_line`` with n = 1-20000 (PG p496-497 (4-178))."""

QST_LINTEG_S: Final = (1.0 / 60.0, 2.0)
"""``QST`` linteg bounds in s, rounded to ``n / f_line`` with n = 1-100 (PG p497 (4-179))."""

QST_MAX_HOLD_S: Final = 655.35
QST_HOLD_RESOLUTION_S: Final = 0.01
QST_MAX_DELAY_S: Final = 65.535
QST_DELAY_RESOLUTION_S: Final = 1e-4
"""``QST`` hold 0-655.35 s (10 ms), delay1/delay2 0-65.535 s (0.1 ms) (PG p497 (4-179))."""


def _finite(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return float(value)


def _on_grid(value: float, step: float) -> bool:
    return abs(value / step - round(value / step)) < 1e-6


def qsv(ch: int, mode: str, vrange: int, start: float, stop: float, cvoltage: float, steps: int,
        icomp: float) -> str:
    """``QSV chnum,mode,vrange,start,stop,cvoltage,step,Icomp``: the QSCV voltage sweep source (PG PDF 497-499);
    ``mode`` ``single``/``double``, ``vrange`` from Table 4-4."""
    if mode not in QSCV_SWEEP_MODES:
        raise ValueError(f"QSV mode must be 'single' or 'double', got {mode!r}")
    _choice(vrange, V_RANGE_CODES, "QSV range")
    start, stop = _finite(start, "QSV start"), _finite(stop, "QSV stop")
    if max(abs(start), abs(stop)) > QSCV_MAX_V:
        raise ValueError(f"QSV start/stop must be within +/-{QSCV_MAX_V:g} V, got {start:g}, {stop:g}")
    if start == stop:
        raise ValueError("QSV start and stop must be different")
    cvoltage = _finite(cvoltage, "QSV cvoltage")
    if not 0 < cvoltage <= QSCV_MAX_CVOLTAGE_V:
        raise ValueError(f"QSV cvoltage must be above 0 and at most {QSCV_MAX_CVOLTAGE_V:g} V, got {cvoltage:g}")
    if isinstance(steps, bool) or not isinstance(steps, int) or not 1 <= steps <= QSCV_MAX_STEPS:
        raise ValueError(f"QSV step must be an integer 1 to {QSCV_MAX_STEPS}, got {steps!r}")
    icomp = _finite(icomp, "QSV Icomp")
    if icomp == 0:
        raise ValueError("QSV Icomp must not be 0 (it is always sent, never the previous value)")
    return (f"QSV {_channel(ch)},{QSCV_SWEEP_MODES[mode]},{vrange},{_num(start)},{_num(stop)},{_num(cvoltage)},"
            f"{steps},{_num(icomp)}")


def qst(cinteg: float, linteg: float, hold: float, delay1: float, delay2: float) -> str:
    """``QST cinteg,linteg,hold,delay1,delay2``: QSCV integration times, hold time and the delays after each step's
    start and end, all always sent (PG PDF 496-497)."""
    cinteg, linteg = _finite(cinteg, "QST cinteg"), _finite(linteg, "QST linteg")
    if not QST_CINTEG_S[0] - 1e-9 <= cinteg <= QST_CINTEG_S[1]:
        raise ValueError(f"QST cinteg must be {QST_CINTEG_S[0]:.6g} to {QST_CINTEG_S[1]:g} s, got {cinteg:g}")
    if not QST_LINTEG_S[0] - 1e-9 <= linteg <= QST_LINTEG_S[1]:
        raise ValueError(f"QST linteg must be {QST_LINTEG_S[0]:.6g} to {QST_LINTEG_S[1]:g} s, got {linteg:g}")
    hold = _finite(hold, "QST hold")
    if not 0 <= hold <= QST_MAX_HOLD_S or not _on_grid(hold, QST_HOLD_RESOLUTION_S):
        raise ValueError(f"QST hold must be 0 to {QST_MAX_HOLD_S} s in 10 ms steps, got {hold}")
    for name, value in (("delay1", delay1), ("delay2", delay2)):
        value = _finite(value, f"QST {name}")
        if not 0 <= value <= QST_MAX_DELAY_S or not _on_grid(value, QST_DELAY_RESOLUTION_S):
            raise ValueError(f"QST {name} must be 0 to {QST_MAX_DELAY_S} s in 0.1 ms steps, got {value}")
    return f"QST {_num(cinteg)},{_num(linteg)},{_num(hold)},{_num(delay1)},{_num(delay2)}"


def qsm(abort: bool, post: str) -> str:
    """``QSM abort,post``: QSCV auto-abort (the source forces start) and the end value (PG PDF 494-495)."""
    if not isinstance(abort, bool):
        raise TypeError(f"QSM abort must be a bool, got {abort!r}")
    if post not in QSCV_POST:
        raise ValueError(f"QSM post must be 'start' or 'stop', got {post!r}")
    return f"QSM {QSCV_ABORT[abort]},{QSCV_POST[post]}"


def qsl(data: bool, compensation: bool) -> str:
    """``QSL data,compen``: leakage data output and compensation; ``QSL 0,0`` skips the leakage (PG PDF 493-494)."""
    if not isinstance(data, bool) or not isinstance(compensation, bool):
        raise TypeError(f"QSL takes two bools, got {data!r}, {compensation!r}")
    return f"QSL {int(data)},{int(compensation)}"


def qso(on: bool, ch: int | None = None, vcomp: float | None = None) -> str:
    """``QSO mode[,chnum[,Vcomp]]``: QSCV smart operation off (initial) or on with a dedicated offset-cancel SMU
    ``ch`` (not the measurement or sweep channel, error 247); needs ``QSC 0`` (PG PDF 495)."""
    if not isinstance(on, bool):
        raise TypeError(f"QSO mode must be a bool, got {on!r}")
    if not on:
        if ch is not None or vcomp is not None:
            raise ValueError("QSO 0 takes no channel or compliance (PG p495)")
        return "QSO 0"
    if ch is None:
        raise ValueError("QSO 1 needs the dedicated SMU channel (error 247)")
    text = f"QSO 1,{_channel(ch)}"
    if vcomp is not None:
        vcomp = _finite(vcomp, "QSO Vcomp")
        if vcomp == 0:
            raise ValueError("QSO Vcomp must not be 0")
        text += f",{_num(vcomp)}"
    return text


def qsc(operation: str) -> str:
    """``QSC mode``: QSCV operation ``normal`` (0, initial) or ``compatible`` (1, 4155C/4156C) (PG PDF 493)."""
    if operation not in QSCV_OPERATION:
        raise ValueError(f"QSC operation must be 'normal' or 'compatible', got {operation!r}")
    return f"QSC {QSCV_OPERATION[operation]}"


def qsr(code: int) -> str:
    """``QSR range``: fixed current range of the QSCV measurements (``QSCV_RANGE_CODES``, PG PDF 496)."""
    return f"QSR {_choice(code, QSCV_RANGE_CODES, 'QSR range')}"


def qsz(mode: int) -> str:
    """``QSZ mode``: offset cancel off/on, or 2 = measure it; after the setup and ``MM 13`` (PG PDF 499-500)."""
    return f"QSZ {_choice(mode, (QSZ_OFF, QSZ_ON, QSZ_MEASURE), 'QSZ mode')}"
