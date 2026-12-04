"""SMU FLEX builders: measurement mode, ADC, ranging, staircase sweeps (``WV``/``WI``, synchronous ``WSV``/``WSI``,
multi-channel ``WNX``), DC force (``DV``/``DI``), conditioning (``FL``, ``SSR``, ``AZ``, ``RM``) and the settings that
outlive a transaction, which every run sets to their initial values first (``HSS``, ``WAT``, ``PAD``).

Conventions and page numbering: ``core.py``.
"""

from __future__ import annotations

import math

from b1500_test_agent.driver.flex.core import _channel, _choice, _int, _num

# -- Parameter domains -------------------------------------------------------------------------------------------

V_RANGE_CODES = frozenset({0, 2, 5, 11, 12, 13, 14, 15, 20, 50, 200, 400, 1000, 2000, 5000, 15000, 30000})
"""SMU voltage ranging codes, 0 = auto, positive = limited auto (Tables 4-2 and 4-4, PDF 335, 339)."""

I_RANGE_CODES = frozenset({0, *range(8, 24)})
"""SMU current ranging codes, 0 = auto, 8 (1 pA) to 23 (40 A) limited auto (Tables 4-3, 4-5, PDF 337)."""

I_OUTPUT_RANGE_CODES = frozenset({0, *range(8, 24)})
"""SMU current output ranging codes, 0 = auto, 8 to 23 limited auto, none fixed (Table 4-5, PDF 340)."""

SWEEP_SOURCE_MODES: dict[str, int] = {"V": 1, "I": 2}
"""``WNX`` source type: 1 = voltage sweep source, 2 = current sweep source (PG PDF 557, printed 4-239)."""

MAX_SWEEP_STEPS = 10001
"""``WV``/``WI`` ``step`` (number of sweep steps): 1 to 10001 (PG PDF 551, 568)."""

RM_MODES = frozenset({1, 2, 3})
"""``RM`` range changing operation modes (PG PDF 501-502); see ``rm``."""

RM_RATE_LIMITS = (11, 100)
"""``RM`` rate (percent) for modes 2 and 3: 11 to 100, default 50 (PG PDF 502)."""


_AIT_N_LIMITS: dict[tuple[int, int], tuple[float, float]] = {
    (0, 0): (1, 1023),
    (0, 1): (1, 1023),
    (0, 2): (1, 100),
    (0, 3): (2e-6, 20e-3),
    (1, 0): (1, 127),
    (1, 1): (1, 127),
    (1, 2): (1, 100),
    (2, 2): (1, 100),
    (2, 3): (2e-6, 20e-3),
}
"""``AIT`` N per (ADC type, mode), Table 4-21 (PDF 358-359); missing pairs are not applicable."""

WAT_SMU_SOURCE = 1
"""``WAT`` type 1: the SMU source wait time, before the output value changes (PG PDF 548, printed 4-230)."""

WAT_SMU_MEASURE = 2
"""``WAT`` type 2: the SMU measurement wait time, before the measurement starts (PG PDF 548)."""

WAT_CMU_MEASURE = 3
"""``WAT`` type 3: the MFCMU measurement wait time, before the measurement starts (PG PDF 548)."""

WAT_N_LIMITS = (0.0, 10.0)
"""``WAT`` N: the coefficient of the initial wait time, 0 to 10 in steps of 0.1, initial setting 1 (PG PDF 548)."""

WAT_OFFSET_LIMITS = (0.0, 1.0)
"""``WAT`` offset: 0 to 1 s in steps of 0.0001 s, default 0 (PG PDF 548)."""

WAT_INITIAL = (1.0, 0.0)
"""The initial ``WAT`` setting of every type: N = 1, offset 0 s (PG PDF 548)."""

SERIES_RESISTOR_MODULES = frozenset({"HRSMU", "MPSMU", "HPSMU"})
"""SMU types with the ``SSR`` series resistor (EX p367 (4-73)); not usable with an ASU (PG PDF 521)."""

RESPONSE_MODE_MODULES = SERIES_RESISTOR_MODULES
"""SMU types whose response mode ``HSS`` sets (HP/MP/HRSMU, PG PDF 438, printed 4-120)."""


def _finite(value: float, name: str) -> float:
    if isinstance(value, bool) or not math.isfinite(float(value)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return float(value)


def _compliance(value: float, name: str) -> float:
    if _finite(value, name) == 0:
        raise ValueError(f"{name} must not be 0")
    return float(value)


def _steps(points: int, name: str) -> int:
    _int(points, name)
    if not 1 <= points <= MAX_SWEEP_STEPS:
        raise ValueError(f"{name} (number of points) must be 1 to {MAX_SWEEP_STEPS}, got {points}")
    return points


def _log_polarity(mode: int, start: float, stop: float) -> None:
    if mode in (2, 4) and (float(start) == 0 or float(stop) == 0 or (float(start) > 0) != (float(stop) > 0)):
        raise ValueError("a log sweep needs non-zero start and stop of the same polarity (PG PDF 551, 569)")


# -- Builders ------------------------------------------------------------------------------------------------------


def cmm(ch: int, op: int) -> str:
    """``CMM chnum,mode``: SMU measurement operation, 0 compliance side (initial), 1 I, 2 V, 3 force side, 4 I and V
    (not HP/MP/HRSMU) (PG PDF 380, printed 4-62)."""
    return f"CMM {_channel(ch)},{_choice(op, range(5), 'CMM mode')}"


def aad(ch: int, adc: int) -> str:
    """``AAD chnum,type``: ADC of a channel, 0 high-speed (initial), 1 high-resolution, 2 pulsed (PG PDF 351)."""
    return f"AAD {_channel(ch)},{_choice(adc, range(3), 'AAD type')}"


def ait(adc: int, mode: int, n: float) -> str:
    """``AIT type,mode,N``: mode and coefficient of one ADC type (PG PDF 356-359, Table 4-21).

    ``adc`` 0 high-speed, 1 high-resolution, 2 pulsed; ``mode`` 0 auto, 1 manual, 2 power-line cycles, 3 time; ``n`` an
    integer coefficient for modes 0-2, seconds (2E-6 to 20E-3) for mode 3.
    """
    _choice(adc, range(3), "AIT type")
    _choice(mode, range(4), "AIT mode")
    limits = _AIT_N_LIMITS.get((adc, mode))
    if limits is None:
        raise ValueError(f"AIT type {adc} does not support mode {mode} (PG Table 4-21)")
    low, high = limits
    if mode == 3:
        if isinstance(n, bool) or not low <= float(n) <= high:
            raise ValueError(f"AIT measurement time must be {low} to {high} s, got {n!r}")
        return f"AIT {adc},{mode},{_num(n)}"
    if isinstance(n, bool) or float(n) != int(n) or not low <= int(n) <= high:
        raise ValueError(f"AIT N for type {adc} mode {mode} must be an integer {int(low)} to {int(high)}, got {n!r}")
    return f"AIT {adc},{mode},{int(n)}"


def ri(ch: int, code: int) -> str:
    """``RI chnum,range``: current measurement ranging, 0 auto, +c limited auto, -c fixed (PG PDF 501, Table 4-3)."""
    _int(code, "RI range")
    if abs(code) not in I_RANGE_CODES:
        raise ValueError(f"RI range must be 0 or +/-8 to +/-23 (PG Table 4-3), got {code}")
    return f"RI {_channel(ch)},{code}"


def rv(ch: int, code: int) -> str:
    """``RV chnum,range``: voltage measurement ranging, 0 auto, +c limited auto, -c fixed (PG PDF 503-504)."""
    _int(code, "RV range")
    if abs(code) not in V_RANGE_CODES:
        raise ValueError(f"RV range must be 0 or +/- a PG Table 4-2 code, got {code}")
    return f"RV {_channel(ch)},{code}"


def wt(
    hold_s: float,
    delay_s: float,
    step_delay_s: float = 0.0,
    trigger_delay_s: float = 0.0,
    measure_delay_s: float = 0.0,
) -> str:
    """``WT hold,delay[,Sdelay[,Tdelay[,Mdelay]]]``: staircase sweep timing in seconds (PG PDF 564-565).

    Optional parameters are sent only up to the last non-zero one (unset ones are 0 on the instrument).
    """
    values = [hold_s, delay_s, step_delay_s, trigger_delay_s, measure_delay_s]
    names = ["hold", "delay", "Sdelay", "Tdelay", "Mdelay"]
    highs = [655.35, 65.535, 1.0, float(delay_s), 65.535]
    for name, value, high in zip(names, values, highs, strict=True):
        if isinstance(value, bool) or not math.isfinite(float(value)) or not 0 <= float(value) <= high:
            raise ValueError(f"WT {name} must be 0 to {high} s, got {value!r}")
    last = max(i for i, value in enumerate(values) if i < 2 or float(value) != 0)
    return "WT " + ",".join(_num(value) for value in values[: last + 1])


def wm(abort: int, post: int) -> str:
    """``WM abort,post``: sweep auto-abort (1 off, 2 on) and post-sweep output (1 start, 2 stop) (PG PDF 552-553)."""
    return f"WM {_choice(abort, (1, 2), 'WM abort')},{_choice(post, (1, 2), 'WM post')}"


def dv(ch: int, rng: int, v: float, icomp: float) -> str:
    """``DV chnum,vrange,voltage,Icomp``: force a DC voltage, ``rng`` from Table 4-4, Icomp always sent (PG PDF 396)."""
    _choice(rng, V_RANGE_CODES, "DV vrange")
    if float(icomp) == 0:
        raise ValueError("DV Icomp must not be 0 A (PG PDF 396)")
    return f"DV {_channel(ch)},{rng},{_num(v)},{_num(icomp)}"


def di(ch: int, rng: int, i: float, vcomp: float) -> str:
    """``DI chnum,irange,current,Vcomp``: force a DC current (PG PDF 391-392, printed 4-73 to 4-74).

    ``rng`` from Table 4-5 (PDF 340); Vcomp is always sent."""
    _choice(rng, I_OUTPUT_RANGE_CODES, "DI irange")
    _finite(i, "DI current")
    _compliance(vcomp, "DI Vcomp")
    return f"DI {_channel(ch)},{rng},{_num(i)},{_num(vcomp)}"


def wv(ch: int, mode: int, rng: int, start: float, stop: float, points: int, icomp: float) -> str:
    """``WV chnum,mode,range,start,stop,step,Icomp``: staircase sweep voltage source (PG PDF 568-570).

    ``mode`` 1/2 linear/log single, 3/4 linear/log double; ``points`` is the manual's ``step``; ``Pcomp`` is not sent.
    """
    _choice(mode, (1, 2, 3, 4), "WV mode")
    _choice(rng, V_RANGE_CODES, "WV range")
    _int(points, "WV step")
    if not 1 <= points <= 10001:
        raise ValueError(f"WV step (number of points) must be 1 to 10001, got {points}")
    if mode in (2, 4) and (float(start) == 0 or float(stop) == 0 or (float(start) > 0) != (float(stop) > 0)):
        raise ValueError("a log sweep needs non-zero start and stop of the same polarity (PG PDF 569)")
    if float(icomp) == 0:
        raise ValueError("WV Icomp must not be 0 A")
    return f"WV {_channel(ch)},{mode},{rng},{_num(start)},{_num(stop)},{points},{_num(icomp)}"


def wi(ch: int, mode: int, rng: int, start: float, stop: float, points: int, vcomp: float) -> str:
    """``WI chnum,mode,range,start,stop,step,Vcomp``: staircase sweep current source (PG PDF 551-552).

    Modes as ``wv``; ``Pcomp`` is not sent. ``WI`` clears the ``WV``, ``WSV``, ``WSI`` and ``WNX`` settings.
    """
    _choice(mode, (1, 2, 3, 4), "WI mode")
    _choice(rng, I_OUTPUT_RANGE_CODES, "WI range")
    _steps(points, "WI step")
    _finite(start, "WI start")
    _finite(stop, "WI stop")
    _log_polarity(mode, start, stop)
    _compliance(vcomp, "WI Vcomp")
    return f"WI {_channel(ch)},{mode},{rng},{_num(start)},{_num(stop)},{points},{_num(vcomp)}"


def wsv(ch: int, rng: int, start: float, stop: float, icomp: float) -> str:
    """``WSV chnum,range,start,stop,Icomp``: synchronous voltage source of a ``WV`` primary (PG PDF 561-563).

    Sent after the primary (which clears it); mode and steps are the primary's, so the staircase setup checks a log
    primary's polarity.
    """
    _choice(rng, V_RANGE_CODES, "WSV range")
    _finite(start, "WSV start")
    _finite(stop, "WSV stop")
    _compliance(icomp, "WSV Icomp")
    return f"WSV {_channel(ch)},{rng},{_num(start)},{_num(stop)},{_num(icomp)}"


def wsi(ch: int, rng: int, start: float, stop: float, vcomp: float) -> str:
    """``WSI chnum,range,start,stop,Vcomp``: synchronous current source of a ``WI`` primary (PG PDF 560-561)."""
    _choice(rng, I_OUTPUT_RANGE_CODES, "WSI range")
    _finite(start, "WSI start")
    _finite(stop, "WSI stop")
    _compliance(vcomp, "WSI Vcomp")
    return f"WSI {_channel(ch)},{rng},{_num(start)},{_num(stop)},{_num(vcomp)}"


def wnx(n: int, ch: int, source: str, rng: int, start: float, stop: float, comp: float) -> str:
    """``WNX N,chnum,mode,range,start,stop,comp``: sweep source ``n`` of a multi-channel sweep (PG PDF 556-559).

    ``source`` ``"V"`` (``comp`` = Icomp) or ``"I"`` (``comp`` = Vcomp); ``n`` 2-10 after the ``WV``/``WI`` primary for
    MM 16, 1-10 for MM 28; ``start`` = ``stop`` is a constant source. ``WV``/``WI``/``WNCC`` clear every ``WNX``.
    """
    if _int(n, "WNX N") not in range(1, 11):
        raise ValueError(f"WNX N must be 1 to 10, got {n}")
    if source not in SWEEP_SOURCE_MODES:
        raise ValueError(f"WNX source must be 'V' or 'I', got {source!r}")
    codes = V_RANGE_CODES if source == "V" else I_OUTPUT_RANGE_CODES
    _choice(rng, codes, f"WNX range ({source} source)")
    _finite(start, "WNX start")
    _finite(stop, "WNX stop")
    _compliance(comp, "WNX comp")
    return f"WNX {n},{_channel(ch)},{SWEEP_SOURCE_MODES[source]},{rng},{_num(start)},{_num(stop)},{_num(comp)}"


# -- SMU conditioning ---------------------------------------------------------------------------------------------


def _switch(on: bool, name: str) -> int:
    if not isinstance(on, bool):
        raise TypeError(f"{name} must be True or False, got {on!r}")
    return int(on)


def fl(on: bool, chs: tuple[int, ...] | list[int] = ()) -> str:
    """``FL mode[,chnum...]``: SMU output filter on (1) or off (0, initial), all channels without any (PG PDF 436)."""
    channels = [_channel(ch) for ch in chs]
    if len(channels) > 10:
        raise ValueError(f"FL takes at most ten channels, got {len(channels)}")
    return ",".join([f"FL {_switch(on, 'FL mode')}", *map(str, channels)])


def ssr(ch: int, on: bool) -> str:
    """``SSR chnum,mode``: SMU series resistor on (1) or off (0, initial); not behind an ASU (PG PDF 521)."""
    return f"SSR {_channel(ch)},{_switch(on, 'SSR mode')}"


def az(on: bool) -> str:
    """``AZ mode``: high-resolution ADC zero on (1) or off (0, initial setting) (PG PDF 363, printed 4-45)."""
    return f"AZ {_switch(on, 'AZ mode')}"


def rm(ch: int, mode: int, rate: int | None = None) -> str:
    """``RM chnum,mode[,rate]``: SMU current auto-ranging (PG PDF 501-502): 1 (initial, no rate), 2 range up at
    range x rate/100, 3 also down below range x rate/1000; ``rate`` 11-100."""
    _choice(mode, sorted(RM_MODES), "RM mode")
    if rate is None:
        return f"RM {_channel(ch)},{mode}"
    if mode == 1:
        raise ValueError("RM mode 1 takes no rate")
    _int(rate, "RM rate")
    if not RM_RATE_LIMITS[0] <= rate <= RM_RATE_LIMITS[1]:
        raise ValueError(f"RM rate must be {RM_RATE_LIMITS[0]} to {RM_RATE_LIMITS[1]}, got {rate}")
    return f"RM {_channel(ch)},{mode},{rate}"


def hss(fast: bool) -> str:
    """``HSS mode``: HP/MP/HRSMU response normal (0) or fast (1, off-spec); ``*RST`` keeps it (PG PDF 438)."""
    return f"HSS {_switch(fast, 'HSS mode')}"


def _on_grid(value: float, step: float) -> bool:
    return math.isclose(round(value / step) * step, value, rel_tol=0.0, abs_tol=step * 1e-6)


def wat(kind: int, n: float, offset: float = 0.0) -> str:
    """``WAT type,N,offset``: wait = N x initial wait + offset (PG PDF 547-548); type 1 SMU source, 2 SMU measure,
    3 MFCMU measure; N 0-10 in 0.1 steps, offset 0-1 s in 0.1 ms steps, always sent."""
    _choice(kind, (WAT_SMU_SOURCE, WAT_SMU_MEASURE, WAT_CMU_MEASURE), "WAT type")
    value = _finite(n, "WAT N")
    if not WAT_N_LIMITS[0] <= value <= WAT_N_LIMITS[1] or not _on_grid(value, 0.1):
        raise ValueError(f"WAT N must be 0 to 10 in steps of 0.1 (PG PDF 548), got {n!r}")
    delay = _finite(offset, "WAT offset")
    if not WAT_OFFSET_LIMITS[0] <= delay <= WAT_OFFSET_LIMITS[1] or not _on_grid(delay, 1e-4):
        raise ValueError(f"WAT offset must be 0 to 1 s in steps of 0.0001 s (PG PDF 548), got {offset!r}")
    return f"WAT {kind},{_num(value)},{_num(delay)}"


def pad(on: bool) -> str:
    """``PAD mode``: parallel SMU measurement on the high-speed ADC on (1) or off (0, initial) (PG PDF 482)."""
    return f"PAD {_switch(on, 'PAD mode')}"
