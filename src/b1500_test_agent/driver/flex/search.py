"""SMU search and quasi-pulsed FLEX builders: ``MM 14`` linear search (``LS*``, ``LG*``), ``MM 15`` binary search
(``BS*``, ``BG*``) and ``MM 9`` quasi-pulsed spot (``BDV``, ``BDT``, ``BDM``) (operation PG PDF 106-111).

A search source steps (linear) or halves its change (binary) until its monitor reaches the target; a synchronous source
(``LSS*``/``BSS*``, sent after the search source, which clears it) forces ``polarity x search + offset``. The monitor
measures its compliance side and the target must stay within its compliance (errors 279, 275). MM 9 sweeps from start
towards stop (``|start - stop| >= 10 V``) until the output settles, then measures once. Status ``G``: target not
found or MM 9 detection timeout; ``S``: automatic abort (Table 1-10, PDF 53). No time stamps. Conventions: ``core.py``.
"""

from __future__ import annotations

import math

from b1500_test_agent.driver.flex.core import _channel, _choice, _num
from b1500_test_agent.driver.flex.smu import I_OUTPUT_RANGE_CODES, I_RANGE_CODES, V_RANGE_CODES

# -- Measurement modes -------------------------------------------------------------------------------------------

QUASI_PULSED_SPOT_MODE = 9
"""``MM 9[,chnum]``: quasi-pulsed spot measurement (Table 4-28, PG PDF 471)."""

LINEAR_SEARCH_MODE = 14
"""``MM 14``: linear search measurement, no channel list (Table 4-28, PG PDF 471)."""

BINARY_SEARCH_MODE = 15
"""``MM 15``: binary search measurement, no channel list (Table 4-28, PG PDF 471)."""

SEARCH_MODES = frozenset({QUASI_PULSED_SPOT_MODE, LINEAR_SEARCH_MODE, BINARY_SEARCH_MODE})
"""The SMU search measurement modes of kind ``smu_search`` (MM syntax PG PDF 470)."""

# -- Parameter domains -------------------------------------------------------------------------------------------

SEARCH_MAX_HOLD_S = 655.35
SEARCH_HOLD_RESOLUTION_S = 0.01
"""``LSTM``/``BST``/``BDT`` hold time: 0 to 655.35 s, 10 ms resolution (PG PDF 459, p374, p365)."""

SEARCH_MAX_DELAY_S = 65.535
"""``LSTM``/``BST`` delay: 0 to 65.535 s, 0.1 ms resolution (PG PDF 459, p374)."""

BDT_MAX_DELAY_S = 6.5535
SEARCH_DELAY_RESOLUTION_S = 1e-4
"""``BDT`` delay: 0 to 6.5535 s; every search delay has 0.1 ms resolution (PG PDF 365, p374, p459)."""

LINEAR_SEARCH_MAX_STEPS = 1001
"""Most search steps of ``LSV``/``LSI`` (PG PDF 460, p454)."""

BDV_MIN_SPAN_V = 10.0
"""``BDV``: ``|start - stop|`` must be 10 V or more (PG PDF 365, p107)."""

SMU_SEARCH_MAX_V = 100.0
SMU_SEARCH_MAX_I = 0.1
"""Syntax domain of search levels and targets over the MP/HRSMU (PG PDF 365-368); module limits: ``modules.py``."""

LINEAR_JUDGE: dict[str, int] = {"below": 0, "above": 1}
"""``LGI``/``LGV`` mode: the result is the first step reading 0 = ``<= target``, 1 = ``>= target`` (PG PDF 443)."""

BINARY_LIMIT_MODE = 0
BINARY_REPEAT_MODE = 1
BINARY_MAX_REPEAT = 16
"""``BGI``/``BGV`` mode 0 = limit (stop at ``target +/- condition``), 1 = repeat count 1-16 (PG PDF 366, p368)."""

BINARY_CONTROL: dict[str, int] = {"normal": 0, "cautious": 1}
"""``BSM`` output control mode (PG PDF 370-372, Figure 4-2)."""

SEARCH_ABORT: dict[bool, int] = {False: 1, True: 2}
"""``LSM``/``BSM`` automatic abort: 1 disabled (initial setting), 2 enabled (PG PDF 454-455, p370)."""

SEARCH_POST: dict[str, int] = {"start": 1, "stop": 2, "last": 3}
"""``LSM``/``BSM`` output after a normal end: 1 start (initial), 2 stop, 3 the value at the target (PG PDF 455)."""

SEARCH_SYNC_POLARITY: dict[int, int] = {-1: 0, 1: 1}
"""``LSS*``/``BSS*`` polarity: 0 negative (``-search + offset``), 1 positive (PG PDF 372, 455-456)."""

BDM_INTERVALS: dict[str, int] = {"short": 0, "long": 1}
"""``BDM`` settling detection: 0 short (initial; > 1 V/ms, <= 3 s), 1 long (> 0.1 V/ms, <= 12 s) (PG PDF 364)."""

BDM_MODES: dict[str, int] = {"V": 0, "I": 1}
"""``BDM`` measurement mode: 0 voltage (default), 1 current (PG PDF 364)."""


def _finite(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return float(value)


def _on_grid(value: float, step: float) -> bool:
    return abs(value / step - round(value / step)) < 1e-6


def _timing(hold: float, delay: float, name: str, max_delay: float) -> tuple[float, float]:
    hold, delay = _finite(hold, f"{name} hold"), _finite(delay, f"{name} delay")
    if not 0 <= hold <= SEARCH_MAX_HOLD_S or not _on_grid(hold, SEARCH_HOLD_RESOLUTION_S):
        raise ValueError(f"{name} hold must be 0 to {SEARCH_MAX_HOLD_S} s in 10 ms steps, got {hold}")
    if not 0 <= delay <= max_delay or not _on_grid(delay, SEARCH_DELAY_RESOLUTION_S):
        raise ValueError(f"{name} delay must be 0 to {max_delay} s in 0.1 ms steps, got {delay}")
    return hold, delay


def _comp(value: float, name: str) -> float:
    if _finite(value, name) == 0:
        raise ValueError(f"{name} must not be 0 (it is always sent, never the previous value)")
    return float(value)


def _level(value: float, name: str, *, current: bool) -> float:
    value = _finite(value, name)
    limit = SMU_SEARCH_MAX_I if current else SMU_SEARCH_MAX_V
    if abs(value) > limit:
        raise ValueError(f"{name} must be within +/-{limit:g} {'A' if current else 'V'}, got {value}")
    return value


def _start_stop(start: float, stop: float, name: str, *, current: bool) -> tuple[float, float]:
    start = _level(start, f"{name} start", current=current)
    stop = _level(stop, f"{name} stop", current=current)
    if start == stop:
        raise ValueError(f"{name} start and stop must be different (error 276, PG PDF 582)")
    return start, stop


def _polarity(polarity: int, name: str) -> int:
    if isinstance(polarity, bool) or polarity not in SEARCH_SYNC_POLARITY:
        raise ValueError(f"{name} polarity must be +1 or -1, got {polarity!r}")
    return SEARCH_SYNC_POLARITY[polarity]


def _linear_steps(start: float, stop: float, step: float) -> int:
    """Number of ``LSV``/``LSI`` steps from ``start`` towards ``stop``, the last one not beyond ``stop``."""
    return math.floor(abs(stop - start) / abs(step) + 1e-9) + 1


def _linear(start: float, stop: float, step: float, name: str, *, current: bool) -> tuple[float, float, float]:
    start, stop = _start_stop(start, stop, name, current=current)
    step = _finite(step, f"{name} step")
    if step == 0 or (step > 0) != (stop > start):
        raise ValueError(f"{name} step must be non-zero and point from start to stop (PG PDF 460), got {step}")
    if _linear_steps(start, stop, step) > LINEAR_SEARCH_MAX_STEPS:
        raise ValueError(f"{name}: at most {LINEAR_SEARCH_MAX_STEPS} search steps (PG PDF 460), got "
                         f"{_linear_steps(start, stop, step)}")
    return start, stop, step


# -- Linear search (MM 14) -----------------------------------------------------------------------------------------


def lstm(hold: float, delay: float) -> str:
    """``LSTM hold,delay``: hold time and per-step delay of the linear search (PG PDF 459, printed 4-141)."""
    hold, delay = _timing(hold, delay, "LSTM", SEARCH_MAX_DELAY_S)
    return f"LSTM {_num(hold)},{_num(delay)}"


def lsm(abort: bool, post: str) -> str:
    """``LSM abort,post``: linear search auto-abort and output after a normal end, both always sent (PG PDF 454-455)."""
    if not isinstance(abort, bool):
        raise TypeError(f"LSM abort must be a bool, got {abort!r}")
    return f"LSM {SEARCH_ABORT[abort]},{SEARCH_POST[_post(post, 'LSM')]}"


def lsvm(sense: bool) -> str:
    """``LSVM mode``: linear search data, ``Data_search`` (0, initial) or plus ``Data_sense`` (1) (PG PDF 460)."""
    if not isinstance(sense, bool):
        raise TypeError(f"LSVM takes a bool, got {sense!r}")
    return f"LSVM {1 if sense else 0}"


def lgi(ch: int, judge: str, irange: int, target: float) -> str:
    """``LGI chnum,mode,range,target``: current monitor of the linear search (PG PDF 443); ``judge`` per
    ``LINEAR_JUDGE``, ``irange`` from Table 4-3. Clears ``LGV``; ignores ``RI``."""
    return _monitor_linear("LGI", ch, judge, irange, target, current=True)


def lgv(ch: int, judge: str, vrange: int, target: float) -> str:
    """``LGV chnum,mode,range,target``: linear search voltage monitor, as ``lgi`` (PG PDF 444); clears ``LGI``."""
    return _monitor_linear("LGV", ch, judge, vrange, target, current=False)


def _monitor_linear(mnemonic: str, ch: int, judge: str, rng: int, target: float, *, current: bool) -> str:
    if judge not in LINEAR_JUDGE:
        raise ValueError(f"{mnemonic} judge must be 'below' or 'above', got {judge!r}")
    _choice(rng, I_RANGE_CODES if current else V_RANGE_CODES, f"{mnemonic} range")
    target = _level(target, f"{mnemonic} target", current=current)
    return f"{mnemonic} {_channel(ch)},{LINEAR_JUDGE[judge]},{rng},{_num(target)}"


def lsv(ch: int, vrange: int, start: float, stop: float, step: float, icomp: float) -> str:
    """``LSV chnum,range,start,stop,step,Icomp``: linear search voltage source, ``step`` from start towards stop, at
    most 1001 steps (PG PDF 459-460). Clears ``LSI``, ``LSSI``, ``LSSV``."""
    _choice(vrange, V_RANGE_CODES, "LSV range")
    start, stop, step = _linear(start, stop, step, "LSV", current=False)
    icomp = _comp(icomp, "LSV Icomp")
    return f"LSV {_channel(ch)},{vrange},{_num(start)},{_num(stop)},{_num(step)},{_num(icomp)}"


def lsi(ch: int, irange: int, start: float, stop: float, step: float, vcomp: float) -> str:
    """``LSI chnum,range,start,stop,step,Vcomp``: linear search current source, as ``lsv`` (PG PDF 453-454). Clears
    ``LSV``, ``LSSI``, ``LSSV``."""
    _choice(irange, I_OUTPUT_RANGE_CODES, "LSI range")
    start, stop, step = _linear(start, stop, step, "LSI", current=True)
    vcomp = _comp(vcomp, "LSI Vcomp")
    return f"LSI {_channel(ch)},{irange},{_num(start)},{_num(stop)},{_num(step)},{_num(vcomp)}"


def lssv(ch: int, polarity: int, offset: float, icomp: float) -> str:
    """``LSSV chnum,polarity,offset,Icomp``: synchronous voltage source, sent after ``LSV`` (PG PDF 456-457)."""
    return _sync("LSSV", ch, polarity, offset, icomp, current=False)


def lssi(ch: int, polarity: int, offset: float, vcomp: float) -> str:
    """``LSSI chnum,polarity,offset,Vcomp``: synchronous current source, sent after ``LSI`` (PG PDF 455-456)."""
    return _sync("LSSI", ch, polarity, offset, vcomp, current=True)


def _sync(mnemonic: str, ch: int, polarity: int, offset: float, comp: float, *, current: bool) -> str:
    code = _polarity(polarity, mnemonic)
    offset = _level(offset, f"{mnemonic} offset", current=current)
    comp = _comp(comp, f"{mnemonic} compliance")
    return f"{mnemonic} {_channel(ch)},{code},{_num(offset)},{_num(comp)}"


# -- Binary search (MM 15) -----------------------------------------------------------------------------------------


def bst(hold: float, delay: float) -> str:
    """``BST hold,delay``: hold time and delay of the binary search (PG PDF 374, printed 4-56)."""
    hold, delay = _timing(hold, delay, "BST", SEARCH_MAX_DELAY_S)
    return f"BST {_num(hold)},{_num(delay)}"


def bsm(control: str, abort: bool, post: str) -> str:
    """``BSM mode,abort,post``: binary search output control (``BINARY_CONTROL``), auto-abort and output after a
    normal end, all always sent (PG PDF 370-372)."""
    if control not in BINARY_CONTROL:
        raise ValueError(f"BSM control must be 'normal' or 'cautious', got {control!r}")
    if not isinstance(abort, bool):
        raise TypeError(f"BSM abort must be a bool, got {abort!r}")
    return f"BSM {BINARY_CONTROL[control]},{SEARCH_ABORT[abort]},{SEARCH_POST[_post(post, 'BSM')]}"


def bsvm(sense: bool) -> str:
    """``BSVM mode``: binary search data, ``Data_search`` (0, initial) or plus ``Data_sense`` (1) (PG PDF 375)."""
    if not isinstance(sense, bool):
        raise TypeError(f"BSVM takes a bool, got {sense!r}")
    return f"BSVM {1 if sense else 0}"


def bgi(ch: int, mode: int, condition: float, irange: int, target: float) -> str:
    """``BGI chnum,mode,condition,range,target``: current monitor of the binary search (PG PDF 366-367): mode 0
    stops at ``target +/- condition``, 1 after ``condition`` (1-16) output changes. Clears ``BGV``; ignores ``RI``."""
    return _monitor_binary("BGI", ch, mode, condition, irange, target, current=True)


def bgv(ch: int, mode: int, condition: float, vrange: int, target: float) -> str:
    """``BGV chnum,mode,condition,range,target``: voltage monitor of the binary search, as ``bgi`` (PG PDF 367-369)."""
    return _monitor_binary("BGV", ch, mode, condition, vrange, target, current=False)


def _monitor_binary(mnemonic: str, ch: int, mode: int, condition: float, rng: int, target: float, *,
                    current: bool) -> str:
    _choice(mode, (BINARY_LIMIT_MODE, BINARY_REPEAT_MODE), f"{mnemonic} mode")
    if mode == BINARY_LIMIT_MODE:
        condition = _finite(condition, f"{mnemonic} limit")
        if condition <= 0:
            raise ValueError(f"{mnemonic} limit (mode 0) must be positive, got {condition}")
        cond_text = _num(condition)
    else:
        if isinstance(condition, bool) or not isinstance(condition, int | float) or condition != int(condition) \
                or not 1 <= int(condition) <= BINARY_MAX_REPEAT:
            raise ValueError(f"{mnemonic} repeat count (mode 1) must be 1 to {BINARY_MAX_REPEAT}, got {condition!r}")
        cond_text = str(int(condition))
    _choice(rng, I_RANGE_CODES if current else V_RANGE_CODES, f"{mnemonic} range")
    target = _level(target, f"{mnemonic} target", current=current)
    return f"{mnemonic} {_channel(ch)},{mode},{cond_text},{rng},{_num(target)}"


def bsv(ch: int, vrange: int, start: float, stop: float, icomp: float) -> str:
    """``BSV chnum,range,start,stop,Icomp``: binary search voltage source (PG PDF 374-375). Clears ``BSI``, ``BSS*``."""
    _choice(vrange, V_RANGE_CODES, "BSV range")
    start, stop = _start_stop(start, stop, "BSV", current=False)
    icomp = _comp(icomp, "BSV Icomp")
    return f"BSV {_channel(ch)},{vrange},{_num(start)},{_num(stop)},{_num(icomp)}"


def bsi(ch: int, irange: int, start: float, stop: float, vcomp: float) -> str:
    """``BSI chnum,range,start,stop,Vcomp``: binary search current source (PG PDF 369). Clears ``BSV``, ``BSS*``."""
    _choice(irange, I_OUTPUT_RANGE_CODES, "BSI range")
    start, stop = _start_stop(start, stop, "BSI", current=True)
    vcomp = _comp(vcomp, "BSI Vcomp")
    return f"BSI {_channel(ch)},{irange},{_num(start)},{_num(stop)},{_num(vcomp)}"


def bssv(ch: int, polarity: int, offset: float, icomp: float) -> str:
    """``BSSV chnum,polarity,offset,Icomp``: synchronous voltage source, sent after ``BSV`` (PG PDF 373-374)."""
    return _sync("BSSV", ch, polarity, offset, icomp, current=False)


def bssi(ch: int, polarity: int, offset: float, vcomp: float) -> str:
    """``BSSI chnum,polarity,offset,Vcomp``: synchronous current source, sent after ``BSI`` (PG PDF 372-373)."""
    return _sync("BSSI", ch, polarity, offset, vcomp, current=True)


# -- Quasi-pulsed spot (MM 9) ---------------------------------------------------------------------------------------


def bdt(hold: float, delay: float) -> str:
    """``BDT hold,delay``: hold time and post-settling delay of the quasi-pulsed measurement (PG PDF 365)."""
    hold, delay = _timing(hold, delay, "BDT", BDT_MAX_DELAY_S)
    return f"BDT {_num(hold)},{_num(delay)}"


def bdm(interval: str, mode: str) -> str:
    """``BDM interval,mode``: settling detection interval and measurement mode (``V``/``I``), both sent (PG PDF 364)."""
    if interval not in BDM_INTERVALS:
        raise ValueError(f"BDM interval must be 'short' or 'long', got {interval!r}")
    if mode not in BDM_MODES:
        raise ValueError(f"BDM mode must be 'V' or 'I', got {mode!r}")
    return f"BDM {BDM_INTERVALS[interval]},{BDM_MODES[mode]}"


def bdv(ch: int, vrange: int, start: float, stop: float, icomp: float) -> str:
    """``BDV chnum,range,start,stop,Icomp``: quasi-pulsed voltage source, ``|start - stop| >= 10 V`` (PG PDF 365)."""
    _choice(vrange, V_RANGE_CODES, "BDV range")
    start, stop = _start_stop(start, stop, "BDV", current=False)
    if abs(stop - start) < BDV_MIN_SPAN_V - 1e-12:
        raise ValueError(f"BDV |start - stop| must be {BDV_MIN_SPAN_V:g} V or more (PG PDF 107, p365), got "
                         f"{abs(stop - start):g} V")
    icomp = _comp(icomp, "BDV Icomp")
    return f"BDV {_channel(ch)},{vrange},{_num(start)},{_num(stop)},{_num(icomp)}"


def _post(post: str, name: str) -> str:
    if post not in SEARCH_POST:
        raise ValueError(f"{name} post must be one of {sorted(SEARCH_POST)}, got {post!r}")
    return post
