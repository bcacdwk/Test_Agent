# Driver map: legacy v0.2 taxonomy → new B1500Driver and WgfmuDriver

Frozen history (blueprint v2 §0 row 1, §9). The v0.2 fake MCP server exposed 379 tools (282 atoms, 97 flows; git
tag `archive/v0.2-fake-mcp`). The re-architecture (`docs/design/blueprint.md`) replaces them with a 10-tool server
over one `B1500Driver` (§2.3) and one `WgfmuDriver`. This folder records what each legacy atom did, which FLEX
commands it named, where that capability then lived, and, for every atom, flow and manual command, whether v2 maps it
or leaves it out of scope with a written reason. Since WP11.2 no entry is open: every family is closed.

**Frozen in v3 (2026-12-03)**, last regenerated when the mainframe settings commands `TM`, `HSS`, `WAT` and `PAD`
were mapped; driver method and builder names may have changed since. Nothing regenerates the map any more and
nothing reads its counts; `tests/unit/test_driver_flex.py` still checks that every `driver/flex/` builder it names
cites its PDF pages. Do not edit it.

This folder is **never auto-loaded**: agent instructions and skills do not point at it. Developers read it on
demand for FLEX driver work (WP1.3 onward).

| File | Content |
|---|---|
| `flex-driver-map.yaml` | FROZEN (generated until v3): 282 atoms, 97 flow names, and one entry per FLEX command of the manual summary. Do not edit |

The v0.2 per-family tool catalogs are no longer in the tree; read them at the tag with
`git show archive/v0.2-fake-mcp:.agents/skills/b1500-semiconductor-testing/references/mcp-tools/<file>.md`.

## How it was built

The builder `scripts/build_driver_map.py` and its test `tests/unit/test_driver_map.py` were deleted when the map was
frozen; read them at the last commit that has them, `git show da883c0:scripts/build_driver_map.py` (and
`da883c0:tests/unit/test_driver_map.py`).

The builder read the legacy package `src/b1500_test_agent/mcp/` from git tag `archive/v0.2-fake-mcp` with
`git show`, parsed it with `ast` and never imported it. It failed unless there were exactly 282 atoms (82 A, 59 B,
99 C, 42 D) and 97 flows (20 A, 16 B, 31 C, 19 AB, 7 D, 4 CD), and every command in
`references/manuals/structured/b1500a-command-summary.yaml` (each `command:` record and each
`grouped_command_index` name) had an entry; its test ran the same checks on the committed YAML.

Where the data came from: for A/B/C atoms, the FLEX basis is the second argument of `_fake_response` (C atoms
pass it through `_c_response`). For D atoms it comes from the `_SPECS` catalog. The mapping decisions were tables
at the top of the builder: `COMMAND_TARGETS`, `M2_COMMANDS`, `ATOM_OVERRIDES`, `D_SUCCESSORS`, `MM_MODE_HINTS`,
`WILDCARD_GROUPS`, `EXTRA_COMMANDS`, `GROUPED_PAGES`, `HOST_TOKENS`, `ATOM_SUCCESSORS`, `FLOW_TARGETS`,
`OUT_OF_SCOPE` and `OUT_OF_SCOPE_TOKENS`.

## YAML fields

`atoms[]` (one line per atom, in legacy registration order):

| Field | Meaning |
|---|---|
| `id`, `class` | legacy tool name and class (`A` connection/status, `B` safety/state, `C` measurement, `D` analysis) |
| `basis` | the legacy basis list, verbatim |
| `flex` | normalized FLEX mnemonics from `basis`. `MM13` and `MM` with a known mode become `MM 13`. Prefix wildcards (`BD*`, `LS*`, `BS*`, `DSMPL*`) expand within their manual group. WGFMU library calls, EasyEXPERT SCPI and host operations are not FLEX and are left out. Always empty for D |
| `target` | list of `B1500Driver.<method>`s (or a `flex.<builder>` when no method sends the command), WGFMU targets (below), `Session.<method>` bus-lifecycle targets (WP11.2), or `unmapped` |
| `unmapped_flex` | only on partially mapped atoms (and on atoms mapped through `ATOM_SUCCESSORS`): the FLEX entries no driver target covers |
| `unmapped_wgfmu` | the same for WGFMU library functions of `basis` that the binding does not call (WP10.8) |
| `priority` | `m1`, `m2` or `later` (scale below) |
| `note` | why a hand decision overrides the automatic rule, or where the capability went instead |
| `legacy_priority`, `successor` | D only: the v0.2 `P0`/`P1`/`P2`, and the new analysis/archive/catalog element that replaces it (§2.6–2.8) |

`flows[]`: `id` and `class` of all 97 legacy flows (A, B, C, AB, D, CD), their `family` and `scope`, and for a
mapped flow its v2 `target` list (`FLOW_TARGETS`). The new architecture composes measurements as recipes (§2.6), not
as flows, so a flow maps onto `recipe:<id>`, `kind:<id>`, `analysis:<method>`, `tool:<MCP tool>` and driver or
session targets.

`commands[]`: one line per manual mnemonic. Fields: `source` (`detailed` record, `grouped` index name, or
`extra` = named by a legacy atom but missing from the summary), `pdf_pages`/`printed_pages` (detailed and extra
entries, and grouped entries listed in `GROUPED_PAGES`; every mapped command has pages), `target` (method, else builder, else `unmapped`), `builder`, `priority`, `atoms` (legacy atoms
naming it), `note`.

Coverage ledger (blueprint v2 §9, WP7.7): every atom, flow and command also carries `family` (`smu`, `cmu`, `spgu`,
`wgfmu`, `system`) and `scope`: `mapped` (a driver target, a D-atom `successor`, an `ATOM_SUCCESSORS` target, or a
flow `target` list of `recipe:<id>`, `kind:<id>`, `analysis:<method>` or driver targets), `out_of_scope`
(with `reason`, from `OUT_OF_SCOPE`) or `open`. Families come from `entry_family` (id words) and, for commands, from
the manual category (`COMMAND_CATEGORY_FAMILY`) with the `COMMAND_FAMILY` overrides. `counts.ledger` holds
mapped/out_of_scope/open per family and entry type; the builder's `--check` failed on an `open` entry of a family in
`CLOSED_FAMILIES` (`smu` since WP7.7, `cmu` since WP8.6, `spgu` with the 16440A selector since WP9.6, `wgfmu` with
the RSU since WP10.8, `system` since WP11.2: all five) and printed the ledger totals
(`... 0 unmapped (open)`). The `cmu` family holds the MFCMU, SCUU and QSCV entries; the GNDU has no
legacy atom, flow or command (its v2 parts are rule R-GNDU-01 and the simulator's return-current accounting, WP8.5).
CMU out of scope: the high-speed spot C `TC`/`TTC` with its monitors `TMACV`/`TMDCV` and the timer-start outputs
`TACV`/`TDCV` (the MM 17 spot and MM 26 time stamps serve the recipes).

`ATOM_SUCCESSORS` (WP9.6) maps an A/B/C atom whose legacy basis names a command v2 does not send for that purpose
to the driver target that serves it, with the legacy command left in `unmapped_flex` and the reason in `note`:
`B_atom_output_spgu_enable_channels` (`CNX` -> `CN`, `enable`) and `A_atom_flex_query_selector_status` (`ERS?`, the
raw digital I/O bits -> `ERSSP?`, `selector_state`). It applies only when the basis maps to nothing. The SPGU
closure also files the output comparison commands `SOPC`/`SOVC` under `smu` (they serve the HVMCU/UHCU/UHVU
expanders, PG p508-510), with the expander reason; the legacy atoms that named them SPGU open/short compensation
stay `spgu`, out of scope with the same reason. SPGU out of scope: the setup read-back queries (`SIM?`, `SPV?`, ...),
`MSP` (the SPGU as a sampling source) and raw digital I/O (`ERM`, `ERC`, `ERS?`).

WGFMU (WP10.8): the library calls of an atom's `basis` map through `WGFMU_FUNCTION_TARGETS` (exactly the C functions
the protocol binds, `transport.wgfmu.api.C_FUNCTIONS`) onto `WgfmuDriver.<method>` (`configure`, `load`, `connect`,
`force_dc`, `measure_dc`, `run`, `read`, `maintenance`, `abort`, `safe_state`, `warnings`), the transaction's WGFMU
phase (`Transaction.wgfmu_phase`: session open and `initialize`; `WgfmuLink.read_live`: the pre-execute channel read;
`WgfmuLink.safe_state_step`: cleanup step 3 with the session close) and, for bound functions no driver method calls,
`WgfmuApi.<method>` (`set_timeout`, `channel_status`, `wait_until_completed`, `errors`, `set_warning_level`,
`warning_level`, `treat_warnings_as_errors`: the kernel keeps the library's warning defaults and reads the warning
summary after every run, blueprint v2 1.2 "error/warning queues"). `ATOM_SUCCESSORS` maps the error summary to
`errors`, the measure times to `read` (times come with the values), `abortChannel` to `abort` and
`dcmeasureAveragedValue` to `measure_dc` (`samples` readings). WGFMU out of scope: the library log file (the audit
log), `exportAscii` (program.json), event-completion reads while running (unproven realtime readback), read-back of
what the program defines (events, force values), pattern editing/transforms (host builders), trigger output and the
force/measure delay trims.

System (WP11.2; blueprint v2 §1.2 system row): the FLEX session flows map onto `tool:station_status`,
`tool:safe_shutdown`, `tool:validate_plan`, the session targets (`SESSION_TARGETS`: `Session.snapshot`,
`Session.read_only`, `Session.transaction`, `Session.safe_shutdown`, `Session.close`; per-transaction VISA) and the
query and cleanup methods; the maintenance flows onto `system.self_test`/`system.self_cal`; the archive flow onto
`get_run`/`list_runs`/`annotate_run`; the host token `session.close` onto `Session.close`. `ATOM_SUCCESSORS` maps
`EMG?` (message lookup) to `ERRX?`, `TSQ` to the `TSC` time stamps, `WZ?` to `LOP?` and `INTLKVTH?` to `*STB?`
bit 3. Out of scope, each with its reason in `OUT_OF_SCOPE`: `IN`, `CA` (`*CAL?` serves), `RCV` (service only),
`DIAG?` (needs the human at the hardware), `ERR?`, `EMG?`, `TSQ`, `BC`/`NUB?`, `WNU?`, `RZ`, `WZ?`, `*SRE`/`*SRE?`,
`INTLKVTH`/`INTLKVTH?`, `ACH`, `PA`/`PAX`/`TM` and the trigger ports, the program memory (`ST`, `END`, `DO`, `RU`,
`SCR`, `LST?`, `VAR`, `VAR?`), `CNX`; every atom and flow of v0.2's EasyEXPERT remote control
(`OUT_OF_SCOPE_TOKENS`). The four last D atoms have successors: column statistics (`quality_report`,
`sampling_summary`), limit checks (bring-up stage checks), envelope audit (the `OutputGuard`, before the fact) and
the report (skill `b1500-test` report template).

## Target vocabulary (§2.3)

| FLEX | `B1500Driver` method | `driver/flex/` builder |
|---|---|---|
| `*IDN?` / `UNT?` / `ERRX?` / `*STB?` / `LOP?` | `identify` / `modules` / `errors` / `status_byte` / `output_state` | `IDN_Q` / `UNT_Q` / `ERRX_Q` / `STB_Q` / `LOP_Q` |
| `AB` / `DZ` / `CL` | `abort` / `zero` / `disconnect` | `AB` / `dz` / `cl` |
| `*RST` / `*TST?` / `*CAL?` | `reset` / `self_test` / `self_calibrate` | `RST` / `TST_Q` / `CAL_Q` (added by WP1.3) |
| `FMT` / `AAD`, `AIT` / `RI`, `RV` / `CN` / `DV` / `DI` | `set_format` / `set_integration` / `set_range` / `enable` / `force_v` / `force_i` | `fmt` / `aad`, `ait` / `ri`, `rv` / `cn` / `dv` / `di` |
| `MM` (modes 2 and 16), `CMM`, `WV`, `WI`, `WSV`, `WSI`, `WNX`, `WT`, `WM` | `staircase` (`staircase_v`: the v1 voltage-primary entry) | `mm`, `cmm`, `wv`, `wi`, `wsv`, `wsi`, `wnx`, `wt`, `wm` |
| `MM 10`, `MCC`, `ML`, `MT`, `MSC`, `MV`, `MI` (sampling; WP7.4) | `sampling_setup` (`MT`, `MV`/`MI` also `sampling_update`) | `mm`, `mcc`, `ml`, `mt`, `msc`, `mv`, `mi` |
| `TSC` / `TSR` (time stamps; WP7.4) | `set_time_stamp` / `reset_timer` | `tsc` / `tsr` |
| `XE` + output-buffer read | `execute_and_read` | `XE` |
| `*OPC?` | `wait_complete` (added by WP1.3) | `OPC_Q` |
| `CM`, `*LRN?`; `ERMOD?`, `ERSSP?`, `SPST?`, `CORRST?`, `ADJ?` | `set_auto_calibration`, `auto_calibration`; the probe queries | WP5.6; WP6.1 |
| MFCMU: `IMP`, `FC`/`ACV`/`DCV`, `RC`, `ACT`, `LMN`, the MM 18-26 sources and timing, `ADJ`, `CORRL`, `CLCORR`, `CORR?`, `DCORR`, `CORRDT`, `CORRST`; `MM` 17-20, 22, 23, 26 (`MM_MODE_TARGETS`); SCUU `SSP`, `SSL` | `CmuOps` (`apply_cmu_signal`, `cv_sweep`, `cf_sweep`, ...), `SwitchOps.scuu_route` | WP8.1 |
| SMU conditioning `FL` / `SSR` / `AZ` / `AV` / `RM`; `WNCC` (WP7.7) | `set_filter` / `set_series_resistor` / `set_adc_zero` / `set_averaging` / `set_range_mode`; `clear_sweep_sources` | `fl` / `ssr` / `az` / `av` / `rm`; `wncc` |
| MFCMU correction data `CORRDT?` (WP8.6; with `CORRL?` for the count) | `correction_data`, `correction_data_list` | `corrdt_q` |
| WGFMU library functions (WP10.8; not FLEX: `WGFMU_FUNCTION_TARGETS`) | `WgfmuDriver.*`, `Transaction.wgfmu_phase`, `WgfmuLink.*`, `WgfmuApi.*` | - (the binding `WgfmuDll`) |

Mapped since: `CM`, `*LRN?` (WP5.6); the probe queries `ERMOD?`, `ERSSP?`, `SPST?`, `CORRST?`, `ADJ?` (WP6.1); the
sampling setup `MM 10`, `MCC`, `ML`, `MT`, `MSC`, `MV`, `MI` and the time stamps `TSC`, `TSR` (WP7.4); `DI`, `WI`,
`WSV`, `WSI`, `WNX` and `MM 16` (WP7.2); the spot setup `MM 1` and the ASU `SAP`, `SAR`, `SAL` (WP7.1); the MFCMU
commands with `MM` 17-20, 22, 23, 26 and the SCUU `SSP`, `SSL` (WP8.1); the correction queries (WP8.2, WP8.6); the
HV-SPGU and 16440A commands (WP9.1, WP9.2); the SMU pulsed (WP7.3), search and quasi-pulsed (WP7.5), conditioning
(WP7.7) and QSCV (WP8.5) commands; the settings every run sets to their initial values first (`TM`, `HSS`,
`WAT`, `PAD`); the WGFMU library calls (WP10.8); the session lifecycle (WP11.2).

Counts (from `counts:` in the YAML, as frozen). Each cell is
mapped / out of scope; no entry is open:

| family | atoms | flows | commands |
|---|---|---|---|
| smu | 49 / 13 | 22 / 2 | 63 / 74 |
| cmu | 41 / 3 | 18 / 1 | 43 / 6 |
| spgu | 17 / 13 | 2 / 1 | 20 / 15 |
| wgfmu | 41 / 13 | 13 / 1 | 0 / 0 |
| system | 49 / 43 | 19 / 18 | 21 / 38 |
| total | 197 / 85 | 74 / 23 | 147 / 133 |

The driver `target` field stays `unmapped` on 126 atoms: the 42 D atoms (hardware-free: their `successor` says where
the function went) and the atoms out of scope; 133 command entries have no driver target (all out of scope).

## Priority scale

| Priority | Meaning | Atoms |
|---|---|---|
| `m1` | M1 vertical path (status → validate → staircase Id-Vg → archive → Vth), `safe_shutdown` cleanup and `system.*` self-test/self-cal. These are the §2.3 driver methods plus the M1 analysis/archive successors of D atoms; v2 additions that map (above) count here too | 72 |
| `m2` | M2 SMU recipe pack: the six cards, stepped and double sweeps, and the M2 analysis methods. Also the rest of the simulator's FLEX subset v1 (`AV`, `BC`, `NUB?`, `TSC`) | 13 |
| `later` | The v1 plan's later work (M4+): pulse, sampling, search, CMU/QSCV, WGFMU, SPGU, HV/HC units and expanders, ASU/SCUU, selectors and DIO, EasyEXPERT, timestamps, program memory and the like; the ledger says what v2 maps and what stays out of scope | 197 |

How a priority is set:
1. A mapped FLEX entry counts as `m1`. An unmapped one counts as `m2` if it is in `M2_COMMANDS`, else `later`.
   An `MM <n>` entry is mapped when `MM_MODE_TARGETS` names the driver method that sends mode n (1, 2, 10, 16 and
   the MFCMU modes 17-20, 22, 23, 26), else `later`. Host tokens: the output-buffer read and `session.close` are `m1`.
   WGFMU and EasyEXPERT tokens are `later`. An atom starts at the latest priority among its entries.
2. If the atom id names a later-scope unit (`wgfmu`, `easyexpert`, `spgu`, `cmu`, `qscv`, `hvsmu`, `hcsmu`,
   `uhcu`, `hvmcu`, `uhvu`, `asu`, `scuu`, `selector`, `dio`), the atom is `later` even if `XE` maps.
3. `ATOM_OVERRIDES` pins `m1` where an atom's core function is M1 and only an auxiliary command comes later
   (for example, `get_status` without `*LRN?`). Each override carries a `note`.
4. D atoms take their priority from `D_SUCCESSORS`.

## Known gaps and handoffs

- `HSS` (high-speed spot standard) is named by `C_atom_smu_configure_high_speed_spot` but is missing from the
  command summary. It is recorded as an `extra` command: Programming Guide PDF page 438, printed 4-120, checked
  with `pdftotext` on 2026-11-17. `references/manuals/**` stays unmodified.
- WP1.3 read the syntax of `AAD`, `AIT`, `CMM`, `LOP?`, `RI`, `RV`, `WM`, `WT` and `WV` (grouped-only in the
  summary) from the PDF with `pdftotext` on 2026-11-17 and recorded their pages in `GROUPED_PAGES`; the builder
  checked them against the chapter-4 formula (PDF = printed 4-N + 318), and `tests/unit/test_driver_flex.py`
  checks that each builder docstring in `driver/flex/` cites the same PDF pages.
- §2.3 lists no builder constants for `*RST`, `*TST?` and `*CAL?`; WP1.3 added `RST`, `TST_Q` and `CAL_Q` (now in
  `driver/flex/core.py`; `driver/flex/` is the only package the FLEX-literal lint allows to hold mnemonics).
- `AAD` → `set_integration` and `CMM` → `staircase_v` are this map's attribution choices; §2.3 leaves them open.
