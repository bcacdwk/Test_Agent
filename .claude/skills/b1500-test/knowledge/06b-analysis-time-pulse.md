---
domain: 06b-analysis-time-pulse
maturity: seed
sources:
  - src/b1500_test_agent/analysis/reliability.py (sampling_summary, time_to_breakdown, weibull_fit)
  - src/b1500_test_agent/analysis/pulse.py (pulsed_vs_dc, pulse_plateau, vth_search_value, breakdown_voltage)
  - src/b1500_test_agent/analysis/nvm.py (memory_window_pulse, switching_kinetics_fit, endurance_summary, retention_fit)
  - src/b1500_test_agent/analysis/nls.py (NLS fit core)
  - src/b1500_test_agent/analysis/pund.py (pund_polarization, plot_pund)
  - src/b1500_test_agent/analysis/registry.py (two-run methods, options.reference_run)
last_reviewed: null
---
<!-- GENERATED from .agents/skills by b1500 dev sync-harness; edit the source -->

# Analysis of time series, pulsed and search runs (knowledge domain 6b)

Trust classes, the quality gate and the reporting rules of [06](06-analysis-extraction.md) apply here too.
Definitions here are identical to the docstrings of `src/b1500_test_agent/analysis/reliability.py`, `pulse.py` and
`nvm.py`; the code wins on any difference and a change to either must change both. PUND: `pund.py` (section
[PUND](#pund)).

## Sampling summary and relaxation fit

Implemented (`sampling_summary`; kind `smu_sampling`). Over the trusted points of one column `y` (default the
only measured current) against `t_s` (seconds since the bias step), inside `t_min`..`t_max`:

- `initial`, `final` = medians of the first and last `edge` (10) points; `mean`, `std`; `drift` = (final - initial)
  / |initial|.
- `fit: stretched_exp`: y(t) = y_inf + (y0 - y_inf) exp(-(t/tau)^beta), linear least squares for y_inf, y0 at each
  (tau, beta), a log grid then Levenberg-Marquardt: `tau` (s), `beta`, `y_inf`; fit `r2`, standard errors. A tau
  beyond 3x the last time or beta at 0.1/1.5 is flagged (poorly constrained). Untrusted points refuse.

## Time to breakdown and Weibull

Implemented (`time_to_breakdown`; recipe `reliability.tddb_cvs`) and the library helper `weibull_fit`.

- t_bd = `t_s` of the first sample of `y` in compliance (`C`), or reaching `i_bd_a`, or starting a current jump:
  |I| at least `jump_factor` (10) x the median of the previous `window` (5) trusted samples, more than 10 noise
  scales above it (the robust noise of the samples before, at least their reading resolution), and persistent: the
  next two samples stay high too (a single spike or a telegraph event is no breakdown). Both jump bounds are
  `TODO(verify)[L9.A7]` (the lab films' pre- and post-breakdown current). A record that is
  noise-dominated as a whole keeps only compliance and `i_bd_a`, with a warning; a jump the record ends before
  confirming is named. Resolution one interval (`fit.t_prev_s`). No breakdown: the last time as a lower bound,
  `classification: no_breakdown` (censored). Breakdown at the first sample is flagged.
- `weibull_fit(runs)` (agent scripts; not an `analyze_run` method): t_bd per run, then the two-parameter Weibull by
  maximum likelihood with right censoring (`weibull_beta`, `weibull_eta` = 63 % life; fit `n`, `failures`,
  `censored`, `beta_se`), or `method: rank` (median ranks, complete data). At least two breakdowns.

## Pulsed versus DC

Implemented (`pulsed_vs_dc`; kinds `smu_pulsed`, `wgfmu_waveform`): a two-run method.
`analyze_run(run_id=<pulsed run>, method="pulsed_vs_dc", options={"reference_run": "<DC run id>"})`; the reference is
a finished DC run of the same roles and bias (`mosfet.idvg` for `mosfet.idvg_pulsed`, `wgfmu.pulsed_iv` and
`wgfmu.fast_iv`, `mosfet.idvd` for `mosfet.idvd_pulsed`). Every two-run method refuses a reference from another
backend (simulated data never serve as the reference of hardware data, nor the other way round) or with another
recorded DUT geometry, and warns on another DUT profile, an edited one, another pin map or DUT instance.

- `x` defaults to the swept voltage, `y` to the measured current (of another role when several: Id of a gate
  sweep); constant source columns of both runs (e.g.
  `drain_V`) must agree within 1 mV + 0.1 %, else `failed`. A family (Id-Vd) compares one curve: `curve` (step
  level; default the largest |level| both runs have).
- Over the common x window the DC run is interpolated at the pulsed x: `pulsed_minus_dc` and `pulsed_over_dc` at
  `v` (default the x of the largest pulsed current: the highest power), `max_rel_difference` = the largest
  |Delta|/|I_dc| where |I_dc| >= `min_current_a` (default 1 % of its maximum).
- Reading (a general reading, not checked against a source): pulsed > DC on an n-type transistor, growing with
  Id x Vd, is DC self-heating (mobility loss); a difference at negligible power is charge trapping (slow traps fill
  during DC) or a mismatch of the runs (rerun DC).

## Pulse plateau

Implemented (`pulse_plateau`; SMU pulsed runs; WGFMU waveforms).

- Time-resolved runs (`t_s`): pulses are the runs of one `cycle` (and one `event` label within it; WGFMU pulse
  trains: the pattern repeat, WGFMU pulsed sweeps: one averaged point per pulse), else of one `event` label, else
  the rows more than `threshold` (0.05 V) from the first row's level, split at jumps above `threshold`; each plateau
  drops `edge` (0.2) of its samples at both ends and averages `y` over the rest (`fit`: `level_v`, `samples`,
  `std`, `plateau_s`; `window` = its `t_s` span).
- One row per pulse (SMU pulsed spot/sweep): each row already is the pulse-end reading over the ADC time.
- Result `plateau_current` (or `plateau_voltage`) at level `v` (interpolated), pulse number `pulse`, or by default
  the pulse with the largest |level|.

## Threshold voltage by search

Implemented (`vth_search_value`; recipe `mosfet.vth_search`, kind `smu_search`, MM 15 binary search).

- The instrument bisects the gate until the drain current is within `limit_rel` (1 %) of I_crit x W/L and returns the
  gate voltage there (`gate_V`, status `N`) and the drain current it read: Vth = that voltage (`fit`:
  `i_measured_a`, `target`, `rel_error`). It is the constant-current Vth ([06](06-analysis-extraction.md#vth-constant-current))
  at the same criterion and drain bias, without interpolation; 1 % of the current is about 0.4 mV of gate voltage
  for an example swing of 80 mV/dec (SS x log10(1.01)).
- Status `G` (target not between start and stop): `failed`, widen the range; `S` (automatic abort: gate or drain
  compliance) or an untrusted drain reading: refused unless `force`.

## Breakdown voltage

Implemented (`breakdown_voltage`; recipes `basic.breakdown_search`, `dielectric.bdv`), read by the search kind:

- Linear search (MM 14 ramp): BDV = the source voltage of the first step whose current reached the criterion
  (status `N`), within one step (`window` previous step .. BDV, `fit.step_v`); `S` with the monitor in compliance is
  the breakdown step stopped by the compliance (same value, warning).
- Quasi-pulsed (MM 9): BDV = the measured voltage where the source hit its compliance (status `C`). `S` (compliance
  before a 10 V change from start) or `G` (detection timeout) refuse: use the linear ramp, the long interval.
- No breakdown up to stop (linear `G`, quasi-pulsed `N`): the stop value as a `lower` bound, `classification:
  no_breakdown` (censored). The value is signed as forced (a reverse junction breakdown is negative;
  `fit.magnitude_v`). Report the criterion (`target`, `icomp`), the step, the status counts and that the site is
  destroyed.

## Program read memory window

Implemented (`memory_window_pulse`; kind `pulse_read`: `fefet.pulse_write_read`, `spgu.program_smu_read`).

- Reads: one group of rows per `cycle` and `phase`; `read` (cycle 0) is the reference read before any pulse,
  `program` / `erase` rows are the read after that operation in that cycle (programmed / erased state).
- Per read (`quantity`, default `auto`): `vth` of a staircase read (`x` default `gate_V`, else the only swept source
  column, e.g. `gate_read_V`; `y` default `drain_I`) by `vth_method` `constant_current` (default; `i_crit_a` x
  `w_over_l`, 100 nA) or `linear_extrapolation` (the max-gm tangent's intercept Vg0 = Vth + Vd/2: the Vd/2 term
  cancels in the window, so the values are that intercept); `current` = the mean of a spot read's trusted samples, or a sweep's
  `y` at `x = at_v` (default the plan parameter `vg_read`). Untrusted points refuse that read unless `force`
  (flagged); `C`/`T` points never enter; a refused or failed read drops out with a warning.
- `memory_window` (V) = mean Vth(erase) - mean Vth(program) (positive for an n-channel FeFET; negative is flagged:
  polarity or naming); `fit`: per-cycle `mw_min`, `mw_max`, `mw_std`, `cycles`, `vth_initial`. Per state
  `vth_program`, `vth_erase`, `vth_initial` (mean; `fit` `first`, `last`, `std`, `reads`). A program-only sequence
  has no window: its state's mean, first and last read show the cumulative shift.
- Spot reads: `i_program`, `i_erase`, `i_initial` (A) and `current_ratio` = |I(program)| / |I(erase)| (1).

## Switching kinetics

Implemented (`switching_kinetics_fit`; `fefet.switching_kinetics`, kind `pulse_read` schedule `grid`).

- Grid from the run's plan program (per point `cycle`, amplitude `level`, `width`, `row`; `grid_mode`). `width` and the
  fit's `w` are the SPT width: start of the leading edge to start of the trailing edge (PG p145 (2-57), Fig. 2-31); with
  equal edges it equals the FWHM; time at the full level = width − lead/0.8, where lead is the 10-90 % time (error 2111,
  PG p591 (5-19)), reported next to the fit as `flat_top_s@<width>s` (from the plan's `grid_flat_top_s`; 0 at width =
  lead/0.8: a triangle). A point's value is the Vth (as above) of the read after its grid pulse; the reads after the
  resets give `vth_reset` (mean, spread: a large spread means incomplete resets).
- `reset` grids: NLS least squares over every usable point, `Vth = V0 + A(V) (1 - exp(-(w / tau(V))^beta))`,
  `tau(V) = tau0 exp((Va / |V|)^alpha)`; `V0` and one `A(V)` per amplitude are linear (projected out), `tau0`, `Va`,
  `beta` (and `alpha` with option `alpha: null`, else fixed at 2: an assumption, not a measured value; literature
  basis `TODO(cite)`) by Levenberg-Marquardt from a per-amplitude grid
  start. Needs 2 amplitudes (3 with free `alpha`), 3 widths per amplitude and more points than parameters. Results
  `tau0` (s; `fit`: `va`, `alpha`, `beta`, `v0`, `rms`, `r2`, `tau0_rel_se`, `tau@<V>V`, `window@<V>V`), `beta`
  (`beta_se`), `va` (V, `va_se`), `alpha` (when fitted); window = the width span. An amplitude whose `tau(V)` lies
  outside the widths constrains the fit weakly (warning).
- `ispp` grids: per width row the cumulative dVth after each step from the row's start (its reset read, else the
  reference read): `v50` (V, amplitude at half the row's final |dVth|, mean over rows; per row in `fit`) and
  `ispp_slope` (V/V, the largest step); no NLS parameters.

## Endurance

Implemented (`endurance_summary`; `fefet.endurance`, schedule `cycles` with checkpoint reads; library helper
`endurance_curve` returns MW per checkpoint).

- Per checkpoint N (the `cycle` of its reads = cumulative program/erase cycles): MW(N) = Vth(erase read) -
  Vth(program read). `memory_window_initial` (first checkpoint), `memory_window_max` (`fit` `cycles_at_max`),
  `memory_window_final` (`fit` `vth_program`, `vth_erase`, `checkpoints`), `wake_up` = MW_max / MW_initial - 1,
  `fatigue` = 1 - MW_final / MW_max, `cycles_to_failure`: the first crossing below `mw_fail` (V) or `fail_fraction`
  x MW_max (default 0.5) after the maximum, log10 N interpolation; never reached: a lower bound at the last
  checkpoint.

## Retention

Implemented (`retention_fit`; `fefet.retention`, schedule `retention`).

- Time axis `t_s`: the measured time from the end of the write. `t0` (the write's end) is the host's monotonic clock
  after `SRP` returns plus the end of the last pulse, `(count - 1) x period + delay + width + trailing/0.8` (PG p145
  (2-57) Fig. 2-31; SMU pulses: when the pulse returns); a read's `t_s` is its `XE` minus `t0`. Two latencies are
  unverified (bring-up L9): from `SRP` returning to the output's start, and from the host's `XE` to the instrument's
  trigger. A read lasts `read_duration_s`, so its Vth belongs somewhere in [`t_s`, `t_s` + `read_duration_s`], a large
  share of t in the first decade when the read is long: pick `first_read` above one read's duration (`validate_plan`
  shows the planner's estimate `read_est_s`, derived, not measured; a run measures `read_duration_s`). The planned
  times stay in the plan (`read_times`); holds only shrink to keep the schedule. `kind_result`: `read_t_s`,
  `read_duration_s` (same order), `read_lateness_max_s`, `late_reads` (reads that started after the next read's
  planned time: warned, the early decades are sampled sparser than planned). The WGFMU path keeps its planned times.
- Per state the reads at `t_s` > 0 (option `t_min`): Vth = a + b log10(t / 1 s) by least squares:
  `retention_slope_program`, `retention_slope_erase` (V/dec; `fit`: `vth_1s`, `r2`, `vth_target`).
- MW(t) of the read pairs with the same index, timed at the geometric mean of their two `t_s`, fitted the same way:
  `memory_window_slope` (V/dec), `memory_window_at_target` (V at `target_time_s`, default 10 years; warning when more
  than two decades beyond the last read), `retention_time` (s: the fit reaches `mw_min` V or `fail_fraction` x the first
  MW, default 0.5; a window that does not decay: lower bound at the target). Extrapolations are derived values: say so
  in the report.

## PUND

Implemented (`pund_polarization`, `plot_pund`; `fecap.pund`, `fecap.endurance_pund`; physics in
[04](04-ferroelectric-oxide.md#fecap-p-v-and-pund)).

- Data: per read (a `cycle` group) the rows of events `P`, `U`, `N`, `D`: `t_s`, forcing voltage `v` (default the
  varying `_V` source column, the programmed top level) and current `i` (default the only measured `_I` column).
  Each sample is the current averaged over one interval dt, so charge Q(k) = s sum I dt; the sign s makes the U
  pulse's charge follow its voltage (either electrode may be measured).
- `pr` (uC/cm^2) = mean of (Q_P - Q_U) / 2A and -(Q_N - Q_D) / 2A, whole-pulse charges (`fit`: `pr_pos`, `pr_neg`,
  `q_switch_c`); `q_switch` (C) = 2 Pr A, needs no area. Area: `geometry.area_um2` (or option `area_um2`).
- `c_lin` (F): slope of Q against V of U and D on their rise between `c_window` (10 %, 50 %) of the peak |V|.
- `ps` (uC/cm^2): ((Qmax_P + Qmax_U) / 2 - C_lin V_peak) / A, and likewise for N/D: the polarization at the peak
  field, dielectric removed (Qmax: the largest charge, at the end of the rise or flat top).
- `vc` (V) = (Vc+ - Vc-) / 2 with Vc+ the voltage at the peak of s (I_P - I_U) and Vc- of s (I_N - I_D) (a parabola
  through five samples); `v_imprint` = (Vc+ + Vc-) / 2; `ec` (MV/cm) = vc / `geometry.tox_nm` (or option
  `thickness_nm`). A peak at a ramp end is flagged (step pulses, or an amplitude below Vc).
- Trust: every sample enters the integrals, so a read with an untrusted or limited sample (WGFMU `V`: saturated
  range) is refused unless `force`.
- Several reads (endurance): the values of the last read, plus `pr_initial`, `pr_max`, `wake_up` = pr_max /
  pr_initial - 1, `fatigue` = 1 - pr_final / pr_max, `cycles_to_failure` (Pr below `fail_fraction` x pr_max after the
  maximum, log10 N interpolation; never: a lower bound at the last read). Window: the forcing-voltage span.
- `plot_pund`: currents against time, polarization (incl. dielectric) against voltage per pulse, Pr against cycles.

## SMU method index

Every `analyze_run` method for SMU runs (family `smu`, plus the stress methods of family `reliability`) and where it
is defined; `list_recipes(recipe_id)` names a recipe's default analyses.

| method | runs | definition |
|---|---|---|
| `quality_report`, `plot_iv`, `plot_timeseries` | every run | [06](06-analysis-extraction.md#quality-gate-and-noise), [plots](06-analysis-extraction.md#plots) |
| `vth_linear_extrapolation`, `vth_constant_current`, `vth_max_gm`, `subthreshold_swing`, `gm_max`, `ion_ioff` | Id-Vg (`mosfet.idvg*`, pulsed) | [06](06-analysis-extraction.md#vth-linear-extrapolation) |
| `output_metrics` | Id-Vd (`mosfet.idvd*`) | [06](06-analysis-extraction.md#output-metrics-ron-and-gds) |
| `dibl`, `body_effect` | `mosfet.idvg_family`, `mosfet.body_effect` | [06](06-analysis-extraction.md#dibl-and-body-effect) |
| `resistance`, `kelvin_resistance` | contact, spot, four-wire | [06](06-analysis-extraction.md#resistance-fit), [03](03-probe-station-wiring.md#four-wire-resistance) |
| `diode_fit`, `forward_voltage`, `leakage_at` | diode, gate leakage | [06](06-analysis-extraction.md#diode-fit-is-n-and-rs) |
| `zero_floor` | `system.zero_check` | [02b](02b-smu-modes.md#zero-check-floor) |
| `pulsed_vs_dc`, `pulse_plateau` | SMU pulsed | [above](#pulsed-versus-dc) |
| `sampling_summary`, `time_to_breakdown` | sampling, TDDB | [above](#sampling-summary-and-relaxation-fit) |
| `vth_search_value`, `breakdown_voltage` | search, BDV | [above](#threshold-voltage-by-search) |
| `bti_power_law`, `degradation_vs_time`, `silc` | stress-measure | [05](05-reliability-defects.md#stress-measure-analysis) |
| `compact_model_fit`, `model_compare`, `export_spice_netlist` | Id-Vg, Id-Vd, families | [07](07-compact-models.md#fit) |
