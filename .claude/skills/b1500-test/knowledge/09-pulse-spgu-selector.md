---
domain: 09-pulse-spgu-selector
maturity: seed
sources:
  - "B1500 Programming Guide Ed. 15 (PG), PDF pages cited inline"
  - lwp/matlab_B1500/lib/SPGU_pulse.m, test_SPGU.m (ERMOD 1, ERSSP p,2, SIM 0, SPRM, SPPER, SER, SPM, SPT, SPV, SPUPD, SRP, SPST? polling)
  - src/b1500_test_agent/models/spgu.py, driver/ops/spgu.py, catalog/kinds/spgu_train.py, catalog/blocks.py spgu_burst
  - src/b1500_test_agent/catalog/kinds/pulse_read.py, pulse_sources.py, catalog/blocks.py smu_pulse_burst, analysis/nvm.py
  - skill b1500-bringup stages/l7-spgu-selector.md
last_reviewed: null
---
<!-- GENERATED from .agents/skills by b1500 dev sync-harness; edit the source -->

# Pulses, HV-SPGU and the selector (knowledge domain 9)

How the kernel puts pulse trains and arbitrary linear waveforms on a pad with the HV-SPGU (B1525A), why the level at
the pad depends on the declared load, and what bounds every output. Routing through the 16440A selector is
[11 switching and routing](11-switching-routing.md); program/erase and read sequences are kind `pulse_read`
([Program and read](#program-and-read)).

## HV-SPGU output and the SER load

- Two channels per module (`101`, `102` in slot 1). 50 Ohm output, **no compliance**: 0 to +-40 V into an open
  load, +-20 V into 50 Ohm (PG p141 (2-53) "SPGU"). Nothing limits the current but the source and load resistances.
- The output level is adjusted to the load the channel is told it drives, `SER` (0.1 Ohm to 1 MOhm, initial 50 Ohm;
  PG p507 (4-189) "SER"). A load `R` sees `V_set (SER + 50) / SER x R / (R + 50)`: the set level when `SER` = `R`,
  **twice the set level on an open load at SER 50 Ohm**. A gate or a capacitor is an open load: declare `SER` 1 MOhm
  (`load_ohm`), then the pad sees the set level (x 1.00005).
- Short-circuit current behind the terminal's series resistance: `V_open / (50 + min_series_ohm)`; 4 V open gives
  0.08 A into a short. A DUT terminal declared `impedance: high_z` makes this an accepted residual the plan summary
  shows (`Isc<=0.08 A residual`); otherwise it must stay within the hard current limit (R-SPGU-01).
- `CORRSER?` measures the load during one pulse (PG p386 (4-68) "CORRSER?"); the kernel never sends it (manual fact
  only): it needs a load of 40 Ohm to at most 5 kOhm (PG p142 (2-54)), so bring-up L7 checks pulses into a known
  1 MOhm load on a scope instead.

## PG pulse trains

- One pulse period for every channel (`SPPER`, 20 ns to 10 s on a 10 ns grid; PG p512 (4-194)). Per channel one pulse
  source (two-level) or the sum of two (three-level: e.g. +4 V then -4 V within one period; PG p146 (2-58)). Per
  source: delay, width, leading and trailing time (`SPT`), base and peak (`SPV`).
- Timing limits (R-PULSE-01): width >= leading / 0.8; period >= delay + width + trailing / 0.8 (errors 2111/2112,
  PG p591-592 (5-19)); transitions 8 ns to 0.4 s, levels on 1 mV (UG p76 (2-36)).
- SPT width: start of the leading edge to start of the trailing edge (PG p145 (2-57), Fig. 2-31); with equal edges
  it equals the FWHM; time at the full level = width − lead/0.8, where lead is the 10-90 % time (error 2111,
  PG p591 (5-19)). A recipe's `width` for an SPGU role is this value, sent unchanged; at width = lead/0.8 the pulse
  is a triangle.
- Every output is bounded: `SPRM 1,count` (1 to 1,000,000 pulses) or `SPRM 2,duration` (PG p512 (4-194) "SPRM").
  Free run (`SPRM 0`, the power-on setting) is never built; a recipe picks `bound: count|duration`.
- Recipe `spgu.pulse_train` (card `spgu/spgu-pulse-train`): one gate, 2- or 3-level, count or duration. The guard
  view of a three-level channel is one train: base = sum of bases, level = the largest magnitude, width = the union of
  both windows; the summary lists every level (`0->-4..4 V`).

## ALWG waveforms

- `SIM 1`: per channel up to 512 patterns of linear vectors (level reached over an incremental time on the 10 ns
  grid, at most 1024 - patterns vectors), one sequence of `(pattern, repeat)` shared by all channels
  (PG p147-150 (2-59) "ALWG"). 50 ns setup delay between different patterns. Bounded by sequences (`count`) or
  `duration`.
- Recipe `spgu.alwg_sequence`: one pattern (`levels`, `times`, `v_initial`), `repeat` per sequence. Recipe default
  (an example waveform, not a program/erase level for any device): a bipolar pair (+4 V and -4 V, 1 us each, 100 ns
  ramps, 10 us at 0 V after each).
- Guard view: the time away from the initial level per sequence is the width, the sequence period the period; the
  pulse count of the summary counts sequences.

## Running a train

1. `SPST?` must read 0 (no output left running by an earlier program).
2. Phase `pulse`: a gate on a selector output is switched to PGU (`ERMOD 1`, `ERSSP p,2`), read back.
3. `CN` of the SPGU channel(s) (and the SMUs of a read); setup `SIM`, `SPRM`, `SPPER`, `SER`, `SPM`, `SPT`, `SPV`,
   `ODSW`, `STGP` (or `ALW`/`ALS` blocks), each channel checked by the guard first; `SPUPD` (the base level appears),
   `ERRX?` drain, `SRP`.
4. `SPST?` polls (every 0.1-1 s, abort checks between) until 0 at the end of the count or duration
   (PG p142 (2-54) "SPST?"). Fallback: still 1 after the planned time plus 2 s (or 5 %) -> `SPP`, verified
   by `SPST?` 0, counted in `kind_result.spp_fallbacks`; a fault latches if it will not stop.
5. `ERRX?` drain; phase `rest` (selector back to open, read back); the cleanup (`SPP` if active, `DZ`, routes to
   rest, `CL`, verify `SPST?` 0 and every selector port) runs whatever happened.

## Readings during a train

- A recipe with SMU roles (`bias_v`, `ground`, `measure_only`) reads them with spot measurements while each train
  runs: `settle` after `SRP`, then `samples` readings; `SPST?` must still read 1 afterwards, else the run fails
  (raise `duration`). Every train must last at least `settle + 2 x samples x read time + 50 ms`.
- An SMU integrates over many periods: it reads the time average of its terminal current over the train, plus any DC
  current the train pumps (charge pumping, [05](05-reliability-defects.md#charge-pumping)).
- Grids: a `float_list` base level (one pgu role) and a `float_list` frequency give one train per point, base outer.

## Guard and rules

- `OutputGuard.check_pulse` at every setup, start and `SER` change: the open-load level at the DUT, width, duty,
  pulses and on-time per start inside the channel's pulse envelope (built from the plan's trains).
- R-PULSE-01: every stored SPGU program inside the module spec (timing, levels, counts, ALWG vectors); R-PULSE-02:
  the DUT terminal declares a `pulse` envelope (missing -> blocked; outside -> `dut_envelope`); R-PULSE-03: above the
  policy soft bands (5 V at the DUT, 10,000 pulses per run, 60 s of pulse time (programmed width), duty 0.5) ->
  `soft_pulse`.
- R-SPGU-01: `SER` = the recipe's `load_ohm`; open-load level within 40 V, the hard limit and the DUT's pulse
  `max_abs_v`; **a `high_z` terminal with `load_ohm` below 1 kOhm is blocked** (50 Ohm would double the level);
  short-circuit current within the hard limit unless `high_z` (then the residual in the summary).
- Summary form: `gate=SPGU1:101 via SEL1.OUT1 pulse 0->4 V 1 us x1000 @10 kHz SER 1 MOhm Isc<=0.08 A residual`.

## Program and read

Kind `pulse_read` (card `nvm/fefet-pulse-write-read`, recipes `fefet.pulse_write_read`,
`spgu.program_smu_read`): route -> pulse source -> route back -> read, per operation and cycle; no step language,
the recipe picks everything by parameters.

- **Roles.** One pulse role: `pgu` (HV-SPGU source), `pulse_v` (SMU pulse source; HR/MP/HPSMU widths 500 us to 2 s,
  PG p486 (4-168) "PT") or `wgfmu` (WGFMU source). Read
  roles are SMU roles (`sweep_v`, `bias_v`, `ground`, `measure_only`). The SMU that reads the pulsed gate is a second
  role on the same pad: `gate_read` with `terminal: gate`; pin map `fefet-sel` puts `gate` on `SEL1.OUT1`, so the
  PGU input carries the pulses and the SMU input the read (Force only through the selector: no Kelvin read there).
- **Operations.** `program` and `erase` levels (set levels, SER-adjusted), `width` (and `erase_width`), `period`,
  `count` pulses per operation (`width` per source: `pgu` the SPT width above; `wgfmu` the flat top at the level,
  edges outside it, so its FWHM is one edge longer; `pulse_v` the `PT` width, PG p486 (4-168), whose edge
  definition is not mapped here); `sequence` `erase_program` (erase, read, program, read), `program_erase`,
  `program` or `erase`; `cycles` repeats it; `initial_read` adds a reference read first. Every operation is a
  bounded SPGU output (`SPRM 1,count`) or `count` single SMU pulses (MM 3, one per `XE`; the pulse-end current is
  recorded in `kind_result`, a compliance stops the run).
- **Run per operation.** The read SMUs go to their pulse level (the gate read SMU to 0 V, a `bias_v` read role to
  its `pulse_bias`, falling levels first), phase `erase`/`program` (`ERMOD 1`, `ERSSP 0,2`, read back), the burst,
  phase `read` (`ERSSP 0,1`, read back), `settle`, the read (Id-Vg sweep or spot), checkpoint. At the end phase
  `rest` (`ERSSP 0,0`); the cleanup returns and verifies every selector output whatever happened.
- **Routes in the plan.** `validate_plan` `resolved.routes` lists them per phase, e.g. `erase: SEL1.OUT1->pgu`,
  `program: SEL1.OUT1->pgu`, `read: SEL1.OUT1->smu`, `rest: SEL1.OUT1->open`; the run's `kind_result.routes` logs
  every application with its cycle (`c1 erase SEL1.OUT1->pgu; c1 read SEL1.OUT1->smu; ...; end rest ...`).
- **Reads.** A read must not program the film: keep the read sweep well inside the device's coercive voltage, which
  comes from the owner's DUT profile (the example profile's 2.8 V and the recipe's -0.5 to 1.8 V read are example
  values, not a real device); single sweeps only. Table rows: `cycle` (0 = reference read) and `phase`
  (the operation the read follows: `program` or `erase`; `read` for the reference read).
- **Long plans** (many cycles, long pulses) run asynchronously with a checkpoint per read and per 10 s of pulse
  output; `safe_shutdown` cancels at the next checkpoint (selector back to rest, verified).
- **Schedules** (parameter `schedule`): `cycles` (above; endurance reads only at log-spaced or listed
  checkpoints, the cycles between run as three-level SPGU bursts, phase `cycling`: the first operation's pulse, the
  other half a `cycle_period` later, at most 1,000,000 periods per burst), `grid` (reset, then one pulse per
  amplitude x width point; ISPP: amplitudes cumulatively) and `retention` (each state written once, reads at log
  times with the SMUs holding 0 V in MM 10 blocks between them); `precycles` wake the film up first. Recipes
  `fefet.switching_kinetics`, `fefet.endurance`, `fefet.retention`
  ([04](04-ferroelectric-oxide.md#pulse-switching-kinetics)).
- **Analysis** `memory_window_pulse`: MW = mean Vth(after erase) - mean Vth(after program) of the Id-Vg reads
  ([06b](06b-analysis-time-pulse.md#program-read-memory-window)); spot reads give the read currents and their ratio.

## Simulator behaviour

- The level at the pad follows the SER divider exactly; `SPST?` reads 1 until the count or duration ends; pulses are
  50 %-width rectangles (edges only in the checks and in the charge-pumping energy window). Faults `spgu_no_stop`
  (ignores stops until an `SPP`) and `spgu_load_mismatch` (a different load than declared).
- An SMU reading while a train runs is the time average over one period plus the charge-pumping current of a MOSFET
  with interface traps (scenario `nmos_cv`); `MM 10` sampling still sees the static levels.
- A selector input recorded `null` in the station profile takes the scenario's cabling (rehearsal); on hardware it
  blocks until a human records it at L7.
