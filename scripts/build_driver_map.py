"""Build `references/driver-map/flex-driver-map.yaml` from the legacy v0.2 fake MCP sources.

The legacy package `src/b1500_test_agent/mcp/` (282 atoms, 97 flows) is read from the git tag
`archive/v0.2-fake-mcp` by default (or from a working-tree directory with `--source-dir`) and parsed with
`ast` only; the legacy modules are never imported. Every A/B/C atom's FLEX basis is the second argument of
its `_fake_response` call (C atoms pass it through `_c_response`, whose third argument is forwarded as that
second argument); D atoms take theirs from the `_SPECS` catalog. Each atom is mapped onto the new
`B1500Driver` methods / `driver/flex/` builders of blueprint §2.3 (its WGFMU library calls onto `WgfmuDriver`, the
transaction's WGFMU phase and `WgfmuApi`, WP10.8; its bus lifecycle onto `Session`, WP11.2), or marked `unmapped`.
The coverage ledger (`family`, `scope`) closes every entry: mapped (a target, a successor, a flow's v2 elements) or
`out_of_scope` with a written reason; `--check` fails on an `open` entry (WP11.2: every family). Manual pages of
commands that the summary lists only in its grouped index come from `GROUPED_PAGES` (read from the Programming
Guide by WP1.3; the same pages are cited in the builder docstrings of `driver/flex/`).

Usage (from the repo root):
    uv run python scripts/build_driver_map.py            # regenerate the YAML
    uv run python scripts/build_driver_map.py --check    # verify counts, coverage and that the file is current
"""

from __future__ import annotations

import argparse
import ast
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REF = "archive/v0.2-fake-mcp"
LEGACY_PACKAGE = "src/b1500_test_agent/mcp"
COMMAND_SUMMARY = "references/manuals/structured/b1500a-command-summary.yaml"
DEFAULT_OUTPUT = "references/driver-map/flex-driver-map.yaml"
SCHEMA_VERSION = 1

ATOM_CLASSES = ("A", "B", "C", "D")
EXPECTED_ATOMS = {"A": 82, "B": 59, "C": 99, "D": 42}
EXPECTED_ATOM_TOTAL = 282
# Registration order of the legacy server (`server.py`): A, B, C atoms/flows, then AB, D, CD.
FLOW_CLASSES = ("A", "B", "C", "AB", "D", "CD")
EXPECTED_FLOWS = {"A": 20, "B": 16, "C": 31, "AB": 19, "D": 7, "CD": 4}
EXPECTED_FLOW_TOTAL = 97

UNMAPPED = "unmapped"
PRIORITIES = ("m1", "m2", "later")
PRIORITY_SCALE = {
    "m1": "M1 vertical path (status -> validate -> staircase Id-Vg -> archive -> Vth), safe_shutdown cleanup "
    "and system.* self-test/self-cal; the B1500Driver methods of blueprint section 2.3; v2 additions mapped since "
    "(CM and *LRN? by WP5.6, the read-only probe queries ERMOD?, ERSSP?, SPST?, CORRST?, ADJ? by WP6.1, the SMU "
    "sampling MM 10 with MCC, ML, MT, MSC, MV, MI and the time stamps TSC/TSR by WP7.4, the sweep sources DI, WI, "
    "WSV, WSI, WNX and MM 16 by WP7.2, MM 1 spot and the ASU commands SAP, SAR, SAL by WP7.1, the MFCMU commands, "
    "MM 17-26 and the SCUU's SSP/SSL by WP8.1, the correction set-up queries CORRL?/DCORR? by WP8.2, the HV-SPGU "
    "PG/ALWG commands by WP9.1, the 16440A selector settings ERMOD/ERSSP by WP9.2, the SMU pulsed modes MM 3, 4, 5, "
    "27, 28 with PT, PV, PI, PWV, PWI, MCPT, MCPNT, MCPNX, MCPWS, MCPWNX by WP7.3, the SMU search modes MM 14, 15 "
    "and the quasi-pulsed spot MM 9 with LS*, LG*, BS*, BG*, BDV, BDT, BDM by WP7.5, the SMU conditioning FL, SSR, "
    "AZ, AV, RM and WNCC by WP7.7, the quasi-static C-V MM 13 with QSV, QST, QSM, QSL, QSO, QSC, QSR and the "
    "offset QSZ by WP8.5)",
    "m2": "M2 SMU recipe pack (six cards, stepped and double sweeps, M2 analysis methods) and the rest of the "
    "simulator's FLEX subset v1 (AV, BC, NUB?, TSC)",
    "later": "the v1 plan's later work: M4+ and the v2 modules (pulse, sampling, search, CMU/QSCV, WGFMU, SPGU, "
    "HV/HC units and expanders, ASU/SCUU, selectors, EasyEXPERT, timestamps, program memory, ...); the coverage "
    "ledger (family, scope) says what v2 maps and what stays out of scope with its reason",
}

# --- Target vocabulary (blueprint section 2.3) -------------------------------------------------------------
DRIVER_METHODS = (
    "identify", "modules", "errors", "status_byte", "output_state", "abort", "zero", "disconnect", "reset",
    "self_test", "self_calibrate", "set_format", "set_integration", "set_range", "enable", "force_v", "force_i",
    "staircase_v", "staircase", "execute_and_read", "wait_complete", "auto_calibration", "set_auto_calibration",
    "selector_control_mode", "selector_state", "pulse_output_active", "correction_enabled",
    "phase_compensation_result",
    "set_time_stamp", "reset_timer", "sampling_setup", "sampling_update",
    "spot_setup", "asu_paths", "asu_1pa_auto", "set_asu_path", "set_asu_1pa_auto", "set_asu_indicator",
    "set_impedance_model", "apply_cmu_signal", "set_cmu_range", "set_cmu_integration", "set_cmu_monitor", "spot_c",
    "cv_sweep", "cf_sweep", "ac_level_sweep", "pulsed_spot_c", "pulsed_cv_sweep", "ct_sampling",
    "set_phase_compensation_mode", "set_correction_frequencies", "measure_correction", "set_correction_standard",
    "set_correction_data", "set_correction", "scuu_route", "set_scuu_indicator", "correction_frequencies",
    "correction_standard",
    "configure_spgu", "apply_pulse_setup", "start_pulses", "stop_pulses", "measure_pulse_load",
    "set_selector_control", "route_selector",
    "pulsed_setup", "pulsed_update",
    "search_setup", "quasi_pulse_setup",
    "set_filter", "set_series_resistor", "set_adc_zero", "set_averaging", "set_range_mode", "clear_sweep_sources",
    "set_trigger_mode", "set_response_mode", "set_wait_time", "set_parallel",
    "qscv_setup", "measure_qscv_offset",
    "correction_data", "correction_data_list",
)  # fmt: skip
COMMAND_BUILDERS = (
    "cn", "cl", "dz", "fmt", "mm", "cmm", "aad", "ait", "ri", "rv", "wt", "wm", "dv", "wv", "cm", "lrn_q",
    "di", "wi", "wsv", "wsi", "wnx",
    "erssp_q", "corrst_q", "adj_q", "tsc", "tsr", "mcc", "ml", "mt", "msc", "mv", "mi", "sap", "sar", "sal",
    "imp", "fc", "acv", "dcv", "rc", "act", "lmn", "wdcv", "wtdcv", "wmdcv", "wfc", "wtfc", "wmfc", "wacv", "wtacv",
    "wmacv", "pdcv", "ptdcv", "pwdcv", "mdcv", "mtdcv", "adj", "corrl", "clcorr", "corr_q", "dcorr", "corrdt",
    "corrst", "ssp", "ssl", "corrl_q", "dcorr_q",
    "sim", "spm", "spt", "spv", "spper", "sprm", "ser", "spupd", "odsw", "stgp", "corrser_q", "alw", "als",
    "ermod", "erssp",
    "XE", "AB", "IDN_Q", "UNT_Q", "ERRX_Q", "STB_Q", "OPC_Q", "LOP_Q", "RST", "TST_Q", "CAL_Q", "ERMOD_Q", "SPST_Q",
    "SRP", "SPP",
    "pt", "pv", "pi", "pwv", "pwi", "mcpt", "mcpnt", "mcpnx", "mcpws", "mcpwnx",
    "lsv", "lsi", "lgv", "lgi", "lsm", "lstm", "lssv", "lssi", "lsvm", "bsv", "bsi", "bgv", "bgi", "bsm", "bst",
    "bssv", "bssi", "bsvm", "bdv", "bdt", "bdm",
    "fl", "ssr", "az", "av", "rm", "wncc", "tm", "hss", "wat", "pad",
    "qsv", "qst", "qsm", "qsl", "qso", "qsc", "qsr", "qsz",
    "corrdt_q",
)  # fmt: skip
WGFMU_DRIVER_METHODS = (
    "configure", "load", "connect", "force_dc", "measure_dc", "run", "read", "maintenance", "abort", "safe_state",
    "warnings",
)  # fmt: skip
WGFMU_SESSION_TARGETS = ("Transaction.wgfmu_phase", "WgfmuLink.read_live", "WgfmuLink.safe_state_step")
WGFMU_API_METHODS = ("set_timeout", "channel_status", "wait_until_completed", "errors", "set_warning_level",
                     "warning_level", "treat_warnings_as_errors")
WGFMU_TARGETS = (tuple(f"WgfmuDriver.{m}" for m in WGFMU_DRIVER_METHODS) + WGFMU_SESSION_TARGETS
                 + tuple(f"WgfmuApi.{m}" for m in WGFMU_API_METHODS))
"""WGFMU targets (blueprint v2 2.4-2.6; WP10.8): methods of the guarded ``WgfmuDriver`` (``driver/wgfmu.py``), the
transaction's WGFMU phase, pre-execute read and cleanup step 3 (``session/wgfmu_phase.py``), and the library protocol
methods (``transport/wgfmu/api.py``, bound 1:1 by ``WgfmuDll``) that no driver method calls: the WGFMU counterparts of
the ``B1500Driver`` methods and ``flex.`` builders."""
SESSION_TARGETS = ("Session.snapshot", "Session.read_only", "Session.transaction", "Session.safe_shutdown",
                   "Session.close")
"""FLEX bus lifecycle targets (blueprint v2 2.4 decision 7, 2.6; WP11.2): the read-only snapshot (``*IDN?``,
``UNT?``, ``ERRX?`` drain, ``*STB?``, ``LOP?``, switch states), a read-only driver for probes, the measurement
transaction (open -> lock -> drain -> pre-execute rules -> work -> verified cleanup -> unlock -> close), the
``safe_shutdown`` cleanup and the release of a bus an interrupted call left open (``session/session.py``)."""
DRIVER_TARGETS = (tuple(f"B1500Driver.{m}" for m in DRIVER_METHODS) + tuple(f"flex.{b}" for b in COMMAND_BUILDERS)
                  + WGFMU_TARGETS + SESSION_TARGETS)
TARGET_OWNERS = frozenset(target.split(".", 1)[0] for target in DRIVER_TARGETS)
"""``B1500Driver``, ``flex``, ``WgfmuDriver``, ``Transaction``, ``WgfmuLink``, ``WgfmuApi``, ``Session``: a flow target
with one of these owners must be one of ``DRIVER_TARGETS``."""
MCP_TOOLS = ("station_status", "list_recipes", "validate_plan", "run_plan", "run_confirmed_plan", "list_runs",
             "get_run", "analyze_run", "annotate_run", "safe_shutdown")
"""The ten MCP tools (``service.common.TOOL_NAMES``, test-checked): a flow target ``tool:<name>`` names one."""
FLOW_TARGET_PREFIXES = ("recipe", "kind", "analysis", "tool")


@dataclass(frozen=True)
class CommandTarget:
    """Where a FLEX mnemonic lives in the new driver: a `B1500Driver` method and/or a `driver/flex/` builder
    (`flex.<name>`, re-exported by `driver/flex/__init__.py`)."""

    method: str | None
    builder: str | None
    note: str | None = None

    @property
    def primary(self) -> str:
        """The method if one sends the command, else the builder."""
        return f"B1500Driver.{self.method}" if self.method else f"flex.{self.builder}"


# WGFMU library function -> the WGFMU targets that call it (WP10.8). Exactly the C functions the protocol binds
# (`transport.wgfmu.api.C_FUNCTIONS`, test); a legacy basis function not listed here is `unmapped_wgfmu`.
WGFMU_FUNCTION_TARGETS: dict[str, tuple[str, ...]] = {
    "WGFMU_openSession": ("Transaction.wgfmu_phase", "WgfmuLink.read_live"),
    "WGFMU_closeSession": ("WgfmuLink.safe_state_step",),
    "WGFMU_initialize": ("Transaction.wgfmu_phase", "WgfmuDriver.safe_state"),
    "WGFMU_clear": ("WgfmuDriver.load",),
    "WGFMU_setTimeout": ("WgfmuApi.set_timeout",),
    "WGFMU_getChannelIdSize": ("WgfmuLink.read_live",),
    "WGFMU_getChannelIds": ("WgfmuLink.read_live",),
    "WGFMU_setOperationMode": ("WgfmuDriver.configure",),
    "WGFMU_setForceVoltageRange": ("WgfmuDriver.configure",),
    "WGFMU_setMeasureMode": ("WgfmuDriver.configure",),
    "WGFMU_setMeasureCurrentRange": ("WgfmuDriver.configure",),
    "WGFMU_setMeasureVoltageRange": ("WgfmuDriver.configure",),
    "WGFMU_setMeasureEnabled": ("WgfmuDriver.configure",),
    "WGFMU_createPattern": ("WgfmuDriver.load",),
    "WGFMU_addVectors": ("WgfmuDriver.load",),
    "WGFMU_setMeasureEvent": ("WgfmuDriver.load",),
    "WGFMU_setRangeEvent": ("WgfmuDriver.load",),
    "WGFMU_addSequence": ("WgfmuDriver.load",),
    "WGFMU_update": ("WgfmuDriver.run",),
    "WGFMU_connect": ("WgfmuDriver.connect",),
    "WGFMU_disconnect": ("WgfmuDriver.safe_state",),
    "WGFMU_execute": ("WgfmuDriver.run",),
    "WGFMU_waitUntilCompleted": ("WgfmuApi.wait_until_completed",),
    "WGFMU_abort": ("WgfmuDriver.abort",),
    "WGFMU_getStatus": ("WgfmuDriver.run",),
    "WGFMU_getChannelStatus": ("WgfmuApi.channel_status",),
    "WGFMU_getMeasureValueSize": ("WgfmuDriver.read",),
    "WGFMU_getMeasureValues": ("WgfmuDriver.read",),
    "WGFMU_dcforceVoltage": ("WgfmuDriver.force_dc",),
    "WGFMU_dcmeasureValue": ("WgfmuDriver.measure_dc",),
    "WGFMU_doSelfTest": ("WgfmuDriver.maintenance",),
    "WGFMU_doSelfCalibration": ("WgfmuDriver.maintenance",),
    "WGFMU_getError": ("WgfmuApi.errors",),
    "WGFMU_getErrorSize": ("WgfmuApi.errors",),
    "WGFMU_setWarningLevel": ("WgfmuApi.set_warning_level",),
    "WGFMU_getWarningLevel": ("WgfmuApi.warning_level",),
    "WGFMU_treatWarningsAsErrors": ("WgfmuApi.treat_warnings_as_errors",),
    "WGFMU_getWarningSummary": ("WgfmuDriver.warnings",),
    "WGFMU_getWarningSummarySize": ("WgfmuDriver.warnings",),
}
"""``WgfmuApi.set_timeout``, ``channel_status``, ``wait_until_completed``, ``errors`` and the warning level and
threshold are bound but called by no driver method: the driver polls ``getStatus`` at most 1 s apart (abort checks)
instead of blocking in ``waitUntilCompleted`` under the library's timeout, the binding reads each error string after a
failed call (``WgfmuError.text``), and the kernel keeps the library's warning defaults (report severe and normal
warnings, turn none into an error) while ``WgfmuDriver.warnings`` reads the summary after every run (WP10.8)."""

# FLEX mnemonic -> new driver target. Every mnemonic not listed here is `unmapped`.
COMMAND_TARGETS: dict[str, CommandTarget] = {
    "*IDN?": CommandTarget("identify", "IDN_Q"),
    "UNT?": CommandTarget("modules", "UNT_Q"),
    "ERRX?": CommandTarget("errors", "ERRX_Q"),
    "*STB?": CommandTarget("status_byte", "STB_Q", "bit 3 = interlock open"),
    "LOP?": CommandTarget(
        "output_state",
        "LOP_Q",
        "ATV-1: cleanup verification; per PG Table 4-26 code 00 = output switch OFF, one code per slot (SMU/MFCMU); "
        "*LRN? 0 is the fallback only for SPGU/WGFMU subchannels",
    ),
    "AB": CommandTarget("abort", "AB", "sent alone"),
    "DZ": CommandTarget("zero", "dz"),
    "CL": CommandTarget("disconnect", "cl"),
    "*RST": CommandTarget("reset", "RST", "sent alone"),
    "*TST?": CommandTarget("self_test", "TST_Q"),
    "*CAL?": CommandTarget("self_calibrate", "CAL_Q"),
    "FMT": CommandTarget("set_format", "fmt", "FMT 1 and 5 only"),
    "AAD": CommandTarget("set_integration", "aad"),
    "AIT": CommandTarget("set_integration", "ait"),
    "RI": CommandTarget("set_range", "ri"),
    "RV": CommandTarget("set_range", "rv"),
    "CN": CommandTarget("enable", "cn"),
    "DV": CommandTarget("force_v", "dv", "OutputGuard-checked"),
    "DI": CommandTarget("force_i", "di", "OutputGuard-checked (current level vs |I|, Vcomp vs |V|); bias_i and "
                        "step_i roles (WP7.2), kind smu_spot bias_i roles (WP7.1)"),
    "MM": CommandTarget("staircase", "mm", "staircase sends MM 2 (staircase) and MM 16 (multi-channel sweep, "
                        "WP7.2), sampling_setup MM 10, spot_setup MM 1 (WP7.1), the MFCMU setups MM 17-26 (WP8.1), "
                        "pulsed_setup MM 3/4/5/27/28 (WP7.3), search_setup MM 14/15 and quasi_pulse_setup MM 9 "
                        "(WP7.5), qscv_setup MM 13 (WP8.5) (MM_MODE_TARGETS); every other mode is unmapped"),
    "CMM": CommandTarget("staircase", "cmm", "sent inside the staircase, sampling and spot setups"),
    "WV": CommandTarget("staircase", "wv", "OutputGuard-checked voltage primary sweep"),
    "WI": CommandTarget("staircase", "wi", "OutputGuard-checked current primary sweep, lin/log single/double "
                        "(WP7.2)"),
    "WSV": CommandTarget("staircase", "wsv", "synchronous voltage source after WV, MM 2; sync_v roles (WP7.2)"),
    "WSI": CommandTarget("staircase", "wsi", "synchronous current source after WI, MM 2; sync_i roles (WP7.2)"),
    "WNX": CommandTarget("staircase", "wnx", "multi-channel sweep sources N = 2-10 after WV/WI, MM 16; the "
                         "second and later sweep roles of a recipe (WP7.2); MM 28 staircase sources N = 1-10 in "
                         "pulsed_setup (WP7.3)"),
    "WT": CommandTarget("staircase", "wt"),
    "WM": CommandTarget("staircase", "wm"),
    "XE": CommandTarget("execute_and_read", "XE"),
    "*OPC?": CommandTarget("wait_complete", "OPC_Q"),
    "CM": CommandTarget("set_auto_calibration", "cm", "R-CAL-02 (WP5.6): asynchronous runs send CM 0 and the "
                        "cleanup restores the state read by *LRN? 31"),
    "*LRN?": CommandTarget("auto_calibration", "lrn_q", "type 31 (CM state) before every run's pre-execute rules "
                           "(R-CAL-01/02); type 0 stays the ATV-1 fallback for SPGU/WGFMU outputs; types 62/63 = "
                           "ASU paths and 1 pA auto ranging (asu_paths, asu_1pa_auto; WP7.1); types 30, 53, 54, 56, "
                           "57, 60 (the settings that outlive a transaction) in every run's pre-execute snapshot, kept "
                           "in the manifest (learn)"),
    "ERMOD?": CommandTarget("selector_control_mode", "ERMOD_Q", "read-only probe (WP6.1); snapshots and the cleanup "
                            "verification read it before ERSSP? (WP9.2)"),
    "ERSSP?": CommandTarget("selector_state", "erssp_q", "read-only probe per declared selector port, only with "
                            "the 16440A control mode on (WP6.1); route read-back, pre-execute R-ROUTE-01 and cleanup "
                            "step 8 per declared port (WP9.2)"),
    "ERMOD": CommandTarget("set_selector_control", "ermod", "ERMOD 1 before every selector route and in cleanup "
                           "step 5 (ATV-18: power-on/*RST leave it off; WP9.2)"),
    "ERSSP": CommandTarget("route_selector", "erssp", "OutputGuard.check_route (16440A route open|smu|pgu|pgu_open; "
                           "PGU open on CH 1 only); apply_routes per phase, rest_switch in cleanup step 5 (WP9.2)"),
    "SPST?": CommandTarget("pulse_output_active", "SPST_Q", "read-only probe (WP6.1); cleanup step 2 (SPP when 1) "
                           "and verification, SpguOps.wait_pulses_stopped polling (WP9.1)"),
    "SIM": CommandTarget("configure_spgu", "sim", "HV-SPGU PG (0) or ALWG (1) mode, first write of every SPGU setup"),
    "SPRM": CommandTarget("configure_spgu", "sprm", "count (1) or duration (2) only; free run (0) is never built"),
    "SPPER": CommandTarget("configure_spgu", "spper", "PG mode"),
    "SER": CommandTarget("configure_spgu", "ser", "per channel in every setup; set_pulse_load changes it through "
                         "OutputGuard.check_pulse (the open-load level rises as SER falls)"),
    "SPM": CommandTarget("configure_spgu", "spm", "two-level (1/2) or three-level (3) pulses; DC (0) is not used"),
    "SPT": CommandTarget("configure_spgu", "spt", "per pulse source"),
    "SPV": CommandTarget("configure_spgu", "spv", "per pulse source; OutputGuard.check_pulse on the open-load level"),
    "ODSW": CommandTarget("configure_spgu", "odsw", "written in every setup (disabled unless the program enables it)"),
    "STGP": CommandTarget("configure_spgu", "stgp", "written in every setup"),
    "ALW": CommandTarget("configure_spgu", "alw", "ALWG pattern data block per channel (Table 2-4)"),
    "ALS": CommandTarget("configure_spgu", "als", "ALWG sequence data block (Table 2-5)"),
    "SPUPD": CommandTarget("apply_pulse_setup", "spupd", "only channels configured by this driver"),
    "SRP": CommandTarget("start_pulses", "SRP", "re-checks every applied channel against the guard"),
    "SPP": CommandTarget("stop_pulses", "SPP", "never gated; cleanup step 2"),
    "CORRSER?": CommandTarget("measure_pulse_load", "corrser_q", "mode 0 only (the guard checks every SER change)"),
    "CORRST?": CommandTarget("correction_enabled", "corrst_q", "read-only probe per installed MFCMU (WP6.1); "
                             "R-CORR-01 pre-execute: M8"),
    "ADJ?": CommandTarget("phase_compensation_result", "adj_q", "mode 0 last result (WP6.1); mode 1 measures the "
                          "compensation: measure_phase_compensation (WP8.1)"),
    "TSC": CommandTarget("set_time_stamp", "tsc", "kind smu_sampling (WP7.4): time stamps before every datum"),
    "TSR": CommandTarget("reset_timer", "tsr", "once before the first sampling trigger (immediate form only)"),
    "MCC": CommandTarget("sampling_setup", "mcc", "clears sampling sources left by an earlier program"),
    "ML": CommandTarget("sampling_setup", "ml"),
    "MT": CommandTarget("sampling_setup", "mt", "also sampling_update between the blocks of a long run"),
    "MSC": CommandTarget("sampling_setup", "msc",
                         "always MSC 2,2: automatic abort (breakdown), bias after a normal end"),
    "MV": CommandTarget("sampling_setup", "mv", "OutputGuard-checked (base and bias)"),
    "MI": CommandTarget("sampling_setup", "mi", "OutputGuard-checked (base and bias)"),
    "SAP": CommandTarget("set_asu_path", "sap", "OutputGuard.check_route (ASU route smu|cmu); CN and CL return the "
                         "path to the SMU side; read back by *LRN? 62 (WP7.1)"),
    "SAR": CommandTarget("set_asu_1pa_auto", "sar", "ranging only; read back by *LRN? 63 (WP7.1)"),
    "SAL": CommandTarget("set_asu_indicator", "sal", "ASU indicator; no output change (WP7.1)"),
    "IMP": CommandTarget("set_impedance_model", "imp", "Table 4-16; run-table modes 10, 11, 100, 101, 200, 201"),
    "FC": CommandTarget("apply_cmu_signal", "fc", "OutputGuard.check_ac; also set_cmu_frequency"),
    "ACV": CommandTarget("apply_cmu_signal", "acv", "OutputGuard.check_ac; also set_cmu_ac, zero_cmu (cleanup)"),
    "DCV": CommandTarget("apply_cmu_signal", "dcv", "OutputGuard.check_ac; MFCMU +-25 V only; also set_cmu_dc, "
                         "zero_cmu (cleanup step 4)"),
    "RC": CommandTarget("set_cmu_range", "rc"),
    "ACT": CommandTarget("set_cmu_integration", "act"),
    "LMN": CommandTarget("set_cmu_monitor", "lmn"),
    "WDCV": CommandTarget("cv_sweep", "wdcv", "OutputGuard.check_ac at both ends; MFCMU form only"),
    "WTDCV": CommandTarget("cv_sweep", "wtdcv"),
    "WMDCV": CommandTarget("cv_sweep", "wmdcv", "also pulsed_cv_sweep"),
    "WFC": CommandTarget("cf_sweep", "wfc", "OutputGuard.check_ac at both ends"),
    "WTFC": CommandTarget("cf_sweep", "wtfc"),
    "WMFC": CommandTarget("cf_sweep", "wmfc"),
    "WACV": CommandTarget("ac_level_sweep", "wacv", "OutputGuard.check_ac at both ends"),
    "WTACV": CommandTarget("ac_level_sweep", "wtacv"),
    "WMACV": CommandTarget("ac_level_sweep", "wmacv"),
    "PDCV": CommandTarget("pulsed_spot_c", "pdcv", "OutputGuard.check_ac at base and pulse"),
    "PTDCV": CommandTarget("pulsed_spot_c", "ptdcv", "also pulsed_cv_sweep"),
    "PWDCV": CommandTarget("pulsed_cv_sweep", "pwdcv", "OutputGuard.check_ac at base, start and stop"),
    "MDCV": CommandTarget("ct_sampling", "mdcv", "OutputGuard.check_ac at base, bias and post"),
    "MTDCV": CommandTarget("ct_sampling", "mtdcv"),
    "ADJ": CommandTarget("set_phase_compensation_mode", "adj", "initializes the MFCMU"),
    "CORRL": CommandTarget("set_correction_frequencies", "corrl"),
    "CLCORR": CommandTarget("set_correction_frequencies", "clcorr"),
    "CORR?": CommandTarget("measure_correction", "corr_q", "OutputGuard.check_ac at every listed frequency"),
    "DCORR": CommandTarget("set_correction_standard", "dcorr"),
    "CORRL?": CommandTarget("correction_frequencies", "corrl_q", "read back by the correction recipes before any "
                            "rewrite, which would clear the other corrections (WP8.2)"),
    "DCORR?": CommandTarget("correction_standard", "dcorr_q", "standards read back by the correction recipes (WP8.2)"),
    "CORRDT": CommandTarget("set_correction_data", "corrdt"),
    "CORRDT?": CommandTarget("correction_data", "corrdt_q", "the correction recipes read the data just measured "
                             "back (correction_data_list: CORRL? count, CORRDT? per frequency; WP8.6)"),
    "CORRST": CommandTarget("set_correction", "corrst"),
    "SSP": CommandTarget("scuu_route", "ssp", "OutputGuard.check_route per output; resets the SMUs (ATV-27); path "
                         "read back with *LRN? 81 (no SSP? exists)"),
    "SSL": CommandTarget("set_scuu_indicator", "ssl"),
    # SMU pulsed measurements (WP7.3, kind smu_pulsed)
    "PT": CommandTarget("pulsed_setup", "pt", "MM 3/4/5 hold, width, period (always sent); OutputGuard.check_pulse"),
    "PV": CommandTarget("pulsed_setup", "pv", "OutputGuard.check at base and pulse + check_pulse; also pulsed_update "
                        "(host list of pulse levels)"),
    "PI": CommandTarget("pulsed_setup", "pi", "current pulse (driver only; no pulse_i role function); check at its "
                        "Vcomp"),
    "PWV": CommandTarget("pulsed_setup", "pwv", "MM 4 pulsed sweep, linear only (error 226); guard at base/start/stop"),
    "PWI": CommandTarget("pulsed_setup", "pwi", "MM 4 current pulsed sweep (driver only)"),
    "MCPT": CommandTarget("pulsed_setup", "mcpt", "MM 27/28 hold, period, Mdelay 0 (automatic), average"),
    "MCPNT": CommandTarget("pulsed_setup", "mcpnt", "per pulse channel; delay 0 and one width on HR/MP/HPSMU"),
    "MCPNX": CommandTarget("pulsed_setup", "mcpnx", "MM 27/28 pulsed bias source N; also pulsed_update"),
    "MCPWS": CommandTarget("pulsed_setup", "mcpws", "MM 28 sweep mode and steps"),
    "MCPWNX": CommandTarget("pulsed_setup", "mcpwnx", "MM 28 pulsed sweep source N"),
    # SMU search and quasi-pulsed spot (WP7.5, kind smu_search)
    "LSV": CommandTarget("search_setup", "lsv", "MM 14 voltage search source; OutputGuard.check at start and stop"),
    "LSI": CommandTarget("search_setup", "lsi", "MM 14 current search source; check at start and stop"),
    "LGV": CommandTarget("search_setup", "lgv", "MM 14 voltage monitor (on a current-forcing role, error 279)"),
    "LGI": CommandTarget("search_setup", "lgi", "MM 14 current monitor; target polarity follows the drive"),
    "LSM": CommandTarget("search_setup", "lsm", "automatic abort and post value, always both sent"),
    "LSTM": CommandTarget("search_setup", "lstm"),
    "LSSV": CommandTarget("search_setup", "lssv", "synchronous source, checked at polarity x start/stop + offset"),
    "LSSI": CommandTarget("search_setup", "lssi", "synchronous current source (sync_i role)"),
    "LSVM": CommandTarget("search_setup", "lsvm", "always 1: Data_search and Data_sense"),
    "BSV": CommandTarget("search_setup", "bsv", "MM 15 voltage search source; OutputGuard.check at start and stop"),
    "BSI": CommandTarget("search_setup", "bsi", "MM 15 current search source; check at start and stop"),
    "BGV": CommandTarget("search_setup", "bgv", "MM 15 voltage monitor, limit or repeat mode"),
    "BGI": CommandTarget("search_setup", "bgi", "MM 15 current monitor, limit (limit_rel) or repeat mode"),
    "BSM": CommandTarget("search_setup", "bsm", "normal/cautious control, abort and post value, always all sent"),
    "BST": CommandTarget("search_setup", "bst"),
    "BSSV": CommandTarget("search_setup", "bssv", "synchronous source, checked at polarity x start/stop + offset"),
    "BSSI": CommandTarget("search_setup", "bssi", "synchronous current source (sync_i role)"),
    "BSVM": CommandTarget("search_setup", "bsvm", "always 1: Data_search and Data_sense"),
    "BDV": CommandTarget("quasi_pulse_setup", "bdv", "MM 9 quasi-pulse source, |stop - start| >= 10 V; check at start "
                         "and stop"),
    "BDT": CommandTarget("quasi_pulse_setup", "bdt"),
    "BDM": CommandTarget("quasi_pulse_setup", "bdm", "detection interval and V/I measurement, both always sent"),
    # SMU conditioning (WP7.7, blueprint v2 1.2): driver capabilities; no v2 kind sends them (initial settings kept)
    "FL": CommandTarget("set_filter", "fl", "named channels only, each in the guard's allowlist"),
    "SSR": CommandTarget("set_series_resistor", "ssr", "channel in the guard's allowlist; not behind an ASU"),
    "AZ": CommandTarget("set_adc_zero", "az", "high-resolution ADC offset cancel; off at *RST"),
    "AV": CommandTarget("set_averaging", "av", "high-speed ADC averaging; the kinds use AIT presets instead"),
    "RM": CommandTarget("set_range_mode", "rm", "auto-range operation of a current measurement"),
    "WNCC": CommandTarget("clear_sweep_sources", "wncc", "clears the WNX sources of a multi-channel sweep"),
    # settings that outlive a transaction: every run sets them to their initial values first (MainframeSettings)
    "TM": CommandTarget("set_trigger_mode", "tm", "TM 1 first in every run with an SMU or MFCMU: TM 4 left by another "
                        "program would start a measurement at every MM"),
    "HSS": CommandTarget("set_response_mode", "hss", "HSS 0 first in every run with an HP/MP/HRSMU (*RST keeps the "
                         "fast mode)"),
    "WAT": CommandTarget("set_wait_time", "wat", "WAT 1/2 (SMU) and 3 (MFCMU) at N 1, offset 0 first in every run"),
    "PAD": CommandTarget("set_parallel", "pad", "PAD 0 first in every run with an SMU"),
    # SMU quasi-static C-V (WP8.5, kind smu_qscv)
    "QSV": CommandTarget("qscv_setup", "qsv", "MM 13 sweep source; OutputGuard.check at start and stop, Icomp always "
                         "sent"),
    "QST": CommandTarget("qscv_setup", "qst", "cinteg, linteg (whole line periods), hold, delay1, delay2 always sent"),
    "QSM": CommandTarget("qscv_setup", "qsm", "automatic abort (error 242) and post value, both always sent"),
    "QSL": CommandTarget("qscv_setup", "qsl", "leakage data output and compensation (recipe setting leakage)"),
    "QSO": CommandTarget("qscv_setup", "qso", "always QSO 0 in normal mode: the smart operation's current is not "
                         "bounded by the guard"),
    "QSC": CommandTarget("qscv_setup", "qsc", "normal or 4155C/4156C compatible operation"),
    "QSR": CommandTarget("qscv_setup", "qsr", "fixed range -9..-14; the kind checks the module has it"),
    "QSZ": CommandTarget("measure_qscv_offset", "qsz", "QSZ 0/1 in qscv_setup (offset cancel off/on), QSZ 2 = the "
                         "offset measurement (physical_setup: probes lifted)"),
}
MM_MODE_TARGETS: dict[int, str] = {1: "B1500Driver.spot_setup", 2: "B1500Driver.staircase",
                                   10: "B1500Driver.sampling_setup", 16: "B1500Driver.staircase",
                                   17: "B1500Driver.spot_c", 18: "B1500Driver.cv_sweep",
                                   19: "B1500Driver.pulsed_spot_c", 20: "B1500Driver.pulsed_cv_sweep",
                                   22: "B1500Driver.cf_sweep", 23: "B1500Driver.ac_level_sweep",
                                   26: "B1500Driver.ct_sampling", 3: "B1500Driver.pulsed_setup",
                                   4: "B1500Driver.pulsed_setup", 5: "B1500Driver.pulsed_setup",
                                   27: "B1500Driver.pulsed_setup", 28: "B1500Driver.pulsed_setup",
                                   9: "B1500Driver.quasi_pulse_setup", 14: "B1500Driver.search_setup",
                                   15: "B1500Driver.search_setup", 13: "B1500Driver.qscv_setup"}
"""``MM <mode>`` entries of the legacy atoms: the driver method that sends each mapped mode (others unmapped)."""
# Mapped commands are all m1; these unmapped ones are m2; everything else is `later`.
M2_COMMANDS = frozenset({"AV", "BC", "NUB?", "TSC"})

# FLEX commands named in the legacy basis but absent from the command summary YAML (never edit
# references/manuals/**; the citation is recorded here instead).
EXTRA_COMMANDS: dict[str, dict[str, Any]] = {
    "HSS": {"pdf_pages": [438], "printed_pages": ["4-120"], "name": "SMU response mode (HSS mode)"},
}

# Manual pages of mapped commands that the command summary lists only in its grouped index, read from the
# Programming Guide (Ed. 15) by WP1.3: mnemonic -> (PDF pages, printed pages). Chapter 4: PDF = printed 4-N + 318.
GROUPED_PAGES: dict[str, tuple[list[int], list[str]]] = {
    "AAD": ([351], ["4-33"]),
    "CORRST?": ([388], ["4-70"]),
    "ERMOD?": ([420, 421], ["4-102 to 4-103"]),
    "ERSSP?": ([434], ["4-116"]),
    "ERMOD": ([419, 420], ["4-101 to 4-102"]),
    "ERSSP": ([433], ["4-115"]),
    "SPST?": ([513, 514], ["4-195 to 4-196"]),
    "SIM": ([508], ["4-190"]),
    "SPRM": ([512, 513], ["4-194 to 4-195"]),
    "SPPER": ([512], ["4-194"]),
    "SER": ([507], ["4-189"]),
    "SPM": ([510, 511], ["4-192 to 4-193"]),
    "SPT": ([514, 515], ["4-196 to 4-197"]),
    "SPV": ([516, 517], ["4-198 to 4-199"]),
    "ODSW": ([478, 479], ["4-160 to 4-161"]),
    "STGP": ([523, 524], ["4-205 to 4-206"]),
    "ALW": ([361, 362], ["4-43 to 4-44"]),
    "ALS": ([360, 361], ["4-42 to 4-43"]),
    "SPUPD": ([515, 516], ["4-197 to 4-198"]),
    "SRP": ([518], ["4-200"]),
    "SPP": ([511], ["4-193"]),
    "CORRSER?": ([385, 386], ["4-67 to 4-68"]),
    "CM": ([379], ["4-61"]),
    "AIT": ([356, 357, 358, 359], ["4-38 to 4-41"]),
    "CMM": ([380], ["4-62"]),
    "LOP?": ([446, 447], ["4-128 to 4-129"]),
    "RI": ([501], ["4-183"]),
    "SAL": ([505], ["4-187"]),
    "SAP": ([505, 506], ["4-187 to 4-188"]),
    "SAR": ([506], ["4-188"]),
    "RV": ([503, 504], ["4-185 to 4-186"]),
    "WM": ([552, 553], ["4-234 to 4-235"]),
    "WT": ([564, 565], ["4-246 to 4-247"]),
    "WV": ([568, 569], ["4-250 to 4-251"]),
    "MCC": ([461], ["4-143"]),
    "MI": ([468, 469], ["4-150 to 4-151"]),
    "ML": ([469, 470], ["4-151 to 4-152"]),
    "MSC": ([472, 473], ["4-154 to 4-155"]),
    "MT": ([474, 475, 476], ["4-156 to 4-158"]),
    "MV": ([477, 478], ["4-159 to 4-160"]),
    "WI": ([551, 552], ["4-233 to 4-234"]),
    "WSV": ([561, 562, 563], ["4-243 to 4-245"]),
    "WSI": ([560, 561], ["4-242 to 4-243"]),
    "WNX": ([556, 557, 558, 559], ["4-238 to 4-241"]),
    # MFCMU and SCUU (WP8.1)
    "IMP": ([441], ["4-123"]),
    "FC": ([435], ["4-117"]),
    "ACV": ([354, 355], ["4-36 to 4-37"]),
    "DCV": ([390, 391], ["4-72 to 4-73"]),
    "RC": ([500], ["4-182"]),
    "ACT": ([354], ["4-36"]),
    "LMN": ([445, 446], ["4-127 to 4-128"]),
    "WDCV": ([549, 550], ["4-231 to 4-232"]),
    "WTDCV": ([566, 567], ["4-248 to 4-249"]),
    "WMDCV": ([554, 555], ["4-236 to 4-237"]),
    "WFC": ([550, 551], ["4-232 to 4-233"]),
    "WTFC": ([567, 568], ["4-249 to 4-250"]),
    "WMFC": ([555, 556], ["4-237 to 4-238"]),
    "WACV": ([547], ["4-229"]),
    "WTACV": ([565, 566], ["4-247 to 4-248"]),
    "WMACV": ([553, 554], ["4-235 to 4-236"]),
    "PDCV": ([484, 485], ["4-166 to 4-167"]),
    "PTDCV": ([487, 488], ["4-169 to 4-170"]),
    "PWDCV": ([489, 490], ["4-171 to 4-172"]),
    "MDCV": ([467, 468], ["4-149 to 4-150"]),
    "MTDCV": ([476, 477], ["4-158 to 4-159"]),
    "CORRL": ([384, 385], ["4-66 to 4-67"]),
    "CLCORR": ([379], ["4-61"]),
    "DCORR": ([389], ["4-71"]),
    "CORRL?": ([385], ["4-67"]),
    "DCORR?": ([389, 390], ["4-71 to 4-72"]),
    "CORRDT?": ([384], ["4-66"]),
    "CORRDT": ([383, 384], ["4-65 to 4-66"]),
    "SSP": ([519, 520, 521], ["4-201 to 4-203"]),
    "SSL": ([519], ["4-201"]),
    # SMU pulsed (WP7.3)
    "PT": ([486, 487], ["4-168 to 4-169"]),
    "PV": ([488, 489], ["4-170 to 4-171"]),
    "PI": ([485, 486], ["4-167 to 4-168"]),
    "PWV": ([492, 493], ["4-174 to 4-175"]),
    "PWI": ([490, 491], ["4-172 to 4-173"]),
    "MCPT": ([464, 465], ["4-146 to 4-147"]),
    "MCPNT": ([461, 462], ["4-143 to 4-144"]),
    "MCPNX": ([462, 463], ["4-144 to 4-145"]),
    "MCPWS": ([465], ["4-147"]),
    "MCPWNX": ([465, 466, 467], ["4-147 to 4-149"]),
    # SMU search and quasi-pulsed spot (WP7.5)
    "LSV": ([459, 460], ["4-141 to 4-142"]),
    "LSI": ([453, 454], ["4-135 to 4-136"]),
    "LGV": ([444], ["4-126"]),
    "LGI": ([443], ["4-125"]),
    "LSM": ([454, 455], ["4-136 to 4-137"]),
    "LSTM": ([459], ["4-141"]),
    "LSSV": ([456, 457], ["4-138 to 4-139"]),
    "LSSI": ([455, 456], ["4-137 to 4-138"]),
    "LSVM": ([460], ["4-142"]),
    "BSV": ([374, 375], ["4-56 to 4-57"]),
    "BSI": ([369], ["4-51"]),
    "BGV": ([367, 368, 369], ["4-49 to 4-51"]),
    "BGI": ([366, 367], ["4-48 to 4-49"]),
    "BSM": ([370, 371, 372], ["4-52 to 4-54"]),
    "BST": ([374], ["4-56"]),
    "BSSV": ([373, 374], ["4-55 to 4-56"]),
    "BSSI": ([372, 373], ["4-54 to 4-55"]),
    "BSVM": ([375], ["4-57"]),
    "BDV": ([365, 366], ["4-47 to 4-48"]),
    "BDT": ([365], ["4-47"]),
    "BDM": ([364], ["4-46"]),
    # SMU conditioning (WP7.7)
    "FL": ([436], ["4-118"]),
    "SSR": ([521], ["4-203"]),
    "AZ": ([363], ["4-45"]),
    "AV": ([362, 363], ["4-44 to 4-45"]),
    "RM": ([501, 502], ["4-183 to 4-184"]),
    "WNCC": ([556], ["4-238"]),
    "TM": ([536], ["4-218"]),
    "WAT": ([547, 548], ["4-229 to 4-230"]),
    "PAD": ([482], ["4-164"]),
    # SMU quasi-static C-V (WP8.5)
    "QSC": ([493], ["4-175"]),
    "QSL": ([493, 494], ["4-175 to 4-176"]),
    "QSM": ([494, 495], ["4-176 to 4-177"]),
    "QSO": ([495], ["4-177"]),
    "QSR": ([496], ["4-178"]),
    "QST": ([496, 497], ["4-178 to 4-179"]),
    "QSV": ([497, 498, 499], ["4-179 to 4-181"]),
    "QSZ": ([499, 500], ["4-181 to 4-182"]),
}
CHAPTER_4_PDF_OFFSET = 318


def _printed_to_pdf(printed: list[str]) -> list[int]:
    """Expand printed chapter-4 pages (`4-38` or `4-38 to 4-41`) to PDF page numbers."""
    pages: list[int] = []
    for item in printed:
        ends = [int(part.strip().split("-", 1)[1]) for part in item.split(" to ")]
        pages.extend(range(ends[0] + CHAPTER_4_PDF_OFFSET, ends[-1] + CHAPTER_4_PDF_OFFSET + 1))
    return pages


# Non-FLEX basis tokens of the legacy atoms (host-side operations and placeholders).
HOST_TOKENS: dict[str, str | None] = {
    "output data buffer read": "B1500Driver.execute_and_read",
    "session.close": "Session.close",
    "SMU IV wrapper": None,
    "HCSMU IV wrapper": None,
    "UHC expander IV wrapper": None,
    "HVMC expander IV wrapper": None,
    "UHV expander IV wrapper": None,
}
HOST_PRIORITY = {"output data buffer read": "m1", "session.close": "m1"}

# Legacy basis lists plain `MM` for these atoms; the mode is implied by the atom
# (Programming Guide Table 4-28, PDF 471-472 / printed 4-153 to 4-154).
MM_MODE_HINTS = {
    "C_atom_smu_execute_pulsed_spot": 3,
    "C_atom_smu_execute_pulsed_sweep": 4,
    "C_atom_smu_execute_sampling": 10,
}

# Legacy prefix wildcards -> the grouped_command_index category they abbreviate.
WILDCARD_GROUPS = {
    "BD*": "Quasi-pulsed Spot",
    "LS*": "Linear Search",
    "BS*": "Binary Search",
    "DSMPL*": "Signal Monitor",
}

# Any of these words in an atom id puts the atom's function out of the M1/M2 scope.
LATER_SCOPES = frozenset({
    "wgfmu", "easyexpert", "spgu", "cmu", "qscv", "hvsmu", "hcsmu", "uhcu", "hvmcu", "uhvu", "scuu",
    "selector", "dio",
})  # fmt: skip

# Hand decisions where the automatic rule (priority = latest of the atom's commands) would mislead.
ATOM_OVERRIDES: dict[str, dict[str, str]] = {
    "A_atom_flex_disconnect": {
        "priority": "m1",
        "note": "successor: per-transaction VISA (blueprint v2 decision 7): every transaction and snapshot opens, "
        "locks, unlocks and closes the resource itself (Session.transaction, Session.read_only); Session.close "
        "releases a bus an interrupted call left open; B1500Driver.disconnect is CL",
    },
    "A_atom_flex_get_status": {
        "priority": "m1",
        "note": "successor: Session.snapshot (IDN, UNT, ERRX, STB, outputs); *LRN? 31 read by the executor "
        "(auto-calibration, R-CAL-01/02)",
    },
    "A_atom_flex_query_settings": {"note": "*LRN? is the ATV-1 fallback for output verification (M4 L1)"},
    "A_atom_flex_query_compliance_status": {
        "priority": "m1",
        "note": "per-point compliance comes from FMT status codes C/T; LIM? not planned",
    },
    "A_atom_flex_read_error_queue": {"priority": "m1", "note": "ERRX? only"},
    "B_atom_safety_b1500_preflight": {
        "priority": "m1",
        "note": "successor: rules pre_execute phase + Session.snapshot; interlock from STB bit 3 (ATV-10)",
    },
    "B_atom_output_b1500_zero_all": {
        "note": "successor: Transaction cleanup AB -> DZ -> CL -> verify and the safe_shutdown tool"
    },
    "C_atom_smu_set_measurement_mode": {"note": "staircase sends MM 2 and MM 16 (WP7.2), sampling_setup MM 10 "
                                        "(WP7.4), spot_setup MM 1 (WP7.1), pulsed_setup MM 3/4/5/27/28 (WP7.3), "
                                        "search_setup MM 14/15, quasi_pulse_setup MM 9 (WP7.5), qscv_setup MM 13 "
                                        "(WP8.5); other modes later"},
    "C_atom_smu_configure_integration": {"priority": "m1", "note": "AV (averaging): set_averaging (WP7.7)"},
    "C_atom_smu_set_measurement_ranging": {"priority": "m1", "note": "RM (auto-ranging operation): set_range_mode "
                                           "(WP7.7)"},
    "C_atom_smu_configure_staircase_sweep": {
        "priority": "m1",
        "note": "WV or WI primary, lin/log single/double; WSV/WSI synchronous and WNX multi-channel sources "
        "(WP7.2)",
    },
}

# A/B/C atoms whose legacy basis names a command v2 does not send for that function: the v2 driver target that serves
# the atom's purpose (`target`), with the basis command kept as `unmapped_flex` and the reason as the note. Applied
# only when the basis maps to nothing (WP9.6).
ATOM_SUCCESSORS: dict[str, tuple[tuple[str, ...], str]] = {
    "B_atom_output_spgu_enable_channels": (
        ("B1500Driver.enable",),
        ("successor: CN (enable; the SPGU kinds enable their channels with CN); CNX differs from CN only for a "
         "module in the high-voltage state (PG p381 (4-63) Table 4-23), which the 42 V ceiling never produces")),
    "A_atom_flex_query_selector_status": (
        ("B1500Driver.selector_state",),
        ("successor: ERSSP? per declared selector port after ERMOD 1 (PG p434 (4-116)); the legacy basis ERS? "
         "reads the raw digital I/O port bits (PG p159 (2-71)), out of scope by blueprint v2 1.2")),
    # family wgfmu (WP10.8)
    "A_atom_wgfmu_read_error_summary": (
        ("WgfmuApi.errors",),
        ("successor: the binding reads each error string (WGFMU_getError) right after a failed call into "
         "WgfmuError.text and the audit; the summary (WGFMU_getErrorSummary, the lab's error handler) repeats the "
         "same strings")),
    "A_atom_wgfmu_get_measure_times": (
        ("WgfmuDriver.read",),
        ("successor: WGFMU_getMeasureValues returns every value with its time stamp (the centre of its averaging "
         "window), read in 100,000-value chunks; no separate time read")),
    "B_atom_lifecycle_wgfmu_abort_channel": (
        ("WgfmuDriver.abort", "WgfmuDriver.safe_state"),
        ("successor: one waveform program per transaction, so the kernel stops every sequencer at once "
         "(WGFMU_abort) and the cleanup's safe state aborts, initializes and disconnects every channel")),
    "C_atom_wgfmu_dc_measure_averaged": (
        ("WgfmuDriver.measure_dc",),
        ("successor: wgfmu.dc_spot takes `samples` readings per level with WGFMU_dcmeasureValue (one row each); the "
         "analysis averages them")),
    # family system (WP11.2)
    "A_atom_flex_lookup_error": (
        ("B1500Driver.errors",),
        ("successor: ERRX? returns every error code with its message (PG p431 (4-113)), so no message lookup by code "
         "(EMG?, PG p398 (4-80), codes 0-999 only) is needed")),
    "A_atom_flex_read_timestamp": (
        ("B1500Driver.set_time_stamp", "B1500Driver.reset_timer"),
        ("successor: with TSC 1 every datum carries the time since TSR (PG p538-539 (4-220 to 4-221)); the kinds "
         "never read the timer alone (TSQ, PG p539 (4-221))")),
    "B_atom_output_b1500_confirm_zero": (
        ("B1500Driver.output_state",),
        ("successor: the cleanup verifies every output switch off with LOP? per slot (PG p446-447 (4-128 to 4-129), "
         "ATV-1) and SPST? for the SPGU; WZ? (PG p570 (4-252)) only tells whether every output is within 2 V of 0 V")),
    "B_atom_safety_b1500_check_interlock": (
        ("B1500Driver.status_byte",),
        ("successor: the interlock state is bit 3 of *STB? (PG p523 (4-205); Table 4-29, PG p518 (4-200); ATV-10); "
         "INTLKVTH? (PG p443 (4-125)) reads the allowed voltage for the interlock-open condition, a non-volatile "
         "setting the agent never changes")),
}

# D atoms are hardware-free analysis stubs: never mapped to the driver; successor in the new layers
# (blueprint sections 2.6-2.8, 5.1) and the milestone that delivers it.
D_SUCCESSORS: dict[str, tuple[str | None, str]] = {
    "D_atom_ingest_request_build_expectation": ("catalog planner: PlanRecord.estimate", "m1"),
    "D_atom_ingest_smu_build_dataset": ("kind.to_table + analysis.load_run", "m1"),
    "D_atom_ingest_easyexpert_build_dataset": (None, "later"),
    "D_atom_ingest_cmu_build_dataset": ("cmu_measure/smu_qscv to_table + analysis.load_run (WP8.3-8.5)", "later"),
    "D_atom_ingest_wgfmu_build_series": (("kind wgfmu_waveform: waveform_table (point_layout, program_levels) + "
                                          "analysis.load_run of data.npz; raw/wgfmu-<ch>-<n>.npz (WP10.4)"), "later"),
    "D_atom_qualify_dataset_classify_status": ("analysis.assess_quality (per-column status)", "m1"),
    "D_atom_qualify_dataset_check_completeness": ("analysis.assess_quality", "m1"),
    "D_atom_qualify_iv_check_compliance": ("analysis.assess_quality (C/T status codes)", "m1"),
    "D_atom_qualify_iv_check_resolution": ("analysis.assess_quality (noise)", "m2"),
    "D_atom_qualify_run_check_context": ("run manifest: rules reports, IDN/UNT?, cleanup report", "m1"),
    "D_atom_qualify_dataset_grade_trust": ("RunData.trusted + QualityReport verdict", "m1"),
    "D_atom_qualify_iv_check_source_tracking": (
        "analysis.assess_quality (C/T: a source that left its set value; status letters per point)", "m1"),
    "D_atom_qualify_dataset_check_continuity": ("smu_sampling kind_result index_gaps, time_source (WP7.4)", "later"),
    "D_atom_qualify_cv_check_correction": ("rule R-CORR-01 + live CORRST?/ADJ? check (catalog/corrections.py; WP8.2)",
                                           "later"),
    "D_atom_qualify_timeseries_check_events": ("analysis.time_to_breakdown (WP7.4)", "later"),
    "D_atom_shape_dataset_split_segments": ("segment fwd/rev option of the Vth extractors", "m2"),
    "D_atom_shape_dataset_stack_family": ("smu_stepped table (Id-Vd family)", "m2"),
    "D_atom_shape_dataset_normalize_geometry": (
        "w_over_l/area_um2/w_um options (vth_constant_current, charge_pumping, compact_model_fit)", "later"),
    "D_atom_derive_curve_compute_derivative": ("analysis.gm", "m1"),
    "D_atom_derive_curve_interpolate": ("analysis.common.interpolate (ion_ioff, leakage_at, forward_voltage)",
                                        "m2"),
    "D_atom_derive_curve_fit_linear": ("inside analysis.vth_linear_extrapolation", "m1"),
    "D_atom_derive_dataset_summarize_columns": (
        ("analysis.quality_report (points, per-column status counts, noise, SNR) and analysis.sampling_summary "
         "(mean, std, drift of a sampled column; WP7.4)"), "later"),
    "D_atom_derive_timeseries_summarize_windows": ("analysis.sampling_summary (WP7.4)", "later"),
    "D_atom_extract_leakage_current": ("analysis.leakage_at", "m2"),
    "D_atom_extract_transfer_vth": ("analysis.vth_linear_extrapolation (M2: vth_constant_current, vth_max_gm)", "m1"),
    "D_atom_extract_transfer_gm_max": ("analysis.gm_max", "m2"),
    "D_atom_extract_transfer_ss": ("analysis.subthreshold_swing", "m2"),
    "D_atom_extract_transfer_on_off": ("analysis.ion_ioff", "m2"),
    "D_atom_extract_transfer_voltage_shift": ("analysis.memory_window", "m2"),
    "D_atom_extract_output_ron": ("analysis.output_metrics", "m2"),
    "D_atom_extract_leakage_breakdown_voltage": ("analysis.breakdown_voltage (WP7.5)", "m1"),
    "D_atom_extract_cv_cox": ("analysis.cv_cox (accumulation extrapolation; WP8.3)", "later"),
    "D_atom_extract_cv_vfb": ("analysis.cv_flatband (flatband capacitance; WP8.3)", "later"),
    "D_atom_assess_value_check_limits": (
        ("bring-up stage checks: b1500 bringup record compares each measured value with the stage's expected value "
         "and tolerance (bringup.py, WP6.3); the recipe quality criteria through analysis.assess_quality"), "later"),
    "D_atom_assess_dataset_check_envelope": (
        ("OutputGuard (the compiled envelope, checked before every output command, never after the fact) and "
         "analysis.assess_quality (C/T codes: a source that reached its compliance)"), "later"),
    "D_atom_assess_dataset_compare_reference": (
        "analysis.pulsed_vs_dc (reference_run), analysis.model_compare (WP7.3, WP7.7)", "later"),
    "D_atom_archive_run_build_manifest": ("archive.store (manifest.json)", "m1"),
    "D_atom_archive_run_write_bundle": ("archive.store (run folder)", "m1"),
    "D_atom_archive_run_load_bundle": ("analysis.load_run", "m1"),
    "D_atom_render_dataset_build_plot_spec": ("analysis.plot_iv", "m2"),
    "D_atom_render_dataset_build_table": ("data.csv + get_run rows", "m1"),
    "D_atom_render_run_build_report": (
        ("the report template of skill b1500-test (SKILL.md part 8) filled from get_run and analyze_run: measured vs "
         "derived with method and window, status-code counts, backend"), "later"),
}


# --- Coverage ledger (blueprint v2 0 row 1, 9 "Driver map v2 = coverage ledger"; WP7.7 closes the SMU rows) ----------
# Every atom, flow and command belongs to one family; an entry is `mapped` (a driver target, a D-atom successor, an
# ATOM_SUCCESSORS target or a flow target), `out_of_scope` (a reason from OUT_OF_SCOPE) or `open`. `--check` fails on
# an `open` entry of a closed family. The module closures closed theirs (7.7 smu, 8.6 cmu, 9.6 spgu, 10.8 wgfmu);
# WP11.2 closed `system`: every family is closed, so the ledger has no open entry (blueprint v2 0 row 1, 3, 9).
LEDGER_FAMILIES = ("smu", "cmu", "spgu", "wgfmu", "system")
CLOSED_FAMILIES = LEDGER_FAMILIES
"""Families whose every entry is mapped or out of scope (`--check` enforces it): smu (WP7.7), cmu (WP8.6), spgu with
the 16440A selector (WP9.6), wgfmu with the RSU (WP10.8), system (WP11.2): all of them."""

COMMAND_CATEGORY_FAMILY: dict[str, str] = {
    "ASU / SCUU / SMU Conditioning": "smu", "SMU Integration Time and Averaging": "smu",
    "High Speed Spot Measurement": "smu", "Source Output": "smu", "Measurement Setup and Ranging": "smu",
    "Staircase Sweep Source Setup": "smu", "Pulsed Source and Sweep": "smu", "Multi-channel Pulse/Sweep Setup": "smu",
    "Quasi-pulsed Spot": "smu", "Sampling Measurement": "smu", "Binary Search": "smu", "Linear Search": "smu",
    "Signal Monitor": "smu", "N1265A Ultra High Current Expander / Fixture": "smu",
    "N1266A HVSMU Current Expander": "smu", "N1268A Ultra High Voltage Expander": "smu",
    "N1272A/B1506A/B1507A Selector and Adapter Control": "smu", "HVSMU Control and Variables": "smu",
    "MFCMU Data Correction": "cmu", "MFCMU Setup": "cmu", "Quasi-static CV": "cmu",
    "MFCMU Sweep and Pulsed Source": "cmu", "MFCMU Sampling": "cmu",
    "SPGU Control": "spgu", "SPGU Pulse Setup": "spgu", "SPGU ALWG Setup": "spgu", "Output Comparison": "smu",
    "Digital I/O and Selectors": "spgu",
}  # fmt: skip
"""Manual category (first group a mnemonic appears in) -> family; every other category is `system`. The output
comparison commands SOPC/SOVC serve the HVMCU, UHCU and UHVU expanders (PG p508-510 (4-190 to 4-192)), so they are
`smu` (WP9.6; listed next to the SPGU commands in the manual's summary)."""

COMMAND_FAMILY: dict[str, str] = {
    "SSP": "cmu", "SSL": "cmu", "TC": "cmu", "TTC": "cmu", "TMACV": "cmu", "TMDCV": "cmu", "FC": "cmu", "ACV": "cmu",
    "DCV": "cmu", "TACV": "cmu", "TDCV": "cmu", "RC": "cmu", "MSP": "spgu", "VAR": "system", "VAR?": "system",
    "PCH": "smu", "PCH?": "smu", "WAT": "smu", "HSS": "smu",
    **{c: "smu" for c in ("ERHPA", "ERHPA?", "ERHPL", "ERHPL?", "ERHPS", "ERHPS?", "ERHPP", "ERHPP?", "ERHPE",
                          "ERHPE?", "ERHPR", "ERHPR?")},
}  # fmt: skip
"""Per-mnemonic overrides of the category rule (SCUU/MFCMU commands in SMU categories, the SPGU-synchronised sampling
pulse, program-memory variables, the HCSMU parallel channel, the SMU wait time, the N1258A/N1259A module selector)."""

_HIGH_SPEED_SPOT = ("high-speed spot (TI/TV/TIV, timer variants): out of scope by blueprint v2 1.2, the MM 1 spot "
                    "(smu_spot) covers single points")
_TIMER_START = "timer-start DC source (TDV/TDI): out of scope by blueprint v2 1.2; DV/DI and TSR serve the kinds"
_SIGNAL_MONITOR = "signal monitor (DSMPL*): out of scope by blueprint v2 1.2; MM 10 sampling records I(t)"
_EXPANDER = ("HV/HC/UHC units, expanders and their selectors/fixtures (N1258A/N1259A, N1265A, N1266A, N1268A, N1272A): "
             "not installed in this station and above the 42 V / 100 mA ceiling (blueprint v2 1.2)")
_HCSMU = "HCSMU dual (parallel) channel: no HCSMU in this station (blueprint v2 1.1)"
_TRIGGER = ("external trigger input/output to other instruments: out of scope (blueprint v2 1.2); the kinds trigger "
            "with XE and poll")
_CMU_HIGH_SPEED_SPOT = ("MFCMU high-speed spot C (TC/TTC) and its AC level/DC bias monitor commands (TMACV/TMDCV): the "
                        "CMU counterpart of the SMU high-speed spot, out of scope by blueprint v2 1.2 (MFCMU in-scope "
                        "list); the MM 17 spot C (cmu_measure, recipe cmu.spot) with LMN monitors covers single points")
_CMU_TIMER_START = ("timer-start MFCMU AC/DC output (TACV/TDCV): the CMU counterpart of TDV/TDI, out of scope by "
                    "blueprint v2 1.2; ACV/DCV set the signal and the C-t sampling (MM 26) carries the time stamps")
_OUTPUT_COMPARISON = ("output power/voltage comparison of the HVMCU, UHCU and UHVU expanders (SOPC/SOVC, PG p508-510 "
                      "(4-190 to 4-192)), not an SPGU function despite the legacy atom names (the SPGU level is "
                      "adjusted to the load by SER and measured by CORRSER?): " + _EXPANDER)
_SPGU_SETUP_QUERY = ("read-back of the SPGU setup (SIM?, SPRM?, SPPER?, SER?, SPM?, SPT?, SPV?, ODSW?, STGP?, ALW?, "
                     "ALS?; PG p360-524 (4-42 to 4-206), the query next to each setting): not in blueprint v2 1.2; "
                     "the driver writes the complete setup of every output itself (built from a bounded program, "
                     "guard-checked before the write), ERRX? after SPUPD reports a refused setting, and SPST? and "
                     "CORRSER? are the read-backs the kinds use")
_SPGU_SAMPLING = ("SPGU as the synchronous source of an MM 10 sampling measurement (MSP, PG p473 (4-155)): not in "
                  "blueprint v2 1.2 (sampling sources are SMUs: MV/MI); SMU readings during an SPGU train come from "
                  "the spgu_pulse spot reads (time averages; mosfet.charge_pumping), a time-resolved pulse response "
                  "from the WGFMU (M10)")
_WGFMU_LOG = ("the library's own log file of errors and warnings (WGFMU_openLogFile/closeLogFile, WG p73 (4-3)): the "
              "audit log records every library call with its arguments, return code and error text (ev wgfmu_call, "
              "transport/wgfmu/audit.py)")
_WGFMU_EXPORT = ("ASCII export of the library's setup (WGFMU_exportAscii): the archive keeps the program as "
                 "program.json (archive.write_program) and the data as data.csv/data.npz plus raw/wgfmu-<ch>-<n>.npz")
_WGFMU_REALTIME = ("reading measurement events while the sequencer runs (WGFMU_getCompletedMeasureEventSize, "
                   "isMeasureEventCompleted): realtime readback is unproven in the lab code (blueprint v2 1.1 "
                   "pitfalls); the kinds read back after completion in 100,000-value chunks and split long runs into "
                   "executions with checkpoints")
_WGFMU_SETUP_READBACK = ("read-back of setup the program itself defines (measure events, force values, interpolated "
                         "levels): the WaveformProgram is the source (archived as program.json); "
                         "catalog.waveforms.point_layout/program_levels give each value's event and level on the host "
                         "(checked against SimWgfmu)")
_WGFMU_PATTERN_EDIT = ("editing or transforming created patterns (setVector/setVectors, mergePatterns, "
                       "multiplyPattern, offsetPattern): the builders compute every pattern whole on the host "
                       "(catalog/waveforms.py) and the guard checks it before one addVectors call")
_WGFMU_TRIGGER = ("WGFMU trigger output to external instruments (setTriggerOutMode, setTriggerOutEvent): out of "
                  "scope by blueprint v2 1.2 (WGFMU row)")
_WGFMU_DELAY = ("per-channel force/measure delay trims (setForceDelay, setMeasureDelay: cable skew between channels): "
                "not in blueprint v2 1.2; the library's initial 0 s delays are kept and the timing lives on the 10 ns "
                "pattern grid; real cable skew is a hardware fact (blueprint v2 7.6 item 9)")
_EASYEXPERT = ("EasyEXPERT remote control (SCPI to the EasyEXPERT software: workspaces, application tests, presets, "
               "results, standby, zero cancel): out of scope by blueprint v2 1.2; the agent drives the B1500A by FLEX "
               "with EasyEXPERT exited (stage S0, WG p39 (2-17)), and EasyEXPERT golden comparisons stay with the "
               "owner (blueprint v2 7.6 item 11)")
"""Reason of every atom and flow whose id names EasyEXPERT (``OUT_OF_SCOPE_TOKENS``)."""
_TRIGGER_FLEX = ("trigger ports, trigger outputs and waits for an external trigger (TGP, TGPC, TGSI, TGSO, TGXO, TGMO, "
                 "OS, OSX, WS, WSX; PG p529-534 (4-211 to 4-216), p480 (4-162), p559 (4-241), p563 (4-245)): "
                 + _TRIGGER)
_PAUSE = ("pause of command or program-memory execution until a wait time or a TM event (PA, PAX; PG p481-482 (4-163 "
          "to 4-164)): the host times every hold, delay and checkpoint, and the kinds trigger with XE; external "
          "triggers are out of scope (blueprint v2 1.2)")
_PROGRAM_MEMORY = ("internal program memory (ST/END store, DO/RU run, SCR scratch, LST? list, VAR/VAR? variables; PG "
                   "p522 (4-204), p393 (4-75), p503 (4-185), p506 (4-188), p457 (4-139), p546 (4-228)): out of scope "
                   "by blueprint v2 1.2; every command goes through the guarded driver one at a time (a stored program "
                   "would run outside the OutputGuard)")
_SRQ = ("service requests (*SRE, *SRE?; PG p517-518 (4-199 to 4-200)): out of scope by blueprint v2 1.2; the kernel "
        "polls (*OPC?, *STB?, SPST?) and reads the interlock bit 3 with *STB?")
_ERR = ("ERR? (PG p430 (4-112)) returns codes 0-999 only: out of scope by blueprint v2 1.2; ERRX? (every code with its "
        "message, PG p431 (4-113)) drains the queue at every snapshot and cleanup")
_EMG = ("message lookup by error code (EMG?, PG p398 (4-80)): ERRX? already returns each message with its code (PG "
        "p431 (4-113))")
_TSQ = ("timer read without a measurement (TSQ, PG p539 (4-221)): with TSC 1 every datum carries the time since TSR "
        "(smu_sampling, cmu C-t), so the kinds never read the timer alone")
_BUFFER = ("output data buffer housekeeping (BC clears it, PG p364 (4-46); NUB? counts its data, PG p478 (4-160)): "
           "execute_and_read reads each block after XE to its terminator and every query is read at once, and the "
           "cleanup reads what an AB leaves (the data measured before it, kept in raw/), so no data is left to count "
           "or clear")
_WNU = ("number of sweep steps (WNU?, PG p556 (4-238)): the planner computes every step count from the recipe's own "
        "sweep parameters (Estimate.points)")
_IN = ("channel initialization (IN, PG p441-442 (4-123 to 4-124)): 0 V with an output-range change and the initial "
       "settings; the cleanup zeroes with DZ and opens the outputs with CL (verified by LOP?), the kinds write their "
       "complete setup, and *RST stays inside kind system")
_CA = ("self-calibration without a returned result (CA [slot], PG p375-376 (4-57 to 4-58)): system.self_cal sends "
       "*CAL? (the mainframe and every module, result returned, PG p376 (4-58)) inside its confirmed transaction")
_RCV = ("re-enabling a module that failed self-test or self-calibration (RCV, PG p500-501 (4-182 to 4-183): \"should "
        "only be used for servicing the B1500\"): a failed module is a hardware fault for the human and service; the "
        "agent never re-enables it")
_DIAG = ("diagnostics of the trigger, high-voltage LED, digital I/O and interlock circuits (DIAG?, PG p392-393 (4-74 "
         "to 4-75)): each item needs a BNC loop, a cable removed, the interlock opened or closed or an LED watched, "
         "so it is service work with the human; the module self-test *TST? (system.self_test) checks the modules")
_INTLKVTH = ("allowed voltage for the interlock-open condition (INTLKVTH 0 or 42, PG p442 (4-124); INTLKVTH?, PG p443 "
             "(4-125)): a non-volatile station setting the agent never changes or relies on (standing decision: "
             "interlock never used, 42 V / 100 mA code ceiling); the interlock state is *STB? bit 3")
_RZ = ("re-applying the outputs that DZ stored (RZ, PG p504 (4-186)): the cleanup never sources again after a safety "
       "zero; a new output comes only from a validated plan")
_WZ = ("WZ? (PG p570 (4-252)) only tells whether every output is within 2 V of 0 V: the cleanup verifies every output "
       "switch off with LOP? per slot (ATV-1) and SPST? for the SPGU")
_ACH = ("channel-number translation for programs written for another module layout (ACH, PG p353 (4-35)): the station "
        "profile and the pin maps resolve every role to its real channel on the host, so the driver always sends real "
        "channel numbers")
_RAW_DIO = ("raw digital I/O port control (ERM port assignment, ERC output bits, ERS? port status; PG p159 (2-71)): "
            "out of scope by blueprint v2 1.2; the 16440A selectors are driven only by ERMOD 1 + ERSSP and read back "
            "by ERSSP?")
OUT_OF_SCOPE: dict[str, str] = {
    # commands of family smu
    **{c: _HIGH_SPEED_SPOT for c in ("TI", "TV", "TIV", "TTI", "TTV", "TTIV")},
    "TDV": _TIMER_START, "TDI": _TIMER_START,
    **{c: _SIGNAL_MONITOR for c in ("DSMPLSETUP", "DSMPLARM", "DSMPLFLUSH")},
    "LIM": _EXPANDER, "LIM?": _EXPANDER, "HVSMUOP": _EXPANDER, "HVSMUOP?": _EXPANDER,
    **{c: _EXPANDER for c in ("ERPFUHCA", "ERPFUHCA?", "ERPFUHCTST?", "ERPFUHCCAL?", "ERPFUHCMAX?", "ERPFGA", "ERPFGA?",
                              "ERPFDA", "ERPFDA?", "ERPFDP", "ERPFDP?", "ERPFDS", "ERPFDS?", "ERPFGP", "ERPFGP?",
                              "ERPFGR", "ERPFGR?", "ERPFTEMP?", "ERHVCA", "ERHVCA?", "ERHVCTST?", "ERHVP", "ERHVP?",
                              "ERHVS", "ERHVS?", "ERHVPV", "ERUHVA", "ERUHVA?", "ERCMAA", "ERCMAA?", "ERCMAGRD",
                              "ERCMAGRD?", "ERCMAIO", "ERCMAIO?", "ERCMAPFGD", "ERPFQG", "ERPFQG?", "ERHPQG", "ERHPQG?",
                              "ERHPA", "ERHPA?", "ERHPL", "ERHPL?", "ERHPS", "ERHPS?", "ERHPP", "ERHPP?", "ERHPE",
                              "ERHPE?", "ERHPR", "ERHPR?")},
    "PCH": _HCSMU, "PCH?": _HCSMU,
    "AITM": ("HRSMU PLC-mode operation type (PG p360 (4-42)): the initial type is kept; integration is set by the AIT "
             "presets short/medium/long"),
    "AITM?": "query of AITM (out of scope, see AITM)",
    # atoms of family smu
    "C_atom_smu_measure_high_speed_spot": _HIGH_SPEED_SPOT,
    "C_atom_smu_force_timer_start_voltage": _TIMER_START,
    "C_atom_smu_force_timer_start_current": _TIMER_START,
    "C_atom_smu_configure_signal_monitor": _SIGNAL_MONITOR,
    "C_atom_smu_configure_trigger_io": _TRIGGER,
    "B_atom_output_smu_set_output_switch_type": "trigger outputs OS/OSX: " + _TRIGGER,
    "B_atom_output_smu_set_compliance_limit": "LIM: " + _EXPANDER,
    **{a: _EXPANDER for a in ("C_atom_hvsmu_set_operation_mode", "C_atom_hvsmu_execute_iv", "C_atom_hcsmu_execute_iv",
                              "C_atom_uhcu_execute_iv", "C_atom_hvmcu_execute_iv", "C_atom_uhvu_execute_iv")},
    # commands of family cmu
    **{c: _CMU_HIGH_SPEED_SPOT for c in ("TC", "TTC", "TMACV", "TMDCV")},
    "TACV": _CMU_TIMER_START, "TDCV": _CMU_TIMER_START,
    # atoms of family cmu
    "C_atom_cmu_measure_high_speed_spot": _CMU_HIGH_SPEED_SPOT,
    "C_atom_cmu_measure_timer_start_ac_voltage": _CMU_TIMER_START,
    "C_atom_cmu_measure_timer_start_dc_voltage": _CMU_TIMER_START,
    # flows of family cmu
    "C_flow_spot_cmu_high_speed": _CMU_HIGH_SPEED_SPOT,
    # flows of family smu
    "C_flow_spot_smu_high_speed": _HIGH_SPEED_SPOT,
    "C_flow_sampling_smu_signal_monitor": _SIGNAL_MONITOR,
    # commands of family smu filed under "Output Comparison" (WP9.6)
    **{c: _OUTPUT_COMPARISON for c in ("SOPC", "SOPC?", "SOVC", "SOVC?")},
    # commands of family spgu (HV-SPGU and the 16440A selector, WP9.6)
    **{c: _SPGU_SETUP_QUERY for c in ("SIM?", "SPRM?", "SPPER?", "SER?", "SPM?", "SPT?", "SPV?", "ODSW?", "STGP?",
                                      "ALW?", "ALS?")},
    "MSP": _SPGU_SAMPLING,
    **{c: _RAW_DIO for c in ("ERM", "ERC", "ERS?")},
    # atoms of family spgu
    **{a: _SPGU_SETUP_QUERY for a in ("A_atom_flex_query_spgu_setup", "A_atom_flex_query_spgu_pulse_switch",
                                      "A_atom_flex_query_spgu_load_impedance", "A_atom_flex_query_spgu_trigger_output",
                                      "A_atom_flex_query_spgu_alwg_pattern", "A_atom_flex_query_spgu_alwg_sequence")},
    **{a: _OUTPUT_COMPARISON for a in ("A_atom_flex_query_spgu_open_comp", "A_atom_flex_query_spgu_short_comp",
                                       "B_atom_correction_spgu_set_open_comp",
                                       "B_atom_correction_spgu_set_short_comp")},
    "C_atom_spgu_configure_sampling_pulse": _SPGU_SAMPLING,
    "B_atom_routing_dio_set_mode": _RAW_DIO,
    "B_atom_output_dio_set_relay_bits": _RAW_DIO,
    # flows of family spgu
    "C_flow_sampling_smu_spgu_bias": _SPGU_SAMPLING,
    # atoms and flows of family wgfmu (WGFMU + RSU, WP10.8)
    "A_atom_wgfmu_open_log": _WGFMU_LOG, "A_atom_wgfmu_close_log": _WGFMU_LOG,
    "A_flow_prepare_wgfmu_logging": _WGFMU_LOG,
    "A_atom_wgfmu_export_ascii": _WGFMU_EXPORT,
    "A_atom_wgfmu_get_completed_event_count": _WGFMU_REALTIME, "A_atom_wgfmu_is_event_completed": _WGFMU_REALTIME,
    "A_atom_wgfmu_get_measure_event_info": _WGFMU_SETUP_READBACK,
    "A_atom_wgfmu_get_interpolated_force_value": _WGFMU_SETUP_READBACK,
    "C_atom_wgfmu_read_force_values": _WGFMU_SETUP_READBACK,
    "C_atom_wgfmu_set_vectors": _WGFMU_PATTERN_EDIT, "C_atom_wgfmu_transform_pattern": _WGFMU_PATTERN_EDIT,
    "C_atom_wgfmu_set_trigger_out_mode": _WGFMU_TRIGGER, "C_atom_wgfmu_set_trigger_event": _WGFMU_TRIGGER,
    "C_atom_wgfmu_configure_force_measure_delay": _WGFMU_DELAY,
    # commands of family system that an spgu atom names (decided by WP9.6)
    "CNX": ("CN variant that also closes the output switch of a module in the high-voltage state without an error "
            "(PG p381 (4-63) Table 4-23): the 42 V ceiling never produces that state, the kinds enable with CN"),
    # commands of family system (WP11.2; blueprint v2 1.2 system row)
    "IN": _IN, "CA": _CA, "RCV": _RCV, "DIAG?": _DIAG, "ERR?": _ERR, "EMG?": _EMG, "TSQ": _TSQ, "BC": _BUFFER,
    "NUB?": _BUFFER, "WNU?": _WNU, "RZ": _RZ, "WZ?": _WZ, "*SRE": _SRQ, "*SRE?": _SRQ, "INTLKVTH": _INTLKVTH,
    "INTLKVTH?": _INTLKVTH, "ACH": _ACH, "PA": _PAUSE, "PAX": _PAUSE,
    **{c: _TRIGGER_FLEX for c in ("TGP", "TGPC", "TGSI", "TGSO", "TGXO", "TGMO", "OS", "OSX", "WS", "WSX")},
    **{c: _PROGRAM_MEMORY for c in ("ST", "END", "DO", "RU", "SCR", "LST?", "VAR", "VAR?")},
    # atoms of family system (WP11.2)
    "A_atom_flex_clear_output_buffer": _BUFFER, "A_atom_flex_query_buffer_count": _BUFFER,
    "A_atom_flex_configure_srq": _SRQ, "B_atom_lifecycle_b1500_initialize": _IN,
    "B_atom_diagnostic_b1500_diagnostics": _DIAG, "B_atom_safety_b1500_set_interlock_threshold": _INTLKVTH,
    "B_atom_output_b1500_recover_zeroed": _RZ,
}  # fmt: skip
"""Reasons for the entries that stay out of scope (blueprint v2 1.2 out-of-scope column, or the stated reason)."""
OUT_OF_SCOPE_TOKENS: dict[str, str] = {"easyexpert": _EASYEXPERT}
"""Id word -> reason for every atom and flow whose id names it and that nothing maps (WP11.2: the 38 EasyEXPERT atoms
and 18 EasyEXPERT flows of v0.2's remote-control layer)."""

FLOW_TARGETS: dict[str, list[str]] = {
    "B_flow_baseline_smu_housekeeping": ["B1500Driver.set_auto_calibration", "B1500Driver.set_adc_zero",
                                         "B1500Driver.set_filter", "B1500Driver.set_series_resistor"],
    "B_flow_preparation_asu_low_current_path": ["recipe:mosfet.gate_leakage", "B1500Driver.set_asu_path"],
    "AB_flow_preparation_asu_low_current_path": ["recipe:mosfet.gate_leakage", "B1500Driver.set_asu_path"],
    "C_flow_spot_smu_iv": ["recipe:generic.smu_spot", "recipe:resistor.kelvin_4w", "kind:smu_spot"],
    "C_flow_sweep_smu_staircase": ["recipe:mosfet.idvg", "recipe:basic.diode_iv", "kind:smu_staircase"],
    "C_flow_sweep_smu_staircase_biased": ["recipe:mosfet.idvd", "recipe:mosfet.idvg_family", "kind:smu_stepped"],
    "C_flow_sweep_smu_synchronous": ["recipe:mosfet.idvg_sync", "kind:smu_staircase"],
    "C_flow_sweep_smu_multi_channel": ["recipe:generic.smu_multi_sweep", "kind:smu_staircase"],
    "C_flow_pulse_smu_spot": ["recipe:basic.pulsed_spot", "kind:smu_pulsed"],
    "C_flow_pulse_smu_sweep": ["recipe:mosfet.idvg_pulsed", "kind:smu_pulsed"],
    "C_flow_pulse_smu_staircase_pulsed_bias": ["recipe:mosfet.idvd_pulsed", "kind:smu_pulsed"],
    "C_flow_pulse_smu_multi_channel": ["recipe:generic.smu_multi_pulsed", "kind:smu_pulsed"],
    "C_flow_pulse_smu_quasi": ["recipe:dielectric.bdv", "kind:smu_search"],
    "C_flow_sampling_smu_iv_time": ["recipe:generic.smu_sampling", "recipe:mosfet.id_t_sampling",
                                    "kind:smu_sampling"],
    "C_flow_search_smu_target": ["recipe:mosfet.vth_search", "recipe:basic.breakdown_search", "kind:smu_search"],
    "D_flow_qualify_iv_dataset": ["analysis:quality_report"],
    "D_flow_screen_iv_leakage": ["analysis:leakage_at"],
    "D_flow_analyze_iv_transfer": ["analysis:vth_linear_extrapolation", "analysis:subthreshold_swing",
                                   "analysis:gm_max", "analysis:ion_ioff", "analysis:compact_model_fit"],
    "D_flow_analyze_iv_output": ["analysis:output_metrics", "analysis:compact_model_fit"],
    "CD_flow_qualify_iv_dataset": ["recipe:mosfet.idvg", "analysis:quality_report"],
    "CD_flow_screen_iv_leakage": ["recipe:mosfet.gate_leakage", "analysis:leakage_at"],
    "CD_flow_analyze_iv_transfer": ["recipe:mosfet.idvg", "analysis:vth_linear_extrapolation"],
    # family cmu (WP8.6)
    "B_flow_preparation_scuu_signal_path": ["B1500Driver.scuu_route", "kind:cmu_measure", "kind:smu_qscv",
                                            "kind:cmu_correction"],
    "AB_flow_preparation_scuu_signal_path": ["B1500Driver.scuu_route", "kind:cmu_measure", "kind:smu_qscv",
                                             "kind:cmu_correction"],
    "B_flow_correction_cmu_phase_compensation": ["recipe:cmu.phase_compensation", "kind:cmu_correction"],
    "AB_flow_correction_cmu_phase_compensation": ["recipe:cmu.phase_compensation", "kind:cmu_correction"],
    "B_flow_correction_cmu_open_short_load": ["recipe:cmu.correction_open", "recipe:cmu.correction_short",
                                              "recipe:cmu.correction_load", "kind:cmu_correction"],
    "AB_flow_correction_cmu_open_short_load": ["recipe:cmu.correction_open", "recipe:cmu.correction_short",
                                               "recipe:cmu.correction_load", "kind:cmu_correction"],
    "B_flow_correction_qscv_offset_cancel": ["recipe:moscap.qscv", "kind:smu_qscv", "B1500Driver.measure_qscv_offset"],
    "AB_flow_correction_qscv_offset_cancel": ["recipe:moscap.qscv", "kind:smu_qscv",
                                              "B1500Driver.measure_qscv_offset"],
    "C_flow_spot_cmu_impedance": ["recipe:cmu.spot", "kind:cmu_measure", "analysis:impedance_convert"],
    "C_flow_sweep_smu_qscv": ["recipe:moscap.qscv", "kind:smu_qscv", "analysis:cv_cox", "analysis:dit_high_low"],
    "C_flow_sweep_cmu_cv": ["recipe:moscap.cv", "recipe:mosfet.cgc_cv", "recipe:mosfet.cgd_cv",
                            "recipe:moscap.cv_multi_freq", "recipe:fecap.cv_butterfly", "kind:cmu_measure"],
    "C_flow_sweep_cmu_cf": ["recipe:moscap.cf", "kind:cmu_measure", "analysis:cf_dispersion"],
    "C_flow_sweep_cmu_ac_level": ["recipe:moscap.cv_ac_level", "kind:cmu_measure", "analysis:cv_ac_dependence"],
    "C_flow_pulse_cmu_spot": ["recipe:moscap.pulsed_cv", "kind:cmu_measure"],
    "C_flow_pulse_cmu_cv": ["recipe:moscap.pulsed_cv", "kind:cmu_measure", "analysis:cv_pulsed_vs_dc"],
    "C_flow_sampling_cmu_ct": ["recipe:moscap.ct", "kind:cmu_measure", "analysis:ct_recovery"],
    "D_flow_qualify_cv_dataset": ["analysis:quality_report", "analysis:cv_cox", "analysis:cv_flatband"],
    "CD_flow_qualify_cv_dataset": ["recipe:moscap.cv", "analysis:quality_report", "analysis:cv_cox"],
    "C_flow_pulse_spgu_train": ["recipe:spgu.pulse_train", "kind:spgu_pulse"],
    "C_flow_waveform_spgu_sequence": ["recipe:spgu.alwg_sequence", "kind:spgu_pulse"],
    # family wgfmu (WP10.8)
    "A_flow_discover_wgfmu_session": ["WgfmuLink.read_live"],
    "A_flow_snapshot_wgfmu_diagnostics": ["WgfmuLink.read_live", "WgfmuApi.channel_status", "WgfmuApi.errors",
                                          "WgfmuDriver.warnings"],
    "A_flow_drain_wgfmu_errors": ["WgfmuApi.errors"],
    "A_flow_teardown_wgfmu_session": ["WgfmuLink.safe_state_step"],
    "B_flow_emergency_wgfmu_abort_disconnect": ["WgfmuDriver.safe_state", "WgfmuLink.safe_state_step"],
    "B_flow_baseline_wgfmu_known_state": ["Transaction.wgfmu_phase", "WgfmuApi.treat_warnings_as_errors"],
    "B_flow_maintenance_wgfmu_self_test_calibration": ["recipe:system.wgfmu_self_test", "recipe:system.wgfmu_self_cal",
                                                       "kind:system", "WgfmuDriver.maintenance"],
    "C_flow_spot_wgfmu_dc": ["recipe:wgfmu.dc_spot", "kind:wgfmu_waveform", "WgfmuDriver.force_dc",
                             "WgfmuDriver.measure_dc"],
    "C_flow_waveform_wgfmu_acquire": ["recipe:wgfmu.custom_waveform", "recipe:wgfmu.pulsed_iv",
                                      "kind:wgfmu_waveform", "WgfmuDriver.load", "WgfmuDriver.run"],
    "AB_flow_startup_wgfmu_baseline_session": ["Transaction.wgfmu_phase"],
    "AB_flow_shutdown_wgfmu_safe_session": ["WgfmuLink.safe_state_step"],
    "AB_flow_recovery_wgfmu_abort_disconnect": ["WgfmuLink.safe_state_step"],
    "AB_flow_maintenance_wgfmu_self_test_calibration": ["recipe:system.wgfmu_self_test",
                                                        "recipe:system.wgfmu_self_cal", "kind:system",
                                                        "WgfmuDriver.maintenance"],
    # family system (WP11.2): the FLEX session, its safety brackets and maintenance (EasyEXPERT: OUT_OF_SCOPE_TOKENS)
    "A_flow_discover_flex_session": ["tool:station_status", "Session.snapshot", "B1500Driver.identify",
                                     "B1500Driver.modules", "B1500Driver.status_byte", "B1500Driver.errors"],
    "A_flow_snapshot_flex_status": ["tool:station_status", "Session.snapshot", "B1500Driver.status_byte",
                                    "B1500Driver.errors", "B1500Driver.output_state", "B1500Driver.auto_calibration"],
    "A_flow_drain_flex_errors": ["Session.snapshot", "B1500Driver.errors"],
    "A_flow_collect_flex_output_buffer": ["B1500Driver.execute_and_read", "B1500Driver.wait_complete"],
    "A_flow_prepare_flex_output_buffer": ["B1500Driver.set_format", "B1500Driver.set_time_stamp",
                                          "B1500Driver.reset_timer"],
    "A_flow_teardown_flex_session": ["Session.transaction", "Session.close"],
    "B_flow_emergency_b1500_abort_zero": ["tool:safe_shutdown", "Session.safe_shutdown", "B1500Driver.abort",
                                          "B1500Driver.zero", "B1500Driver.disconnect", "B1500Driver.output_state"],
    "B_flow_safe_state_b1500_zero_disable": ["Session.transaction", "B1500Driver.zero", "B1500Driver.disconnect",
                                             "B1500Driver.output_state"],
    "B_flow_preflight_b1500_gate": ["tool:validate_plan", "Session.transaction"],
    "B_flow_baseline_b1500_known_state": ["Session.transaction", "B1500Driver.set_auto_calibration"],
    "B_flow_maintenance_b1500_self_test_calibration": ["recipe:system.self_test", "recipe:system.self_cal",
                                                       "kind:system", "B1500Driver.self_test",
                                                       "B1500Driver.self_calibrate"],
    "AB_flow_startup_flex_safe_session": ["tool:station_status", "Session.transaction"],
    "AB_flow_shutdown_flex_safe_session": ["tool:safe_shutdown", "Session.safe_shutdown", "Session.close"],
    "AB_flow_recovery_flex_emergency_zero": ["tool:safe_shutdown", "Session.safe_shutdown"],
    "AB_flow_recovery_flex_reset_rediscover": ["tool:safe_shutdown", "tool:station_status", "Session.snapshot"],
    "AB_flow_maintenance_flex_self_test_calibration": ["recipe:system.self_test", "recipe:system.self_cal",
                                                       "kind:system", "B1500Driver.self_test",
                                                       "B1500Driver.self_calibrate"],
    "AB_flow_preparation_flex_nonmeasurement_baseline": ["Session.transaction", "B1500Driver.set_format",
                                                         "B1500Driver.set_auto_calibration", "B1500Driver.set_adc_zero",
                                                         "B1500Driver.set_filter"],
    "D_flow_archive_run_bundle": ["tool:get_run", "tool:list_runs", "tool:annotate_run"],
    "D_flow_qualify_timeseries_dataset": ["kind:wgfmu_waveform", "analysis:quality_report", "analysis:it_statistics",
                                          "analysis:plot_timeseries"],
}
"""v2 successors of the legacy flows (recipes, kinds, analysis methods, MCP tools, driver and session targets): a flow
is a recipe now. The baseline flows never reset: ``*RST`` would drop the MFCMU corrections and set the SPGU to free run
(PG p179-180 (2-91)); every transaction starts from the verified cleanup state and the kind writes its whole setup."""

_ATOM_FAMILY_TOKENS: tuple[tuple[str, frozenset[str]], ...] = (
    ("cmu", frozenset({"qscv", "cmu", "scuu", "cv"})),
    ("spgu", frozenset({"spgu", "selector", "dio"})),
    ("wgfmu", frozenset({"wgfmu"})),
    ("system", frozenset({"easyexpert"})),
    ("smu", frozenset({"smu", "asu", "hvsmu", "hcsmu", "uhcu", "hvmcu", "uhvu"})),
)
"""First match wins: id words -> family (QSCV is an SMU mode the CMU work package owns; EasyEXPERT is `system`)."""

_ANALYSIS_SMU_TOKENS = frozenset({"iv", "transfer", "output", "leakage", "curve"})
"""Words that make a D/CD (analysis) atom or flow an SMU I-V entry."""


def entry_family(entry_id: str) -> str:
    """Family of an atom or flow id by its words (``_ATOM_FAMILY_TOKENS``; analysis entries with an I-V word are
    ``smu``; else ``system``)."""
    words = set(entry_id.split("_"))
    found = next((family for family, tokens in _ATOM_FAMILY_TOKENS if words & tokens), None)
    if found is None and entry_id.startswith(("D_", "CD_")) and words & _ANALYSIS_SMU_TOKENS:
        return "smu"
    return found or "system"


def command_family(mnemonic: str, categories: dict[str, str]) -> str:
    """Family of a manual mnemonic: ``COMMAND_FAMILY`` override, else its first manual category."""
    if mnemonic in COMMAND_FAMILY:
        return COMMAND_FAMILY[mnemonic]
    return COMMAND_CATEGORY_FAMILY.get(categories.get(mnemonic, ""), "system")


def out_of_scope_reason(entry_id: str) -> str | None:
    """The written reason an entry stays out of scope: ``OUT_OF_SCOPE``, else an ``OUT_OF_SCOPE_TOKENS`` word of an
    atom or flow id; ``None`` when there is none."""
    if entry_id in OUT_OF_SCOPE:
        return OUT_OF_SCOPE[entry_id]
    if "_atom_" in entry_id or "_flow_" in entry_id:
        words = set(entry_id.split("_"))
        return next((reason for token, reason in OUT_OF_SCOPE_TOKENS.items() if token in words), None)
    return None


def scope_of(entry_id: str, mapped: bool) -> dict[str, str]:
    """``scope`` (mapped | out_of_scope | open) and the reason of an out-of-scope entry."""
    if mapped:
        return {"scope": "mapped"}
    reason = out_of_scope_reason(entry_id)
    if reason is not None:
        return {"scope": "out_of_scope", "reason": reason}
    return {"scope": "open"}


class DriverMapError(RuntimeError):
    """Raised when the legacy sources or the manual summary do not match the expected shape."""


# --- Legacy sources ------------------------------------------------------------------------------------------
def _git(*args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(REPO_ROOT), *args], capture_output=True, text=True, encoding="utf-8", check=False
    )
    if result.returncode != 0:
        raise DriverMapError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def resolve_commit(ref: str) -> str:
    """Return the commit hash a ref points to (raises DriverMapError if it does not exist)."""
    return _git("rev-parse", "--verify", f"{ref}^{{commit}}").strip()


def load_legacy_sources(ref: str = DEFAULT_REF, source_dir: Path | None = None) -> dict[str, str]:
    """Return {file name: source text} for the legacy `*_atoms.py`, `*_flows.py` and `common.py` modules."""

    def wanted(name: str) -> bool:
        return name.endswith(("_atoms.py", "_flows.py")) or name == "common.py"

    if source_dir is not None:
        return {p.name: p.read_text(encoding="utf-8") for p in sorted(source_dir.iterdir()) if wanted(p.name)}
    names = [Path(line).name for line in _git("ls-tree", "--name-only", f"{ref}:{LEGACY_PACKAGE}").splitlines()]
    return {name: _git("show", f"{ref}:{LEGACY_PACKAGE}/{name}") for name in sorted(names) if wanted(name)}


def _registered_names(tree: ast.Module, list_name: str) -> list[str]:
    """Names in the module-level `<list_name> = [...]` registration list (plain or annotated assignment)."""
    for node in tree.body:
        target = node.targets[0] if isinstance(node, ast.Assign) and len(node.targets) == 1 else None
        target = node.target if isinstance(node, ast.AnnAssign) else target
        if isinstance(target, ast.Name) and target.id == list_name and isinstance(node.value, ast.List):
            return [elt.id for elt in node.value.elts if isinstance(elt, ast.Name)]
    raise DriverMapError(f"registration list {list_name} not found")


def _function_defs(tree: ast.Module, prefix: str) -> dict[str, ast.FunctionDef]:
    return {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name.startswith(prefix)}


def _check_fake_response_signature(tree: ast.Module) -> None:
    """Assert `common._fake_response(atom, flex_basis, **payload)`: its 2nd argument is the FLEX basis."""
    func = _function_defs(tree, "_fake_response").get("_fake_response")
    if func is None or [a.arg for a in func.args.args][:2] != ["atom", "flex_basis"]:
        raise DriverMapError("common.py: _fake_response(atom, flex_basis, ...) not found")


def _check_c_response_forwarding(tree: ast.Module) -> None:
    """Assert `_c_response(atom, object_name, basis, ...)` forwards `basis` as `_fake_response`'s 2nd argument."""
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "_c_response":
            params = [a.arg for a in node.args.args]
            calls = [
                c for c in ast.walk(node) if isinstance(c, ast.Call) and getattr(c.func, "id", "") == "_fake_response"
            ]
            if (
                params[:3] == ["atom", "object_name", "basis"]
                and len(calls) == 1
                and isinstance(calls[0].args[1], ast.Name)
                and calls[0].args[1].id == "basis"
            ):
                return
            raise DriverMapError("_c_response no longer forwards basis as _fake_response's second argument")
    raise DriverMapError("_c_response not found in c_atoms.py")


def _abc_basis(func: ast.FunctionDef) -> list[str]:
    """The literal FLEX basis list of the single `_fake_response`/`_c_response` call in an A/B/C atom."""
    calls = [
        c
        for c in ast.walk(func)
        if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id in ("_fake_response", "_c_response")
    ]
    if len(calls) != 1:
        raise DriverMapError(f"{func.name}: expected one _fake_response/_c_response call, found {len(calls)}")
    call = calls[0]
    if ast.literal_eval(call.args[0]) != func.name:
        raise DriverMapError(f"{func.name}: response names a different atom")
    basis = ast.literal_eval(call.args[1] if call.func.id == "_fake_response" else call.args[2])
    if not isinstance(basis, list) or not all(isinstance(t, str) for t in basis):
        raise DriverMapError(f"{func.name}: basis is not a list of strings")
    return basis


def _d_specs(tree: ast.Module) -> dict[str, dict[str, Any]]:
    """{D atom id: {basis, legacy_priority}} from the `_SPECS` catalog of d_atoms.py."""
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") == "_SPECS":
            specs: dict[str, dict[str, Any]] = {}
            for key, value in zip(node.value.keys, node.value.values, strict=True):
                if not (isinstance(value, ast.Call) and getattr(value.func, "id", "") == "_s"):
                    raise DriverMapError("_SPECS entry is not an _s(...) call")
                basis = next((kw.value for kw in value.keywords if kw.arg == "basis"), None)
                specs[ast.literal_eval(key)] = {
                    "basis": list(ast.literal_eval(basis)) if basis is not None else [],
                    "legacy_priority": ast.literal_eval(value.args[3]),
                }
            return specs
    raise DriverMapError("_SPECS not found in d_atoms.py")


def extract_legacy(sources: dict[str, str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (atoms, flows) from the legacy sources, in registration order, with consistency checks."""
    if "common.py" not in sources:
        raise DriverMapError("legacy module common.py missing")
    _check_fake_response_signature(ast.parse(sources["common.py"], filename="common.py"))
    atoms: list[dict[str, Any]] = []
    for cls in ATOM_CLASSES:
        module = f"{cls.lower()}_atoms.py"
        if module not in sources:
            raise DriverMapError(f"legacy module {module} missing")
        tree = ast.parse(sources[module], filename=module)
        names = _registered_names(tree, f"{cls}_ATOM_FUNCTIONS")
        defs = _function_defs(tree, f"{cls}_atom_")
        if sorted(names) != sorted(defs) or len(set(names)) != len(names):
            raise DriverMapError(f"{module}: {cls}_ATOM_FUNCTIONS does not match the {cls}_atom_* definitions")
        if cls == "C":
            _check_c_response_forwarding(tree)
        specs = _d_specs(tree) if cls == "D" else {}
        if cls == "D" and sorted(specs) != sorted(names):
            raise DriverMapError("d_atoms.py: _SPECS keys do not match D_atom_* definitions")
        for name in names:
            if cls == "D":
                atoms.append({"id": name, "class": cls, **specs[name]})
            else:
                atoms.append({"id": name, "class": cls, "basis": _abc_basis(defs[name])})
    flows: list[dict[str, Any]] = []
    for cls in FLOW_CLASSES:
        module = f"{cls.lower()}_flows.py"
        if module not in sources:
            raise DriverMapError(f"legacy module {module} missing")
        tree = ast.parse(sources[module], filename=module)
        names = _registered_names(tree, f"{cls}_FLOW_FUNCTIONS")
        defs = _function_defs(tree, f"{cls}_flow_")
        if sorted(names) != sorted(defs) or len(set(names)) != len(names):
            raise DriverMapError(f"{module}: {cls}_FLOW_FUNCTIONS does not match the {cls}_flow_* definitions")
        flows.extend({"id": name, "class": cls} for name in names)
    return atoms, flows


# --- Manual command summary -----------------------------------------------------------------------------------
@dataclass(frozen=True)
class CommandSummary:
    """The manual's command vocabulary: every `commands[].command` record plus every grouped-index name."""

    order: list[str]  # every mnemonic, first-seen order (detailed records first)
    detailed: dict[str, dict[str, Any]]  # mnemonic -> detailed record
    groups: dict[str, list[str]]  # grouped_command_index category -> mnemonics

    @property
    def categories(self) -> dict[str, str]:
        """mnemonic -> the first grouped-index category that lists it."""
        out: dict[str, str] = {}
        for category, names in self.groups.items():
            for name in names:
                out.setdefault(name, category)
        return out

    @property
    def vocabulary(self) -> set[str]:
        return set(self.order) | set(EXTRA_COMMANDS)

    @property
    def groups_flat(self) -> set[str]:
        return {name for names in self.groups.values() for name in names}


def load_command_summary(path: Path | None = None) -> CommandSummary:
    """Load `b1500a-command-summary.yaml` (read-only; references/manuals/** is never modified)."""
    path = path or REPO_ROOT / COMMAND_SUMMARY
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    detailed = {rec["command"]: rec for rec in data["commands"]}
    order = list(detailed)
    groups: dict[str, list[str]] = {}
    for group in data.get("grouped_command_index", []):
        groups.setdefault(group["category"], []).extend(group["commands"])
        order.extend(c for c in group["commands"] if c not in order)
    return CommandSummary(order, detailed, groups)


# --- Mapping -----------------------------------------------------------------------------------------------
def _priority_max(values: list[str]) -> str:
    return max(values, key=PRIORITIES.index) if values else "later"


def classify_token(token: str, summary: CommandSummary) -> tuple[str, list[str]]:
    """Classify one legacy basis token -> (kind, normalized FLEX entries).

    kind is `flex`, `wgfmu`, `easyexpert` or `host`. FLEX entries are mnemonics; `MM<n>` becomes `MM <n>`
    and prefix wildcards such as `BD*` expand to the mnemonics with that prefix in their manual group
    (WILDCARD_GROUPS), so `LS*` does not pick up the program-memory query `LST?`.
    """
    if token.startswith("WGFMU_"):
        return "wgfmu", []
    if token.startswith((":", "[", "EasyEXPERT ")):
        return "easyexpert", []
    if token in HOST_TOKENS:
        return "host", []
    if token.startswith("MM") and token[2:].isdigit():
        return "flex", [f"MM {int(token[2:])}"]
    if token.endswith("*") and not token.startswith("*"):
        group = summary.groups.get(WILDCARD_GROUPS.get(token, ""), [])
        expanded = [m for m in group if m.startswith(token[:-1])]
        if not expanded:
            raise DriverMapError(f"wildcard {token!r} has no WILDCARD_GROUPS entry or matches no mnemonic")
        return "flex", expanded
    if token in summary.vocabulary:
        return "flex", [token]
    raise DriverMapError(f"unknown basis token {token!r}; add it to the manual vocabulary or HOST_TOKENS")


def _mnemonic(entry: str) -> str:
    return entry.split(" ", 1)[0]


def _flex_target(entry: str) -> str | None:
    """New driver target of one normalized FLEX entry, or None if unmapped."""
    mnemonic = _mnemonic(entry)
    if mnemonic == "MM" and " " in entry:
        return MM_MODE_TARGETS.get(int(entry.split(" ", 1)[1]))
    target = COMMAND_TARGETS.get(mnemonic)
    return target.primary if target else None


def _flex_priority(entry: str) -> str:
    """m1 if mapped, m2 for the M2_COMMANDS, else later (`MM <n>` of an unmapped mode is later)."""
    if _flex_target(entry):
        return "m1"
    return "m2" if _mnemonic(entry) in M2_COMMANDS else "later"


def map_atom(atom: dict[str, Any], summary: CommandSummary) -> dict[str, Any]:
    """Build one map entry (id, class, basis, flex, target, unmapped_flex, priority, note, ...)."""
    atom_id, cls, basis = atom["id"], atom["class"], atom["basis"]
    entry: dict[str, Any] = {"id": atom_id, "class": cls, "basis": basis}
    if cls == "D":
        successor, priority = D_SUCCESSORS[atom_id]
        entry.update(flex=[], target=UNMAPPED, priority=priority, legacy_priority=atom["legacy_priority"])
        if successor:
            entry["successor"] = successor
        entry.update(family=entry_family(atom_id), **scope_of(atom_id, successor is not None))
        return entry
    flex: list[str] = []
    targets: list[str] = []
    unmapped_flex: list[str] = []
    unmapped_wgfmu: list[str] = []
    priorities: list[str] = []
    for token in basis:
        kind, entries = classify_token(token, summary)
        if kind == "flex":
            if entries == ["MM"] and atom_id in MM_MODE_HINTS:
                entries = [f"MM {MM_MODE_HINTS[atom_id]}"]
            for item in entries:
                if item in flex:
                    continue
                flex.append(item)
                target = _flex_target(item)
                if target is None:
                    unmapped_flex.append(item)
                elif target not in targets:
                    targets.append(target)
                priorities.append(_flex_priority(item))
        elif kind == "wgfmu":
            mapped = WGFMU_FUNCTION_TARGETS.get(token)
            if mapped is None:
                unmapped_wgfmu.append(token)
            else:
                targets.extend(target for target in mapped if target not in targets)
            priorities.append("later")
        elif kind == "host":
            host_target = HOST_TOKENS[token]
            if host_target and host_target not in targets:
                targets.append(host_target)
            priorities.append(HOST_PRIORITY.get(token, "later"))
        else:
            priorities.append("later")
    priority = _priority_max(priorities)
    if LATER_SCOPES.intersection(atom_id.split("_")):
        priority = "later"
    override = dict(ATOM_OVERRIDES.get(atom_id, {}))
    if atom_id in ATOM_SUCCESSORS:
        if targets:
            raise DriverMapError(f"ATOM_SUCCESSORS names {atom_id}, whose basis already maps to {targets}")
        successors, override["note"] = ATOM_SUCCESSORS[atom_id]
        targets = list(successors)
    priority = override.get("priority", priority)
    entry.update(flex=flex, target=targets or UNMAPPED)
    if targets and unmapped_flex:
        entry["unmapped_flex"] = unmapped_flex
    if targets and unmapped_wgfmu:
        entry["unmapped_wgfmu"] = unmapped_wgfmu
    entry["priority"] = priority
    if "note" in override:
        entry["note"] = override["note"]
    entry.update(family=entry_family(atom_id), **scope_of(atom_id, bool(targets)))
    return entry


def map_commands(summary: CommandSummary, atoms: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per manual mnemonic (plus EXTRA_COMMANDS): target, builder, priority, legacy atoms using it."""
    users: dict[str, list[str]] = {}
    for atom in atoms:
        for item in atom["flex"]:
            users.setdefault(_mnemonic(item), [])
            if atom["id"] not in users[_mnemonic(item)]:
                users[_mnemonic(item)].append(atom["id"])
    entries: list[dict[str, Any]] = []
    for mnemonic in [*summary.order, *EXTRA_COMMANDS]:
        target = COMMAND_TARGETS.get(mnemonic)
        entry: dict[str, Any] = {"command": mnemonic}
        if mnemonic in EXTRA_COMMANDS:
            entry["source"] = "extra"
            entry["pdf_pages"] = EXTRA_COMMANDS[mnemonic]["pdf_pages"]
            entry["printed_pages"] = EXTRA_COMMANDS[mnemonic]["printed_pages"]
        elif mnemonic in summary.detailed:
            entry["source"] = "detailed"
            entry["pdf_pages"] = list(summary.detailed[mnemonic].get("pdf_pages") or [])
            entry["printed_pages"] = list(summary.detailed[mnemonic].get("printed_pages") or [])
        else:
            entry["source"] = "grouped"
            if mnemonic in GROUPED_PAGES:
                entry["pdf_pages"], entry["printed_pages"] = (list(x) for x in GROUPED_PAGES[mnemonic])
        entry["target"] = target.primary if target else UNMAPPED
        if target and target.builder:
            entry["builder"] = f"flex.{target.builder}"
        entry["priority"] = _flex_priority(mnemonic)
        entry["atoms"] = users.get(mnemonic, [])
        if target and target.note:
            entry["note"] = target.note
        entry.update(family=command_family(mnemonic, summary.categories), **scope_of(mnemonic, target is not None))
        entries.append(entry)
    return entries


def map_flow(flow: dict[str, Any]) -> dict[str, Any]:
    """One flow entry: id, class, family, scope, and the v2 ``target`` elements (``FLOW_TARGETS``) when mapped."""
    entry = dict(flow)
    targets = FLOW_TARGETS.get(flow["id"])
    entry["family"] = entry_family(flow["id"])
    if targets:
        entry["target"] = list(targets)
    entry.update(scope_of(flow["id"], bool(targets)))
    return entry


def build_map(
    sources: dict[str, str], *, source_ref: str, commit: str | None, summary_path: Path | None = None
) -> dict[str, Any]:
    """Build the complete driver-map document (a plain dict, YAML-ready)."""
    raw_atoms, flows = extract_legacy(sources)
    ids = {a["id"] for a in raw_atoms}
    d_ids = {a["id"] for a in raw_atoms if a["class"] == "D"}
    if set(D_SUCCESSORS) != d_ids:
        raise DriverMapError(f"D_SUCCESSORS keys differ from the D atoms: {sorted(set(D_SUCCESSORS) ^ d_ids)}")
    stale = sorted((set(ATOM_OVERRIDES) | set(MM_MODE_HINTS) | set(ATOM_SUCCESSORS)) - ids)
    if stale:
        raise DriverMapError(f"ATOM_OVERRIDES/MM_MODE_HINTS/ATOM_SUCCESSORS name unknown atoms: {stale}")
    summary = load_command_summary(summary_path)
    bad_pages = {m: pages for m, pages in GROUPED_PAGES.items() if _printed_to_pdf(pages[1]) != pages[0]}
    if bad_pages or not set(GROUPED_PAGES) <= set(summary.groups_flat) - set(summary.detailed):
        raise DriverMapError(f"GROUPED_PAGES: inconsistent pages {bad_pages} or not a grouped-only command")
    atoms = [map_atom(a, summary) for a in raw_atoms]
    commands = map_commands(summary, atoms)
    flows = [map_flow(f) for f in flows]
    doc = {
        "schema_version": SCHEMA_VERSION,
        "source": {"ref": source_ref, "commit": commit, "package": LEGACY_PACKAGE, "command_summary": COMMAND_SUMMARY},
        "priority_scale": PRIORITY_SCALE,
        "counts": _counts(atoms, flows, commands),
        "driver_targets": list(DRIVER_TARGETS),
        "atoms": atoms,
        "flows": flows,
        "commands": commands,
    }
    problems = check_map(doc, summary_path)
    if problems:
        raise DriverMapError("driver map failed its checks:\n  " + "\n  ".join(problems))
    return doc


# --- Checks (also used by tests on the committed YAML, without git) ------------------------------------------
def _counts(atoms: list[dict[str, Any]], flows: list[dict[str, Any]], commands: list[dict[str, Any]]) -> dict:
    atom_counts = Counter(a["class"] for a in atoms)
    flow_counts = Counter(f["class"] for f in flows)
    return {
        "atoms": {**{c: atom_counts[c] for c in ATOM_CLASSES}, "total": len(atoms)},
        "atoms_by_priority": {p: sum(a["priority"] == p for a in atoms) for p in PRIORITIES},
        "atoms_unmapped": sum(a["target"] == UNMAPPED for a in atoms),
        "flows": {**{c: flow_counts[c] for c in FLOW_CLASSES}, "total": len(flows)},
        "commands": len(commands),
        "commands_mapped": sum(c["target"] != UNMAPPED for c in commands),
        "ledger": ledger_counts(atoms, flows, commands),
    }


def ledger_counts(atoms: list[dict[str, Any]], flows: list[dict[str, Any]],
                  commands: list[dict[str, Any]]) -> dict[str, dict[str, dict[str, int]]]:
    """Per family and entry type, the number of mapped, out-of-scope and open entries."""
    out: dict[str, dict[str, dict[str, int]]] = {}
    for family in LEDGER_FAMILIES:
        out[family] = {}
        for name, entries in (("atoms", atoms), ("flows", flows), ("commands", commands)):
            mine = [e for e in entries if e.get("family") == family]
            out[family][name] = {scope: sum(e.get("scope") == scope for e in mine)
                                 for scope in ("mapped", "out_of_scope", "open")}
    return out


def check_map(doc: dict[str, Any], summary_path: Path | None = None) -> list[str]:
    """Return a list of problems (empty = ok): counts, flows, targets, priorities and manual command coverage."""
    problems: list[str] = []
    atoms, flows, commands = doc["atoms"], doc["flows"], doc["commands"]
    ids = [a["id"] for a in atoms]
    counts = Counter(a["class"] for a in atoms)
    if dict(counts) != EXPECTED_ATOMS or len(atoms) != EXPECTED_ATOM_TOTAL:
        problems.append(f"atom counts {dict(counts)} (total {len(atoms)}) != {EXPECTED_ATOMS} ({EXPECTED_ATOM_TOTAL})")
    if len(set(ids)) != len(ids):
        problems.append("duplicate atom ids")
    for atom in atoms:
        if not atom["id"].startswith(f"{atom['class']}_atom_"):
            problems.append(f"{atom['id']}: class {atom['class']} does not match the id")
        targets = atom["target"]
        if targets != UNMAPPED and not (isinstance(targets, list) and targets and set(targets) <= set(DRIVER_TARGETS)):
            problems.append(f"{atom['id']}: target {targets!r} is not a list of driver targets or {UNMAPPED!r}")
        if atom["priority"] not in PRIORITIES:
            problems.append(f"{atom['id']}: priority {atom['priority']!r} not in {PRIORITIES}")
        if atom["class"] == "D" and (atom["flex"] or targets != UNMAPPED):
            problems.append(f"{atom['id']}: D atoms are hardware-free and must stay unmapped")
    flow_ids = [f["id"] for f in flows]
    flow_counts = Counter(f["class"] for f in flows)
    if len(flows) != EXPECTED_FLOW_TOTAL or len(set(flow_ids)) != len(flow_ids) or dict(flow_counts) != EXPECTED_FLOWS:
        problems.append(
            f"flows: {len(set(flow_ids))} unique of {len(flows)}, by class {dict(flow_counts)}; "
            f"expected {EXPECTED_FLOW_TOTAL} {EXPECTED_FLOWS}"
        )
    for flow in flows:
        if not flow["id"].startswith(f"{flow['class']}_flow_"):
            problems.append(f"{flow['id']}: class {flow['class']} does not match the id")
    by_command = {c["command"]: c for c in commands}
    if len(by_command) != len(commands):
        problems.append("duplicate command entries")
    for mnemonic in load_command_summary(summary_path).order:
        entry = by_command.get(mnemonic)
        if entry is None:
            problems.append(f"manual command {mnemonic!r} missing from the map")
        elif entry["target"] != UNMAPPED and entry["target"] not in DRIVER_TARGETS:
            problems.append(f"manual command {mnemonic!r}: target {entry['target']!r} is not a driver target")
        elif entry["priority"] not in PRIORITIES:
            problems.append(f"manual command {mnemonic!r}: priority {entry['priority']!r} not in {PRIORITIES}")
    for atom in atoms:
        for item in atom["flex"]:
            if _mnemonic(item) not in by_command:
                problems.append(f"{atom['id']}: FLEX {item!r} missing from commands")
    for entry in commands:
        if entry["target"] != UNMAPPED and not entry.get("pdf_pages"):
            problems.append(f"mapped command {entry['command']!r} has no manual pages")
    if doc.get("counts") != _counts(atoms, flows, commands):
        problems.append("counts block does not match the entries")
    problems += check_ledger(atoms, flows, commands)
    return problems


def check_ledger(atoms: list[dict[str, Any]], flows: list[dict[str, Any]],
                 commands: list[dict[str, Any]]) -> list[str]:
    """Ledger rules: known family and scope on every entry, a reason on every out-of-scope entry, valid flow targets,
    no out-of-scope decision on a mapped entry, and no `open` entry in a closed family."""
    problems: list[str] = []
    known_recipes, known_kinds = _recipe_ids(), _recipe_kinds()
    for kind, entries, key in (("atom", atoms, "id"), ("flow", flows, "id"), ("command", commands, "command")):
        for entry in entries:
            name = entry[key]
            if entry.get("family") not in LEDGER_FAMILIES or entry.get("scope") not in ("mapped", "out_of_scope",
                                                                                        "open"):
                problems.append(f"{kind} {name}: family/scope missing or unknown")
                continue
            if entry["scope"] == "out_of_scope" and not entry.get("reason"):
                problems.append(f"{kind} {name}: out_of_scope without a reason")
            if entry["scope"] == "open" and entry["family"] in CLOSED_FAMILIES:
                problems.append(f"{kind} {name}: {entry['family']} entry is neither mapped nor out_of_scope "
                                "(closed family: map it or give an OUT_OF_SCOPE reason)")
    for name in OUT_OF_SCOPE:
        mapped = [e for e in [*atoms, *flows, *commands] if e.get("id", e.get("command")) == name
                  and e.get("scope") == "mapped"]
        if mapped:
            problems.append(f"{name}: mapped and listed in OUT_OF_SCOPE (remove the out-of-scope decision)")
    for flow in flows:
        for target in flow.get("target", []):
            prefix, sep, value = target.partition(":")
            if sep and prefix in FLOW_TARGET_PREFIXES:
                if prefix == "recipe" and known_recipes and value not in known_recipes:
                    problems.append(f"flow {flow['id']}: recipe {value} does not exist")
                if prefix == "kind" and known_kinds and value not in known_kinds:
                    problems.append(f"flow {flow['id']}: kind {value} is no recipe's kind")
                if prefix == "tool" and value not in MCP_TOOLS:
                    problems.append(f"flow {flow['id']}: {value} is not one of the ten MCP tools")
            elif target.split(".", 1)[0] in TARGET_OWNERS:
                if target not in DRIVER_TARGETS:
                    problems.append(f"flow {flow['id']}: target {target} is not a driver target")
            else:
                problems.append(f"flow {flow['id']}: target {target!r} is not recipe:/kind:/analysis:/tool: or a "
                                "driver target")
    return problems


def _recipe_files() -> list[dict[str, Any]]:
    """The mappings of ``recipes/**/*.yaml`` (empty when the folder is missing)."""
    paths = sorted((REPO_ROOT / "recipes").rglob("*.yaml"))
    docs = [yaml.safe_load(path.read_text(encoding="utf-8")) for path in paths]
    return [doc for doc in docs if isinstance(doc, dict)]


def _recipe_ids() -> set[str]:
    """Recipe ids of ``recipes/**/*.yaml`` (empty when the folder is missing)."""
    return {doc["id"] for doc in _recipe_files() if isinstance(doc.get("id"), str)}


def _recipe_kinds() -> set[str]:
    """The measurement kinds the recipes use (empty when the folder is missing)."""
    return {doc["kind"] for doc in _recipe_files() if isinstance(doc.get("kind"), str)}


# --- Rendering ---------------------------------------------------------------------------------------------
HEADER = """\
# GENERATED by scripts/build_driver_map.py from the legacy sources named under `source:`; do not edit.
# Frozen v0.2 fake-MCP taxonomy (282 atoms, 97 flows) mapped onto the new B1500Driver and WgfmuDriver (blueprint 2.3)
# and coverage of every command in references/manuals/structured/b1500a-command-summary.yaml.
# Field meanings and the priority scale: README.md next to this file. Never auto-loaded by agents.
"""


def _flow(value: Any) -> str:
    return yaml.safe_dump(value, default_flow_style=True, sort_keys=False, width=1_000_000, allow_unicode=False).strip()


def render_yaml(doc: dict[str, Any]) -> str:
    """Deterministic YAML text: block layout for the header keys, one flow-style line per atom/flow/command."""
    lines = [HEADER.rstrip("\n")]
    for key in ("schema_version", "source", "priority_scale", "counts"):
        block = yaml.safe_dump({key: doc[key]}, sort_keys=False, width=110, allow_unicode=False)
        lines.append(block.rstrip("\n"))
    lines.append("driver_targets: " + _flow(doc["driver_targets"]))
    for key in ("atoms", "flows", "commands"):
        lines.append(f"{key}:")
        lines.extend(f"- {_flow(item)}" for item in doc[key])
    text = "\n".join(lines) + "\n"
    if yaml.safe_load(text) != doc:
        raise DriverMapError("rendered YAML does not round-trip")
    return text


# --- CLI -------------------------------------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    """Build or check the driver map; returns the process exit code."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--ref", default=DEFAULT_REF, help=f"git ref with the legacy sources (default {DEFAULT_REF})")
    parser.add_argument(
        "--source-dir",
        type=Path,
        help=f"read the legacy package from this directory instead (e.g. a working tree's {LEGACY_PACKAGE})",
    )
    parser.add_argument("--output", type=Path, default=REPO_ROOT / DEFAULT_OUTPUT, help="YAML file to write/check")
    parser.add_argument("--check", action="store_true", help="do not write; fail if the file is missing or stale")
    args = parser.parse_args(argv)
    try:
        if args.source_dir is not None:
            sources, ref, commit = load_legacy_sources(source_dir=args.source_dir), "working-tree", None
        else:
            sources, ref, commit = load_legacy_sources(ref=args.ref), args.ref, resolve_commit(args.ref)
        doc = build_map(sources, source_ref=ref, commit=commit)
        text = render_yaml(doc)
    except DriverMapError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    counts = doc["counts"]
    print(
        f"atoms {counts['atoms']}; flows {counts['flows']['total']}; commands {counts['commands']} "
        f"({counts['commands_mapped']} mapped); atoms by priority {counts['atoms_by_priority']}"
    )
    totals = Counter()
    for family in counts["ledger"].values():
        for scopes in family.values():
            totals.update(scopes)
    print(f"ledger ({len(CLOSED_FAMILIES)}/{len(LEDGER_FAMILIES)} families closed): {totals['mapped']} mapped, "
          f"{totals['out_of_scope']} out_of_scope, {totals['open']} unmapped (open)")
    if args.check:
        current = args.output.read_text(encoding="utf-8") if args.output.is_file() else None
        if current != text:
            print(f"error: {args.output} is missing or stale; run scripts/build_driver_map.py", file=sys.stderr)
            return 1
        print(f"ok: {args.output} is current")
        return 0
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
