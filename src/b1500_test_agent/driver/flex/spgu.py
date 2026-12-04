"""HV-SPGU FLEX builders and constants: operation mode, PG pulse setup, load, output control, pulse switch, trigger and
the ALWG pattern/sequence data.

``sprm`` never builds the free-run mode 0, on purpose: an SPGU output is always bounded by a count or a duration
(R-PULSE-01). ``alw``/``als`` return ``(header, block)``, the command header and the binary block that follows it on
the bus (PG PDF 150-151, Tables 2-4 and 2-5): big endian, levels in 1 uV counts (+-40 V, 1 mV resolution),
incremental times in 1 ns counts (10 ns grid) with the pulse-switch state in the top bit. Module spec, envelope and
policy: ``modules.SPGU_SPEC``, ``guard.check_pulse``, ``rules/``. Conventions: ``core.py``.
"""

from __future__ import annotations

import math
import struct
from collections.abc import Sequence
from typing import Final

from b1500_test_agent.driver.flex.core import MAX_CHANNELS_MM, _channel, _channels, _choice, _int, _num
from b1500_test_agent.models.spgu import AlwgPattern

# -- Constants ---------------------------------------------------------------------------------------------------

SPST_Q = "SPST?"
"""SPGU waveform output state, 0 inactive, 1 active; one answer per mainframe (PG PDF 513-514; PDF 142)."""

SPST_STATES = frozenset({0, 1})
"""The ``SPST?`` answers (PDF 513-514)."""

SRP = "SRP"
"""Start every SPGU channel set up by ``SPUPD``; ``SPST?`` reads 1 until a stop condition (PG PDF 518; PDF 142)."""

SPP = "SPP"
"""Stop every SPGU output to its base (PG) or initial (ALWG) level; a DC bias stays (PG PDF 511, printed 4-193)."""

SIM_PG = 0
"""``SIM`` mode 0: PG (pulse generator) mode, the initial setting (PG PDF 508; Table 2-12, PDF 179)."""

SIM_ALWG = 1
"""``SIM`` mode 1: ALWG (arbitrary linear waveform generator) mode (PG PDF 508)."""

SPM_MODES: Final[dict[int, str]] = {
    0: "DC voltage output",
    1: "2-level pulse output using pulse signal source 1",
    2: "2-level pulse output using pulse signal source 2",
    3: "3-level pulse output using pulse signal sources 1 and 2",
}
"""``SPM`` channel output modes (PG PDF 510-511, printed 4-192 to 4-193)."""

SPRM_COUNT = 1
"""``SPRM`` mode 1: output ``condition`` pulses (PG mode) or sequences (ALWG mode), 1 to 1,000,000 (PG PDF 512-513)."""

SPRM_DURATION = 2
"""``SPRM`` mode 2: output for ``condition`` seconds, 1E-6 to 31,556,926 s, 10 ns resolution (PG PDF 512-513)."""

SPRM_MAX_COUNT = 1_000_000
"""Largest ``SPRM 1`` count (PG PDF 513)."""

SPRM_DURATION_S = (1e-6, 31_556_926.0)
"""``SPRM 2`` duration range in seconds (PG PDF 513)."""

SPGU_LEVEL_V = 40.0
"""``SPV`` base/peak and ALWG level range +-40 V, 1 mV resolution (PG PDF 516; Table 2-4, PDF 150)."""

SER_LOAD_OHM = (0.1, 1e6)
"""``SER`` load impedance range in Ohm, initial 50 Ohm (PG PDF 507)."""


ALWG_MAX_PATTERNS = 512
"""Patterns per channel and pattern cycles per sequence: 1 to 512 (PG PDF 150-151, Tables 2-4 and 2-5)."""

ALWG_MAX_VECTORS = 1024
"""Total vectors of one channel's pattern data: at most ``1024 - patterns`` (PG PDF 150, Table 2-4)."""

ALWG_MAX_REPEAT = 1_048_576
"""Repeat count of one pattern cycle: 1 to 1,048,576 (PG PDF 151, Table 2-5)."""

ALWG_DT_NS = (10, 671_088_630)
"""Incremental vector time in 1 ns counts: 10 ns to (2^26 - 1) x 10 ns, 10 ns resolution (PG PDF 150)."""

# -- Syntax helpers ----------------------------------------------------------------------------------------------


def _real(value: float, low: float, high: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(f"{name} must be a number, got {value!r}")
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if not low <= value <= high:
        raise ValueError(f"{name} must be {low:g} to {high:g}, got {value!r}")
    return float(value)


def _level_counts(value: float, name: str) -> int:
    """A level in 1 uV counts, on the 1 mV resolution, within +-40 V (Table 2-4, PDF 150)."""
    level = _real(value, -SPGU_LEVEL_V, SPGU_LEVEL_V, name)
    millivolts = round(level * 1e3)
    if abs(level * 1e3 - millivolts) > 1e-6:
        raise ValueError(f"{name} {value!r} V is not on the 1 mV resolution")
    return millivolts * 1000


def _time_counts(value: float, name: str) -> int:
    """An incremental vector time in 1 ns counts: 10 ns to 671.08863 ms on the 10 ns grid (Table 2-4, PDF 150)."""
    low, high = ALWG_DT_NS
    seconds = _real(value, low * 1e-9, high * 1e-9 * (1 + 1e-12), name)
    tens = round(seconds * 1e8)
    if abs(seconds * 1e8 - tens) > 1e-6 or not low <= tens * 10 <= high:
        raise ValueError(f"{name} {value!r} s is not a multiple of 10 ns within 10 ns to 671.08863 ms")
    return tens * 10


# -- Builders ------------------------------------------------------------------------------------------------------


def sim(mode: int) -> str:
    """``SIM mode``: operation mode of every SPGU, 0 PG, 1 ALWG; enabled channels output 0 V (PG PDF 508)."""
    return f"SIM {_choice(mode, (SIM_PG, SIM_ALWG), 'SIM mode')}"


def spm(ch: int, mode: int) -> str:
    """``SPM chnum,mode``: output mode of an SPGU channel (``SPM_MODES``), PG mode only (PG PDF 510-511)."""
    return f"SPM {_channel(ch)},{_choice(mode, tuple(SPM_MODES), 'SPM mode')}"


def spt(ch: int, src: int, delay: float, width: float, leading: float, trailing: float | None = None) -> str:
    """``SPT chnum,src,delay,width,leading[,trailing]``: timing of one pulse source, PG mode (PG PDF 514-515); the
    period relations and resolutions are ``SPGU_SPEC`` checks."""
    parts = [str(_channel(ch)), str(_choice(src, (1, 2), "SPT src")),
             _num(_real(delay, 0.0, 10.0 - 2e-8, "SPT delay")), _num(_real(width, 1e-8, 10.0 - 1e-8, "SPT width")),
             _num(_real(leading, 8e-9, 0.4, "SPT leading"))]
    if trailing is not None:
        parts.append(_num(_real(trailing, 8e-9, 0.4, "SPT trailing")))
    return "SPT " + ",".join(parts)


def spv(ch: int, src: int, base: float, peak: float | None = None) -> str:
    """``SPV chnum,src,base[,peak]``: levels of signal source 0 (DC) or 1/2 (pulse), PG mode (PG PDF 516-517); the
    level at the DUT depends on ``SER``."""
    _choice(src, (0, 1, 2), "SPV src")
    parts = [str(_channel(ch)), str(src), _num(_real(base, -SPGU_LEVEL_V, SPGU_LEVEL_V, "SPV base"))]
    if peak is not None:
        if src == 0:
            raise ValueError("SPV: a DC bias source (src 0) has no peak level")
        parts.append(_num(_real(peak, -SPGU_LEVEL_V, SPGU_LEVEL_V, "SPV peak")))
    return "SPV " + ",".join(parts)


def spper(period: float) -> str:
    """``SPPER period``: pulse period of every SPGU channel, 20 ns to 10 s (PG PDF 512, printed 4-194)."""
    return f"SPPER {_num(_real(period, 2e-8, 10.0, 'SPPER period'))}"


def sprm(mode: int, condition: float) -> str:
    """``SPRM mode,condition``: output bounded by a count (1) or a duration (2) (PG PDF 512-513); the free-run mode
    0 (initial after ``*RST``) is never built."""
    if _choice(mode, (SPRM_COUNT, SPRM_DURATION), "SPRM mode (free run 0 is never built)") == SPRM_COUNT:
        if isinstance(condition, bool) or not isinstance(condition, int) or not 1 <= condition <= SPRM_MAX_COUNT:
            raise ValueError(f"SPRM count must be an integer 1 to {SPRM_MAX_COUNT}, got {condition!r}")
        return f"SPRM {mode},{condition}"
    low, high = SPRM_DURATION_S
    return f"SPRM {mode},{_num(_real(condition, low, high, 'SPRM duration'))}"


def ser(ch: int, load: float) -> str:
    """``SER chnum,loadZ``: load impedance; an open load sees ``|V| (SER + 50) / SER`` (PG PDF 507, printed 4-189)."""
    low, high = SER_LOAD_OHM
    return f"SER {_channel(ch)},{_num(_real(load, low, high, 'SER load'))}"


def spupd(chs: Sequence[int]) -> str:
    """``SPUPD chnum...``: apply the setup of up to ten channels, which hold their base or initial level until
    ``SRP`` (PG PDF 515-516)."""
    return "SPUPD " + ",".join(str(ch) for ch in _channels(chs, limit=MAX_CHANNELS_MM, required=True))


def odsw(ch: int, state: int, normal: int | None = None, delay: float | None = None,
         width: float | None = None) -> str:
    """``ODSW chnum,state[,normal[,delay,width]]``: pulse switch of an SPGU channel (PG PDF 478-479, printed 4-160)."""
    parts = [str(_channel(ch)), str(_choice(state, (0, 1), "ODSW state"))]
    if normal is None:
        if delay is not None or width is not None:
            raise ValueError("ODSW: delay and width need the normal state")
        return "ODSW " + ",".join(parts)
    parts.append(str(_choice(normal, (0, 1), "ODSW normal")))
    if (delay is None) != (width is None):
        raise ValueError("ODSW: delay and width are given together")
    if delay is not None and width is not None:
        parts += [_num(_real(delay, 0.0, 10.0 - 1e-7, "ODSW delay")), _num(_real(width, 1e-7, 10.0, "ODSW width"))]
    return "ODSW " + ",".join(parts)


def stgp(ch: int, state: int) -> str:
    """``STGP chnum,state``: trigger output of the channel's SPGU module, 0 off to 3 (PG PDF 523-524)."""
    return f"STGP {_channel(ch)},{_choice(state, (0, 1, 2, 3), 'STGP state')}"


def alw(ch: int, patterns: Sequence[AlwgPattern]) -> tuple[str, bytes]:
    """``ALW chnum,length`` + one channel's ALWG pattern data block, ALWG mode only (PG PDF 361-362; format PDF 150,
    Table 2-4); 1 to 512 patterns, at most ``1024 - patterns`` vectors."""
    count = len(patterns)
    if not 1 <= count <= ALWG_MAX_PATTERNS:
        raise ValueError(f"ALW: 1 to {ALWG_MAX_PATTERNS} patterns, got {count}")
    vectors = sum(len(p.vectors) for p in patterns)
    if vectors > ALWG_MAX_VECTORS - count:
        raise ValueError(f"ALW: {vectors} vectors exceed 1024 - {count} patterns = {ALWG_MAX_VECTORS - count}")
    chunks = [struct.pack(">BBH16x", 0, 0, count)]
    for index, pattern in enumerate(patterns, start=1):
        chunks.append(struct.pack(">Hi", len(pattern.vectors),
                                  _level_counts(pattern.initial_v, f"ALW pattern {index} initial level")))
        for number, vector in enumerate(pattern.vectors, start=1):
            where = f"ALW pattern {index} vector {number}"
            word = (0x8000_0000 if vector.switch_closed else 0) | _time_counts(vector.dt_s, f"{where} time")
            chunks.append(struct.pack(">iI", _level_counts(vector.v, f"{where} level"), word))
    block = b"".join(chunks)
    return f"ALW {_channel(ch)},{len(block)}", block


def als(cycles: Sequence[tuple[int, int]]) -> tuple[str, bytes]:
    """``ALS length`` + the ALWG sequence data block of every channel, (pattern number, repeat count) cycles
    (PG PDF 360-361; format PDF 151, Table 2-5)."""
    if not 1 <= len(cycles) <= ALWG_MAX_PATTERNS:
        raise ValueError(f"ALS: 1 to {ALWG_MAX_PATTERNS} pattern cycles, got {len(cycles)}")
    chunks = [struct.pack(">BBH16x", 0, 0, len(cycles))]
    for number, repeat in cycles:
        if not 1 <= _int(number, "ALS pattern number") <= ALWG_MAX_PATTERNS:
            raise ValueError(f"ALS: pattern number must be 1 to {ALWG_MAX_PATTERNS}, got {number}")
        if not 1 <= _int(repeat, "ALS repeat count") <= ALWG_MAX_REPEAT:
            raise ValueError(f"ALS: repeat count must be 1 to {ALWG_MAX_REPEAT}, got {repeat}")
        chunks.append(struct.pack(">HI", number, repeat))
    block = b"".join(chunks)
    return f"ALS {len(block)}", block
