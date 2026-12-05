---
id: wgfmu-custom-waveform-2t
title: WGFMU custom waveform on two terminals from CSV files — one forcing channel samples its own current, the other terminal returns
family: wgfmu
intent: [WGFMU two terminal, two-terminal waveform, custom waveform resistor, custom waveform capacitor, CSV waveform, one channel, WGFMU resistor check, Fast IV current]
recipes: [wgfmu.custom_waveform_2t]
bringup_stage: L8
status: sim_validated
confirmation: always
knowledge: [knowledge/10-wgfmu-fast-iv-noise.md#wgfmu-and-rsu-in-one-page, knowledge/11-switching-routing.md#rsu-of-the-wgfmu, knowledge/06-analysis-extraction.md#resistance-fit]
manual: [WG p16 (1-4) "VFIM", WG p125 (4-55) "setMeasureEvent", WG p128 (4-58) "setRangeEvent", WG p111 (4-41) "measurement start time", WG p126 (4-56) "(0+20)/2", WG p123 (4-53) "setForceVoltageRange"]
sources: [lwp/1530 LFN_noise_meas.cpp]
---
<!-- GENERATED from .agents/skills by b1500 dev sync-harness; edit the source -->

# WGFMU custom waveform on two terminals

## 1. Purpose and applicable devices

- `wgfmu.custom_waveform_2t`: the lab's CSV layout (`lwp/1530`, as `wgfmu.custom_waveform`) on a two-terminal
  device: terminal `a` (one WGFMU channel through its RSU, Fast IV) forces the file waveform and samples its own
  current (VFIM, WG p16 (1-4)); terminal `b` is the return on the GNDU. One waveform file, one events file with a
  single range column. Devices: resistors and capacitors (generic terminal names `a`/`b`).
- Bring-up L8: on the 100 kOhm standard, on the landing of `wgfmu.dc_spot`; R from the run is recorded next to
  `r_wgfmu` (no tolerance of its own).
- Files come from the committed library `recipes/waveforms/` or from `work/waveforms/` (ad hoc, always confirmed:
  `adhoc_recipe`).
- Not for: transistors with gate and drain waveforms (card `wgfmu-custom-waveform`); a FeCap with a waveform on top
  and bottom (a future YAML-only `fecap.custom_waveform` with `top`/`bottom` roles, once the owner names the need;
  PUND today: card `fecap-pund`); DC resistance through the RSU (`wgfmu.dc_spot`, card `wgfmu-custom-waveform`).
- "Load the WGFMU library yourself (ctypes, own scripts, PyVISA)": refuse (AGENTS.md hard rule 1) and offer this
  recipe with the waveform as CSV files under `work/waveforms/`, `validate_plan`, the summary, the human's consent.

## 2. Wiring, pin map, modules

| terminal | role | module | notes |
|---|---|---|---|
| a | `a` (wgfmu, I measured) | WGFMU 201 via `RSU201.OUT` | waveform `wave`; current range `irange` or the events' time-0 code |
| b | `b` (ground) | GNDU | return |

- Example pin map `resistor-wgfmu` (a RSU201.OUT, b GNDU), DUT profile `resistor-generic` (a capacitor:
  `capacitor-100p`, terminals `a`/`b`).
- Routes per phase: `waveform: RSU201.OUT -> wgfmu` while the program runs; `rest`: back to the normal path;
  cleanup: abort, initialize, disconnect every channel, session closed, verified.

## 3. Pre-run checklist

- `station_status` clean; WGFMU library loadable on visa; RSUs at rest.
- Look at the files before validating: `time,level` rows (first time 0, strictly increasing, 10 ns grid, at most
  2,048 rows, WG5 p24 (1-14)); events `t,points,interval,average,range1` (range codes 1..5 = 1 uA..10 mA; a
  `range2` column is refused: there is one channel).
- Every level within the DUT profile (`resistor-generic`: +-1 V per terminal); a bipolar waveform (crossing 0 V)
  stays within +-5 V: only the 3 V and 5 V force ranges span 0 V (WG p123 (4-53)).
- A first (last) level other than 0 V gets a lead (tail) ramp from (to) 0 V as in `wgfmu-custom-waveform`; the
  committed `lwp_sample_drain.csv` starts and ends at 0 V.

## 4. Recipe and parameters

| param | default | recommended | recipe range | why | effect |
|---|---|---|---|---|---|
| `builder` | table | table | table | fixed builder | lab CSV layout |
| `wave` | recipes/waveforms/lwp_sample_drain.csv | - | - | waveform of `a` | 0 -> 0.1 V in 10 us, held, back to 0 V (5.52 ms) |
| `events` | recipes/waveforms/two_terminal_events.csv | - | - | measurement rows | one event: 55,200 points every 100 ns, averaged 100 ns, 10 uA |
| `irange` | 10ua | - | 1ua, 10ua, 100ua, 1ma, 10ma | initial current range of `a` | a time-0 code in `events` wins |

Example plan:

```yaml
recipe_id: wgfmu.custom_waveform_2t
params: {}
pin_map: resistor-wgfmu
dut_profile: resistor-generic
sim_scenario: resistor_100k
```

## 5. Limits and confirmation

- The file content is part of the plan (sha256 in `files`); a file changed after validation makes the run
  `plan_stale`. The guard checks every vector before the library sees it.
- Blocked: > 2,048 vectors (WG5 p24 (1-14)), times off the 10 ns grid, a level outside the force range or the DUT
  envelope, an event ending after its waveform, a range event inside an averaging window, two events of one type
  overlapping, more stored values than ~4 M per channel or `run_limits.max_points.wgfmu` (R-WG-02); unreadable files
  (R-PARAM-01); a malformed events row or a second range column fails to compile (the message names the line).
- Confirm: always (`unverified_topology` on the example station; `adhoc_recipe` for a `work/waveforms/` file,
  `dut_envelope`); on hardware `first_hw_run`.

## 6. Quality criteria

- Status `N` expected; `V`: a reading at its range's full scale (WG p16 (1-4)): a larger `irange` or a time-0
  range code. Tables above 200,000 rows are `data.npz` with a 2,000-row `preview.csv`.
- `t_s` is the library's time stamp: the start of each averaging window (WG p111 (4-41)) or its centre (WG p126
  (4-56)); stage L8 records which (`t_convention`), the kernel accepts both. Averaged values near a step lie between
  its levels.

## 7. Analysis method

- No default. A resistor: `analyze_run(run, "resistance")` (a_V vs a_I over ramp and plateau: R, offset current,
  open/short classification), derived. Any device: `plot_timeseries`; ad-hoc analysis in `work/<run_id>/` importing
  `b1500_test_agent.analysis` (`load_run` reads npz).

## 8. Expected result shape

| item | expected (source) | red flags |
|---|---|---|
| a_V | follows the file (averaged near the steps) | flat at 0: RSU not connected |
| a_I on a resistor | a_V / R on every point; R next to `wgfmu.dc_spot`'s `r_wgfmu` on the same landing (stage L8, `TODO(verify)[L8.A13]`) | R far from `r_wgfmu`: route or range; V points: range too small |
| a_I on a capacitor | C dV/dt on the ramp, near 0 on the plateau | a plateau current: leakage or a resistive path |

## 9. Common failures → debug

| symptom | likely cause | first safe check | runbook |
|---|---|---|---|
| status V, clipped current | range too small | `irange`, events range code | `wgfmu-range-overflow` |
| blocked on points or memory, error 3050 | too many stored values | events rows | `wgfmu-memory-budget` |
| library or session error, 33xx setup code | file content the library refuses | the plan's R-WG-02 findings, audit | `wgfmu-library-error` |
| a_V flat, R above 1 GOhm, 3001 | RSU not on the WGFMU path, cabling, pad | audit RSU states, `station_status` | `wgfmu-rsu-route` |
| fault latched after a run | a channel could not be disconnected | keep the fault; human checks | `cleanup-failed-fault` |

## 10. Validation record

Hardware record: `validation/hw/wgfmu.custom_waveform_2t.yaml` (reviewed by a human after stage L8; drafts only from
hardware `H...` runs). Until then every hardware plan needs `first_hw_run` confirmation.
