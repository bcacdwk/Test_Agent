---
stage: L8
title: WGFMU and RSU - library session, self-test and self-calibration, DC into a known resistor through the RSU, fast versus DC Id-Vg, the lab waveform rerun, RTN and LFN records, FeCap PUND, fast FeFET program/read
recipes: [system.wgfmu_self_test, system.wgfmu_self_cal, wgfmu.dc_spot, wgfmu.pulsed_iv, wgfmu.fast_iv, wgfmu.pulse_train, wgfmu.custom_waveform, wgfmu.custom_waveform_2t, wgfmu.rtn, wgfmu.lfn, fecap.pund, fefet.fast_program_read]
checks:
  - {id: session_probe, quantity: wgfmu_session, reference: 'doctor --probe --wgfmu-session at the start of L8', text: 'PASS: the library lists 201 and 202, idle, session closed again'}
  - {id: lock_cycle, quantity: lock_cycle, reference: 'audit of every L8 run (checkpoints wgfmu_phase, wgfmu_phase_end)', text: 'FLEX lock released before and taken back after every WGFMU phase; no BusLocked'}
  - {id: rsu_vmonitor, quantity: rsu_vmonitor, reference: 'oscilloscope (high impedance) on the RSU201 V Monitor (WG p20 (1-8))', text: 'the waveform during a run, 0 V after it (RSU back on its SMU path)'}
  - {id: pg_level, quantity: pg_level, unit: V, reference: 'oscilloscope on the RSU201 V Monitor during wgfmu.pulse_train with gate_mode pg (WG p20 (1-8))', text: 'level recorded against vg_peak on the insulated gate'}
  - {id: no_fw_errors, quantity: library_errors, reference: 'wgfmu_call errors in the audit of every L8 run; kind_result.wgfmu_warnings', text: 'no 30xx/33xx firmware code (module, RSU, memory, setup); every library warning explained'}
  - {id: smu_bias_held, quantity: smu_bias_held, reference: 'wgfmu.pulsed_iv on mosfet-wgfmu-body at vb 0 and at a body bias of the L4 body_effect run', text: 'the shift between the two curves as the L4 body_effect predicts: the SMU bias, set after the phase''s initialize, held through the executions'}
  - {id: pund_rate, quantity: pund_rate, reference: 'Vc of fecap.pund at its default and two other rise values (knowledge 04: faster ramps raise the apparent Ec)', text: 'Vc per rise recorded'}
  - {id: wgfmu_self_test_result, recipe: system.wgfmu_self_test, quantity: result, method: kind_result, reference: 'library self-test result (0 = pass)', tolerance: {max_abs: 0.5}, text: 'result 0, no failed unit'}
  - {id: wgfmu_self_test_cleanup, recipe: system.wgfmu_self_test, quantity: cleanup, reference: run manifests, text: 'verified: lop; session closed, FLEX relocked'}
  - {id: wgfmu_self_cal_result, recipe: system.wgfmu_self_cal, quantity: result, method: kind_result, reference: 'library self-calibration result (0 = pass)', tolerance: {max_abs: 0.5}, text: 'result 0, no failed unit'}
  - {id: wgfmu_self_cal_cleanup, recipe: system.wgfmu_self_cal, quantity: cleanup, reference: run manifests, text: 'verified: lop; session closed, FLEX relocked'}
  - {id: r_wgfmu, recipe: wgfmu.dc_spot, quantity: resistance, method: resistance, unit: Ohm, reference: 'DMM reading of the 100 kOhm standard (L2 r_dmm)', tolerance: {rel: 0.03}, text: 'I(R) through the RSU: +-3 % vs DMM'}
  - {id: dc_spot_cleanup, recipe: wgfmu.dc_spot, quantity: cleanup, reference: run manifests, text: 'verified: lop; every WGFMU channel disconnected, RSUs at rest'}
  - {id: pulsed_vs_dc, recipe: wgfmu.pulsed_iv, quantity: pulsed_over_dc, method: pulsed_vs_dc, unit: '1', reference: 'mosfet.idvg on mosfet-4t through the RSU SMU inputs, same vd (options.reference_run)', text: 'recorded and explained: about 1 at 1 % duty; a difference has a named cause'}
  - {id: pulsed_cleanup, recipe: wgfmu.pulsed_iv, quantity: cleanup, reference: run manifests, text: 'verified: lop; every WGFMU channel disconnected, RSUs at rest'}
  - {id: fast_iv_gm, recipe: wgfmu.fast_iv, quantity: gm_max, method: gm_max, unit: S, reference: 'gm_max of the DC reference Id-Vg (same vd)', text: recorded (up and down ramp; fast hysteresis)}
  - {id: fast_iv_cleanup, recipe: wgfmu.fast_iv, quantity: cleanup, reference: run manifests, text: 'verified: lop; every WGFMU channel disconnected, RSUs at rest'}
  - {id: train_plateau, recipe: wgfmu.pulse_train, quantity: plateau_current, method: pulse_plateau, unit: A, reference: 'the pulsed_iv plateau at the same gate level', text: recorded (drift over the train)}
  - {id: train_cleanup, recipe: wgfmu.pulse_train, quantity: cleanup, reference: run manifests, text: 'verified: lop; every WGFMU channel disconnected, RSUs at rest'}
  - {id: lwp_values, recipe: wgfmu.custom_waveform, quantity: values, method: kind_result, reference: 'the lab''s own run of the same CSV files (lwp/1530), if any; the committed sample: gate rows of lwp/1530/ch1_wave_pt.csv, drain and events synthetic (2 x 55,200 values)', text: 'every event value read back, as many as the events define'}
  - {id: custom_cleanup, recipe: wgfmu.custom_waveform, quantity: cleanup, reference: run manifests, text: 'verified: lop; every WGFMU channel disconnected, RSUs at rest'}
  - {id: r_2t, recipe: wgfmu.custom_waveform_2t, quantity: resistance, method: resistance, unit: Ohm, reference: 'r_wgfmu of wgfmu.dc_spot on the same landing (agent step 3)', text: 'recorded next to r_wgfmu (no tolerance of its own)'}
  - {id: custom_2t_cleanup, recipe: wgfmu.custom_waveform_2t, quantity: cleanup, reference: run manifests, text: 'verified: lop; every WGFMU channel disconnected, RSUs at rest'}
  - {id: rtn_tau_c, recipe: wgfmu.rtn, quantity: tau_c, method: rtn_levels, unit: s, reference: 'lab RTN data of the device, if any', text: recorded with tau_e and delta_i_rel (at least 200 transitions)}
  - {id: rtn_cleanup, recipe: wgfmu.rtn, quantity: cleanup, reference: run manifests, text: 'verified: lop; every WGFMU channel disconnected, RSUs at rest'}
  - {id: lfn_gamma, recipe: wgfmu.lfn, quantity: gamma, method: psd_welch, unit: '1', reference: 'the lab''s LFN program (lwp/1530/LFN_noise_meas.cpp) rerun on the same device, if the owner has a record', text: recorded with the PSD at f_ref}
  - {id: lfn_cleanup, recipe: wgfmu.lfn, quantity: cleanup, reference: run manifests, text: 'verified: lop; every WGFMU channel disconnected, RSUs at rest'}
  - {id: pund_pr, recipe: fecap.pund, quantity: pr, method: pund_polarization, unit: uC/cm^2, reference: 'lab P-V data of the film, if any', text: 'recorded with Ps, Ec and the window'}
  - {id: pund_vc, recipe: fecap.pund, quantity: vc, method: pund_polarization, unit: V, reference: 'recorded (L6 runs later: its butterfly_vc is compared with this value)', text: recorded}
  - {id: pund_cleanup, recipe: fecap.pund, quantity: cleanup, reference: run manifests, text: 'verified: lop; every WGFMU channel disconnected, RSUs at rest'}
  - {id: fast_mw, recipe: fefet.fast_program_read, quantity: memory_window, method: memory_window_pulse, unit: V, reference: 'pulse_mw of fefet.pulse_write_read at L7 (same FeFET)', text: 'same sign as the L7 pulse MW; ratio recorded'}
  - {id: fast_pr_cleanup, recipe: fefet.fast_program_read, quantity: cleanup, reference: run manifests, text: 'verified: lop; every WGFMU channel disconnected, RSUs at rest'}
version: 3
---
<!-- GENERATED from .agents/skills by b1500 dev sync-harness; edit the source -->

# L8 - WGFMU and RSU

The B1530A WGFMU and its RSUs through the library: self-test and self-calibration, DC and a two-terminal waveform into
the 100 kOhm standard (`wgfmu-custom-waveform-2t`), the L4 MOSFET (pulsed vs DC, fast ramp, pulse train, lab waveforms,
RTN/LFN: `wgfmu-pulsed-iv`, `wgfmu-custom-waveform`, `wgfmu-rtn-noise`), a FeCap PUND (`fecap-pund`), the L7 FeFET's
fast program/read. No compliance: the guard checks every vector (R-WG-02). Endurance PUND, fast BTI: L9.

## 1. Preconditions

- The earlier stages' steps passed or deferred (`uv run b1500 bringup next` names this stage, after L7); L0's
  `wgfmu_library` and `wgfmu_session` PASS (the x64 library); `station_status` clean: no fault, no run, RSUs at rest.
- The 100 kOhm standard with its DMM reading (L2), the L4 MOSFET (EasyEXPERT reference), a FeCap with area and
  thickness known (DUT profile reviewed: pulse envelope, `geometry`), the L7 FeFET; an oscilloscope if available.

## 2. Physical steps (human)

1. RSUs on WGFMU 201/202 since S0: cable SMU4/SMU3 Force to the From SMU inputs, RSU outputs open (WG p20 (1-8)); name
   which SMU feeds which RSU, adopt the reviewed proposal (or the agent on your word, `--by NAME`): `uv run b1500 config
   adopt work/bringup/station.proposed.yaml --as station`. SMU4/SMU3 then take at most +-25 V, 100 mA (R-RSU-01).
2. Lift the probes (RSU outputs open) for agent step 2; confirm in chat.
3. Land the 100 kOhm standard from the RSU201 output to ground (`resistor-wgfmu`; agent steps 3, 13, 12); confirm.
4. Land the L4 MOSFET: gate RSU201, drain RSU202, source GNDU (pin map `mosfet-wgfmu`; through the RSU SMU paths the
   same landing is `mosfet-4t`); a scope on the RSU201 V Monitor if you have one (`rsu_vmonitor`, `pg_level`). For
   the lab's own waveforms copy the CSV files to `work/waveforms/` and name them in chat.
5. After agent step 6: move the MOSFET's bulk to SMU5 as at L4 (pin map `mosfet-wgfmu-body`, adopted); confirm.
6. Land the FeCap: top RSU201, bottom RSU202 (pin map `fecap-wgfmu`, DUT profile with area and thickness); confirm.
7. Land the L7 FeFET with gate RSU201, drain RSU202, source GNDU (pin map `fefet-wgfmu`); confirm.

## 3. Agent steps

1. `uv run b1500 bringup status`; `station_status`; `uv run b1500 doctor --probe --wgfmu-session` (`session_probe`).
   Wiring of step 1: `uv run b1500 bringup propose-station`; in `work/bringup/station.proposed.yaml` give each RSU its
   `smu` input and `rest: smu` (WG p19 (1-7)), or delete the `smu` side of one with no SMU (a `null` makes R-RSU-01
   block SMU plans above +-25 V); show the diff, hand the adoption over, stop.
2. Open terminals (`open-smus`): validate `system.wgfmu_self_test`, then `system.wgfmu_self_cal` (`system_self_test`,
   `system_self_cal`, `first_hw_run`), summary and the open-terminal question, stop; run after consent: failed units.
3. `wgfmu.dc_spot` on `resistor-wgfmu`, DUT `resistor-generic`, card params, `samples: 10`: `resistance` vs the DMM.
4. DC reference: `mosfet.idvg` on `mosfet-4t` (DUT `nmos-wgfmu`; vd 1 V, vg 0 to 2 V in 21 points, as the pulsed plan),
   then `wgfmu.pulsed_iv` on `mosfet-wgfmu` (card example) and `analyze_run(run, "pulsed_vs_dc", {reference_run: <DC
   run>})`; explain any difference (knowledge 10). Then `wgfmu.fast_iv` (`gm_max`) and `wgfmu.pulse_train`
   (`pulse_plateau`; card example), once more with `gate_mode: pg` while the human reads the V Monitor (`pg_level`).
5. `wgfmu.custom_waveform`: the human's CSV files from `work/waveforms/` (`adhoc_recipe`) or the committed sample;
   compare `kind_result.values` and the shapes with the lab's own run of the same files, if the owner has one; from the
   first run's `t_s`: averaging-window start (WG p111 (4-41)) or centre (WG p126 (4-56)) (`t_convention`).
6. `wgfmu.rtn`, then `wgfmu.lfn` (card examples; a short `points` first): `rtn_levels`, `psd_welch`.
7. Bias through the phase (physical step 5): `wgfmu.pulsed_iv` on `mosfet-wgfmu-body` at `vb` 0 and at a body bias of
   L4's `mosfet.body_effect` run (consent each); the phase sets the bulk SMU after its `initialize` (WG Ex. 10's order):
   a shift as L4's `body_effect` predicts shows the bias held (`smu_bias_held`).
8. FeCap (physical step 6): `fecap.pund` on `fecap-wgfmu` (card example): `pund_polarization` (Pr, Ps, Ec, Vc); then
   at two other `rise` values inside the recipe's recommended range: Vc per ramp (`pund_rate`).
9. FeFET (physical step 7): `fefet.fast_program_read` on `fefet-wgfmu`: `memory_window_pulse` next to L7's MW.
10. After each run `get_run(run, include=[summary, audit])`: `wgfmu_phase` checkpoints (`lock_cycle`); library errors
    and warnings (`kind_result.wgfmu_warnings`, `wgfmu_warning_text`: `no_fw_errors`; two errors in one audit: both
    strings or one repeated, `geterror_order`); `done` before `completed` (`done_status`); no MCP run ended in a
    transport error (`stdio_clean`); the first cleanup's idle `abort` (a failure is "covered by initialize" when
    `initialize` and every `disconnect` succeed, which else latch) and step 1's `getStatus` (an error: INFO)
    (`idle_abort`). Report derived values, status counts, backend; last, `uv run b1500 doctor`: `local config` PASS.
11. Hardware: `uv run b1500 bringup capture H... H...` of one `wgfmu.dc_spot` and one `wgfmu.rtn` run, and of every
    L8 run whose audit holds library errors or warnings (their strings become fixtures), for the parser fixtures.
12. After step 13: `wgfmu.dc_spot` on `resistor-wgfmu` driven beyond full scale of the 1 uA, then of the 10 uA range
    (consent each); what those points read, with their status (`--observe wgfmu_overrange=<per range>`).
13. After step 3, same landing: `wgfmu.custom_waveform_2t` (card example, 0 to 0.1 V; `resistor-generic` allows 1 V),
    then `analyze_run(run, "resistance")`: R next to `r_wgfmu` (`r_2t`).

## 4. Expected values

| check | expected | tolerance | source |
|---|---|---|---|
| `session_probe` | library lists 201, 202; idle; closed again | PASS | `doctor --probe --wgfmu-session` |
| `lock_cycle`, `no_fw_errors` | lock released and retaken around each phase; no 30xx/33xx code; warnings explained | pass/fail | audit, `kind_result` |
| `rsu_vmonitor`, `pg_level` | waveform at the V Monitor during a run, 0 V after it; the PG level against `vg_peak` | pass/fail; recorded | oscilloscope |
| `smu_bias_held` | the body-biased pulsed curve shifted as L4's `body_effect` predicts | pass/fail | agent step 7 |
| `wgfmu_self_test_result`, `wgfmu_self_cal_result` | `kind_result.result` 0 through the library | 0 | WG p92 (4-22) "WGFMU_doSelfTest" |
| `r_wgfmu` | 100 kOhm standard through the RSU, 10 uA range, 10 readings per level | +-3 % of the DMM (design default; WG5 p24 (1-14): +-(0.1 % + 0.2 % of range) averaged) | `resistance` |
| `r_2t` | R of the two-terminal waveform run on the same landing, next to `r_wgfmu` | recorded | `resistance` |
| `pulsed_vs_dc` | pulsed/DC Id at 1 % duty (no self-heating, few traps) | recorded, explained | `pulsed_vs_dc` |
| `lwp_values` | every event value read back (committed sample: 2 x 55,200; its drain and events are synthetic) | as the events define | `kind_result` |
| `fast_iv_gm`, `train_plateau`, `rtn_tau_c`, `lfn_gamma` | fast ramp gm; plateau current over the train; trap times; 1/f exponent near 1 | recorded | `gm_max`, `pulse_plateau`, `rtn_levels`, `psd_welch` |
| `pund_pr`, `pund_vc`, `pund_rate`, `fast_mw` | Pr, Vc (and Ps, Ec) of the PUND; Vc per `rise` (L6's butterfly comes later); fast program/read MW, same sign as L7 | recorded | `pund_polarization`, `memory_window_pulse` |
| `wgfmu_self_test_cleanup`, `wgfmu_self_cal_cleanup`, `dc_spot_cleanup`, `pulsed_cleanup`, `fast_iv_cleanup`, `train_cleanup`, `custom_cleanup`, `custom_2t_cleanup`, `rtn_cleanup`, `lfn_cleanup`, `pund_cleanup`, `fast_pr_cleanup` | every run verified, every channel disconnected, session closed | pass/fail | manifests |

- The records carry the library call times of the run audits: `wgfmu_self_test_s`, `wgfmu_self_cal_s`,
  `wgfmu_dc_read_s` and `wgfmu_readback_s_per_value` (the readback time of the long RTN/LFN records per value).
- TODO(verify)[L8.A2, L8.A3, L8.A4, L8.A5, L8.A6, L8.A7, L8.A8, L8.A10, L8.A11, L8.A12, L8.A13]: the released FLEX lock
  suffices for the library session and relocks clean (else `settings.wgfmu.flex_during_phase: close`); an SMU bias set
  after `initialize` holds through the executions (`smu_bias_held`); the time stamps (`t_convention`); an idle `abort`
  and a channel-less `getStatus` (`idle_abort`); `getError` pops its string (`geterror_order`); a two-terminal waveform
  reads the standard (`r_2t`); the RSU SMU path reaches the DUT; an accepted `disconnect` opened the RSU relay; the
  library's error and warning formats (captured); 3307 vs 3304 above 2,048 vectors; noise and bandwidth with the real
  cables; `gate_mode: pg` puts the set level on the open gate (`pg_level`); fast-IV timing; RTN statistics behind the
  `wgfmu.rtn` defaults; the film's apparent Ec against the ramp rate (`pund_rate`); an over-range reading
  (`wgfmu_overrange`); `done` before `completed` (`done_status`); no library output on the server's stdio
  (`stdio_clean`). The WGFMU state after a FLEX device clear is unobservable: the phase exit always resets it.

## 5. Abort criteria

- A 3000 (module) or 3001 (RSU) code (WG p152 (4-82)), any 30xx code twice, a phase that does not relock (`BusLocked`),
  a cleanup not verified, a level on the V Monitor after a run, `r_wgfmu` off by more than 10 %, status `V` on every
  point of a read (runbooks `wgfmu-library-error`, `wgfmu-rsu-route`, `wgfmu-range-overflow`, `wgfmu-memory-budget`).
- On any of them: `safe_shutdown(reason)`, report, skill `b1500-debug`, wait for the human; never raise a limit, never
  touch the library yourself (no script, no `config/local` edit).

## 6. Record

- Hardware: one record per recipe (`uv run b1500 bringup record L8 --run H... --operator NAME`; `--reference
  r_wgfmu=<DMM Ohm>`, `r_2t=<r_wgfmu Ohm>`, `fast_mw=<L7 pulse MW>`) and the stage record (`--recipe` omitted, `--probe
  latest`, the runs of steps 2 to 4; the human adds `rsu_vmonitor`, `pg_level`, `lock_cycle`, `no_fw_errors`,
  `smu_bias_held`, `pund_rate`), reviewed by the human into `validation/hw/` (stage-l8, 12 recipes).
- Simulator rehearsal (scenarios `resistor_100k`, `nmos_wgfmu`, `nmos_rtn`, `fecap_basic`, `fefet_lab`): no record
  from `S...` runs; say which records hardware drafts.
