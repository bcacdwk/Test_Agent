"""MFCMU FLEX builders and constants: measurement parameter, signal, ranging, ADC, monitor output, the sweep, pulse and
sampling sources of ``MM 18``-``26`` (the modes themselves: ``core.mm``), phase compensation and open/short/load
correction.

The DC bias commands (``DCV``, ``WDCV``, ``PDCV``, ``PWDCV``, ``MDCV``) take the MFCMU's own +-25 V only: a higher
bias comes from an SMU behind the SCUU and is out of scope, so ``WDCV`` never carries the SMU-only compliance.
Capabilities and policy: ``modules.CMU_SPEC``, ``guard.check_ac``, R-CMU-01, R-CORR-01. Parameter tables: 4-16
(PDF 347), 4-17 and 4-18 (PDF 348). Conventions: ``core.py``.
"""

from __future__ import annotations

import math
from typing import Final

from b1500_test_agent.driver.flex.core import _channel, _choice, _int, _num
from b1500_test_agent.models.station import CorrectionFunction

# -- Parameter domains -------------------------------------------------------------------------------------------

IMP_MODES: Final[dict[int, tuple[str, str]]] = {
    1: ("R", "X"), 2: ("G", "B"), 10: ("Z", "theta_rad"), 11: ("Z", "theta_deg"), 20: ("Y", "theta_rad"),
    21: ("Y", "theta_deg"), 100: ("Cp", "G"), 101: ("Cp", "D"), 102: ("Cp", "Q"), 103: ("Cp", "Rp"),
    200: ("Cs", "Rs"), 201: ("Cs", "D"), 202: ("Cs", "Q"), 300: ("Lp", "G"), 301: ("Lp", "D"), 302: ("Lp", "Q"),
    303: ("Lp", "Rp"), 400: ("Ls", "Rs"), 401: ("Ls", "D"), 402: ("Ls", "Q"),
}  # fmt: skip
"""``IMP`` measurement modes and their (primary, secondary) parameters (Table 4-16, PDF 347); initial 100 (Cp-G)."""

IMP_INITIAL = 100
"""``IMP`` initial setting: Cp-G (PG PDF 441; Table 2-13, PDF 180)."""

CMU_FREQ_HZ: Final = (1.0e3, 5.0e6)
"""MFCMU output signal frequency span for ``FC``, ``WFC`` and ``CORRL`` (Table 4-18, PDF 348): 1 kHz to 5 MHz."""

CMU_MAX_AC_V = 0.25
"""Largest oscillator level of ``ACV``/``WACV``: 250 mV (PG PDF 354-355, 547)."""

CMU_MAX_DC_V = 25.0
"""Largest DC bias of the MFCMU itself (``DCV``, ``WDCV``, ``PDCV``, ``PWDCV``, ``MDCV``; PG PDF 390-391)."""

CMU_MAX_STEPS = 1001
"""Largest number of steps of the MFCMU sweeps ``WDCV``, ``WFC``, ``WACV``, ``PWDCV`` (PG PDF 547-550, 490)."""

RC_MODES: Final[dict[int, str]] = {0: "auto", 2: "fixed"}
"""``RC`` ranging modes (PG PDF 500): 0 auto ranging (initial setting), 2 fixed range."""


ACT_N_LIMITS: Final[dict[int, tuple[int, int]]] = {0: (1, 1023), 2: (1, 100)}
"""``ACT`` N per averaging mode: 0 auto (initial, N 2) 1-1023, 2 power-line cycles 1-100 (PG PDF 354)."""

ADJ_MODES: Final[dict[int, str]] = {0: "auto", 1: "manual", 2: "load_adaptive"}
"""``ADJ`` phase compensation modes: 0 auto (initial), 1 manual, 2 load adaptive (PG PDF 355)."""

ADJ_MANUAL = 1
"""``ADJ`` mode that lets ``ADJ? chnum,1`` measure the phase compensation data (PG PDF 355; error 680 otherwise)."""

ADJ_READ_LAST = 0
"""``ADJ?`` mode 0: return the result of the last phase compensation without measuring (PG PDF 355-356)."""

ADJ_MEASURE = 1
"""``ADJ?`` mode 1: measure the phase compensation data (about 30 s, terminals open; PG PDF 355-356)."""

ADJ_RESULTS: Final[dict[int, str]] = {
    0: "phase compensation measurement was normally completed",
    1: "phase compensation measurement failed",
    2: "phase compensation measurement was aborted",
    3: "phase compensation measurement has not been performed",
}
"""``ADJ?`` answers (PG PDF 356, printed 4-38)."""

CORRECTION_CODES: Final[dict[CorrectionFunction, int]] = {"open": 1, "short": 2, "load": 3}
"""``CORRST``/``CORRST?``/``CORR?``/``DCORR`` correction mode: 1 open, 2 short, 3 load (PG PDF 388, printed 4-70)."""

CORR_RESULTS: Final[dict[int, str]] = {
    0: "correction data measurement completed successfully",
    1: "correction data measurement failed",
    2: "correction data measurement aborted",
}
"""``CORR?`` answers (PG PDF 383, printed 4-65)."""

DCORR_MODES: Final[dict[CorrectionFunction, int]] = {"open": 100, "short": 400, "load": 400}
"""``DCORR`` reference mode per standard: 100 Cp-G (open; F, S), 400 Ls-Rs (short, load; H, Ohm) (PG PDF 389)."""

CLCORR_MODES: Final[dict[int, str]] = {1: "clear", 2: "default_frequencies"}
"""``CLCORR`` options (PG PDF 379): 1 clears the frequency list, 2 also loads ``CLCORR_DEFAULT_FREQS_HZ``."""

CLCORR_DEFAULT_FREQS_HZ: Final = (
    1e3, 2e3, 5e3, 1e4, 2e4, 5e4, 1e5, 2e5, 5e5, 1e6, 1.2e6, 1.5e6, 2e6, 2.5e6, 2.7e6, 3e6, 3.2e6, 3.5e6, 3.7e6,
    4e6, 4.2e6, 4.5e6, 5e6,
)  # fmt: skip
"""The default correction frequencies ``CLCORR chnum,2`` sets (PG PDF 379, printed 4-61)."""

SWEEP_MODES: Final[dict[int, str]] = {1: "linear", 2: "log", 3: "linear_double", 4: "log_double"}
"""Sweep modes of ``WDCV``, ``WFC``, ``WACV`` (PG PDF 547-550); ``PWDCV`` takes 1 and 3 only (PDF 490)."""

LRN_ADJ_MODE = 90
"""``*LRN? 90``: the MFCMU phase compensation mode, ``ADJ chnum,mode`` (PG PDF 452, printed 4-134)."""

LRN_ADJ_ITEM = "ADJ"
"""The item name of the ``*LRN? 90`` answer (PG PDF 452)."""

PTDCV_MIN_WIDTH_S = 8e-3
"""Shortest ``PTDCV`` width, 8 ms; the instrument checks the lower-frequency limits (error 284, PDF 488)."""


def _real(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(float(value)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return float(value)


def _within(value: float, low: float, high: float, name: str, unit: str) -> float:
    number = _real(value, name)
    if not low <= number <= high:
        raise ValueError(f"{name} must be {low:g} to {high:g} {unit}, got {value!r}")
    return number


def _dc(value: float, name: str) -> float:
    number = _real(value, name)
    if abs(number) > CMU_MAX_DC_V:
        raise ValueError(f"{name} must be within +-{CMU_MAX_DC_V:g} V (MFCMU), got {value!r}")
    return number


def _steps(steps: int, name: str) -> int:
    if not 1 <= _int(steps, name) <= CMU_MAX_STEPS:
        raise ValueError(f"{name} must be 1 to {CMU_MAX_STEPS}, got {steps}")
    return steps


def _log_ok(mode: int, start: float, stop: float, what: str) -> None:
    if mode in (2, 4) and (start == 0 or stop == 0 or (start > 0) != (stop > 0)):
        raise ValueError(f"a log {what} sweep needs non-zero start and stop of the same polarity")


def _timing(mnemonic: str, values: list[float], highs: list[float]) -> str:
    """``<mnemonic> hold,delay[,Sdelay[,Tdelay[,Mdelay]]]`` with optional parameters sent up to the last non-zero."""
    names = ["hold", "delay", "Sdelay", "Tdelay", "Mdelay"]
    for name, value, high in zip(names, values, highs, strict=True):
        if isinstance(value, bool) or not math.isfinite(float(value)) or not 0 <= float(value) <= high:
            raise ValueError(f"{mnemonic} {name} must be 0 to {high:g} s, got {value!r}")
    last = max(i for i, value in enumerate(values) if i < 2 or float(value) != 0)
    return f"{mnemonic} " + ",".join(_num(value) for value in values[: last + 1])


def _abort_post(mnemonic: str, abort: int, post: int) -> str:
    abort = _choice(abort, (1, 2), f"{mnemonic} abort")
    return f"{mnemonic} {abort},{_choice(post, (1, 2), f'{mnemonic} post')}"


def _corr(corr: CorrectionFunction, what: str) -> int:
    if corr not in CORRECTION_CODES:
        raise ValueError(f"{what} correction must be one of {sorted(CORRECTION_CODES)}, got {corr!r}")
    return CORRECTION_CODES[corr]


# -- Measurement parameter, signal, ranging, A/D converter, monitor -----------------------------------------------


def imp(mode: int) -> str:
    """``IMP mode``: the parameter pair the MFCMU returns (``IMP_MODES``; PG PDF 441, Table 4-16); MM 17-26."""
    return f"IMP {_choice(mode, tuple(IMP_MODES), 'IMP mode')}"


def fc(ch: int, freq_hz: float) -> str:
    """``FC chnum,freq``: MFCMU signal frequency, 1 kHz to 5 MHz (PG PDF 435, printed 4-117; Table 4-18)."""
    low, high = CMU_FREQ_HZ
    return f"FC {_channel(ch)},{_num(_within(freq_hz, low, high, 'FC freq', 'Hz'))}"


def acv(ch: int, vrms: float) -> str:
    """``ACV chnum,voltage``: oscillator level 0-0.25 V rms; starts the AC output (PG PDF 354-355, printed 4-36)."""
    return f"ACV {_channel(ch)},{_num(_within(vrms, 0.0, CMU_MAX_AC_V, 'ACV voltage', 'V'))}"


def dcv(ch: int, v: float) -> str:
    """``DCV chnum,voltage``: MFCMU DC bias within +-25 V (PG PDF 390-391, printed 4-72)."""
    return f"DCV {_channel(ch)},{_num(_dc(v, 'DCV voltage'))}"


def rc(ch: int, mode: int, rng: int | None = None) -> str:
    """``RC chnum,mode[,range]``: MFCMU ranging, 0 auto (initial) or 2 fixed, a Table 4-17 range (PG PDF 500)."""
    _choice(mode, tuple(RC_MODES), "RC mode")
    if mode == 0:
        if rng is not None:
            raise ValueError("RC auto ranging (mode 0) takes no range")
        return f"RC {_channel(ch)},0"
    if rng is None or _int(rng, "RC range") < 0:
        raise ValueError(f"RC fixed ranging (mode 2) needs a range >= 0, got {rng!r}")
    return f"RC {_channel(ch)},2,{rng}"


def act(mode: int, n: int) -> str:
    """``ACT mode,N``: MFCMU ADC averaging, 0 auto (N x initial samples) or 2 power-line cycles (PG PDF 354)."""
    _choice(mode, tuple(ACT_N_LIMITS), "ACT mode")
    low, high = ACT_N_LIMITS[mode]
    if not low <= _int(n, "ACT N") <= high:
        raise ValueError(f"ACT N for mode {mode} must be {low} to {high}, got {n}")
    return f"ACT {mode},{n}"


def lmn(mode: int) -> str:
    """``LMN mode``: 1 adds ``Osc_level`` and ``Dc_bias`` after each MFCMU pair, 0 (initial) not; MM 17, 18, 22, 23
    (PG PDF 445-446)."""
    return f"LMN {_choice(mode, (0, 1), 'LMN mode')}"


# -- Sweep, pulse and sampling sources ----------------------------------------------------------------------------


def wdcv(ch: int, mode: int, start: float, stop: float, steps: int) -> str:
    """``WDCV chnum,mode,start,stop,step``: DC bias sweep of MM 18 (PG PDF 549-550); never the SMU-only compliance."""
    _choice(mode, tuple(SWEEP_MODES), "WDCV mode")
    first, last = _dc(start, "WDCV start"), _dc(stop, "WDCV stop")
    _log_ok(mode, first, last, "DC bias")
    return f"WDCV {_channel(ch)},{mode},{_num(first)},{_num(last)},{_steps(steps, 'WDCV step')}"


def wtdcv(hold_s: float, delay_s: float, step_delay_s: float = 0.0, trigger_delay_s: float = 0.0,
          measure_delay_s: float = 0.0) -> str:
    """``WTDCV hold,delay[,Sdelay[,Tdelay[,Mdelay]]]``: MM 18 sweep timing in seconds (PG PDF 566-567)."""
    return _timing("WTDCV", [hold_s, delay_s, step_delay_s, trigger_delay_s, measure_delay_s],
                   [655.35, 65.535, 1.0, float(delay_s), 65.535])


def wmdcv(abort: int, post: int) -> str:
    """``WMDCV abort,post``: MM 18/20 auto-abort (1 off, 2 on) and DC bias after a normal end (1 start, 2 stop)
    (PG PDF 554-555)."""
    return _abort_post("WMDCV", abort, post)


def wfc(ch: int, mode: int, start_hz: float, stop_hz: float, steps: int) -> str:
    """``WFC chnum,mode,start,stop,step``: frequency sweep of MM 22, 1 kHz to 5 MHz (PG PDF 550-551)."""
    _choice(mode, tuple(SWEEP_MODES), "WFC mode")
    low, high = CMU_FREQ_HZ
    first = _within(start_hz, low, high, "WFC start", "Hz")
    last = _within(stop_hz, low, high, "WFC stop", "Hz")
    return f"WFC {_channel(ch)},{mode},{_num(first)},{_num(last)},{_steps(steps, 'WFC step')}"


def wtfc(hold_s: float, delay_s: float, step_delay_s: float = 0.0, trigger_delay_s: float = 0.0,
         measure_delay_s: float = 0.0) -> str:
    """``WTFC hold,delay[,Sdelay[,Tdelay[,Mdelay]]]``: MM 22 sweep timing in seconds (PG PDF 567-568)."""
    return _timing("WTFC", [hold_s, delay_s, step_delay_s, trigger_delay_s, measure_delay_s],
                   [655.35, 655.35, 1.0, min(float(delay_s), 65.535), 65.535])


def wmfc(abort: int, post: int) -> str:
    """``WMFC abort,post``: MM 22 auto-abort and frequency after a normal end (PG PDF 555-556)."""
    return _abort_post("WMFC", abort, post)


def wacv(ch: int, mode: int, start_vrms: float, stop_vrms: float, steps: int) -> str:
    """``WACV chnum,mode,start,stop,step``: AC level sweep of MM 23, 0-0.25 V rms (PG PDF 547, printed 4-229)."""
    _choice(mode, tuple(SWEEP_MODES), "WACV mode")
    first = _within(start_vrms, 0.0, CMU_MAX_AC_V, "WACV start", "V")
    last = _within(stop_vrms, 0.0, CMU_MAX_AC_V, "WACV stop", "V")
    _log_ok(mode, first, last, "AC level")
    return f"WACV {_channel(ch)},{mode},{_num(first)},{_num(last)},{_steps(steps, 'WACV step')}"


def wtacv(hold_s: float, delay_s: float, step_delay_s: float = 0.0, trigger_delay_s: float = 0.0,
          measure_delay_s: float = 0.0) -> str:
    """``WTACV hold,delay[,Sdelay[,Tdelay[,Mdelay]]]``: MM 23 sweep timing in seconds (PG PDF 565-566)."""
    return _timing("WTACV", [hold_s, delay_s, step_delay_s, trigger_delay_s, measure_delay_s],
                   [655.35, 655.35, 1.0, min(float(delay_s), 65.535), 65.535])


def wmacv(abort: int, post: int) -> str:
    """``WMACV abort,post``: MM 23 auto-abort and AC level after a normal end (PG PDF 553-554)."""
    return _abort_post("WMACV", abort, post)


def pdcv(ch: int, base: float, pulse: float) -> str:
    """``PDCV chnum,base,pulse``: pulsed DC bias of MM 19 within +-25 V (PG PDF 484-485)."""
    return f"PDCV {_channel(ch)},{_num(_dc(base, 'PDCV base'))},{_num(_dc(pulse, 'PDCV pulse'))}"


def ptdcv(hold_s: float, width_s: float, period_s: float = 0.0, trigger_delay_s: float = 0.0) -> str:
    """``PTDCV hold,width,period[,Tdelay]``: MM 19/20 pulse timing in seconds (PG PDF 487-488); the period
    (0 = automatic) is always sent, as the pulsed sweep CV form requires."""
    hold = _within(hold_s, 0.0, 655.35, "PTDCV hold", "s")
    width = _within(width_s, PTDCV_MIN_WIDTH_S, 655.35, "PTDCV width", "s")
    period = _real(period_s, "PTDCV period")
    if period != 0:
        gap = 2e-3 if width <= 0.1 else 10e-3
        if not (10e-3 <= period <= 655.35 and period >= width + gap - 1e-12):
            raise ValueError(f"PTDCV period must be 0 or 10 ms to 655.35 s and >= width + {gap * 1e3:g} ms, "
                             f"got {period_s!r}")
    tdelay = _within(trigger_delay_s, 0.0, width, "PTDCV Tdelay", "s")
    parts = [hold, width, period] + ([tdelay] if tdelay else [])
    return "PTDCV " + ",".join(_num(value) for value in parts)


def pwdcv(ch: int, mode: int, base: float, start: float, stop: float, steps: int) -> str:
    """``PWDCV chnum,mode,base,start,stop,step``: pulsed DC bias sweep of MM 20, modes 1 and 3 (PG PDF 489-490)."""
    _choice(mode, (1, 3), "PWDCV mode")
    values = [_dc(base, "PWDCV base"), _dc(start, "PWDCV start"), _dc(stop, "PWDCV stop")]
    return f"PWDCV {_channel(ch)},{mode},{','.join(_num(v) for v in values)},{_steps(steps, 'PWDCV step')}"


def mdcv(ch: int, base: float, bias: float, post: float | None = None) -> str:
    """``MDCV chnum,base,bias[,post]``: DC bias source of MM 26; no ``post``: the previous stays (PG PDF 467)."""
    values = [_dc(base, "MDCV base"), _dc(bias, "MDCV bias")] + ([] if post is None else [_dc(post, "MDCV post")])
    return f"MDCV {_channel(ch)},{','.join(_num(v) for v in values)}"


def mtdcv(hold_bias_s: float, interval_s: float, number: int, hold_base_s: float = 0.0) -> str:
    """``MTDCV h_bias,interval,number[,h_base]``: MM 26 sampling timing (PG PDF 476-477, printed 4-158)."""
    h_bias = _within(hold_bias_s, 0.0, 655.35, "MTDCV h_bias", "s")
    interval = _within(interval_s, 0.008, 655.35, "MTDCV interval", "s")
    if not 1 <= _int(number, "MTDCV number") <= 10001:
        raise ValueError(f"MTDCV number must be 1 to 10001, got {number}")
    h_base = _within(hold_base_s, 0.0, 655.35, "MTDCV h_base", "s")
    parts = [_num(h_bias), _num(interval), str(number)] + ([_num(h_base)] if h_base else [])
    return "MTDCV " + ",".join(parts)


# -- Phase compensation and data correction -----------------------------------------------------------------------


def adj(ch: int, mode: int) -> str:
    """``ADJ chnum,mode``: phase compensation mode (``ADJ_MODES``); initializes the MFCMU (PG PDF 355, printed 4-37)."""
    return f"ADJ {_channel(ch)},{_choice(mode, tuple(ADJ_MODES), 'ADJ mode')}"


def adj_q(ch: int, mode: int) -> str:
    """``ADJ? chnum,mode``: phase compensation, answers ``ADJ_RESULTS`` (PG PDF 355-356, printed 4-37).

    Mode 1 measures (about 30 s, terminals open, needs ``ADJ chnum,1``, resets the MFCMU); mode 0 returns the last
    result. The mode is always written (the manual defaults it to 1). TODO(verify)[L0.A2, L6.A3]: mode 0 changes no
    output (PDF 355 says the command resets the MFCMU).
    """
    return f"ADJ? {_channel(ch)},{_choice(mode, (0, 1), 'ADJ? mode')}"


def corrl(ch: int, freq_hz: float) -> str:
    """``CORRL chnum,freq``: add a correction frequency; corrections off, data cleared (PG PDF 384-385)."""
    low, high = CMU_FREQ_HZ
    return f"CORRL {_channel(ch)},{_num(_within(freq_hz, low, high, 'CORRL freq', 'Hz'))}"


def corrl_q(ch: int, index: int | None = None) -> str:
    """``CORRL? chnum[,index]``: the number of correction frequencies, or the ``index``-th (1 = first) (PG PDF 385)."""
    if index is None:
        return f"CORRL? {_channel(ch)}"
    if _int(index, "CORRL? index") < 1:
        raise ValueError(f"CORRL? index starts at 1, got {index}")
    return f"CORRL? {_channel(ch)},{index}"


def clcorr(ch: int, mode: int) -> str:
    """``CLCORR chnum,mode``: corrections off, data and list cleared; mode 2 loads the default list (PG PDF 379)."""
    return f"CLCORR {_channel(ch)},{_choice(mode, tuple(CLCORR_MODES), 'CLCORR mode')}"


def corr_q(ch: int, corr: CorrectionFunction) -> str:
    """``CORR? chnum,corr``: measure the open, short or load correction data at every listed frequency
    (PG PDF 382-383); the human connects the standard first."""
    return f"CORR? {_channel(ch)},{_corr(corr, 'CORR?')}"


def dcorr(ch: int, corr: CorrectionFunction, mode: int, primary: float, secondary: float) -> str:
    """``DCORR chnum,corr,mode,primary,secondary``: reference value of a standard (``DCORR_MODES``); corrections
    off, data cleared (PG PDF 389)."""
    code = _corr(corr, "DCORR")
    if _int(mode, "DCORR mode") != DCORR_MODES[corr]:
        raise ValueError(f"DCORR mode for the {corr} standard is {DCORR_MODES[corr]}, got {mode}")
    return f"DCORR {_channel(ch)},{code},{mode},{_num(_real(primary, 'DCORR primary'))}," \
           f"{_num(_real(secondary, 'DCORR secondary'))}"


def dcorr_q(ch: int, corr: CorrectionFunction) -> str:
    """``DCORR? chnum,corr``: a standard's reference value, ``mode,primary,secondary`` (PG PDF 389-390)."""
    return f"DCORR? {_channel(ch)},{_corr(corr, 'DCORR?')}"


def corrdt_q(ch: int, index: int) -> str:
    """``CORRDT? chnum,index``: correction data of the ``index``-th frequency (1 = first) (PG PDF 384):
    ``freq,open_r,open_i,short_r,short_i,load_r,load_i``, open as G, B in S, short and load as R, X in Ohm."""
    if _int(index, "CORRDT? index") < 1:
        raise ValueError(f"CORRDT? index starts at 1, got {index}")
    return f"CORRDT? {_channel(ch)},{index}"


def corrst(ch: int, corr: CorrectionFunction, on: bool) -> str:
    """``CORRST chnum,corr,state``: a correction function on (needs ``CORR?`` data, error 685) or off (PG PDF 387)."""
    if not isinstance(on, bool):
        raise TypeError(f"CORRST state must be a bool, got {on!r}")
    return f"CORRST {_channel(ch)},{_corr(corr, 'CORRST')},{1 if on else 0}"


def corrst_q(ch: int, corr: CorrectionFunction) -> str:
    """``CORRST? chnum,corr``: whether a correction function is on (1) or off (0) (PG PDF 388, printed 4-70)."""
    return f"CORRST? {_channel(ch)},{_corr(corr, 'CORRST?')}"
