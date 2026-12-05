---
domain: 02b-smu-modes
maturity: seed
sources:
  - "B1500 Series Programming Guide Ed. 15 (PG), pages cited inline"
  - src/b1500_test_agent/catalog/kinds (smu_sampling, smu_pulsed, smu_search, stress_measure)
  - src/b1500_test_agent/analysis/floor.py (zero_floor)
  - src/b1500_test_agent/driver/flex/smu.py (FL, SSR, AZ, AV, RM, WNCC)
  - src/b1500_test_agent/driver/flex/qscv.py, catalog/kinds/smu_qscv.py (QSCV MM 13)
last_reviewed: null
---
<!-- GENERATED from .agents/skills by b1500 dev sync-harness; edit the source -->

# SMU measurement modes, conditioning and long runs (knowledge domain 2b)

The SMU modes beyond the staircase, the zero-check floor, the conditioning settings and long SMU runs. Module
table, channel numbering, status letters, integration and ranging, cleanup and errors stay in
[02](02-b1500-instrument.md). PDF page numbers are physical PDF pages.

Contents: [Sampling MM 10](#sampling-measurement-mm-10) · [Pulsed](#pulsed-measurements-mm-3-4-5-27-28) ·
[Search](#search-measurements-mm-9-14-15) · [QSCV MM 13](#quasi-static-c-v-mm-13) ·
[Zero check floor](#zero-check-floor) ·
[Conditioning](#smu-output-conditioning) · [Long runs](#long-smu-runs)

## Sampling measurement MM 10

Kind `smu_sampling` (recipes `mosfet.id_t_sampling`, `generic.smu_sampling`, `reliability.tddb_cvs`); PG sampling
measurements PG p112-114 (2-24), `MT` PG p474-476 (4-156).

- On the trigger the synchronous sources (`MV`/`MI`) force their base value, `hold_base` later their bias value (the
  time origin, `t_s = 0`), `hold_bias` later the first sample; then one sample per `interval` (2 ms to 65 s in 1 ms
  steps; 0.1 ms to 2 ms linear only; PG p474-475 (4-156)). DC sources (`DV`/`DI`) are set before the trigger and keep
  their level.
- Each sample carries its sampling index (`FMT 1,1`) and, with `TSC 1`, a time stamp per channel (time since `TSR`);
  `t_s` comes from the stamps. A sample that would start while the channels are busy is skipped (index gap).
- `MSC 2,2`: compliance of any channel, overflow or oscillation stops the sampling at once (later data read
  `199.999E+99`, dropped from the table) and the sources go to their base value; a normal end keeps the bias.
- Runs with more than 60 s of linear sampling are chains of 25 s blocks: continuation blocks hold the stress
  (base = bias) and the time stamps run on, so `t_s` stays exact; each block is a checkpoint (progress, cancel).

## Pulsed measurements MM 3 4 5 27 28

Kind `smu_pulsed` (card `smu-pulsed-iv`); PG p93-105 (2-5), `PT` PG p486-487 (4-168), `MCPT` PG p464 (4-146).

- A pulse source sits at its base, pulses to its peak for `width` once per `period` and returns to base; the
  measurement (pulsed ADC, `AIT 2,3,<time>`) ends with the pulse. MM 3: one pulse, one reading; MM 4: one pulse per
  step of a `PWV` pulsed sweep; MM 5: a `WV`/`WI` staircase with one `PV` pulse per step; MM 27/28: up to ten
  channels pulse together (`MCPNX` bias, `MCPWNX` sweep, `WNX` staircase) and measure in parallel.
- HR/MP/HPSMU: width 500 us-2 s in 100 us steps, period 5 ms-5 s with period >= width + 2 ms (10 ms above 100 ms)
  (PG p486-487 (4-168) "PT"); no delay, one common width (R-PULSE-01, PG p462 (4-144), Table 4-27); MM 4/5 sweep
  linearly only (error 226, PG p579 (5-7)).
- Auto ranging in a pulsed measurement means the compliance range (PG p337 (4-19)): set a tight compliance or
  `irange` for small pulsed currents. A pulse far shorter than the thermal time constant reads the device cold.

## Search measurements MM 9 14 15

Kind `smu_search` (cards `smu-search`, `tddb-bdv`); PG p108-111 (2-20), p106-107 (2-18). One `XE`, one result.
- Linear (`LSV`) steps, binary (`BSV`) halves its change until the monitor (`LGI`/`BGI`) meets the target: result
  `Data_search` (value forced there), `Data_sense`; `G` not in range, `S` aborted; binary cautious never forces stop.
- Quasi-pulsed (`BDV`): ramps until the source hits its compliance (breakdown, `C`) and reads the voltage there; it
  needs a 10 V change from start before the compliance (else `S`, PG p53 (1-33)): thin films use a linear ramp.

## Quasi-static C-V MM 13

Kind `smu_qscv` (recipe `moscap.qscv`, card `moscap-dit`); PG p115-117 (2-27), example PG p241-245 (3-61).
- The `QSV` SMU sweeps start -> stop (start and stop not measured); per step it moves `cvoltage` around the step
  voltage over `cinteg` and integrates the charge, with the leakage measured before and after (`linteg`): `C = (I -
  Leak) cinteg / (V - V0)` (`QSL 1,1`). A step equal to cvoltage joins the transitions (PG p116 (2-28)).
- `QSR` is a fixed range (10 pA..1 uA, PG p496 (4-178); an MPSMU from 1 nA without an ASU, PG p337 (4-19)) for
  the charge current `C cvoltage / cinteg` plus the leakage; `QSM 2` stops at compliance, overflow or oscillation
  (error 242, PG p580 (5-8); dummy data). `QSZ 2` measures the path offset with the probes lifted
  (`physical_setup`), `QSZ 1` subtracts it (PG p499 (4-181)); `QSO` (smart operation) stays off.
- The run's `kind_result` keeps `offset_f` (offset run) and `leakage_max_a` (largest |leakage| of the sweep): the
  bring-up L6 checks compare them with the stage's provisional criteria (offset below 5 pF; leakage small against
  the charge current `C cvoltage / cinteg`, below 1 nA provisionally), not with general limits.
- Through an SCUU (`SSP 7,3`) the same landing then gives the MFCMU C-V: [08](08-capacitance-cv.md#quasi-static-c-v).

## Zero check floor

Implemented (`zero_floor`, M7; recipe `system.zero_check`; the definition shared with
`src/b1500_test_agent/analysis/floor.py`, kept here next to the ranging because the analysis file is at its line
budget).

- Every SMU at 0 V, terminals open: per measured current and range label (`<role>_range`) the offset = mean and the
  floor = sample standard deviation of the trusted readings (3 significant digits). One result per role:
  `<role>_floor` = floor on its lowest range; `fit` = the floor of every range (`10pA`, `1nA` ...), `offset` (lowest
  range) and `max_abs_offset`. Options `max_floor_a`, `max_offset_a` give `pass`/`fail`. C/T readings at 0 V are
  excluded and warned: the terminal is not open. Trust classes as in
  [06](06-analysis-extraction.md#run-table-and-trust-classes).

## SMU output conditioning

No recipe changes `TM`, `RM`, `AV`, `AZ`, `FL`, `SSR`, `PAD`, `HSS`, `WAT` or `WNCC`: at the start of every run
`apply_settings` (`driver/ops/smu.py`) writes their initial values (PG p180 (2-92) Table 2-13), the first lines of
every plan's FLEX preview, in this order: `TM 1` (PG p536 (4-218), measurements start on `XE`), `AZ 0`, `PAD 0`
(PG p482 (4-164), no parallel measurement), `HSS 0` (PG p438 (4-120), normal response; only with an HP/MP/HRSMU),
`WAT 1,1,0` and `WAT 2,1,0` (PG p548 (4-230), SMU source and measurement wait time N = 1, offset 0; `WAT 3,1,0`
with an MFCMU), `SSR ch,0` on channels with a series resistor, `RM ch,1` and `FL 0` on the SMUs.

- `FL mode[,ch...]` (PG p436 (4-118) "FL"): SMU output filter, initial **disconnected** (0) on the B1500; connected it
  removes spikes and overshoot but slows the source. Never sent to "all channels" by the driver.
- `SSR ch,mode` (PG p521 (4-203) "SSR"): about 1 MOhm series resistor, initial disconnected; the set voltage then
  divides between it and the DUT. Not with an ASU, HCSMU, HVSMU or MCSMU; with the output on it forces 0 V for a
  moment. The simulator keeps the setting but not the divider.
- `AZ mode` (PG p363 (4-45) "AZ"): ADC zero (offset cancel) of the high-resolution ADC, initial off; on roughly
  doubles the integration time (the simulator models that) and helps low-voltage readings.
- `AV number[,mode]` (PG p362 (4-44) "AV"): high-speed ADC averaging (1-1023 samples, or -1..-100 PLC); the kinds
  set the same ADC with `AIT` presets instead.
- `RM ch,mode[,rate]` (PG p502 (4-184) "RM"): auto-range operation of a current measurement: 1 (initial), 2 (range up
  after a reading above range x rate/100), 3 (also down below range x rate/1000); rate 11-100, default 50.
- Never changed from the initial value: parallel measurement (`PAD`), response mode (`HSS`), the wait-time factor
  (`WAT`), trigger mode (`TM`). Out of scope: high-speed spot (`TI`/`TV`), timer-start sources (`TDV`/`TDI`),
  signal monitor (`DSMPL*`), the HRSMU PLC operation type (`AITM`), HV/HC units and expanders.

## Long SMU runs

- A plan above `max_sync_run_s` (300 s) runs asynchronously: `run_plan`/`run_confirmed_plan` returns `running`,
  `get_run(include=[progress])` follows it, `safe_shutdown` (any process, also `uv run b1500 shutdown`) cancels it at
  the next checkpoint (outcome `cancelled`, verified cleanup, rows so far in `partial.csv`); above
  `long_run_confirm_s` (600 s) the plan needs `long_run` consent.
- Sampling runs and stress holds are chains of MM 10 blocks of at most 25 s (one checkpoint each, the time stamps run
  on); a hold forces the stress level with one monitor sample per block (`stress_measure`, card
  `bti-stress-measure`).
- Asynchronous runs send `CM 0` first and the cleanup restores the auto-calibration state read by `*LRN? 31`
  (R-CAL-02): auto-calibration starts once every SMU output has been off for 30 min and needs open terminals
  (PG p379 (4-61)), and a long run can hold the outputs off that long with the probes landed (retention waits); a
  job that may leave the device connected should disable it (PG p79 (1-59)).
- A killed server (codex-cli ends it at every headless turn end; on Windows a closed harness session counts as
  one until bring-up L10 shows otherwise) leaves the outputs and `CM 0` as they were until the next transaction on
  that instrument: it finds the instrument's in-flight marker (`station_status`: `interrupted_run`), runs the
  recovery cleanup (`AB`, `DZ`, `CL`, verify), restores auto-calibration from the marker and finalizes the run
  `aborted` (bring-up drill: L9; skill `b1500-debug`, runbook `async-run-interrupted`). An unverified cleanup or
  recovery latches the fault and leaves `CM 0`; after the human clears the latch, the next verified run restores
  auto-calibration.
