---
stage: L7
title: HV-SPGU and 16440A selector - selector map and wiring record, pulses into 1 MOhm, FeFET program/read against the dual sweep, switching kinetics, charge pumping
recipes: [system.selector_check, spgu.pulse_train, spgu.alwg_sequence, fefet.dual_sweep_mw, fefet.pulse_write_read, spgu.program_smu_read, fefet.switching_kinetics, mosfet.charge_pumping]
checks:
  - {id: selector_states, recipe: system.selector_check, quantity: states_verified, method: kind_result, reference: 'the plan''s steps: 4 per CH 1 output, 3 per CH 2 output (SEL p12 (6))', text: 'ERSSP? read back as set in every state (= the steps)'}
  - {id: selector_cleanup, recipe: system.selector_check, quantity: cleanup, reference: run manifests, text: 'verified: lop on every run, every selector output open'}
  - {id: relays_observed, quantity: relays_observed, reference: 'the human at the selectors (relay click, front-panel LED)', text: 'an LED change per step on every output; a relay click on every step but PGU on -> PGU open (semiconductor relay only, SEL p12 (6))'}
  - {id: erssp_negative, quantity: erssp_negative, reference: 'system.selector_check with the SEL1 control cable disconnected (recabled with the B1500A off, SEL p15 (9))', text: 'recorded: a read-back mismatch (ERSSP? reads the relays) or every state read back (the command only: residual)'}
  - {id: wiring_recorded, quantity: wiring_recorded, reference: 'config/local/station.yaml switches, adopted by the human or by the agent on their word (`--by`)', text: 'every selector input the pin maps use recorded (no null); certainty verified only after the scope check'}
  - {id: pulse_level_1meg, quantity: pulse_level_1meg, unit: V, reference: 'oscilloscope (10:1 probe) across the 1 MOhm load, SER 1 MOhm', text: 'peak = v_peak +-5 %'}
  - {id: pulse_level_ser50, quantity: pulse_level_ser50, unit: V, reference: 'oscilloscope across the 1 MOhm load, SER 50 Ohm (50 Ohm source, PG p142 (2-54); SER, PG p507 (4-189))', text: 'peak = 2 x v_peak +-5 % (open-load doubling)'}
  - {id: pulse_edges, quantity: pulse_edges, reference: 'oscilloscope (10:1 probe) across the 1 MOhm load', text: 'rise time, fall time and overshoot recorded'}
  - {id: relay_settle, quantity: relay_settle, reference: 'oscilloscope: the first pulse of each train, right after the route change', text: 'recorded: complete and at the level of the later pulses or not (the setup between the route change and the start outlasts the kernel''s settle wait, so it bounds no settle time)'}
  - {id: train_spst, recipe: spgu.pulse_train, quantity: spp_fallbacks, method: kind_result, reference: 'SPST? reads 0 at the end of the count', tolerance: {max_abs: 0.5}, text: '0 (every train ended by itself)'}
  - {id: train_waited, recipe: spgu.pulse_train, quantity: waited_s, method: kind_result, unit: s, reference: kind_result output_s_planned of the same run, text: recorded (planned output time plus polling)}
  - {id: train_early_end, recipe: spgu.pulse_train, quantity: early_ends, method: kind_result, reference: 'SPST? read 0 more than two polls before the planned output time (count x period or duration, PG p512 (4-194))', tolerance: {max_abs: 0.5}, text: '0 (no train ended before its planned time)'}
  - {id: train_cleanup, recipe: spgu.pulse_train, quantity: cleanup, reference: run manifests, text: 'verified: lop on every run, SPST? 0, selector at rest'}
  - {id: alwg_spst, recipe: spgu.alwg_sequence, quantity: spp_fallbacks, method: kind_result, reference: 'SPST? for ALWG sequences', tolerance: {max_abs: 0.5}, text: '0 (every sequence output ended by itself)'}
  - {id: alwg_cleanup, recipe: spgu.alwg_sequence, quantity: cleanup, reference: run manifests, text: 'verified: lop on every run, SPST? 0, selector at rest'}
  - {id: dual_sweep_mw, recipe: fefet.dual_sweep_mw, quantity: memory_window, method: memory_window, unit: V, reference: 'EasyEXPERT or lab loop of the same FeFET, if any', text: recorded (the DC reference of pulse_mw)}
  - {id: dual_sweep_cleanup, recipe: fefet.dual_sweep_mw, quantity: cleanup, reference: run manifests, text: 'verified: lop on every run'}
  - {id: read_window, quantity: read_window, reference: 'fefet.dual_sweep_mw confined to the read sweep of fefet.pulse_write_read, repeated (knowledge 04 read disturb)', text: 'minor-loop MW and the branch-Vth drift over the repeats recorded'}
  - {id: pulse_mw, recipe: fefet.pulse_write_read, quantity: memory_window, method: memory_window_pulse, unit: V, reference: 'dual_sweep_mw of the same FeFET (--reference pulse_mw=<V>)', tolerance: {rel: 0.2}, text: 'MW consistent with the dual sweep: same sign, +-20 % (provisional)'}
  - {id: pulse_routes, recipe: fefet.pulse_write_read, quantity: routes, method: kind_result, reference: 'the plan''s routes per phase', text: 'PGU before and SMU after every operation, rest at the end'}
  - {id: pulse_rw_cleanup, recipe: fefet.pulse_write_read, quantity: cleanup, reference: run manifests, text: 'verified: lop on every run, selector at rest'}
  - {id: spot_ratio, recipe: spgu.program_smu_read, quantity: current_ratio, method: memory_window_pulse, unit: '1', reference: 'the Id ratio of the pulse_mw reads at vg_read', text: 'recorded (|I(program)|/|I(erase)| of the reads, analysis nvm.py)'}
  - {id: spot_cleanup, recipe: spgu.program_smu_read, quantity: cleanup, reference: run manifests, text: 'verified: lop on every run, selector at rest'}
  - {id: kinetics_tau0, recipe: fefet.switching_kinetics, quantity: tau0, method: switching_kinetics_fit, unit: s, reference: 'lab switching data of the film, if any', text: recorded with beta and va (NLS fit)}
  - {id: kinetics_cleanup, recipe: fefet.switching_kinetics, quantity: cleanup, reference: run manifests, text: 'verified: lop on every run, selector at rest'}
  - {id: cp_qcp, recipe: mosfet.charge_pumping, quantity: qcp, method: charge_pumping, unit: C, reference: 'Icp linear in f over the frequency list', text: recorded with nit (fit window and r2)}
  - {id: cp_cleanup, recipe: mosfet.charge_pumping, quantity: cleanup, reference: run manifests, text: 'verified: lop on every run, SPST? 0, selector at rest'}
version: 3
---
<!-- GENERATED from .agents/skills by b1500 dev sync-harness; edit the source -->

# L7 - HV-SPGU and 16440A selector

The selectors (SEL1 ports 0/1, SEL2 ports 2/3, card `selector-check`) and their wiring record, SPGU pulses into 1 MOhm
(`spgu-pulse-train`), the FeFET (`fefet-*`), charge pumping (`charge-pumping`), a negative control of the read-back. The
SPGU has no compliance: every pulse plan is bounded and checked (R-SPGU-01, R-PULSE-01..03); endurance, retention: L9.

## 1. Preconditions

- The earlier stages' steps passed or deferred (`uv run b1500 bringup next` names this stage, after L5);
  `station_status` clean: no fault, no run, selectors at rest, `SPST?` 0 (`uv run b1500 doctor --probe`); 16445A
  powered, control cable digital I/O -> SEL1 -> SEL2; station `switches` `present: true`.
- A 1 MOhm resistor (DMM reading), an oscilloscope with a 10:1 probe; the lab FeFET (DUT profile `fefet-lab` reviewed:
  gate pulse envelope against the film's coercive voltage); a MOSFET with a body contact for charge pumping.

## 2. Physical steps (human)

1. Cable each SMU Force to a selector SMU input (Sense stays open) and each SPGU channel to a PGU input; note which
   channel feeds which input and which pad each output reaches. Stand at the selectors for agent step 2: report per
   output whether every state changed its LED and clicked (PGU on -> PGU open is silent, SEL p12 (6)).
2. Give the agent that wiring in chat; review its proposal and diff, then adopt it (or the agent on your word, `--by
   NAME`): `uv run b1500 config adopt work/bringup/station.proposed.yaml --as station` (still `certainty: unverified`).
3. Land the 1 MOhm load from the `SEL1.OUT1` pad to ground with the scope probe across it; adopt the proposed pin map
   `sel1-load` and DUT profile `r1m-pulse` (`--as pinmap`, `--as dut`). During agent step 4 read per train the peak, the
   first pulse (complete, at level?), edges, overshoot; fast trains: FWHM, ringing; three-level: levels, spacing.
4. After agent step 4: only if the scope showed the pulses on the right pad, have the agent mark the selectors
   `certainty: verified` in the proposal (or edit it yourself) and adopt it again (as in step 2).
5. For agent steps 6 and 7 land the FeFET's gate probe straight on SMU3 Force (pin map `fefet-direct`, adopted).
6. For agent step 10 land the MOSFET on `mosfet-cp` (gate `SEL1.OUT1`, bulk SMU4), DUT profile reviewed (`nmos-cv`).
7. Negative control, after agent step 10: switch the B1500A off, disconnect the control cable at the CONTROL Input
   of SEL1 (recable only with the B1500A off, SEL p15 (9)), switch it on, exit EasyEXPERT as at S0; confirm.
8. After agent step 11: switch the B1500A off, reconnect the control cable, switch it on, exit EasyEXPERT; confirm. A
   latch clears after a verified `uv run b1500 shutdown`: `uv run b1500 fault clear --by NAME --reason TEXT` (you or the
   agent).
9. After agent step 7: move the gate probe back to `SEL1.OUT1` (pin map `fefet-sel`) for agent steps 8, 9; confirm.

## 3. Agent steps

1. `uv run b1500 bringup status`; `station_status`; `uv run b1500 doctor --probe` (read-only).
2. `system.selector_check` (`fefet-sel`, `params {dwell_s: 1.0}`): validate (`unverified_topology`, `first_hw_run`),
   summary, stop, consent, run; `kind_result`, audit `routes`, per output the human's observation; a mismatch: abort.
3. Wiring: `uv run b1500 bringup propose-station`; write the human's inputs into `work/bringup/station.proposed.yaml`
   (`switches[].ports.OUTn.inputs`), show the diff, hand over the adoption, stop. Propose `sel1-load`, `r1m-pulse` (gate
   `impedance: resistive`, `min_series_ohm: 1.0e+6`, pulse envelope 5 V), `fefet-direct` (gate 3, drain 4, source GNDU).
4. `spgu.pulse_train` on `sel1-load`, one consent per run, the human at the scope (physical step 3): the default train
   (4 V, 1 us, 1000 pulses, 1 MOhm), `{v_peak: 2.0, load_ohm: 50}`, the fast trains `{width: 1.0e-8, t_edge: 8.0e-9}`
   and widths `2.0e-8`, `5.0e-8` (`fast_pulses`), a three-level train `{three_level: true, v_peak: 2.0, v_peak2: -2.0,
   period: 1.0e-3, delay2: 5.0e-4, count: 5000}` (`three_level`; `waited_s` near count x period, 5 s: the count is
   periods) and a 5 s train `{bound: duration, duration: 5.0, period: 1.0e-3}`; per run `spp_fallbacks`, `early_ends`,
   `waited_s` vs `output_s_planned`. Then `spgu.alwg_sequence` (card example) the same way; an `ALW`/`ALS` refusal (e.g.
   2151, PG p592 (5-20)): `safe_shutdown`, the human sets `visa.block_write: joined` in `config/local/settings.yaml`,
   the same plan with a new consent (`block_write`: the form that worked).
5. After the re-adoption (physical step 4): `station_status` switches, `uv run b1500 config check` (steps 8, 9 read
   through the selector's SMU path).
6. `fefet.dual_sweep_mw` on `fefet-direct` (card params): `memory_window` = the DC reference.
7. Read window: `fefet.dual_sweep_mw` again, at least twice in a row, with `vg_start`/`vg_stop` = the read sweep of the
   `fefet.pulse_write_read` card example: minor-loop MW and branch-Vth drift over the repeats (`read_window`); a loop
   that opens or drifts means the reads disturb the state (knowledge 04).
8. `fefet.pulse_write_read` on `fefet-sel` (card example; `soft_pulse` if outside the bands): MW from
   `memory_window_pulse`; `kind_result.routes`. Then `spgu.program_smu_read` (spot reads; `adhoc_recipe`):
   `current_ratio`. Report both as derived next to the DC MW.
9. `fefet.switching_kinetics` (card example, grid): `switching_kinetics_fit` (tau0, beta, va); compare with the pulse MW
   (how far a 1 us pulse switches the film: no prior value).
10. `mosfet.charge_pumping` on `mosfet-cp`: `charge_pumping` (Qcp, Nit, the fit window).
11. After physical step 7: `system.selector_check` once more (new consent): a read-back mismatch (`ERSSP?` reads the
    relays) is the finding, not an abort; all states as set: `ERSSP?` reports the command only (a residual,
    `docs/safety-model.md`). Record it (`erssp_negative`), `safe_shutdown("L7 negative control")`, then physical step 8.
12. After physical step 8: `uv run b1500 doctor --probe`: no fault, selectors at rest.
13. Hardware: `uv run b1500 bringup capture H... H...` of one `system.selector_check` (`ERMOD?`, `ERSSP?` per
    state) and one `spgu.pulse_train` run (`SPST?` 1 while the train runs) for the parser fixtures.
14. Report every value as derived (method, window, status counts, backend visa) and each human observation as such.

## 4. Expected values

| check | expected | tolerance | source |
|---|---|---|---|
| `selector_states` | every state read back as set (`kind_result.states_verified` = steps) | pass/fail | `get_run` |
| `relays_observed` | an LED change per step; a relay click on every step but PGU on -> PGU open (semiconductor relay only, SEL p12 (6)) | pass/fail | the human |
| `erssp_negative` | read-back with SEL1 disconnected: mismatch, or as set (command only) | recorded | agent step 11 |
| `wiring_recorded` | every used selector input recorded; `verified` only after the scope check (step 4) | pass/fail | station file |
| `pulse_level_1meg`, `pulse_level_ser50` | scope peak = `v_peak` (4 V) at SER 1 MOhm; = 2 x `v_peak` (4 V for 2 V) at SER 50 Ohm (50 Ohm source, PG p142 (2-54); SER, PG p507 (4-189)) | +-5 % | oscilloscope |
| `pulse_edges`, `relay_settle` | edges and overshoot; first pulse of each train complete and at level | recorded | oscilloscope |
| `train_spst`, `alwg_spst`, `train_early_end`; `train_waited` | `spp_fallbacks` 0 (`SPST?` fell to 0 by itself), `early_ends` 0 (not before the planned time); `waited_s` close to `output_s_planned` (three-level: count x period if the count is periods) | 0; recorded | `kind_result` |
| `dual_sweep_mw`, `read_window` | DC memory window (both branch Vths); MW and Vth drift of the loops confined to the read sweep | recorded | `memory_window` |
| `pulse_mw` | pulse MW, same sign as the DC MW | +-20 % of `dual_sweep_mw` (provisional) | `memory_window_pulse` |
| `pulse_routes` | `c1 erase SEL1.OUT1->pgu; c1 read SEL1.OUT1->smu; ...; end rest` | pass/fail | `kind_result` |
| `spot_ratio`, `kinetics_tau0`, `cp_qcp` | `current_ratio` = \|I(program)\|/\|I(erase)\| (above 1 when the programmed state conducts more at `vg_read`); tau0, beta, va (NLS fit); Qcp (Icp linear in f), Nit | recorded | `memory_window_pulse`, `switching_kinetics_fit`, `charge_pumping` |
| `selector_cleanup`, `train_cleanup`, `alwg_cleanup`, `dual_sweep_cleanup`, `pulse_rw_cleanup`, `spot_cleanup`, `kinetics_cleanup`, `cp_cleanup` | every run `verified: lop`, every selector output open | pass/fail | manifests |

- Basis: `pulse_level_*` +-5 % is scope practice (SEL p29 (23): selector overshoot < 5 % typical; SPGU amplitude
  accuracy `TODO(cite)`); `pulse_mw`'s same sign is physics, its +-20 % provisional (basis: none). `TODO(owner)`: which
  tolerances does the lab accept for `pulse_mw` against the dual-sweep MW and for the scope levels at L7?
- TODO(verify)[L7.A2, L7.P2, L7.A4, L7.A7, L7.A9, L7.A11, L7.A12, L7.A13]: power-on and a device clear leave the
  selector outputs open and need `ERMOD 1` (no tool sends `*RST`); `ERSSP?` reports the relays, not only the command
  (`erssp_negative`); no pulse lost after a route change (`relay_settle`); `SPST?` 0 within a poll of the end of a count
  or a duration; a three-level count counts periods (`SPRM`, PG p512 (4-194)); pulse fidelity into the real load (edges,
  overshoot, SER levels, the fast widths at 8 ns edges: SEL p29 (23) specifies 20 ns); the `ALW`/`ALS` framing
  (`block_write`); `DZ`/`AB` do not stop a running SPGU (PG p142 (2-54)); the 16440A wiring map; the FeFET's read window
  and switching kinetics behind the card defaults; `SPST?`/`ERSSP?` fixtures (agent step 13).

## 5. Abort criteria

- An `ERSSP?` read-back mismatch (`RouteNotVerified`) outside agent step 11, a relay silent on a step that must click, a
  selector off rest after a run, `SPST?` still 1 after a train or 0 well before its end (`spp_fallbacks` or `early_ends`
  above 0 twice), a scope level off by more than 10 % or a pulse on the wrong pad; a FeFET read at compliance or a pulse
  MW of the opposite sign (runbooks `spgu-pulse-no-effect`, `spgu-selector-state`, `spgu-load-mismatch`).
- On any of them: `safe_shutdown(reason)`, report, skill `b1500-debug`, wait for the human; never raise a limit.

## 6. Record

- Hardware: one record per recipe with checks (`uv run b1500 bringup record L7 --run H... --operator NAME`, `--reference
  pulse_mw=<dual sweep MW>`) and the stage record (runs of steps 2 and 4; the human adds the observations, scope
  readings and `read_window`), reviewed by the human into `validation/hw/` (stage-l7, 8 recipes).
- Simulator rehearsal (scenario `lab_station` or `fefet_lab`; null selector inputs take the scenario's cabling):
  no record from `S...` runs; say which records hardware drafts.
