"""Switch FLEX builders and constants: the 16440A SMU/PGU selector over the digital I/O port (``ERMOD``, ``ERSSP``),
the ASU of an HRSMU or B1511B MPSMU (``SAP``, read back by ``*LRN? 62``/``63``) and the SCUU paths (``SSP``; the
manual has no ``SSP?``, ``*LRN? 81`` reads the path back). Every path change is a route that
``OutputGuard.check_route`` checks. Conventions: ``core.py``.
"""

from __future__ import annotations

from typing import Final

from b1500_test_agent.driver.flex.core import _channel, _choice, _int
from b1500_test_agent.models.routing import PGU_OPEN_PORTS, SELECTOR_PORTS, SwitchState

ERMOD_Q = "ERMOD?"
"""Digital I/O control mode: the sum of the enabled ``ERMOD_MODES`` (PG PDF 420-421, printed 4-102)."""

ERMOD_SELECTOR = 1
"""The ``ERMOD?`` mode value (bit) of the 16440A selector control mode; ``ERSSP`` needs it (PG PDF 433)."""

ERMOD_MAX = 63
"""Largest ``ERMOD?`` answer: every control mode of PDF 421 enabled (1 + 2 + 4 + 8 + 16 + 32)."""

ERMOD_MODES: Final = (0, 1, 2, 4, 8, 16, 32)
"""``ERMOD`` control modes (PG PDF 419): 0 general purpose (initial), 1 16440A selector, 2 N1258A/N1259A,
4 N1265A, 8 N1266A, 16 N1268A, 32 N1272A."""

ERSSP_STATES: Final[dict[int, SwitchState]] = {0: "open", 1: "smu", 2: "pgu", 3: "pgu_open"}
"""``ERSSP``/``ERSSP?`` status: 0 all open (initial), 1 SMU on, 2 PGU on, 3 PGU open (PG PDF 433-434)."""

ERSSP_CODES: Final[dict[SwitchState, int]] = {state: code for code, state in ERSSP_STATES.items()}
"""Selector route state -> ``ERSSP`` status code."""


def ermod(mode: int, enable: bool = True) -> str:
    """``ERMOD mode[,option]``: enable a digital I/O control mode, or disable it (``enable=False``: option 0)
    (PG PDF 419-420); no output change."""
    if not isinstance(enable, bool):
        raise TypeError(f"ERMOD option must be a bool, got {enable!r}")
    code = _choice(mode, ERMOD_MODES, "ERMOD mode")
    return f"ERMOD {code}" if enable else f"ERMOD {code},0"


def erssp(port: int, status: int) -> str:
    """``ERSSP port,status``: connect one 16440A selector output (PG PDF 433): ports 0/1 = outputs 1/2 of the
    first selector, 2/3 of the second; PGU open only on ports 0 and 2 (PDF 154). Needs ``ERMOD 1``."""
    if _int(port, "ERSSP port") not in SELECTOR_PORTS:
        raise ValueError(f"ERSSP port must be 0 to 3, got {port}")
    code = _choice(status, tuple(ERSSP_STATES), "ERSSP status")
    if ERSSP_STATES[code] == "pgu_open" and port not in PGU_OPEN_PORTS:
        raise ValueError(f"ERSSP {port},{code}: PGU open exists only on CH 1 of a selector (ports 0 and 2)")
    return f"ERSSP {port},{code}"


def erssp_q(port: int) -> str:
    """``ERSSP? port``: one selector output's status, ``ERSSP_STATES`` (PG PDF 434); read only while ``ERMOD?``
    shows the 16440A mode (PG p434 (4-116) names no execution condition)."""
    if _int(port, "ERSSP? port") not in SELECTOR_PORTS:
        raise ValueError(f"ERSSP? port must be 0 to 3, got {port}")
    return f"ERSSP? {port}"


# -- ASU (atto sense and switch unit) ----------------------------------------------------------------------------

ASU_PATHS: Final[dict[int, SwitchState]] = {0: "smu", 1: "cmu"}
"""``SAP`` path: 0 SMU (initial, also after ``CL``), 1 AUX input, ``cmu`` when it carries the MFCMU (PG PDF 505)."""

ASU_PATH_CODES: Final[dict[SwitchState, int]] = {state: code for code, state in ASU_PATHS.items()}
"""Route state -> ``SAP`` path code."""

SAR_ENABLE_1PA = 0
"""``SAR`` mode that enables the 1 pA range for auto ranging (PG PDF 506, printed 4-188)."""

SAR_DISABLE_1PA = 1
"""``SAR`` mode that disables the 1 pA range for auto ranging (initial setting, PG PDF 506)."""

SAP_RESPONSE = "SAP"
"""Item mnemonic of the ``*LRN? 62`` answer: ``SAP chnum,path[;SAP chnum,path]...`` (PG PDF 451, printed 4-133)."""

SAR_RESPONSE = "SAR"
"""Item mnemonic of the ``*LRN? 63`` answer: ``SAR chnum,mode[;SAR chnum,mode]...`` (PG PDF 451, printed 4-133)."""

LRN_ASU_PATH = 62
"""``*LRN? 62``: the ASU connection path of every SMU with an ASU (PG PDF 451, printed 4-133)."""

LRN_ASU_1PA = 63
"""``*LRN? 63``: the 1 pA auto ranging mode of every SMU with an ASU (PG PDF 451, printed 4-133)."""


def sap(ch: int, path: int) -> str:
    """``SAP chnum,path``: ASU path of SMU ``ch``, 0 SMU (also after ``CL`` and ``CN``) or 1 AUX (PG PDF 505-506);
    not effective while the high-voltage indicator is lit."""
    return f"SAP {_channel(ch)},{_choice(path, tuple(ASU_PATHS), 'SAP path')}"


# -- SCUU (SMU CMU unify unit) ----------------------------------------------------------------------------------------

SSP_PATHS: Final[dict[int, tuple[SwitchState, SwitchState]]] = {
    1: ("smu", "open"), 2: ("open", "smu"), 3: ("smu", "smu"), 4: ("cmu", "cmu"),
}  # fmt: skip
"""``SSP`` path -> (output 1, output 2) of the SCUU (Table 4-30, PG PDF 520; Table 1-5, PDF 37): output 1
is CMUH/Force1 (SMU in the MFCMU's slot - 1), output 2 CMUL/Force2 (slot - 2); power-on and ``*RST`` open both."""


LRN_SCUU_ITEM = "SSP"
"""The item name of the ``*LRN? 81`` answer (PG PDF 452)."""

LRN_SCUU_PATH = 81
"""``*LRN? 81``: the SCUU path, ``SSP chnum,mode`` (PG PDF 452); the manual has no ``SSP?``."""


def _scuu_cmu(ch: int, mnemonic: str) -> int:
    """The MFCMU channel of an SCUU command: 3 to 10 or 301 to 1001 (two SMU slots below it; PG PDF 519-520)."""
    slot = _channel(ch) if ch <= 10 else _channel(ch) // 100
    if slot < 3 or (ch > 10 and ch % 100 != 1):
        raise ValueError(f"{mnemonic} chnum must be an MFCMU channel 3 to 10 or 301 to 1001, got {ch}")
    return ch


def ssp(ch: int, path: int) -> str:
    """``SSP chnum,path``: connect the SCUU outputs of MFCMU channel ``ch`` (PG PDF 519-521, ``SSP_PATHS``).

    A connection switches the unit's output ON; SMU to MFCMU sets the SMU to 0 V, 100 V range, 20 mA compliance, series
    resistor off; back to SMU: 0 V, 20 V range, 100 uA compliance.
    """
    return f"SSP {_scuu_cmu(ch, 'SSP')},{_choice(path, tuple(SSP_PATHS), 'SSP path')}"
