---
stage: L2
title: Known resistors - DC accuracy against a DMM (100 kOhm, 1 MOhm; spot, multi-channel sweep) and four-wire 1 Ohm (Kelvin)
recipes: [basic.contact_resistor, generic.smu_multi_sweep, generic.smu_spot, resistor.kelvin_4w]
checks:
  - {id: r_dmm, recipe: basic.contact_resistor, quantity: resistance, method: resistance, unit: Ohm, reference: DMM reading of the same resistor just before, tolerance: {rel: 0.01}, text: '+-1 % vs DMM'}
  - {id: linearity, recipe: basic.contact_resistor, quantity: linearity_r2, method: resistance, reference: a linear resistor, text: 'recorded (expect r2 above 0.999)'}
  - {id: offset, recipe: basic.contact_resistor, quantity: offset_current, method: resistance, unit: A, reference: L1 floor of the same SMU, text: recorded}
  - {id: cleanup, recipe: basic.contact_resistor, quantity: cleanup, reference: run manifests, text: 'verified: lop on every run'}
  - {id: warm_up, recipe: basic.contact_resistor, quantity: warm_up, unit: h, reference: 'time since the B1500A was powered on (the human); the data sheet warm-up time', text: recorded}
  - {id: multi_r, recipe: generic.smu_multi_sweep, quantity: resistance, method: resistance, unit: Ohm, reference: DMM reading of the 100 kOhm resistor on terminal a, tolerance: {rel: 0.01}, text: '+-1 % vs DMM (one-source multi-channel sweep)'}
  - {id: multi_cleanup, recipe: generic.smu_multi_sweep, quantity: cleanup, reference: run manifests, text: 'verified: lop on every run'}
  - {id: r_spot, recipe: generic.smu_spot, quantity: resistance, method: resistance, unit: Ohm, reference: DMM reading of the 100 kOhm resistor, tolerance: {rel: 0.01}, text: '+-1 % vs DMM'}
  - {id: spot_cleanup, recipe: generic.smu_spot, quantity: cleanup, reference: run manifests, text: 'verified: lop on every run'}
  - {id: r_kelvin, recipe: resistor.kelvin_4w, quantity: resistance, method: kelvin_resistance, unit: Ohm, reference: certified value (or 4-wire DMM reading) of the 1 Ohm standard, tolerance: {rel: 0.01}, text: '+-1 % vs the standard'}
  - {id: offset_v, recipe: resistor.kelvin_4w, quantity: offset_voltage, method: kelvin_resistance, unit: V, reference: 'thermoelectric offset of probes and pads (station-specific, no prior value)', text: recorded}
  - {id: kelvin_cleanup, recipe: resistor.kelvin_4w, quantity: cleanup, reference: run manifests, text: 'verified: lop on every run'}
  - {id: contact_r_2w, recipe: resistor.kelvin_4w, quantity: contact_r_2w, unit: Ohm, reference: 'two-wire R of the same standard (Sense lifted, agent step 8) minus r_kelvin', text: 'recorded (leads and contacts of this station)'}
version: 4
---
<!-- GENERATED from .agents/skills by b1500 dev sync-harness; edit the source -->

# L2 - Known resistors

DC accuracy of each SMU used later, on metal-film resistors measured with a DMM just before. Recipe
`basic.contact_resistor` (card `contact-resistor-check`): -0.1 V to +0.1 V, 21 points, 1 mA compliance, so about
+-1 uA through 100 kOhm and +-100 nA through 1 MOhm. The multi-channel sweep `generic.smu_multi_sweep` (card
`smu-spot-kelvin`, MM 16) repeats the 100 kOhm reading with `params {start: -0.1, stop: 0.1, points: 21}`. Spot path:
`generic.smu_spot` (same card, MM 1), five spot points at -0.1..0.1 V on the same 100 kOhm. Four-wire:
`resistor.kelvin_4w` forces -10, -5, +5, +10 mA through a 1 Ohm standard and senses its voltage on Kelvin probes.
Every hardware plan needs the human's consent (`first_hw_run`; generic recipes also `adhoc_recipe`).

## 1. Preconditions

- L1's steps passed for every SMU used here (at least those L3 and L4 use; L1 is never deferred);
  `uv run b1500 bringup status` names L2.
- Instrument warmed up (the data sheet's warm-up time; the time at the station is recorded as `warm_up`).
- The S0 resistors with fresh DMM readings (model, range, 2- or 4-wire, reading, temperature); the 1 Ohm standard
  with its certificate or a 4-wire DMM reading; Kelvin probes (Force and Sense) for SMU3 and the GNDU.

## 2. Physical steps (human)

1. Mount the 100 kOhm resistor between the SMU force path under test and GNDU (fixture or probes); shield box
   closed. Tell the agent the DMM reading and how long the B1500A has been on.
2. Adopt the pin map `res-smuN` per SMU (`a` = the slot, `b` = `GNDU`; the agent proposes it under
   `work/bringup/`) and the DUT profiles `r100k` and `r1m` (copies of `resistor-generic` with `nominal.r` = the DMM
   value): `uv run b1500 config adopt FILE --as pinmap`, `--as dut`. Mark a pin map `verified` only after checking
   the wiring yourself.
3. After the 100 kOhm runs (agent step 12): land the 1 MOhm resistor as in step 1 (pin map `res-smuN`) and give
   its DMM reading.
4. Four-wire: land Force and Sense of SMU3 on pad a and of the GNDU on pad b of the 1 Ohm standard; record
   `kelvin: true` for SMU3 in the station profile; adopt the pin map `res4w-smu3` (copy of `resistor-4w`) and the
   DUT profile `r1` (copy of `resistor-1r` with `nominal.r` = the certified value).
5. Two-wire comparison, after the four-wire run: lift both Sense probes, Force stays landed; confirm.
6. Opposite polarity, after agent step 6: land the 100 kOhm between the SMU under test (`a`) and a second SMU (`c`)
   instead of GNDU; adopt the proposed pin map `res-opp` (copy of `res-smuN` with `c` = the second SMU's slot; `b`
   stays on GNDU, not landed) and DUT profile `r100k-opp` (`r100k` with a terminal `c` like `a`).

## 3. Agent steps

1. `uv run b1500 bringup status`; `station_status` clean.
2. Propose the pin maps and DUT profiles of physical steps 2, 4 and 6 under `work/bringup/`; ask for the
   review; stop (on their word you adopt them, `--by NAME`).
3. Per SMU, on the 100 kOhm: `validate_plan` of `basic.contact_resistor` with pin map `res-smuN` and DUT profile
   `r100k`, default params; tier `needs_confirmation` (`first_hw_run`, `unverified_pin_map` while unverified);
   summary, stop, consent, `run_confirmed_plan`. `sweep_time_ratio`: the sweep's measured time (from `XE` to its
   data in the run audit) over the plan's estimate (`~D s` in the summary).
4. `get_run` (`summary`, `quality`); `analyze_run(run_id, "resistance")` when the default analysis was not kept;
   report R, linearity and offset as derived values (method `resistance`, window -0.1..0.1 V) next to the DMM
   value, with the deviation in percent.
5. `generic.smu_multi_sweep` on the 100 kOhm resistor (pin map `res-smuN`, DUT profile `r100k`, `params {start:
   -0.1, stop: 0.1, points: 21}`): same flow; `analyze_run(run_id, "resistance", {"x": "a_V", "y": "a_I"})`.
6. Spot path on the 100 kOhm (SMU3): `generic.smu_spot` with `res-smu3` and `r100k`, default params; consent;
   `analyze_run(run_id, "resistance")`; compare with the DMM like step 4.
7. Four-wire: `resistor.kelvin_4w` with `res4w-smu3` and `r1`, default params; consent; report R, offset voltage
   and r2 from `analyze_run(run_id, "kelvin_resistance")` next to the standard's value. Ask the human to confirm the
   sense landings before calling the value four-wire.
8. After physical step 5: the same `resistor.kelvin_4w` plan again (new consent). The reading now includes leads
   and contacts (the card's two-wire comparison; here not an abort): `contact_r_2w` = this R minus `r_kelvin`, a
   station fact; this run stays out of the `resistor.kelvin_4w` record.
9. `annotate_run(run_id, "DMM <value> (<model>, 4-wire), <temperature>")` so the reference stays with each run.
10. Hardware: `uv run b1500 bringup capture H... H...` of one `basic.contact_resistor` and one `generic.smu_spot`
    run (FMT 1 sweep and spot blocks) for the parser fixtures.
11. Hardware: the recipe records (section 6) with one `--reference` per run.
12. After physical step 6: `generic.smu_spot` on `res-opp` and `r100k-opp`, `a_levels` positive only, `c_v: 0` and
    `c_icomp` below the current a's highest level drives through the resistor; consent. Report c's current against
    its compliance and range (`opposite_compliance`): the rules book a voltage-forcing SMU's worst current as
    |Icomp| + 12 % of the lowest range covering it (EX p354 (4-60)), a margin this reading checks.
13. After physical step 3, per SMU: step 3's plan with DUT profile `r1m`; report as in step 4 against the 1 MOhm
    DMM reading.

## 4. Expected values

| check | expected | tolerance | source |
|---|---|---|---|
| `r_dmm` | R of the `resistance` analysis, classification `in_range` | +-1 % of the DMM reading | DMM |
| `linearity` | `linearity_r2` close to 1 | recorded (above 0.999) | `resistance` |
| `offset` | `offset_current` near the L1 floor of the SMU | recorded | `resistance` |
| `cleanup` | every run `verified: lop`, error queue empty | pass/fail | run manifests |
| `warm_up` | hours since power-on at the first run | recorded | the human |
| `multi_r` | R of the multi-channel sweep's terminal a | +-1 % of the DMM reading | DMM |
| `multi_cleanup` | every run `verified: lop` | pass/fail | run manifests |
| `r_spot` | R of the spot points (`resistance`), `in_range` | +-1 % of the DMM reading | DMM |
| `spot_cleanup` | every spot run `verified: lop` | pass/fail | run manifests |
| `r_kelvin` | four-wire R (`kelvin_resistance`), `in_range`, r2 above 0.9999 | +-1 % of the standard | certificate or 4-wire DMM |
| `offset_v` | `offset_voltage` of the four-wire fit (no prior value: thermal EMF is station-specific) | recorded | `kelvin_resistance` |
| `kelvin_cleanup` | every four-wire run `verified: lop` | pass/fail | run manifests |
| `contact_r_2w` | two-wire minus four-wire R of the 1 Ohm standard (leads and contacts) | recorded | agent step 8 |

- Plans: tier `needs_confirmation` with `first_hw_run` (and `unverified_pin_map` while unverified; `adhoc_recipe`
  for the generic recipes).
- Runs: outcome `completed`, every status `N`, quality `ok`. A four-wire R clearly above the standard (lead and
  contact resistance added, UG p116 (3-38)) means Sense is not landed (a two-wire reading): not passed.
- Tolerance basis: +-1 % against the DMM reading or the certificate is the design default (the owner may
  tighten); the SMU's own accuracy at these levels is not in the manual corpus (module data sheets: `TODO(cite)`).
  `opposite_compliance` and `sweep_time_ratio` are recorded observations, no pass criterion.
  The 1 mV four-wire offset abort is a provisional criterion (basis: none). `TODO(owner)`: which four-wire offset
  voltage on the 1 Ohm standard does the lab accept before the Kelvin probes are checked?
- TODO(verify)[L2.P1, L2.A3, L2.A8, L2.A10, L2.A12, L2.A13]: the real FMT 1 blocks of a sweep and a spot measurement
  (agent step 10); DC accuracy, settling and integration noise on known resistors (they set the tolerances the simulator
  assumes); the warm-up time the station needs (`warm_up`); the station's lead and contact resistance (`contact_r_2w`,
  knowledge 03); the sweep time against the estimate, which sets the read timeout's ranging allowance
  (`sweep_time_ratio`); an SMU's current at its compliance when driven from the opposite polarity, which sets the
  envelope margin (`opposite_compliance`).

## 5. Abort criteria

- A deviation above 5 %, classification `open` or `short`, or compliance statuses (`C`): stop, check wiring and
  contacts with the human before repeating. Between 1 % and 5 %: not passed; check the DMM mode and temperature,
  repeat with `params {integration: long}`.
- Four-wire: voltage compliance (`open`), a negative R or an offset voltage above 1 mV (provisional): stop; the
  human checks the Kelvin probes.
- Cleanup `unverified` or a latched fault: `safe_shutdown(reason)`, skill `b1500-debug`, wait for the human.
- Never widen the tolerance to pass; the owner may only tighten it.

## 6. Record

- Hardware: one recipe record per recipe, each run with its own reference:
  `uv run b1500 bringup record L2 --run H... --run H... --reference r_dmm@H...=<DMM Ohm> --reference r_dmm@H...=<DMM Ohm> --operator NAME`.
  The human reviews it (and fills `warm_up`) and moves it to `validation/hw/basic.contact_resistor.yaml`; the
  promotion to `hw_validated` is a later developer change (`uv run b1500 dev recipe-check` checks the record).
- `generic.smu_multi_sweep`: `uv run b1500 bringup record L2 --run H... --reference multi_r=<DMM Ohm> --operator NAME`
  → `validation/hw/generic.smu_multi_sweep.yaml`.
- Likewise `generic.smu_spot` (`--reference r_spot=...`) → `validation/hw/generic.smu_spot.yaml` and
  `resistor.kelvin_4w` (`--reference r_kelvin=...`, the four-wire run only; the reviewer fills `contact_r_2w` from
  agent step 8) → `validation/hw/resistor.kelvin_4w.yaml`; each command lists only that recipe's runs.
- Simulator rehearsal: no record (runs are `S...`); say that hardware drafts these four records.
