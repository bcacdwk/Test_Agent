---
domain: 02-b1500-instrument
maturity: seed
sources:
  - "deck slides 3, 8, 9 and 11: topics only (illustrative, not evidence: owner 2026-11-26)"
  - "B1500 Series Programming Guide Ed. 15 (PG), PDF pages cited inline"
  - "B1500A User's Guide Ed. 17 (UG), PDF pages cited inline"
  - references/manuals/structured (command parameters, command summary, error codes, initial settings)
  - code tables in src/b1500_test_agent/driver/modules.py and models/station.py
  - "lab: the UNT? snapshot lwp/matlab_B1500/B1500_Config.mat (config/station.example.yaml) and the lwp MATLAB scripts"
last_reviewed: null
---
<!-- GENERATED from .agents/skills by b1500 dev sync-harness; edit the source -->

# B1500A instrument (knowledge domain 2)

What the mainframe and its modules can do, how channels are numbered, and how to read
status letters, errors and the FLEX preview of a plan. FLEX appears here only so that plans and audit logs can be
understood: the agent never sends FLEX. Every instrument action goes through the `b1500` tools (validate a plan,
run it); there is no raw-command tool and none may be improvised. PDF page numbers are physical PDF pages.

## Mainframe slots and GNDU

- Ten module slots plus the built-in ground unit (GNDU) (UG p44 (2-4)). The HPSMU occupies two slots (UG p44 (2-4));
  HCSMU and HVSMU (two slots each, PG p334 (4-16)) are not B1500A modules (UG p58 (2-18)). With a WGFMU the sum of
  the module ratings must stay below 60 (WG p17 (1-5)); the modules of the lab's `UNT?` snapshot
  (`lwp/matlab_B1500/B1500_Config.mat`) sum to 37 (SPGU 12 + WGFMU 10 + four SMUs at 2 + MFCMU 7).
- GNDU: a 0 V source, the measurement ground reference, Force and Sense in one connector; it sinks up to 4.2 A (UG
  p58 (2-18) "4.2 A"). Its cable must be the 16493L GNDU cable (4.2 A; an ordinary triax cable is rated 1 A, UG PDF
  93). It measures nothing: a terminal whose current matters (substrate current, charge pumping) needs an SMU at 0 V.
- In pin maps a terminal bound to `GNDU` (source, bulk) is grounded through the GNDU; only a plain `ground` role may
  use it (R-PIN-01). Status letters name it `V` (Table 1-11).
- Return-current budget (rule R-GNDU-01, plan phase, block): when a role or any pin-map pad is on the GNDU, the
  compliances of every SMU channel of the plan plus the currents of the sources without compliance (an HV-SPGU's
  short-circuit bound from its pulse envelope, else 40 V into 50 Ohm; a WGFMU's 100 mA) must stay within 4.2 A. The
  lab station (four MP/HRSMUs at <= 100 mA, two SPGU channels, two WGFMU channels) stays below about 2.2 A, so the rule
  matters for added high-power modules and custom station profiles. The simulator accounts the current that really
  returns (`gndu_peak_a`); tests keep it below the rule's bound.
- DUT envelope (rule R-DUT-01, plan phase): the DUT profile must describe every pad the plan reaches, GNDU and MFCMU
  Low terminals, pads co-wired to a driven node and, when the plan drives anything, every pad on the GNDU (else
  block). It confirms (`dut_envelope`) a pad's |V| above its `max_abs_v`; a channel's worst current above its pad's
  `max_abs_i` (an SMU's compliance plus the opposite-polarity margin, counted at the manual's upper end, 12 % of the
  lowest covering range, EX p354 (4-60); a real unit's margin is `TODO(verify)[L2.A12]`); the summed driven currents
  above the `max_abs_i` of a pad on the GNDU; a terminal pair's worst |Va - Vb| above its optional `pairs` limit. A
  device type the recipe is not meant for confirms `dut_type`.

## SMU and module table

From the User's Guide (page per row). DC values; v1 sources DC only.

| Type | Model | Slots | Max DC V / I / P | Smallest ranges | Notes |
|---|---|---|---|---|---|
| HPSMU | B1510A | 2 | ±200 V / ±1 A / 20 W | 2 V, 1 nA | power devices (UG PDF 60) |
| MPSMU | B1511B | 1 | ±100 V / ±100 mA / 2 W | 0.5 V, 1 nA (1 pA with ASU) | general I-V; ASU only on B1511B (UG PDF 44, 63) |
| HRSMU | B1517A | 1 | ±100 V / ±100 mA / 2 W | 0.5 V, 10 pA (1 pA with ASU) | low current; on the 1 pA range output resolution 1 fA, measurement resolution 100 aA (UG p70-71 (2-30), Tables 2-12, 2-14) |
| MCSMU | B1514A | 1 | ±30 V / ±100 mA / 3 W | 0.2 V, 10 uA | 1 A and 30 W in pulse mode only (UG PDF 67) |
| MFCMU | B1520A | 1 | DC bias ±25 V (±100 V via SMU + SCUU) | — | 1 kHz-5 MHz, 10-250 mVrms; one per mainframe (UG PDF 73) |
| HVSPGU | B1525A | 1 | ±40 V open load, ±20 V into 50 ohm | — | 2 pulse channels, PG or ALWG (UG PDF 76) |
| WGFMU | B1530A | 1 | 0 to ±10 V or ±5 V (Fast IV, DC) | 1 uA | 2 channels + RSU, 5 ns sampling (UG PDF 77) |

- HRSMU/MPSMU output envelope: up to 100 mA at |V| ≤ 20 V, 50 mA to 40 V, 20 mA to 100 V (UG Table 2-12,
  PDF 70; PG Tables 4-6/4-7, PDF 341-342). Rule R-LIM-01 checks every plan against these corners.
- The lab's `UNT?` snapshot (`lwp/matlab_B1500/B1500_Config.mat`) lists no MCSMU: slots 1-7 hold SPGU, WGFMU, two
  HRSMUs, two MPSMUs and the MFCMU; slots 8-10 are not recorded until bring-up L0 reads them.
- On top of module ratings, v1 caps every plan at 42 V and 100 mA in code; the example policy asks for confirmation
  above 10 V or 10 mA compliance. `station_status` shows the live limits; the human owns them.
- Low current: prefer an HRSMU (smallest native range 10 pA) on the terminal whose current matters (drain for
  Ioff/SS, gate for leakage). The example station has SMU3/SMU4 as HRSMU.

## Channel numbering and UNT

- PG Table 4-1 (PDF 334): an SMU or MFCMU in slot n is channel n (also written n01). The two subchannels of a
  WGFMU or HVSPGU in slot n are n01 and n02 (the lab WGFMU in slot 2: 201, 202). A two-slot module uses the lower
  slot number.
- Commands take channel numbers 1-10 and 101-1002 (PG p334 (4-16), Table 4-1). The numbers 11-20 exist only in
  the channel field of the binary data format, for subchannel 2 of slots 1-10 (PG p67 (1-47), Table 1-14); the
  kernel reads ASCII data.
- `UNT?` returns model and revision per slot, `[FrameModel,FrameRevision;]Slot1Model,Slot1Revision;...`
  (PG PDF 545); an empty slot is assumed to read `0,0`, which the manual does not document (`TODO(verify)[L0.A2]`:
  the bring-up probe reads slots 8-10, which the lab snapshot does not record). Rule R-INV-01 compares
  it with the station profile before every run, and `station_status` reports the inventory.
- Status letters and data blocks name channels by letter: `A`-`J` = slots 1-10, `a`-`j` = their subchannel 2,
  `V` = GNDU (PG Table 1-11, PDF 54).

## Measurement modes

Folded from the former mode-map stub and checked against PG Chapter 2 (PDF 91-132) and the `XE` required-command
table (PDF 571-572). Implemented: modes 1-5, 9, 10, 14-16, 27 and 28 (WP7.2 added the current, synchronous and
multi-channel sweeps; WP7.1 the spot, mode 1; WP7.3 the pulsed modes; WP7.5 the search modes).

| MM | Mode | Modules | v1 |
|---|---|---|---|
| — | high-speed spot (`TI`, `TV`, no `MM`/`XE`) | SMU | not used |
| 1 | spot | SMU | `smu_spot` (all measured roles at once; host list of levels, range survey) |
| 2 | staircase sweep (`WV`/`WI` lin/log, single/double; one synchronous `WSV`/`WSI` source) | SMU | `smu_staircase`, `smu_stepped` (host loop over a stepped V or I bias) |
| 3, 4, 5 | pulsed spot, pulsed sweep, staircase with pulsed bias | SMU | `smu_pulsed` (section below) |
| 9 | quasi-pulsed spot (`BDV` ramp to the compliance, then one reading) | SMU | `smu_search` (`dielectric.bdv`) |
| 10 | sampling | SMU | `smu_sampling` (I(t) transients, TDDB; section below) |
| 13 | quasi-static C-V (`QSV` sweep, charge integration, leakage compensation) | SMU | `smu_qscv` (`moscap.qscv`; [02b](02b-smu-modes.md#quasi-static-c-v-mm-13)) |
| 14, 15 | linear / binary search (`LS*`/`LG*`, `BS*`/`BG*`) | SMU | `smu_search` (section below) |
| 16 | multi-channel sweep (`WV`/`WI` primary + `WNX` sources, either mode; PDF 102) | SMU | `smu_staircase` with two or more sweep roles |
| 17-20, 22, 23, 26 | spot C, C-V, pulsed C, C-f, C-V(AC level), C-t | MFCMU | driver + simulator (WP8.1); recipes M8 |
| 27, 28 | multi-channel pulsed spot / sweep | SMU | `smu_pulsed` with two pulse or measuring roles |

WGFMU waveforms run through the B1530A instrument library (WG p14 (1-2), WG p85 (4-15)) and SPGU pulses through
their own commands (`SRP`/`SPP`, PG p144 (2-56)), not through `MM`: the commands required before `XE` cover SMU and
CMU modes only (PG p571 (4-253), Table 4-33).

The SMU modes beyond the staircase (sampling, pulsed, search), the zero-check floor, the SMU conditioning commands
(filter, series resistor, ADC zero, averaging, auto-range operation) and long SMU runs: [02b](02b-smu-modes.md).

## Measurement sequence and cleanup

One I-V sweep is a fixed sequence: reset, data format, ADC, enable channels, mode, measured quantity, range,
sweep source, trigger, wait, read, zero, disconnect. In v1 the recipe kind compiles that sequence from the plan;
`validate_plan` returns it as the plan's FLEX preview (writes only) so a human can audit it.

- Every run is one transaction: rules re-checked under the instrument lock, output guard on every source command,
  then cleanup abort, SPGU stop, zero, switches to rest, disconnect, verify (zero and disconnect after any error
  and after every measurement), whatever happened. Unverified cleanup latches a fault that only a human
  clears. Switches to rest: every declared 16440A port `ERMOD 1` + `ERSSP p,0`, SCUU/ASU paths, all read back
  ([11](11-switching-routing.md#cleanup-and-verification)).
- SPGU stop (cleanup step 2, mainframes with an HV-SPGU, e.g. the lab's slot 1): `SPST?` and, while it reads 1,
  `SPP` (PG PDF 511, 513-514); the verification also needs `SPST?` = 0. `DZ` does not stop a running SPGU output
  (it is not a stop condition, PG PDF 142); an SPGU that ignores `SPP` latches the fault unless the retry stops it.
- On hardware the verification is `LOP?` (PG PDF 446-447: `00` = output off, `01` = forcing voltage, `1x` =
  compliance). Its positive control: right after `CN` (outputs on at 0 V, before any level) the run reads `LOP?`
  once and every switched-on SMU must show a non-`00` code; only then does the all-`00` answer after `CL` prove
  the outputs off (`verified: lop`; evidence in the run's `manifest.json` `cleanup.positive_control` and the
  `lop_positive_control` line of `get_run` `audit`). A control that reads `00` stops the run before any level and
  latches the fault (`cleanup_unverified`): report it, `safe_shutdown`, skill `b1500-debug`.
- Before `XE` the instrument needs channels enabled, a mode and its sources (PG PDF 571-572); missing pieces are
  instrument errors, which v1 drains with `ERRX?` and treats as a reason to abort before triggering.
- The pre-measurement checklist maps to rules: modules and channel map via `UNT?` (R-INV-01),
  calibration state (R-CAL-01), C-V correction (R-CORR-01), compliance set (R-COMP-01).

## Lab scripts vs the kernel

The lab's MATLAB scripts (`lwp/matlab_B1500`, read-only; transcripts in `tests/fixtures/lab/`) send the same Id-Vg
measurement as `mosfet.idvg` on pin map `mosfet-3t-lab` with these deliberate differences (full list with reasons:
`tests/integration/test_lab_idvg_sequence.py`):

- No `*RST`: it drops MFCMU corrections, sets the SPGU to free-run, resets the selector paths and hides the
  instrument's prior state (PG p179 (2-91), Table 2-12; PG p180 (2-92), Table 2-13; `ERMOD` and `ERSSP` initial
  settings: PG p419 (4-101), PG p433 (4-115)); only kind `system` may send it.
- `FMT 1,1` instead of `FMT 21,1`: one status letter per value, which the kernel keeps; the lab parser keeps only
  the number, so its compliance and overflow points look like readings.
- Compliances: drain 1 mA (lab 100 mA for a 0.4 uA device), gate 1 uA (lab 10 mA), source the sum of the two;
  10 mA gate or 100 mA drain is outside the recipe ranges (blocked).
- Auto ranging (lab: `RI` 1 nA limited, `WV` 20 V limited), `WT 0,0` (lab 10 ms delay; `delay_s: 0.01` matches
  it), `WM 2,1` automatic abort (lab off), `AAD` written explicitly.
- No `ERSSP` (the lab sends `ERSSP p,0` = open without `ERMOD 1`); `ERRX?` drained before the trigger and in the
  cleanup, both `0,` and `+0,` read as no error; a verified cleanup instead of a bare `DZ`, `CL`. The lab's SPGU
  script never sends `CL` at all.
- Id(t) sampling (`lib/IVt_sampling.m` vs `mosfet.id_t_sampling` on `mosfet-3t-lab`; reasons in
  `tests/integration/test_lab_ivt_sequence.py`): same `ML 1`, `MT`, `MV` step and `MM 10` drain; `FMT 1,1` (status
  letters and the sampling index) instead of `FMT 21,0`, `MSC 2,2` automatic abort (lab off), `MCC` and `TSR`
  (the lab relies on `*RST`), compliances 1 uA gate / 1 mA drain (lab 10 mA / 100 mA).

## FLEX glossary for reading plans and audit logs

| Mnemonic | Meaning | PG PDF |
|---|---|---|
| `*RST`, `*IDN?`, `UNT?` | reset to initial settings; identity; module inventory | 502, 440, 545 |
| `FMT` | data output format (v1: ASCII with status header) | 436-438 |
| `CN`, `CL` | output switch on / off for channels | 380, 378 |
| `DV`, `DI`, `DZ` | force DC voltage / current; set channels to 0 V | 396, 391, 397 |
| `WV`, `WT`, `WM` | staircase voltage sweep; hold/delay times; abort and post-sweep output | 568, 564, 552 |
| `WI`, `WSV`, `WSI`, `WNX` | current sweep; synchronous V/I source (MM 2); multi-channel source N (MM 16) | 551, 561, 560, 557 |
| `MM`, `CMM` | measurement mode and channels; measured quantity per channel | 470, 380 |
| `RI`, `RV` | current / voltage measurement range | 501, 503 |
| `AAD`, `AIT` | ADC type; integration time | 351, 356-359 |
| `XE`, `AB`, `*OPC?`, `NUB?` | trigger; abort; wait for completion; data count | 570, 351, 479, 478 |
| `ERRX?`, `LOP?` | oldest error code and message; per-slot output state | 431, 446-447 |
| `*TST?`, `*CAL?`, `CM` | self-test; self-calibration; auto-calibration on/off | 540, 376, 379 |
| `SAP`, `SAR`, `SAL`, `SSP` | ASU path; ASU 1 pA auto range; ASU indicator; SCUU path | 505, 506, 505, 519 |
| `SIM`, `SPRM`, `SPPER` | SPGU mode PG/ALWG; count or duration (free run never); pulse period | 508, 512-513, 512 |
| `SER`, `SPM`, `SPT`, `SPV` | SPGU load (sets the open-load level); 2/3-level mode; timing; levels | 507, 510-511, 514-517 |
| `SPUPD`, `SRP`, `SPP`, `SPST?` | apply setup (base level); start; stop; output active | 515-516, 518, 511, 513-514 |
| `ODSW`, `STGP`, `CORRSER?`, `ALW`/`ALS` | pulse switch; trigger out; load measurement; ALWG data blocks | 478, 523, 385-386, 360-362 |
| `QSV`, `QST`, `QSL`, `QSM` | QSCV sweep source; integration, hold and delays; leakage data/compensation; abort/post | 497-499, 496-497, 493-494, 494-495 |
| `QSR`, `QSC`, `QSO`, `QSZ` | QSCV range; normal/4155C mode; smart operation (always off); offset cancel or measure | 496, 493, 495, 499-500 |

## Data status codes

Measurement status letter `A` of each data element (PG Table 1-10, PDF 53):

| Letter | Meaning (manual) | v1 trust class |
|---|---|---|
| `N` | no status error | ok |
| `T` | another channel reached its compliance | limited (excluded from fits) |
| `C` | this channel reached its compliance | limited |
| `V` | over the measurement range, or sweep aborted (automatic abort or power compliance); value 199.999E+99 | untrusted |
| `X` | a channel oscillating, or the output did not settle before the measurement | untrusted |
| `F` | SMU force saturation | untrusted |
| `G`, `S` | search: target not found / stopped (quasi-pulsed: timing, early compliance); the search analyses read them | untrusted |
| `U`, `D` | CMU null-loop unbalance / CMU IV amplifier saturation | untrusted |

- The manual definitions above are the only ones used. Any other letter (or none) counts as untrusted. Source-data
  elements carry `W`/`E` instead (sweep step intermediate/last, PG Table 1-7, PDF 52); they are not measurement
  statuses. After an automatic abort the source element of each later step is the dummy 199.999E+99 (PG p553 (4-235)) with
  no letter the manual names: `V`, `W` or `E` is accepted there, the source cell stays empty and the run completes
  with flags (`TODO(verify)[L3.A6]`). The all-`V` rows after a compliance row count as `aborted` (no data), not
  untrusted: verdict `limited`, warning "Compliance stop".
- Severity for SMUs: N < G < S < T < C < V < X; for the quasi-pulsed spot N < T < C < V < X < G or S (PG p51 (1-31)).
- In `data.csv` each measured value has a `<role>_<V|I>_status` column; trust and refusal rules:
  [06](06-analysis-extraction.md#run-table-and-trust-classes).
- v1 warns when more than 5 % of the points inside a fit window are limited (a software default) and refuses
  extraction on any untrusted point.

## Integration time and ranging

- ADC types (`AAD`, PG PDF 351): high-speed (initial setting, every SMU), high-resolution (not on MCSMU, HCSMU,
  HVSMU), high-speed for pulses. Integration (`AIT`, PG PDF 356-359): auto, manual sample count, power-line cycles
  (PLC, 1-100), or time.
- v1 recipes expose only an `integration` preset: `short` = high-speed ADC auto with N = 1 (fastest, noisiest),
  `medium` (default) = 1 PLC, `long` = 16 PLC. Time estimates assume 50 Hz (20 ms per PLC), the code's assumption
  until bring-up records the lab's line frequency (`TODO(verify)[S0.P5]`).
- Longer integration lowers noise and improves repeatability at the cost of time; low currents and low voltages
  need it most (PG PDF 80). Raising the preset is an autonomous re-measure knob (skill part 7) as long as the
  new plan stays `ok` and inside the run-time limit.
- Ranging: auto (initial), limited auto (never below a given range) or fixed; fewer range changes are faster
  (PG PDF 80). Recipes choose it per role: `irange` (limited auto from that range, `RI ch,+code`), `asu_1pa`
  (limited auto from the ASU's 1 pA range, R-ASU-01) or a `ranges` survey (fixed ranges, the zero check). Low-current points need settling time after a range change; slow settling shows as `X` or drift.
- The wait before a measurement grows with cable and DUT capacitance; slow-response devices need longer hold and
  delay times (PG PDF 81).

## Status byte errors and interlock

- Status byte (PG PDF 76-78): bit 0 data ready, bit 1 wait, bit 3 interlock open (an event: an output or
  compliance above 42 V was requested with the interlock open; cleared by a serial poll, `*RST` or device clear),
  bit 4 set ready, bit 5 error, bit 6 service request.
- `ERRX?` returns the oldest error code with its message (PG PDF 431). Families (PG PDF 575-601): 100-299
  syntax, parameter and setup (100 undefined command, 200 output switch must be on, 201 compliance must be set,
  202 interlock must be closed, 203 cannot enable channel), 300-399 hardware condition (305 excess current in
  HPSMU: outputs switched off), 600-699 setup conflicts. Lookup:
  `references/manuals/structured/b1500a-error-codes.yaml` (partial).
- Interlock: with the Interlock terminal open, SMU output is limited to ±42 V (UG PDF 55); a red LED lights above
  ±42 V (UG PDF 49); the interlock function must be checked daily (UG PDF 142). v1 never exceeds 42 V, so no v1
  workflow needs a closed interlock (deck slide 8 rule kept as R-IL-01 for later).
- `station_status.interlock` says what the reading means: on the simulator the scenario's state (`SIMULATED
  open`); on hardware "not used at this station". Both add status bit 3 when set: the B1500A (and the simulator)
  sets it only for a refused request above 42 V with the interlock open (PG PDF 76), so a clear bit never means
  "closed".

## Self-test self-calibration and auto calibration

- Self-test `*TST?` (PG PDF 540) and self-calibration `*CAL?` (PG PDF 376) are recipes `system.self_test` and
  `system.self_cal` (simulator and hardware); they always need confirmation and require open measurement terminals
  (UG PDF 142): ask the human to lift the probes first. Both leave every module in the `CL` state; a failed module
  stays disabled until the `RCV` command re-enables it (PG p541 (4-223)). The kernel never sends `RCV`: report the
  failed slot to the human.
- Auto calibration (`CM`): when on, the instrument self-calibrates every 30 minutes once every SMU output switch has
  been off for 30 minutes (PG p379 (4-61)), and it needs open terminals; a batch job that may leave the device
  connected for over 30 minutes after the measurements should disable it (PG p79 (1-59)). Initial setting after
  reset: off (PG Table 2-13, PDF 180). Rule R-CAL-01 records the state as a warning.

## MFCMU phase compensation and correction

- Phase compensation (`ADJ`/`ADJ?`, PG PDF 355) zeroes the cable phase; open/short/load data correction (`CORR?`,
  PG PDF 382) removes the fixture's stray admittance and series impedance at every listed frequency. Order (PG PDF
  251): phase compensation (terminals open at the device end, about 30 s), then open (open), short (shorted), load
  (standard). Recipes `cmu.phase_compensation`, `cmu.correction_open|short|load`, card `cmu/cmu-correction`.
- `CLCORR`, `CORRL` (frequency list) and `DCORR` (standard values) clear the data of every correction (PG PDF 379,
  384, 389): the recipes read the list and standards back and rewrite them only when they differ. `*RST`, a device
  clear or a power cycle switch every correction off (PG PDF 175, 388). `CORRDT?` (PG PDF 384) reads the data
  of a listed frequency back (open G, B; short and load R, X): each data correction reports their medians
  (`open_cp_f`, `short_rs_ohm`, ...) as a plausibility check of the probe state (v2 WP8.6).
- The server keeps a record per correction (`data/state/corrections/<alias>.json`: frequencies, time, `*IDN?`, pin
  map and station hashes). Rule R-CORR-01 blocks a capacitance plan without fresh phase/open/short records for its
  pin map and frequencies (`policy.corrections.max_age_h`, default 8 h) and, before the run, when `CORRST?`/`ADJ?`
  show them lost. `station_status.corrections` shows the freshness per MFCMU.

## Manual extracts and page conventions

Structured extracts (read-only, outside this skill; open them by path):

- `references/manuals/structured/b1500a-command-parameters.md`: channel numbers, modes, FMT, status/channel/type
  codes, status byte, ranging, timing.
- `references/manuals/structured/b1500a-command-summary.yaml`: command lookup with PDF pages.
- `references/manuals/structured/b1500a-error-codes.yaml`: error codes (partial, sampled).
- `references/manuals/structured/b1500a-initial-settings.md`: reset defaults (Table 2-13).
- `references/manuals/structured/b1530a-*`: WGFMU library, timing and errors (knowledge 10).

"PDF N" is the physical 1-based page of the PDF; printed pages look like `4-62`. For PG chapter 4,
PDF = printed + 318 (see `references/manuals/b1500a-programming-guide-index.md`).
