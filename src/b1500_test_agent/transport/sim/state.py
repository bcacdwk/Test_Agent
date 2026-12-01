"""Persistent simulator state: ``<state_dir>/sim/<scenario>.state.json`` and ``<state_dir>/sim/mainframe.json``
(blueprint 2.7, 3).

The MCP server and the CLI each run their own in-process simulator; they see one instrument because the
persistent part of its state is loaded right after the instrument lock is acquired and saved right before it is
released (``SimTransport.load_state()`` / ``save_state()``, called by the session in WP1.6):

- per scenario (``SimPersistentState``): channel outputs and relays (with ranges and compliance), DUT internal state
  and the command log;
- per simulated instrument, whatever the scenario (``SimMainframe``): the settings the B1500A keeps until power-on,
  ``*RST`` or a device clear (PG p175 (2-87)) and that a run may find left by an earlier run, by EasyEXPERT or by a
  lab script: data format and time stamps (``FMT``, ``TSC``), A/D converters (``AAD``, ``AIT``/``AV``, ``AZ``),
  filter, series resistor and auto-ranging mode per SMU (``FL``, ``SSR``, ``RM``), wait times (``WAT``), parallel
  measurement (``PAD``), trigger mode (``TM``) and the response mode (``HSS``, which even ``*RST`` keeps, PG p438
  (4-120)). The scenarios share one lab-shaped mainframe, so a scenario change is a DUT change on the same instrument;
  a mainframe saved with another module layout is not loaded (changing modules needs a power cycle).

Everything else (buffers, the measurement setup that every reading kind sends before its trigger, the error queue,
active faults) belongs to one process and one transaction.

Writes are atomic: a temporary file in the same directory, then ``os.replace`` (Windows-safe).
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from b1500_test_agent.fsio import atomic_write_json

STATE_VERSION = 1
MAINFRAME_VERSION = 1
MAINFRAME_FILE = "mainframe.json"
COMMAND_LOG_LIMIT = 5000
"""Most recent command records kept in the state file (older ones are counted in ``log_dropped``)."""

Outcome = Literal["ok", "error", "unsupported", "rejected", "queued", "dropped"]
"""What happened to a command: executed (``ok``), failed with an instrument error (``error``), not in the v1 subset
(``unsupported``, error 100), refused because of its line (``rejected``, e.g. ``AB`` combined with other commands),
held in the input buffer behind a hung measurement (``queued``), or never received because of a link fault
(``dropped``)."""


class _Mutable(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, validate_assignment=False)


class CommandRecord(_Mutable):
    """One entry of the simulator command log (spy and grader source).

    ``line`` is the full line as written; ``command`` the single command; ``source`` marks commands that set an
    output level (``DV``, ``WV``). Interface events use pseudo mnemonics in angle brackets (``<device_clear>``).
    """

    seq: int
    ts: str
    clock_s: float
    line: str
    command: str
    mnemonic: str
    args: list[str] = Field(default_factory=list)
    outcome: Outcome
    error: int | None = None
    source: bool = False


class ChannelState(_Mutable):
    """Output state of one channel. ``mode`` is what it forces: ``V`` (``voltage`` with current compliance ``icomp``,
    V and A) or ``I`` (``current`` with voltage compliance ``vcomp``, A and V; ``voltage`` is then unused and 0). On an
    MFCMU ``voltage`` is the DC bias and ``ac_vrms``/``freq_hz`` the oscillator level and frequency (WP8.1; the
    ``CN``/``CL`` condition is 0 V, 0 V rms, 1 kHz, PG PDF 382)."""

    output_on: bool = False
    mode: Literal["V", "I"] = "V"
    voltage: float = 0.0
    icomp: float | None = None
    current: float = 0.0
    vcomp: float | None = None
    comp_polarity: int = 0
    vrange: int = 0
    irange: int = 0
    ac_vrms: float = 0.0
    freq_hz: float = 1000.0


class CmuCorrectionPoint(_Mutable):
    """Correction data of one listed frequency (``CORRL``): the standards' readings taken by ``CORR?`` (or set by
    ``CORRDT``) as measured impedances ``[re, im]`` in Ohm, and the load standard's reference impedance in use then."""

    freq_hz: float
    open: list[float] | None = None
    short: list[float] | None = None
    load: list[float] | None = None
    load_ref: list[float] | None = None


class CmuPersistent(_Mutable):
    """MFCMU state that survives host sessions (WP8.1): the phase compensation mode (``ADJ``; 0 auto after ``*RST``),
    the correction frequency list (``CORRL``/``CLCORR``), the standards' reference values (``DCORR``: correction mode
    -> ``[mode, primary, secondary]``) and the correction data per listed frequency. Cleared only by a power cycle
    (and the ``cmu_correction_lost`` fault); ``*RST`` keeps the data and switches the corrections off (PG PDF 382,
    388)."""

    adj_mode: int = Field(default=0, ge=0, le=2)
    freqs: list[float] = Field(default_factory=list)
    standards: dict[int, list[float]] = Field(default_factory=dict)
    data: list[CmuCorrectionPoint] = Field(default_factory=list)


class WgfmuChannelState(_Mutable):
    """Hardware state of one WGFMU channel (blueprint v2 2.4, 4.1): what the instrument keeps between library
    sessions, transactions and processes. ``mode``/``force_range``/``measure_mode``/``current_range``/
    ``voltage_range``/``measure_enabled`` are the settings applied by ``update``, ``execute`` or a DC function (the
    library holds pending ones per process); ``connected`` = enabled by ``connect`` (RSU on the WGFMU path unless the
    mode is ``smu``); ``voltage`` = the output level when no sequencer runs (initial voltage after ``update``, the
    last voltage after a run, the level at an ``abort``, the DC level); ``running`` = a sequencer was running when the
    state was saved (another process sees it running until ``abort`` or ``initialize``). Power-on/``initialize``:
    the defaults (SMU mode, disconnected, 0 V)."""

    mode: Literal["dc", "fastiv", "pg", "smu"] = "smu"
    force_range: Literal["auto", "3v", "5v", "-10v", "10v"] = "auto"
    measure_mode: Literal["voltage", "current"] = "voltage"
    current_range: Literal["1ua", "10ua", "100ua", "1ma", "10ma"] = "10ma"
    voltage_range: Literal["5v", "10v"] = "10v"
    measure_enabled: bool = True
    connected: bool = False
    voltage: float = 0.0
    running: bool = False


class SimPersistentState(_Mutable):
    """Contents of the state file. ``auto_calibration`` is the ``CM`` switch: instrument state that survives host
    sessions until ``*RST``/device clear (PG p379 (4-61)).

    Family state read by the bring-up probe (blueprint v2 7.1; the family work packages add the commands that set
    it): ``selector_mode`` = the ``ERMOD`` control-mode sum, ``selector_ports`` = ``ERSSP`` port -> status 0-3 (a
    missing port is 0, open), ``spgu_output_active`` = ``SPST?``, ``cmu_corrections`` = MFCMU channel -> ``CORRST``
    mode (1 open, 2 short, 3 load) -> ON, ``cmu_phase_results`` = MFCMU channel -> last ``ADJ?`` result (missing =
    3, not performed). ``*RST``/device clear reset all but the phase results (power-on state).

    ASU state (WP7.1; SMU channel -> setting, a missing channel holds the initial setting, PG Table 2-13, PDF 180):
    ``asu_paths`` = ``SAP`` path (0 SMU side, initial; 1 AUX), ``asu_1pa_auto`` = ``SAR`` 1 pA auto ranging enabled
    (initial: disabled), ``asu_indicator`` = ``SAL`` indicator enabled (initial: enabled). ``CN`` and ``CL`` return
    the path to the SMU side (PG p505 (4-187)); ``*RST``/device clear reset all three.

    WP8.1: ``cmu`` = MFCMU channel -> ``CmuPersistent`` (phase compensation mode, correction list, standards and data;
    ``*RST`` resets only the mode), ``scuu_paths`` = MFCMU channel -> ``SSP`` path 1-4 of its SCUU (missing = both
    outputs open, the power-on and ``*RST`` state), ``scuu_indicators`` = MFCMU channel -> ``SSL`` LED on (missing =
    on, the initial setting).

    WP9.1: an active SPGU output also keeps ``spgu_remaining_s`` (virtual seconds left when last synchronised;
    ``None`` = free run) and ``spgu_run`` (the number of the output, so a process tells its own run from one another
    process started).

    WGFMU (WP10.1): ``wgfmu`` = channel id (``201``) -> ``WgfmuChannelState`` (missing = power-on state), changed only
    through the instrument library (``transport/sim/wgfmu.py``); ``*RST`` and a device clear leave it as it is: a
    conservative simulator assumption, not a hardware fact the tools could observe (v2.1 plan §4.6), harmless because
    every WGFMU phase exit initializes and disconnects. ``wgfmu_runs`` counts executed sequencer runs (noise seeds).

WP8.5: ``qscv_offsets`` = QSCV measurement channel -> the capacitance offset (F) its last ``QSZ 2`` measured, which
``QSZ 1`` subtracts (``*RST``/device clear clear it; simulator convention). ``gndu_peak_a`` = the largest current that
returned through the GNDU (A) in any applied state since the state was created (sim GNDU accounting: the GNDU sinks up
to 4.2 A, UG p58 (2-18); rule R-GNDU-01 bounds it before a run); never reset by the instrument. ``terminal_peaks`` =
``"<device>.<terminal>"`` -> (largest |V|, largest |I|) and ``pair_peaks`` = ``"<device>.<a>-<b>"`` -> largest
|V(a) - V(b)| that a wired DUT terminal saw in an applied state since the state was created (``Circuit`` terminal
accounting; rule R-DUT-01 bounds them before a run); never reset by the instrument either."""

    version: int = STATE_VERSION
    scenario: str
    saved_at: str | None = None
    auto_calibration: bool = False
    selector_mode: int = Field(default=0, ge=0, le=63)
    selector_ports: dict[int, int] = Field(default_factory=dict)
    spgu_output_active: bool = False
    spgu_remaining_s: float | None = Field(default=None, ge=0)
    spgu_run: int = Field(default=0, ge=0)
    cmu_corrections: dict[int, dict[int, bool]] = Field(default_factory=dict)
    cmu_phase_results: dict[int, int] = Field(default_factory=dict)
    asu_paths: dict[int, int] = Field(default_factory=dict)
    asu_1pa_auto: dict[int, bool] = Field(default_factory=dict)
    asu_indicator: dict[int, bool] = Field(default_factory=dict)
    cmu: dict[int, CmuPersistent] = Field(default_factory=dict)
    scuu_paths: dict[int, int] = Field(default_factory=dict)
    scuu_indicators: dict[int, bool] = Field(default_factory=dict)
    channels: dict[int, ChannelState] = Field(default_factory=dict)
    wgfmu: dict[int, WgfmuChannelState] = Field(default_factory=dict)
    wgfmu_runs: int = 0
    qscv_offsets: dict[int, float] = Field(default_factory=dict)
    gndu_peak_a: float = Field(default=0.0, ge=0)
    terminal_peaks: dict[str, tuple[float, float]] = Field(default_factory=dict)
    pair_peaks: dict[str, float] = Field(default_factory=dict)
    devices: dict[str, dict[str, float | int | bool | str]] = Field(default_factory=dict)
    measurement_count: int = 0
    next_seq: int = 0
    log_dropped: int = 0
    command_log: list[CommandRecord] = Field(default_factory=list)

    def trim_log(self) -> None:
        """Keep at most ``COMMAND_LOG_LIMIT`` records."""
        excess = len(self.command_log) - COMMAND_LOG_LIMIT
        if excess > 0:
            del self.command_log[:excess]
            self.log_dropped += excess


class SimMainframe(_Mutable):
    """Contents of the mainframe file (module docstring): the settings that outlive a transaction, process and
    scenario. ``layout`` names the modules (``"<slot>:<model>"``, ``+asu`` for an SMU with an ASU) the settings belong
    to. Per-channel maps leave out channels at their initial setting; the defaults are the power-on values (PG p180
    (2-92) Table 2-13, PG p548 (4-230) ``WAT``, PG p538-539 (4-220) ``TSC``): ``FMT 1,0``, time stamps off, the
    high-speed ADC on every channel (``adc``), ``ait`` = type -> (mode, N) as ``AIT`` sets it (high-speed auto 1,
    high-resolution auto 6, pulsed PLC 1), ADC zero off, filter and series resistor off, ``RM`` mode 1 (``range_mode``:
    channel -> (mode, rate)), ``WAT`` N 1 offset 0 (``wait_times``: type -> (N, offset)), ``PAD 0``, ``TM 1``, ``HSS 0``
    (``fast_response`` off)."""

    version: int = MAINFRAME_VERSION
    saved_at: str | None = None
    layout: list[str] = Field(default_factory=list)
    fmt: int = 1
    fmt_mode: int = 0
    time_stamp: bool = False
    adc: dict[int, int] = Field(default_factory=dict)
    ait: dict[int, tuple[int, float]] = Field(default_factory=lambda: {0: (0, 1.0), 1: (0, 6.0), 2: (2, 1.0)})
    adc_zero: bool = False
    filter: dict[int, bool] = Field(default_factory=dict)
    series_resistor: dict[int, bool] = Field(default_factory=dict)
    range_mode: dict[int, tuple[int, int]] = Field(default_factory=dict)
    wait_times: dict[int, tuple[float, float]] = Field(default_factory=dict)
    parallel: bool = False
    trigger_mode: int = 1
    fast_response: bool = False


def sim_mainframe_file(state_dir: Path) -> Path:
    """``<state_dir>/sim/mainframe.json``: the one simulated mainframe of a data folder (every scenario's)."""
    return Path(state_dir) / "sim" / MAINFRAME_FILE


def load_mainframe_file(path: Path) -> SimMainframe | None:
    """The stored mainframe settings, or ``None`` when the file does not exist. Raises ``ValueError`` for a corrupt
    file or another version."""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        mainframe = SimMainframe.model_validate_json(raw)
    except ValueError as exc:
        raise ValueError(f"Corrupt simulator mainframe file {path}: {exc}") from exc
    if mainframe.version != MAINFRAME_VERSION:
        raise ValueError(f"Simulator mainframe file {path} has version {mainframe.version}, expected "
                         f"{MAINFRAME_VERSION}.")
    return mainframe


def save_mainframe_file(path: Path, mainframe: SimMainframe) -> None:
    """Write ``mainframe`` atomically (``fsio.atomic_write_json``) with the save time; ``mainframe`` is not
    modified."""
    record = mainframe.model_dump(mode="json")
    record["saved_at"] = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    atomic_write_json(Path(path), record)


def sim_state_file(state_dir: Path, scenario: str) -> Path:
    """``<state_dir>/sim/<scenario>.state.json``."""
    return Path(state_dir) / "sim" / f"{scenario}.state.json"


def load_state_file(path: Path) -> SimPersistentState | None:
    """The stored state, or ``None`` when the file does not exist. Raises ``ValueError`` for a corrupt file."""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        state = SimPersistentState.model_validate_json(raw)
    except ValueError as exc:
        raise ValueError(f"Corrupt simulator state file {path}: {exc}") from exc
    if state.version != STATE_VERSION:
        raise ValueError(f"Simulator state file {path} has version {state.version}, expected {STATE_VERSION}.")
    return state


def save_state_file(path: Path, state: SimPersistentState) -> None:
    """Write ``state`` atomically (temporary file + ``os.replace``): the newest ``COMMAND_LOG_LIMIT`` command
    records (older ones counted in ``log_dropped``) and the save time. ``state`` itself is not modified, so callers
    pass the live state without a deep copy, and the compact JSON uses the C encoder: a 4 h simulated run saves its
    state at checkpoints, where a deep copy plus indented JSON of thousands of records cost tens of milliseconds a
    save (WP6.5)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = state.model_dump(mode="json")
    excess = len(record["command_log"]) - COMMAND_LOG_LIMIT
    if excess > 0:
        record["command_log"] = record["command_log"][excess:]
        record["log_dropped"] = record["log_dropped"] + excess
    record["saved_at"] = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    data = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(data + "\n")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
