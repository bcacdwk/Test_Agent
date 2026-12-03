"""Loaders for the lab fixtures in ``tests/fixtures/lab/`` (blueprint v2 4.4, 10.2 row 6.2; guardrail 10.0.8).

Two kinds of files, both derived from the read-only lab code and data in ``../lwp/``:

- ``idvg_real.csv``: ONE 61-point Id-Vg curve of the lab's transistor, data rows unchanged, header reduced to the
  instrument model and firmware (``%`` comment lines, then ``V_G,I_D,I_G,V_D,V_S``: programmed gate voltage, measured
  drain and gate current, programmed drain and source voltage). The lab parser dropped the instrument's status codes,
  so the rows carry none (they are read as ``N``). One of the only two lwp-derived data samples the plan allows.
- ``lwp_<script>.txt``: the FLEX command sequence a lab MATLAB script sends, reconstructed by reading its code (no
  instrument data). A header of ``# key: value`` lines (``source``, ``kind: lwp_sequence``, ``configuration``, any
  number of ``note``), then one bus operation per line: the command exactly as the script writes it (``<read>`` = a
  data read without a command), two blanks, ``#``, the lwp file and line(s) that send it and an optional remark.

Also the lab's Id-Vg sequence next to the kernel's plan of it (``LAB_IDVG_REQUEST``, ``kernel_preview``) and the lab
curve's constant-current criterion (``I_CRIT_A``).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from b1500_test_agent.analysis.dataset import RunData
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.plan import PlanRequest
from tests.support.analysis_data import idvg_table, manifest
from tests.support.world import World

LAB_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "lab"
REAL_IDVG = LAB_DIR / "idvg_real.csv"
REAL_VD = 0.1
"""Drain bias of the lab curve (V; lwp ``test_IdVg.m`` line 19, column ``V_D``)."""



def lwp_dir() -> Path:
    """Where the read-only lab code lives: ``<manuals dir>/lwp/matlab_B1500`` (``B1500_MANUALS_DIR``, default the
    repository's parent, as for the WGFMU guide ``lwp/matlab_B1500/9018-01706.pdf`` in the manual catalog). Present
    on the developer Mac only; tests that read it skip elsewhere."""
    base = os.environ.get("B1500_MANUALS_DIR") or str(Path(__file__).resolve().parents[2].parent)
    return Path(base) / "lwp" / "matlab_B1500"

READ = "<read>"
_STEP = re.compile(r"^(?P<command>\S.*?)  # (?P<file>[\w./]+\.m):(?P<lines>[\d,\-]+)(?: (?P<remark>.*))?$")


def real_idvg() -> pd.DataFrame:
    """The lab curve as a table (columns ``V_G``, ``I_D``, ``I_G``, ``V_D``, ``V_S``)."""
    return pd.read_csv(REAL_IDVG, comment="%")


def real_idvg_header() -> list[str]:
    """The comment lines of ``idvg_real.csv`` without the leading ``%``."""
    return [line[1:].strip() for line in REAL_IDVG.read_text(encoding="utf-8").splitlines() if line.startswith("%")]


def real_idvg_run() -> RunData:
    """The lab curve as ``RunData`` of ``mosfet.idvg`` (``gate_V``, ``drain_I``, ``gate_I``, all status ``N``;
    resolved ``vd`` = 0.1 V) for the analysis methods."""
    table = real_idvg()
    data = idvg_table(table["V_G"].to_numpy(), table["I_D"].to_numpy(), gate_i=table["I_G"].to_numpy())
    params = {"vg_start": Quantity(value=-2.0, unit="V"), "vg_stop": Quantity(value=2.0, unit="V"),
              "vg_points": Quantity(value=len(table)), "vd": Quantity(value=REAL_VD, unit="V")}
    return RunData(manifest(params=params), data)


@dataclass(frozen=True)
class LabStep:
    """One bus operation of a lab script: ``command`` as written (or ``<read>``), the lwp ``file`` and ``lines``."""

    command: str
    file: str
    lines: str
    remark: str = ""

    @property
    def mnemonic(self) -> str:
        return self.command if self.command == READ else self.command.split(" ", 1)[0]

    @property
    def args(self) -> list[str]:
        parts = self.command.split(" ", 1)
        return parts[1].split(",") if len(parts) > 1 else []

    @property
    def is_query(self) -> bool:
        return self.mnemonic.endswith("?")

    def line_numbers(self) -> list[int]:
        """Every line number named (``92-94,100`` -> 92, 93, 94, 100)."""
        numbers: list[int] = []
        for part in self.lines.split(","):
            lo, _, hi = part.partition("-")
            numbers += list(range(int(lo), int(hi or lo) + 1))
        return numbers


@dataclass(frozen=True)
class LabSequence:
    path: Path
    source: str
    kind: str
    configuration: str
    notes: tuple[str, ...]
    steps: tuple[LabStep, ...]

    def writes(self) -> list[str]:
        """The commands that are not queries or reads, in order."""
        return [s.command for s in self.steps if not s.is_query and s.command != READ]


def load_sequence(name: str) -> LabSequence:
    """Parse ``tests/fixtures/lab/<name>.txt``; raises ``ValueError`` when it breaks the convention."""
    path = LAB_DIR / f"{name}.txt"
    header: dict[str, list[str]] = {}
    steps: list[LabStep] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if line.startswith("#"):
            if steps:
                raise ValueError(f"{path.name}:{number}: header line after the first command")
            key, sep, value = line[1:].strip().partition(":")
            if not sep:
                raise ValueError(f"{path.name}:{number}: header line without 'key:'")
            header.setdefault(key.strip(), []).append(value.strip())
            continue
        match = _STEP.match(line)
        if match is None:
            raise ValueError(f"{path.name}:{number}: not '<command>  # <file>.m:<lines> [remark]': {line!r}")
        steps.append(LabStep(command=match["command"], file=match["file"], lines=match["lines"],
                             remark=(match["remark"] or "").strip()))
    for key in ("source", "kind", "configuration"):
        if len(header.get(key, [])) != 1:
            raise ValueError(f"{path.name}: header needs exactly one '{key}:' line")
    if header["kind"] != ["lwp_sequence"]:
        raise ValueError(f"{path.name}: kind must be lwp_sequence")
    if not steps:
        raise ValueError(f"{path.name}: no command lines")
    return LabSequence(path=path, source=header["source"][0], kind=header["kind"][0],
                       configuration=header["configuration"][0], notes=tuple(header.get("note", [])),
                       steps=tuple(steps))


SEQUENCES = ("lwp_test_idvg", "lwp_test_ivt_sampling", "lwp_test_spgu")


def log_decades(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """``log10(|a| / |b|)`` element by element (decades between two current arrays)."""
    return np.log10(np.abs(a)) - np.log10(np.abs(b))


# -- the lab Id-Vg sequence and the kernel's plan of it --------------------------------------------------------------


LAB_PIN_MAP = "mosfet-3t-lab"

LAB_IDVG_REQUEST: dict[str, Any] = {
    "recipe_id": "mosfet.idvg", "pin_map": LAB_PIN_MAP, "dut_profile": "nmos-generic",
    "params": {"vg_start": -2.0, "vg_stop": 2.0, "vg_points": 61, "vd": REAL_VD},
}
"""``test_IdVg.m``'s measurement as a ``mosfet.idvg`` request (integration preset ``medium`` = the lab's
``AIT 0,2,1``)."""

SETTINGS_WHY = ("kernel only: the settings that outlive a transaction (trigger mode, ADC zero, parallel measurement, "
                "response mode, wait times; series resistor, ranging mode and filter of each SMU), set to their "
                "initial values before the setup (PG p180 (2-92) Table 2-13): the lab's *RST resets them (all but "
                "HSS, PG p438 (4-120)); the kernel never resets, and EasyEXPERT or a script may have changed them")

FLOW_DIFFERENCES: dict[str, str] = {
    "*RST": ("lab only (IV_sweep.m:55, before every setup): it resets the MFCMU corrections, sets the SPGU to "
             "free-run and resets the switch paths (PG p179-180 (2-91)) and hides what state the instrument was in "
             "(blueprint v2 1.1 pitfall); the kernel never sends it outside kind system (lint), sets every "
             "parameter it relies on and starts each transaction from a verified state (in-flight recovery, "
             "baseline ERRX? drain)"),
    "ERSSP": ("lab only (IV_sweep.m:35-38): four ERSSP p,0 without ERMOD 1 (commented out), so the selector "
              "control mode may be off; state 0 means open, not 'to SMU' (PG p433 (4-115)), and the *RST that "
              "follows resets the paths anyway; the lab pin map is SMU-direct, and selector routes belong to the "
              "switch kinds (ERMOD 1, routes verified with ERSSP?, rest after the run)"),
    "FMT": "lab sends FMT 21,1 twice (test_IdVg.m:61 and IV_sweep.m:56); the kernel once, after the lock",
    "AAD": ("kernel only: the ADC type is written for each measured channel (high-speed, the initial setting the "
            "lab relies on after its *RST) because the kernel never resets"),
    "WM": "kernel only: see setup field abort",
    "TSC": ("kernel only: time stamps off before the read it parses (an earlier sampling run, or the lab's own "
            "IVt_sampling.m, leaves TSC 1, which puts a time before every datum; PG p538-539 (4-220))"),
    **dict.fromkeys(("TM", "AZ", "PAD", "HSS", "WAT", "SSR", "RM", "FL"), SETTINGS_WHY),
    "RI": "lab only: see setup fields range.3/range.4",
    "*OPC?": ("lab only (IV_sweep.m:105): the kernel's data read after XE blocks until the data are complete, with a "
              "timeout of 2 x estimate + 10 s"),
    "ERRX?": ("lab: once after the sweep, failing unless the answer starts with '+0,' (IV_sweep.m:107-110); the "
              "kernel drains before XE (setup errors abort before triggering), after CN, at the transaction start "
              "and in the cleanup, and accepts both '0,' (PG p432 (4-114)) and the lab firmware's '+0,'"),
    "*IDN?": ("lab: identity once at connect; the kernel reads *IDN?, UNT?, ERRX?, *STB?, LOP? and *LRN? 31 before "
              "each run (pre-execute rules: inventory R-INV-01, auto-calibration R-CAL-01, fault state), and *LRN? 30, "
              "53, 54, 56, 57, 60 (the settings it then sets back, kept in the manifest)"),
    "LOP?": ("kernel only: the hardware positive control (outputs on after CN) and the cleanup's verification "
             "(all 00 after CL); the lab never checks the output state"),
    "cleanup": ("lab: DZ, CL in the script's finally block, unverified; kernel: AB if a measurement is pending, DZ, "
                "CL, ERRX? drain, LOP? verify, device clear and one retry, else the fault latch"),
}
"""Commands outside the setup where the flows differ (by mnemonic; ``cleanup`` = the end of the sequence)."""


def kernel_preview(world: World) -> list[str]:
    """The ``mosfet.idvg`` FLEX preview of ``LAB_IDVG_REQUEST`` (planning only; no instrument I/O)."""
    world.use_scenario("lab_nmos_2025")
    executor = world.executor()
    try:
        record = executor.plan(PlanRequest.model_validate(LAB_IDVG_REQUEST))
    finally:
        executor.close()
    assert record.kind == "smu_staircase" and record.tier == "needs_confirmation"
    return list(record.flex_preview)


# -- the lab curve's constant-current criterion ----------------------------------------------------------------------


I_CRIT_A = 1e-8
"""Constant-current criterion for this device (module docstring)."""
