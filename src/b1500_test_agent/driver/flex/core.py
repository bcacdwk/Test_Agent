"""Core FLEX builders and constants: system queries, output switches, format and measurement mode.

``driver/flex/`` is the only package that spells FLEX mnemonics in string literals. A builder returns one command and
never joins commands with ``;`` (so ``AB`` always travels alone) and checks only the syntax domain; capabilities,
envelopes and policy are ``driver/modules.py``, ``driver/guard.py`` and ``rules/``. Some accept less than the manual on
purpose: ``FMT`` 1 and 5, ``MM`` in ``MEASUREMENT_MODES``, ``CN`` with explicit channels. No tool sends ``*RST`` (lint
``tests/unit/test_lint_rst.py``). The ``_num`` ... ``_with_channels`` helpers are shared with the family modules.
Source: Keysight B1500 Programming Guide, Edition 15 ("PG"); "PDF n" is the physical page of ``B1500A Programming
Guide.pdf``; chapter 4 printed page 4-N is PDF page N + 318.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

from b1500_test_agent.models.measurement import CHANNEL_NUMBERS

# -- Constants (each one command, always sent alone) -------------------------------------------------------------

XE = "XE"
"""Trigger the measurement set up by ``MM`` (PG PDF 570-572, printed 4-252 to 4-254)."""

AB = "AB"
"""Abort the present operation, always sent alone; a DC bias keeps its output (PG PDF 351-352, printed 4-33)."""

IDN_Q = "*IDN?"
"""Identification query (PG PDF 440, printed 4-122): ``manufacturer,model,0,revision``."""

UNT_Q = "UNT?"
"""Module inventory query (PG PDF 545, printed 4-227): ``Slot1Model,Slot1Revision;...;Slot10Model,Slot10Revision``."""

ERRX_Q = "ERRX?"
"""Error queue query, one entry per call (PG PDF 431-432, printed 4-113 to 4-114): ``code,"message"``."""

STB_Q = "*STB?"
"""Status byte query (PG PDF 523, printed 4-205); does not clear the status byte, unlike a serial poll."""


LOP_Q = "LOP?"
"""Operation status of all modules, ten two-digit slot codes (PG PDF 446-447, Table 4-26); verifies cleanup."""

LOP_RESPONSE_PREFIX = "LOP"
"""Header of the ``LOP?`` response; the manual's example is ``LOP00,11,00,00,00,00,00,00,00,00`` (PDF 447)."""

RST = "*RST"
"""Reset to the initial settings (PG PDF 502-503, printed 4-184 to 4-185); no tool sends it."""

SER_SETTING = "SER"
"""The HV-SPGU load-impedance setting (``SER chnum,loadZ``, PG PDF 507) the plan summary names; never sent alone."""

TST_Q = "*TST?"
"""Self-test of all modules, 0 = passed (PG PDF 540-541, Table 4-32); modules end in ``CL``, open the terminals."""

CAL_Q = "*CAL?"
"""Self-calibration of all modules, 0 = passed (PG PDF 376-377); modules end in ``CL``, open the terminals first."""

# -- Parameter domains -------------------------------------------------------------------------------------------

MAX_CHANNELS_CN_CL_DZ = 15
"""``CN``, ``CL`` and ``DZ`` take at most 15 channels (PDF 378, 381, 397)."""

MAX_CHANNELS_MM = 10
"""``MM`` modes 1, 2, 10 and 16 take at most ten channels (PDF 470)."""

FORMATS = frozenset({1, 5})
"""``FMT`` formats this driver sends: ASCII with header, CR/LF (1) or comma (5) terminated (Table 4-24, PDF 437)."""

MEASUREMENT_MODES = frozenset({1, 2, 3, 4, 5, 9, 10, 13, 14, 15, 16, 17, 18, 19, 20, 22, 23, 26, 27, 28})
"""``MM`` modes a measurement kind implements (Table 4-28, PDF 471-472); every other mode is refused."""

ONE_CHANNEL_MODES = frozenset({3, 4, 5, 17, 19, 20, 22, 23, 26})
"""``MM`` modes that take exactly one channel (PDF 470); mode 18 takes the MFCMU, then up to nine SMUs."""

OPTIONAL_CHANNEL_MODES = frozenset({9, 13})
"""``MM 9[,chnum]``, ``MM 13[,chnum]``: without a channel the ``BDV``/``QSV`` channel measures (PDF 470, 497)."""

NO_CHANNEL_MODES = frozenset({14, 15})
"""``MM 14``, ``MM 15`` take no channel; ``LGI``/``LGV``/``BGI``/``BGV`` set the search monitor (PDF 470)."""

LRN_TYPES = range(111)
"""``*LRN?`` type parameter: 0 to 110 (some numbers unused; PG PDF 447, printed 4-129)."""

LRN_OUTPUT_SWITCHES = 0
"""``*LRN? 0``: the output switch ON/OFF status (PG PDF 447, printed 4-129)."""

LRN_OUTPUTS_ALL_OFF = "CL"
"""The whole ``*LRN? 0`` answer when no output switch is ON (PG PDF 447, printed 4-129)."""

LRN_OUTPUTS_ON_PREFIX = "CN"
"""Header of the ``*LRN? 0`` answer ``CN[chnum[,chnum ...]]`` that lists the channels whose output switch is ON (PG PDF
447, printed 4-129)."""

LRN_SETTINGS = 31
"""``*LRN? 31``: ``TM``, ``AV``, ``CM``, ``FMT`` and ``MM`` settings (PG PDF 448, printed 4-130)."""

LRN_AUTO_CALIBRATION = "CM"
"""The ``*LRN? 31`` response item that holds the auto-calibration mode (``CM 0|1``, PG PDF 448)."""

LRN_FILTER = 30
"""``*LRN? 30``: the SMU filter ON/OFF status (``FL0 ...;FL1 ...``, PG PDF 448, printed 4-130)."""

LRN_SERIES_RESISTOR = 53
"""``*LRN? 53``: the SMU series resistor ON/OFF status (``SSR chnum,mode;...``, PG PDF 450, printed 4-132)."""

LRN_RANGE_MODE = 54
"""``*LRN? 54``: the auto ranging mode status (``RM chnum,mode[,rate];...``, PG PDF 450, printed 4-132)."""

LRN_ADC = 56
"""``*LRN? 56``: the ADC averaging or integration time settings and the ADC zero function (PG PDF 451)."""

LRN_WAIT_TIME = 57
"""``*LRN? 57``: the source/measurement wait time settings (``WAT``, PG PDF 451, printed 4-133)."""

LRN_TIME_STAMP = 60
"""``*LRN? 60``: the time stamp setting (``TSC enable``, PG PDF 451, printed 4-133)."""

PERSISTENT_LRN_TYPES = (LRN_FILTER, LRN_SERIES_RESISTOR, LRN_RANGE_MODE, LRN_ADC, LRN_WAIT_TIME, LRN_TIME_STAMP)
"""``*LRN?`` types a run's snapshot records: settings that outlive a transaction (only power-on, ``*RST`` or a device
clear reset them, PG PDF 175; ``CL`` resets the filter but not the series resistor, PDF 378)."""

TM_MODES = frozenset({1, 2, 3, 4})
"""``TM`` event modes (PG PDF 536, printed 4-218); see ``tm``."""

TM_INITIAL = 1
"""The initial ``TM`` mode (PG PDF 180, printed 2-92, Table 2-13): measurements start with ``XE`` (or GPIB GET)."""


def _num(value: float) -> str:
    """Format a numeric expression: shortest round-trip decimal, upper-case exponent, no trailing ``.0``."""
    if isinstance(value, bool):
        raise TypeError(f"FLEX numeric parameters must be numbers, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"FLEX numeric parameters must be finite, got {value!r}")
    if number == 0:
        return "0"
    return repr(number).removesuffix(".0").replace("e", "E")


def _int(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer, got {value!r}")
    return value


def _channel(ch: int) -> int:
    if _int(ch, "channel") not in CHANNEL_NUMBERS:
        raise ValueError(f"channel {ch} is not a B1500 channel number (PG Table 4-1: 1-10, 101/102 ... 1001/1002)")
    return ch


def _channels(chs: Sequence[int], *, limit: int, required: bool) -> list[int]:
    channels = [_channel(ch) for ch in chs]
    if required and not channels:
        raise ValueError("at least one channel is required")
    if len(channels) > limit:
        raise ValueError(f"at most {limit} channels can be set, got {len(channels)}")
    if len({ch * 100 + 1 if ch <= 10 else ch for ch in channels}) != len(channels):  # 1 and 101 are one channel
        raise ValueError(f"a channel is listed twice: {channels}")
    return channels


def _choice(value: int, allowed: Sequence[int] | frozenset[int], name: str) -> int:
    if _int(value, name) not in allowed:
        raise ValueError(f"{name} must be one of {sorted(allowed)}, got {value}")
    return value


def _with_channels(mnemonic: str, channels: list[int]) -> str:
    return f"{mnemonic} {','.join(str(ch) for ch in channels)}" if channels else mnemonic


# -- Builders ------------------------------------------------------------------------------------------------------


def cn(chs: Sequence[int]) -> str:
    """``CN chnum[,chnum...]``: output switch ON, 1-15 channels in order; never a bare ``CN`` (PG PDF 380-381)."""
    return _with_channels("CN", _channels(chs, limit=MAX_CHANNELS_CN_CL_DZ, required=True))


def cl(chs: Sequence[int] = ()) -> str:
    """``CL [chnum...]``: output switch OFF, 0 V, 20 V range, 100 uA compliance (PG PDF 378, printed 4-60).

    Without channels it disables every SMU, SPGU and CMU; listed channels may not be in the high-voltage state.
    """
    return _with_channels("CL", _channels(chs, limit=MAX_CHANNELS_CN_CL_DZ, required=False))


def dz(chs: Sequence[int] = ()) -> str:
    """``DZ [chnum...]``: store the settings and set the channels (all enabled ones without any) to 0 V (PG PDF 397)."""
    return _with_channels("DZ", _channels(chs, limit=MAX_CHANNELS_CN_CL_DZ, required=False))


def cm(mode: int) -> str:
    """``CM mode``: SMU auto-calibration OFF (0, initial) or ON (1) (PG PDF 379, printed 4-61); an asynchronous run
    turns it off for its duration (R-CAL-02)."""
    return f"CM {_choice(mode, (0, 1), 'CM mode')}"


def lrn_q(kind: int) -> str:
    """``*LRN? type``: the settings of one group, 0 = output switches, 1-10 = slot source state (PG PDF 447-453)."""
    if _int(kind, "*LRN? type") not in LRN_TYPES:
        raise ValueError(f"*LRN? type must be {LRN_TYPES.start} to {LRN_TYPES.stop - 1}, got {kind}")
    return f"*LRN? {kind}"


def fmt(fmt: int = 1, mode: int = 1) -> str:
    """``FMT format,mode``: clear the output buffer, select the data format (PG PDF 436-438, Tables 4-24, 4-25).

    ``mode`` 0 = measurement data only, 1 = plus the primary sweep source output, 2 = plus the synchronous source.
    """
    _choice(fmt, FORMATS, "FMT format")
    _choice(mode, range(11), "FMT mode")
    return f"FMT {fmt},{mode}"


def mm(mode: int, chs: Sequence[int]) -> str:
    """``MM mode[,chnum...]``: measurement mode and channels (PG PDF 470-471, printed 4-152; Table 4-28).

    Channels measure in the given order: up to ten, one (``ONE_CHANNEL_MODES``), at most one
    (``OPTIONAL_CHANNEL_MODES``) or none (``NO_CHANNEL_MODES``); MM 18 takes the MFCMU first and up to nine SMUs.
    That the channels are the right module types is the caller's (and the instrument's) check.
    """
    _choice(mode, MEASUREMENT_MODES, "MM mode")
    if mode in NO_CHANNEL_MODES:
        if list(chs):
            raise ValueError(f"MM {mode} takes no channel (the search monitor is set by its own command, PDF 470)")
        return f"MM {mode}"
    if mode in OPTIONAL_CHANNEL_MODES:
        return f"MM {mode}" + "".join(f",{ch}" for ch in _channels(chs, limit=1, required=False))
    limit = 1 if mode in ONE_CHANNEL_MODES else MAX_CHANNELS_MM
    return f"MM {mode},{','.join(str(ch) for ch in _channels(chs, limit=limit, required=True))}"


def tm(mode: int) -> str:
    """``TM mode``: the events that start a measurement (PG PDF 536, printed 4-218): 1 (initial) = ``XE`` and GPIB
    GET, 2 = ``XE``, 3 = plus an external trigger, 4 = plus every ``MM``."""
    return f"TM {_choice(mode, sorted(TM_MODES), 'TM mode')}"


def tsc(on: bool) -> str:
    """``TSC mode``: time stamp OFF (0, initial) or ON (1) (PG PDF 538-539, printed 4-220).

    ON puts a ``Time`` element (type ``T``, time since ``TSR``, PG PDF 46) before every datum; not for MM 9, 14, 15.
    """
    if not isinstance(on, bool):
        raise TypeError(f"TSC takes a bool, got {on!r}")
    return f"TSC {1 if on else 0}"


def tsr(ch: int | None = None) -> str:
    """``TSR [chnum]``: clear the timer now, or at an SMU/MFCMU channel's next source output (PG PDF 539-540)."""
    if ch is None:
        return "TSR"
    if _int(ch, "TSR channel") not in range(1, 11):
        raise ValueError(f"TSR takes an SMU or MFCMU channel 1-10 (PG PDF 540), got {ch}")
    return f"TSR {ch}"
