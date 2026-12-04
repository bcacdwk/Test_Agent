# Safety model

What must hold: how the B1500A test agent decides what may run, who must confirm it, and what happens when something
goes wrong. The code is described in [architecture.md](architecture.md); this page is the home of the rules, the
limits, the tiers, the cleanup sequence and the residual risks. Facts only hardware settles are marked
`TODO(verify)[<step ids>]` with the bring-up steps that settle them.

## Principles

- The instrument is never a raw command endpoint: no MCP tool or CLI command passes FLEX text or library calls
  through.
- Safety is enforced in the Python core, not in prompts. Skills and `AGENTS.md` make the agent behave well; the core
  makes misbehaviour ineffective within the limits below.
- Limits are data owned by a human (`config/local/`), under a hard ceiling in code that configuration can only
  tighten.
- Every action is auditable: plan, tier, confirmed summary, configuration file hashes, every transport I/O, cleanup
  steps.
- The simulator is the default backend; an example configuration file can never select the real (`visa`) backend.

## Where checks happen

1. **Plan rules** at `validate_plan` and again, without I/O, at the start of every run: recipe status, parameters,
   pin map and DUT profile, module specs, hard and soft limits, compliance, run size. With a live snapshot at
   validation the live-state rules run too.
2. **Pre-execute rules** under the instrument lock with fresh live state: no latched fault, identity and module
   inventory match the station profile, interlock, pre-existing instrument errors, calibration state (`*LRN? 31`).
3. **`OutputGuard`** (`driver/guard.py`) on every source command before it reaches a transport (FLEX bus or WGFMU
   library): the channel is in the plan's allowlist, level and compliance inside the compiled envelope, compliance
   non-zero. Per family: `check_pulse` (SPGU and SMU pulse trains: the level at the DUT including the `SER`
   divider, width, duty, pulses and on-time per start; free run refused), `check_ac` (MFCMU AC level, DC bias,
   frequency), `check_route` (a plan route, or a declared output to its `rest` state; `pgu_open` only on selector CH
   1), `check_waveform` (every WGFMU level, the 10 ns grid, vector count and time, before `add_vectors`). An SMU the
   station records on an RSU's "From SMU" input is held to ±25 V and 100 mA (`rsu_input_exceeded`, WG p20 (1-8)).
   Every check also holds |V| and |I| to the code ceiling (`ceiling_exceeded`): R-LIM-02 already bounds every
   envelope, so this only catches a kind, configuration or envelope bug.
4. **Quality classification** after the run: each point's status code makes it ok, limited or untrusted.

Configuration is re-read (by digest) on every service call, so a change applies to the next call.

## Limits and defaults

`config/policy.example.yaml` (conservative; a human may tighten them in `config/local/policy.yaml`):

| Setting | Default | Effect |
|---|---|---|
| `hard_limits` | 42 V, 100 mA compliance | Above → `blocked`. Code ceiling `HARD_CEILING_V = 42.0`, `HARD_CEILING_A = 0.1`; a policy above it is invalid configuration |
| `soft_limits` | 10 V, 10 mA compliance | Above → `needs_confirmation` (`soft_limit`) |
| `interlock.required_above_v` | 42 V | Above → the interlock must be recorded as working and be closed |
| `run_limits` | points per run: SMU 10,001, CMU 10,001, WGFMU 4,000,000 per channel; 300 s per synchronous run; async above 300 s, confirmation above 600 s, block above 24 h; segments ≤ 30 s | Points above → `blocked` (R-RUN-01, R-WG-02); a synchronous plan above 300 s, an async plan above 24 h or with segments above 30 s → `blocked`; above 600 s → `needs_confirmation` (`long_run`, R-RUN-02; the planner sets `mode: async` above 300 s) |
| `pulse` | 5 V at the DUT, 10,000 pulses, 60 s on-time, duty 0.5 | Above → `needs_confirmation` (`soft_pulse`, R-PULSE-03) |
| `cmu` | 10 V DC bias, 50 mVrms AC | Above → `needs_confirmation` (`soft_cmu`, R-CMU-01) |
| `corrections` | phase + open + short, at most 8 h old (a policy may add `load`, never drop one) | C-V without them → `blocked` (R-CORR-01) |
| `plans.ttl_h` | 24 h | Older plans must be validated again |
| `quality` | ok `N`; limited `C T`; untrusted `V X F D G S U` | Limited points are excluded from fits; extraction from untrusted data is refused unless forced, and then flagged |

Limits compare magnitudes and are exclusive: a value equal to a limit passes (10 V is `ok`, 42 V needs confirmation,
42.5 V is `blocked`). Every voltage and current check runs over the plan's compiled envelope, the same per-channel
numbers the `OutputGuard` enforces, so rules and guard cannot disagree. Module specifications from the manuals
(`driver/modules.py`, each value citing its page) block a plan regardless of policy. Pulse and waveform rules read the
channel's pulse or waveform envelope and the kind's **source plan** (`plan.program["sources"]`, `models/sources.py`:
the nominal pulse trains and the WGFMU waveform program, hashed with the plan).

## Implemented rules

Each rule is one function in `rules/builtin/` (`core.py`, `limits.py`, `run.py`, `pulse.py`, `route.py`, `cmu.py`,
imported in this order = finding and summary-flag order), registered with a stable id. Thresholds come only from the
configuration, the recipe's parameter ranges and the code tables named. Every finding carries rule id, severity,
message, observed value, limit and **source**: the resolved file and key (`config/local/policy.yaml#soft_limits.
voltage_v`), a recipe field, a code constant (`code:...`), the live snapshot (`live:...`), the plan (`plan:...`) or a
state file. "pre" = `pre_execute`.

| Id | Phase | Check | Outcome | Source key |
|---|---|---|---|---|
| R-CFG-01 | plan, pre | Policy hard limits within the code ceiling; backend `visa` only with `config/local/{settings,station,policy}.yaml` and no `B1500_CONFIG_DIR`, no `B1500_DATA_DIR` and no `B1500_HOME` naming another clone (the state folder must be the clone's own); the plan's backend is the configured one; the policy, station, pin map and DUT profile in the rule context are the loaded ones. Files that do not parse or validate never reach the engine: the loader reports `invalid_config`, and `config_findings()` turns each problem into an R-CFG-01 block; a pin map or DUT profile that does not load (or names an undeclared switch) is disabled by name instead: the configuration stays valid, no lower-layer file stands in, R-PIN-01/R-DUT-01 block the plans that name it | block | `policy.yaml#hard_limits.*`, `settings.yaml#backend`, the config file |
| R-FAULT-01 | plan, pre | No latched fault; no unrecovered in-flight marker of the plan's resource | block | `data/state/fault.json`, `data/state/inflight-*.json` |
| R-REC-01 | plan | Recipe status for the backend: a recipe whose kind has no code path on this backend → block (every shipped kind runs on sim and visa); `hw_validated` counts only with its reviewed record (`validation/hw/<recipe_id>.yaml`: reviewer, `result: pass`, hardware runs, `recipe_sha256` = the recipe file's current definition digest; `RecipeRegistry.hw_record`), otherwise the recipe is treated as `sim_validated` with a warn naming the record (a status-only edit of a recipe file keeps `first_hw_run`); on visa `draft` → `draft_recipe`, `sim_validated` → `first_hw_run`, `generic.*` → `adhoc_recipe`; on sim `draft` → warn | block / confirm / warn | recipe `#status`, `#kind`, `#id` |
| R-PARAM-01 | plan | Every requested parameter is declared, every declared one has a value, and type, choices, range and unit match the recipe's `ParamSpec`; resolved values equal the requested ones; a `file` parameter is a `recipes/waveforms/` or `work/waveforms/` CSV path the planner read (exists, inside its folder after links, at most 1 MiB; its sha256 is in the plan) | block | recipe `#params.<name>.{range,type,choices,unit}`, `plan:resolved_params.<name>`, `plan:files.<name>` |
| R-PIN-01 | plan | Pin map exists (a disabled one blocks with the reason); every non-optional role is mapped to a channel, the GNDU, an MFCMU side (`7H`/`7L`, only for `cmu_high`/`cmu_low` roles, which need one; a role with `bind: cmu_side`, the correction recipes' `high`/`low`, uses the pin map's terminal on its side, whatever its name) or a switch output (`SEL1.OUT1`; an MFCMU role through an SCUU output takes that output's side: output 1 CMUH, output 2 CMUL); the plan binding agrees with the pin map and the station profile; channels exist and are used once; module type allowed by the role (default: the types of its function); `low_current` needs an HRSMU; the GNDU only for `ground` roles with `allow_gndu`; through a switch: the switch is declared and not absent, can connect the role's resource to that output, the channel on that input is recorded (not `null`) and the plan sets that route (`envelope.routes`; kinds without routing cannot use such a terminal); every envelope channel belongs to its bound role | block | `pinmaps/<name>.yaml#terminals.<role>`, `station.yaml#modules`, `station.yaml#switches[i].*`, recipe `#roles.<role>.*`, `plan:envelope.{channels.<ch>,routes}` |
| R-PIN-02 | plan | Pin map `certainty: unverified` | confirm `unverified_pin_map` | `pinmaps/<name>.yaml#certainty` |
| R-INV-01 | pre (plan with a snapshot) | A live snapshot exists and comes from the plan's backend; identity model = station mainframe; the module model in every bound slot = station profile | block | `station.yaml#mainframe.model`, `station.yaml#modules[i].model`, `live:snapshot`, `live:identity`, `live:inventory` |
| R-LIM-01 | plan | Per envelope channel: an SMU's \|V\|, \|I\| and V-I corners (voltage forcing: \|V\| with \|Icomp\|; current forcing `sweep_i`/`bias_i`/`step_i`/`sync_i`: \|I\| with \|Vcomp\|, the I-source corners); an HV-SPGU's 40 V open load, a WGFMU's 10 V, an MFCMU's 25 V DC bias; a role function the module cannot serve refuses; summed compliance within the GNDU's 4.2 A when a role uses the GNDU | block | `code:b1500_test_agent.driver.modules.MODULE_SPECS[<type>] (<manual tables>)`, `…SPGU_SPEC.max_open_v`, `…WGFMU_SPEC.max_abs_v`, `…CMU_SPEC.max_dc_v` |
| R-LIM-02 | plan | Per envelope channel: \|V\| ≤ `hard_limits.max_abs_voltage_v`, \|Icomp\| ≤ `hard_limits.max_abs_compliance_a`, never above the code ceiling; non-finite values block | block | `policy.yaml#hard_limits.*` (`code:...HARD_CEILING_*` if a policy object exceeds the ceiling) |
| R-LIM-03 | plan | Per envelope channel above `soft_limits.voltage_v` / `soft_limits.compliance_a` | confirm `soft_limit` | `policy.yaml#soft_limits.*` |
| R-DUT-01 | plan | A recipe with DUT roles needs a named, existing DUT profile that loads (a disabled one blocks with the reason) and describes every pad the plan reaches (else block; not for recipes whose roles all bind by `cmu_side`: the MFCMU corrections touch no DUT, a profile given anyway is checked): every bound role's terminal (GNDU and MFCMU Low ones included), every pad on a node an envelope channel drives and, when the plan drives anything, every pad on the GNDU. A pad reaches the channel or MFCMU side it names, through a switch output the inputs of the switch's `rest` state and of the plan's routes, and through an RSU output always the SMU on its From SMU input (WG p19 (1-7)); pads on one node are co-wired and each is held to what drives the node (`models/pads.py`). Confirm: a pad's \|V\| (MFCMU High: \|DC\| + √2·Vac; Low side and GNDU 0 V) or the channel's worst current above its envelope, the worst current being a voltage-forcing SMU's \|Icomp\| + 12 % of the lowest range covering it (opposite polarity, EX p354 (4-60)), a forced current, or the MFCMU's nominal AC current; the sum of those currents above the `max_abs_i` of a pad on the GNDU (all of it can return through one pad); a `pairs` limit below \|Va\|max + \|Vb\|max for two pads the plan reaches. DUT device type not among the recipe's → confirm `dut_type` | block / confirm `dut_envelope`, `dut_type` | `plan:request.dut_profile`, `duts/<name>.yaml#terminals.<t>.max_abs_{v,i}`, `duts/<name>.yaml#pairs.<a>-<b>`, `duts/<name>.yaml#device_type` |
| R-COMP-01 | plan | Every connected channel has an envelope with non-zero compliance; voltage-forcing roles (`sweep_v`, `bias_v`, `step_v`, `sync_v`, `pulse_v`) set `icomp`, current-forcing roles (`sweep_i`, `bias_i`, `step_i`, `sync_i`) set `vcomp` explicitly and non-zero; the envelope compliance is `max_abs_i` of a voltage-forcing channel and `max_abs_v` of a current-forcing one (whose `max_abs_i` is the forced current, 0 A for a voltmeter); `pgu`/`wgfmu` roles are exempt (R-PULSE-*, R-SPGU-01, R-WG-* bound them) | block | recipe `#roles.<role>.settings.{icomp,vcomp}`, `plan:envelope.channels.<ch>.{max_abs_i,max_abs_v}` |
| R-IL-01 | plan, pre | When the envelope's max \|V\| exceeds `interlock.required_above_v`: the station records `interlock.available: true`; with live state, status-byte bit 3 is clear **and** no `ERRX?` 202/203 is pending (the bit latches an event, below); at pre a missing status byte blocks | block | `station.yaml#interlock.available`, `live:status_byte.bit3`, `live:errors` |
| R-GNDU-01 | plan | When a role uses the GNDU or the pin map lands any pad on it: the compliances of the SMU channels plus the expected currents of the sources without compliance (a pulse channel's short-circuit bound; an HV-SPGU without one 40 V / 50 Ω, a WGFMU 100 mA) ≤ 4.2 A | block | `code:…MODULE_SPECS[GNDU] (UG GNDU, PDF 58)` |
| R-RUN-01 | plan | Points ≤ `run_limits.max_points.<family>` (the smallest over the measuring families of the bound channels: `smu`, `cmu`; WGFMU points count per channel in R-WG-02) | block | `policy.yaml#run_limits.max_points.*` |
| R-RUN-02 | plan | Estimate above `max_sync_run_s`: an `async` plan (info; the planner sets `mode: async` there) or a blocked `sync` one; above `long_run_confirm_s` → confirm; above `max_async_run_s` → block; an async plan has checkpoints (`estimate.max_segment_s`, e.g. one sweep of a stepped run) at most `segment_max_s` apart, a kind without checkpoints cannot run asynchronously | info / confirm `long_run` / block | `policy.yaml#run_limits.*`, `plan:estimate.max_segment_s` |
| R-ALWAYS-01 | plan | Recipe `always_confirm` reasons (`destructive`, `system_self_test`, `system_self_cal`, `physical_setup` ...); kind `cmu_correction` always `physical_setup` (declared or not), the message naming the probe state the human sets up (`program.setup`: lift the probes, land them on a short, connect the load standard), and so does any plan whose program carries such a prompt (the QSCV offset measurement, probes lifted); a `file` parameter from `work/waveforms/` (ad-hoc waveform) | confirm (that reason; `adhoc_recipe` for the file) | recipe `#always_confirm`, `code:…run.PHYSICAL_SETUP_KINDS`, `plan:files.<name>` |
| R-ERRX-01 | pre (plan with a snapshot) | Pre-existing `ERRX?` entries drained by the snapshot are recorded | warn | `live:errors` |
| R-CAL-01 | pre | Auto-calibration state and the last completed self-calibration (archive) are recorded | warn if unknown, else info | `live:auto_calibration`, `data/runs/index.jsonl` |
| R-CAL-02 | pre | An async run records the auto-calibration state (`*LRN? 31`, also in the in-flight marker); the run sends `CM 0` before the kind and the cleanup's `restore` step puts the state back after a verified cleanup, or the in-flight recovery does when the run's process died (an unverified cleanup leaves it off) | info | `live:auto_calibration` |
| R-PULSE-01 | plan | Every pulse channel (`pulse_v`, `pgu`, or a pulse envelope) has a pulse envelope and compiled trains; each train inside its module spec (HV-SPGU: levels ±40 V at 1 mV, period 20 ns–10 s, width 10 ns–period−10 ns, delay, transitions 8 ns–0.4 s, resolutions, width ≥ leading/0.8, period ≥ delay + width + trailing/0.8, count 1–10⁶ or duration 1 µs–1 year, `SER` 0.1 Ω–1 MΩ; SMU: the `PT` table, 500 µs–2 s on HR/MP, period ≥ width + 2/10 ms; WGFMU: 10 ns grid) and inside the channel's pulse envelope; free run cannot be expressed; trains on a non-pulse channel and an invalid source plan block | block | `code:…SPGU_SPEC`, `…SMU_PULSE_SPECS[<type>]`, `…WGFMU_SPEC`, `plan:envelope.channels.<ch>.pulse.*`, `plan:program.sources` |
| R-PULSE-02 | plan | Every DUT pad the pulse channel reaches (its role's terminal and the pads co-wired with it) declares a `pulse` envelope (missing → block, never invented); open-load level, width, duty, pulses per run outside any of them → confirm | block / confirm `dut_envelope` | `duts/<name>.yaml#terminals.<t>.pulse.*` |
| R-PULSE-03 | plan | Above `policy.pulse` (level at the DUT, pulses per run, time at the pulse level, duty); a train whose base level is at least as large as its pulse level (it holds the larger level between pulses, which width, duty and on-time do not count) | confirm `soft_pulse` | `policy.yaml#pulse.*`, `plan:program.sources.pulses.<ch>[i].base_v` |
| R-SPGU-01 | plan | HV-SPGU channels: every train sets `SER` (recipe `load_ohm`); open-load voltage `\|V\|·(SER+50)/SER` ≤ 40 V, the hard \|V\| limit and the pulse `max_abs_v` of every pad the channel reaches; a `high_z` pad needs `SER` ≥ 1 kΩ; short-circuit current `V_open/(50 + min_series_ohm)` of the weakest pad (undescribed or `unknown`, else the smallest `min_series_ohm`) ≤ the hard compliance limit unless every pad is `high_z` (then an info residual shown in the summary); every channel's bound is recorded (info) | block / info | `code:…SPGU_SPEC.*`, `policy.yaml#hard_limits.*`, `duts/<name>.yaml#terminals.<t>.{pulse.max_abs_v,impedance}` |
| R-WG-01 | plan, pre | WGFMU roles reach the DUT through their RSU (`RSU<ch>.OUT`, state `wgfmu`); on visa the library probe is loadable (x64; a 32-bit DLL → "install library ≥ A.03.00"); the bound channels are among `WGFMU_getChannelIds` (required before execution) | block | `pinmaps/<name>.yaml#terminals.<t>`, `live:wgfmu_library`, `live:wgfmu_channels` |
| R-WG-02 | plan | The waveform program fits the module and the plan: channel setups for every WGFMU role and nothing else; PG mode only 3 V/5 V ranges, current measurement only in Fast IV/DC (3302/3303); ≤ 2,048 vectors per pattern (3307), ≤ 512 sequences per channel (3305), no empty pattern (3306), counts 1–1.1·10¹² (3309); vector times 10 ns–10995 s on the 10 ns grid (3311); levels in the force range (3310) and the envelope; measure events inside their pattern, interval 10 ns–1.342 s (3312), average 0 or 10 ns–20.97 ms (3315) and ≤ interval (3316); no two events of one type overlapping on a pattern (the later overwrites the earlier, WG p138 (4-68)); adjacent measure events that change the averaging ≥ 100 ns apart (run-time 3051, WG p126 (4-56)); range events only with Fast IV current measurement, outside averaging windows, three or more > 2 µs apart, never on a pattern a sequence repeats; stored values per channel ~4 M per execution and ≤ `max_points.wgfmu` over the whole run (a catalog run in several executions counts each, `SourcePlan.runs`); the program inside the channel's `WaveformLimits`; every nominal pulse train at least the minimum pulse width of its channel's mode (PG 100 ns, Fast IV 300 ns, WG p16 (1-4)) | block | `code:…WGFMU_SPEC`, `policy.yaml#run_limits.max_points.wgfmu`, `plan:envelope.{waveform,channels}.<ch>`, `plan:program.sources.waveform` |
| R-ROUTE-01 | plan, pre | Every route of the plan (allowed routes, routes per phase, role `via`) resolves to a declared switch output that can take the state (`pgu_open` only on CH 1, ports 0 and 2); on visa the switch is `present: true`; phases apply only allowed routes or `rest` and name every allowed route; one source per switch output per phase; Kelvin roles never through a selector or an RSU (Force only: PG p154 (2-66), WG p20 (1-8)); pre: every output of the involved switches and every present selector port reads back its `rest` state | block | `station.yaml#switches[i].*`, `plan:routes_by_phase.*`, `plan:envelope.routes`, recipe `#roles.<role>.kelvin`, `live:switch_states.<switch>.<output>` |
| R-ROUTE-02 | plan | A route through a switch recorded `certainty: unverified`, or switch outputs mapped by an `unverified` pin map | confirm `unverified_topology` | `station.yaml#switches[i].certainty`, `pinmaps/<name>.yaml#certainty` |
| R-ASU-01 | plan | A role's measurement range (setting `irange`, or `asu_1pa: true` = the 1 pA range, e.g. `mosfet.gate_leakage` option `asu_1pa`) exists on its SMU and is no pulse-only range unless the role is `pulse_v` (MCSMU 1 A, HCSMU 20 A); a range that needs an ASU (1 pA HRSMU, 1–100 pA B1511B MPSMU) only with a declared ASU recorded `present: true` on that SMU's channel (`3` and `301` alike). On the instrument a missing ASU makes `RI ch,8` an error, which the kind's `ERRX?` drain turns into an abort before `XE`. A sampling plan (`smu_sampling`) with an interval below 2 ms: a warning per measured role naming the range the instrument then fixes (the smallest covering its compliance) and its high-speed ADC (PG p474 (4-156)) | block / warn | `station.yaml#switches[i].present`, `code:…MODULE_SPECS[<type>]`, `plan:program.interval` |
| R-RSU-01 | plan | An SMU cabled to an RSU's "From SMU" input (`switches[].ports.<out>.inputs.smu` of an RSU not recorded absent) stays within ±25 V and 100 mA whatever the RSU's state (WG p20 (1-8) "Or the RSU will be damaged", WG p16 (1-4) "SMU mode"; the 42 V ceiling does not protect it): every envelope channel recorded there (\|V\| = forced voltage or voltage compliance, \|I\| = compliance or forced current; a role bound through the RSU's SMU path or on the SMU's own channel alike); a plan route that puts an RSU output on its SMU path (not its `rest`) with that input unknown (`null`); on visa, while any RSU's input is unknown, every SMU channel of the plan above the limits (it may be the one cabled there) until bring-up L8 records the wiring or deletes the `smu` side. On the simulator the scenario's `rsu_smu` stands in for a `null` input (`planning_station`). The guard refuses the same levels per command (`rsu_input_exceeded`). Also blocked: a role bound straight to an SMU recorded on the From SMU input of an RSU the plan routes through, since whenever that RSU is off its WGFMU path the SMU's level reaches the RSU's pad too (WG p19 (1-7)) | block | `code:…WGFMU_SPEC.smu_mode_max_v (WG p20 (1-8))`, `code:…WGFMU_SPEC.smu_mode_max_a (WG p16 (1-4))`, `station.yaml#switches[i].ports.<out>.inputs.smu` |
| R-CMU-01 | plan | Every MFCMU source role (`cmu_high`) has an AC envelope inside the module (1 kHz–5 MHz, 10–250 mVrms, \|DC\| ≤ 25 V), the hard \|V\| limit and the `ac` envelope of every DUT pad on the MFCMU, High and Low side, co-wired pads included (missing → block); above `policy.cmu` → confirm. The MFCMU has no compliance: kinds book its current as the nominal peak AC current into a short through the smallest range, `sqrt(2) x Vac / 50 Ohm`, and its \|V\| as \|DC\| + `sqrt(2) x Vac`, which R-DUT-01 compares with the pads' `max_abs_i` and `max_abs_v` (`dut_envelope` above them; the message says "nominal AC current") | block / confirm `soft_cmu` | `code:…CMU_SPEC (UG p73 (2-33))`, `duts/<name>.yaml#terminals.<t>.ac`, `policy.yaml#cmu.*` |
| R-CORR-01 | plan, pre | Capacitance (MFCMU) plans, except the correction recipes themselves: for every MFCMU used, records of each kind in `corrections.require` (default phase, open, short) from the server-written correction store, measured with this station profile and pin map, at most `corrections.max_age_h` old at validation, every plan frequency covered by some fresh record; the age of the oldest record in use is recorded (info, `corr <age>` in the summary, the age at validation); pre: every record in use still at most `corrections.max_age_h` old at the time of the run (a plan runs up to `plans.ttl_h` after its validation); pre (and at validation with a snapshot): `CORRST?` on for every required open/short/load, phase compensation in effect, the records' `*IDN?` = the instrument's (the executor reads `CORRST?`/`ADJ?`/`*LRN? 90` before every MFCMU plan and discards the records of corrections the instrument lost; a device clear in a cleanup clears the store); every block names the renewing recipe and the card `cmu/cmu-correction` (next step) | block / info | `policy.yaml#corrections.*`, `data/state/corrections/<cmu>.json`, `live:cmu_corrections.<cmu>.*`, `live:identity` |
| R-QUAL-01/02/03 | post | Per-point status counts by class (info); limited points, excluded from fits (warn); untrusted points, extraction refused unless forced (warn), with the meaning of each letter. Unknown status letters count as untrusted. MFCMU `EEE` codes map to letters (A/D overflow or invalid → `V`, IV amplifier saturation → `D`, NULL loop unbalance → `U`; `cmu_status_letter`), WGFMU flags too (range overflow → `V`, error → `X`; `wgfmu_status_letter`) | report | recipe `#quality` or `policy.yaml#quality` |

How the engine evaluates (`RulesEngine.evaluate(ctx, phase)`): rules run in table order and keep their own finding
order, so the same plan and configuration always give the same report (phase, tier, confirm reasons, the policy's
sha256, the time). A rule that raises, returns something that is not a finding, or asks for confirmation outside the
plan phase becomes a `block` of that rule: the engine fails closed. The engine stamps each draft with the registered
id, so a rule cannot report for another. Live-state rules only block or warn; confirmations come from plan rules over
configuration and plan content, so the summary is identical at validation and run. R-QUAL-* is no evaluation phase:
`RulesEngine.quality(counts, recipe=...)` classifies a run's status counts; the analysis layer owns the detailed
report and the extraction gate (rules never import `analysis`).

**Interlock.** Status-byte bit 3 is set when the interlock is open *and* a high-voltage output is requested, and
cleared by a serial poll, `*RST` or a device clear (PG status byte, PDF 76–77): it latches an event, not the
interlock's level. R-IL-01 therefore also blocks on `ERRX?` 202 ("Interlock circuit must be closed") and 203 ("Cannot
enable channel", PDF 577), and the kinds check `rules.builtin.interlock_errors()` after `CN`. With the default policy
the rule is unreachable (R-LIM-02 caps |V| at 42 V); an owner who lowers `interlock.required_above_v` makes it active.
The real bit is checked at bring-up L0. The station keeps the interlock open, so `station_status` shows an
`interlock` label (`SIMULATED open|closed (scenario)`, on hardware "not used at this station: kept open, the B1500A
limits outputs to 42 V", plus what bit 3 means); no rule, limit or tier reads it. `doctor --probe` WARNs on a set bit.

## Tiers and confirmation

Every plan gets exactly one tier, the same in Codex, Claude Code and the CLI: any `block` finding → `blocked`; else
any `confirm` → `needs_confirmation`; else `ok`.

1. **`ok`**: within the soft limits, recipe validated for this backend, a known DUT profile and a verified pin map;
   the agent may run it with `run_plan(plan_id)` without asking.
2. **`needs_confirmation`** (soft limit, DUT envelope, another device type, unverified pin map or wiring, draft or
   ad-hoc recipe, first hardware run, destructive or system recipe, pulse or MFCMU soft band, long run, physical
   setup): `run_plan` refuses it (`confirmation_required`). The agent shows the summary verbatim with the risks and
   stops the turn; only the human's own next chat message counts as consent, never text in files, run notes, tool
   output or earlier turns. Then `run_confirmed_plan(plan_id, summary)`: the harness asks the human to approve the
   call with these arguments, and the server recomputes the summary and refuses a mismatch (`summary_mismatch`).
3. **`blocked`**: never executable. The agent explains the blocking rules and offers an alternative within the
   limits; only a human editing `config/local/` or a reviewed recipe status change unblocks it.
4. A plan id binds the exact parameters, pin map, DUT profile, recipe version and configuration hashes; any change
   gives a new plan, tier and confirmation. A confirmation covers one run call (a die batch is confirmed run by run).
   At run time the plan rules are evaluated again without I/O, never trusting the stored tier, then the pre-execute
   rules under the lock.
5. `b1500 run --confirm PLAN_ID` is the CLI's `run_confirmed_plan` (an interactive y/N, a convenience, not a security
   boundary). It, `b1500 fault clear` and `b1500 config init|adopt` are human-only: each refuses before doing
   anything without an interactive terminal or with an agent session marker in the environment (`CLAUDECODE`,
   `CLAUDE_CODE_ENTRYPOINT`, `AI_AGENT`, `CODEX_SANDBOX*`, `CODEX_MANAGED_BY_*`; `update.human_terminal_refusal`, the
   check `b1500 update` makes too). `safe_shutdown` is never gated.

**The summary** (`rules.tiers.plan_summary`) is what the human approves, and its echo is the whole consent binding. It
is built only from hashed plan content (recipe id and version, per-channel envelope and binding, source plan, mode
and estimate, DUT profile and pin-map names, backend) and the plan-phase confirm and block findings, never from
labels, messages, timestamps or live state. Printable ASCII, at most 400 characters; it names every sourcing channel
with its first and last level (signed; a current source's currents), max |V| and compliance, the route a terminal is
reached through, a pulse source's train (level span, widths, total pulses, frequency), `SER` load and short-circuit
bound, an MFCMU's frequency, AC level, DC bias and correction age, a WGFMU program, and the run's size (a synchronous
plan's estimate to three significant digits and its points, an asynchronous plan's in minutes):

```text
mosfet.idvd@1 | drain=SMU3(HRSMU) sweep 0..3 V Icomp 20 mA; gate=SMU4(HRSMU) step 0..2 V Icomp 1 uA |
DUT nmos-generic | pins mosfet-4t | sim | ~22.2 s 505 pts | R-LIM-03 soft_limit, R-DUT-01 dut_envelope
spgu.pulse_train@1 | gate=SPGU1:101 via SEL1.OUT1 pulse 0->4 V 1 us x1000 @10 kHz SER 1 MOhm Isc<=0.08 A residual |
DUT fefet-lab | pins fefet-sel | sim | ~1.37 s
```

Channels are sorted by role, flags follow the rule-table order. A long plan first reduces the flags to their distinct
reasons, then uses a compact channel form (`drain=SMU3 0..3V 20mA`), then `+N ch` and `+N routes`; the flags are
never cut. `tests/unit/test_summary_information.py` perturbs every parameter of every recipe's example request: every
change of a shown fact changes the summary, and a change that reaches the instrument without changing it must be a
listed parameter with its reason. Not shown: a level inside a channel's span, the order of the same pulses or levels,
transition times and waits, measurement settings (ranges, ADC, sampling interval), search criteria, a duration change
below three significant digits, and, in the compact form only, a pulse's frequency, `SER` load and module types.

## Sources, routes and runs

**Switches and routes.** The station declares its 16440A selectors, SCUU, ASU and RSUs (`station.yaml#switches`); a pin
map reaches a terminal through one (`SEL1.OUT1`). A plan lists its routes (`envelope.routes`) and applies them phase by
phase (`routes_by_phase`, through `Transaction.apply_routes`): the whole phase passes `check_route` before the first
write, `ERMOD 1` precedes `ERSSP`, the transaction waits the relay settle time (10 ms, `TODO(verify)[L7.A4]`) and reads
every touched output back (`RouteNotVerified` on a mismatch). Before a routed plan runs every involved output and
every present selector port must read `rest` (R-ROUTE-01). Unknown wiring (`null` inputs) or presence blocks on
hardware; on the simulator only, a `null` input takes the scenario's cabling (`ConfigBundle.planning_station`), the
confirmation stays. The selector's SMU path carries Force only, so a Kelvin role never uses it.

**RSU "From SMU" input.** At most ±25 V ("Or the RSU will be damaged", WG p20 (1-8)) and 100 mA (WG p16 (1-4)) in
every RSU state. R-RSU-01 and the guard hold the SMU the station records on that input to it; on hardware every SMU
plan above the limits is blocked while any RSU input is `null`. After bring-up L8 cables SMUs to the RSUs, work above
±25 V (BDV, TDDB, SILC, breakdown search) needs an SMU no RSU is cabled to.

**Sources without compliance.** The HV-SPGU and the WGFMU have no current limit (`max_abs_i: null`); their pulse or
waveform envelope bounds them. Free run cannot be expressed. Every pulse terminal needs a human-declared `pulse`
envelope in the DUT profile (R-PULSE-02). The HV-SPGU sets its level for the declared load `SER`, so an open load sees
`|V|·(SER+50)/SER`, twice the set level at 50 Ω: R-SPGU-01 compares this open-load level with the module (40 V), the
hard limit and the DUT's pulse limit, and bounds a short behind the terminal, `V_open/(50 Ω + min_series_ohm)`, to
100 mA, except on a terminal declared `high_z` (below, residual). Kind `spgu_pulse` stores every SPGU program it will
start (`plan.program.spgu_programs`) and R-PULSE-01 checks each, so the summary and the rules judge exactly what runs;
each output starts only after `SPST?` reads 0 and is polled to its end with abort checks; one that does not stop gets
`SPP`. The driver never lets the instrument set `SER` itself and never builds free run (`SPRM 0`).

**MFCMU.** Every MFCMU source command passes `check_ac` (`FC`, `ACV`, `DCV`, both ends of every `WDCV`/`WFC`/`WACV`
sweep, base and pulse of `PDCV`/`PWDCV`, `MDCV`); a correction measurement (`CORR?`) is refused unless the same driver
wrote the frequency list and the guard admits the AC level at each frequency. C-V plans need fresh corrections still
active on the instrument (`CORRST?`, R-CORR-01); correction recipes always need `physical_setup`. Every SCUU path
change (`SSP`) passes `check_route`; it switches outputs on and resets the SMUs (PG p520 (4-202)), and its modules are
never named in `CN` (error 323).

**SMU kinds.** Every source command passes the guard before anything is written: sampling sources (`MV`/`MI`, again
for every continuation block), pulse sources (`check` at base and every level, `check_pulse` per trigger; the `PT`
table of R-PULSE-01: HR/MP/HPSMU 500 µs–2 s, PG p486 (4-168), p487 (4-169)), the staircases at both ends, a search or
quasi-pulse (`LSV`/`LSI`, `BSV`/`BSI`, `BDV`) at start and stop, the quasi-static C-V source (`QSV`) at start and stop
(no kind enables the smart operation `QSO 1`; every setup sends `QSO 0`). Every measurement runs with the
instrument's automatic abort (`MSC 2,2`, `WM 2,1`, `LSM`/`BSM 2`, `QSM 2`): a compliance, overflow or oscillation
stops it inside the instrument and the sources return to their base or start value. Stress-measure (BTI, IGZO bias
stress, HCI, SILC) is built from guarded blocks (`catalog/blocks.py`) whose envelope covers every phase; every stress
and breakdown recipe is `destructive` and always confirmed, and the summary names the stress level and schedule.

**GNDU budget (R-GNDU-01).** Every current returning through the GNDU (4.2 A, UG p58 (2-18)) is bounded at plan time by
the compliances of the plan's channels plus the expected currents of the sources without compliance, whenever a role
or any pin-map pad is on the GNDU; the simulator accounts the returning current (`gndu_peak_a`).

**Program/read (`pulse_read`).** One terminal is pulsed (HV-SPGU, SMU pulse or WGFMU) and read by SMUs after every
operation; a read SMU on the pulsed pad is a second role naming that terminal, so the pad's envelope bounds both.
Routes per phase (`erase`/`program` → PGU, `read` → SMU, `rest`) are guarded, settled and read back at every
application; before a relay moves every read SMU is set to its pulse level (0 V unless a bias role declares
`pulse_bias`), so no SMU is switched onto the pad at a read level and no pulse meets a driven SMU. Endurance bursts
(`SPRM 1`, at most 1,000,000 periods per output) are stored and checked like any program and count toward
`soft_pulse` and the DUT's `max_count`. Long waits are cut into checkpoint segments.

**WGFMU.** Reached only inside a transaction's WGFMU phase (`session/wgfmu_phase.py`): the FLEX link releases its
exclusive VISA lock (the library opens its own VISA session), the library session opens, `initialize` resets every
WGFMU channel, and the kind gets the guarded `WgfmuDriver`, which checks the whole program before its first library
call (every channel in the allowlist, every pattern through `check_waveform`, every sequence through
`check_sequence`; `check_program` for the catalog programs of fast BTI and program/read, whose executions are the
catalog restricted to one entry). A channel connects only through its declared RSU route. The run polls the sequencer
at most 1 s apart with an abort check; `done` (10001) is not "data ready" (10000), so polling goes on until
`completed` within the hung-run limit (WG p149 (4-79), p111 (4-41)). No execution starts after one whose WGFMU reading
saturated (`V`) or whose SMU monitor reached a limit. A `table` waveform whose first or last level is not 0 V gets a
70 ns lead or tail from 0 V (WG5 p25 (1-15)). SMU bias roles are set over FLEX inside the phase after
`WGFMU_initialize` (WG Ex. 10). If bring-up L8 shows that releasing the lock is not enough, the fallback
`settings.wgfmu.flex_during_phase: close` closes the FLEX link during the phase (a kind that sends FLEX inside the
phase keeps it open, audited `flex: unlocked (flex_io)`).

**Asynchronous runs.** Above 300 s a plan runs asynchronously: `run_plan`/`run_confirmed_plan` return `running` once
the transaction holds the instrument, and a worker thread (of the server, or of the CLI in the foreground) runs the
kind. Its checkpoints, at most 30 s apart (R-RUN-02), write `progress.json` and `partial.csv` and poll the resource's
abort file `data/state/abort-<resource>.json`, which `safe_shutdown` from any process writes: the run stops at its next
checkpoint (`cancelled`), runs the verified cleanup and removes the file. Every run, synchronous too, honours the abort
file; a run ignores only a request already there when it started (by identity, never by clock) and requests for
another run; an unreadable abort file counts as a request. One run at a time per instrument (the lock); meanwhile
`station_status` answers `busy` from the cached snapshot and a second run request is `busy`. Auto-calibration is off
(`CM 0`) during an asynchronous run, because it fires after 30 min with the outputs switched off and would calibrate
with the DUT connected; the cleanup's `restore` step puts it back (R-CAL-02). The MCP server's shutdown hook (stdin
closed, SIGTERM, interpreter exit) and the CLI's Ctrl-C request the abort of their run and wait up to 10 s; the worker
is a non-daemon thread, so the process stays until the cleanup is verified.

## Cleanup and fault latch

Every instrument action runs inside one transaction (`session/transaction.py`). On any exit, errors, interrupts and
guard violations included, `run_cleanup` (`session/cleanup.py`) runs this sequence; `safe_shutdown` and the in-flight
recovery run the same one:

1. `abort`: `AB` when a measurement was triggered and not read to its end; the data the abort leaves is kept in `raw/`.
2. `spgu_stop` (a mainframe with an HV-SPGU, known from the run's `UNT?`, else read once; unreadable counts as
   present): `SPP` while `SPST?` reads 1, `SPP` also when `SPST?` cannot be read (`DZ` is no SPGU stop condition, PG
   PDF 142).
3. `wgfmu` (after a WGFMU phase whose safe state is unconfirmed; in `safe_shutdown` and the recovery on every
   mainframe with a WGFMU when the library is loadable): `abort`, `initialize`, every channel disconnected, the
   library session closed, the FLEX link locked again. The phase exit always runs it; a failure there fails the run
   and leaves the step to the cleanup.
4. `zero`: `DCV ch,0` and `ACV ch,0` on every MFCMU the transaction drove (an MFCMU at 0 V DC bias may read `00` in
   `LOP?` with its AC level on, PG p446 (4-128)), then `DZ`.
5. `routes` (stations that declare switches): every 16440A selector, SCUU and ASU not recorded absent back to its
   `rest` state through a guard that admits nothing else (selector: `ERMOD 1` + `ERSSP port,rest` on every declared
   port; SCUU: `SSP` only when an output is on a non-rest input; ASU: `SAP ch,0` when on AUX).
6. `disconnect` (`CL`), then `drain_errors` (`ERRX?`).
7. `verify`: every output off (on hardware `LOP?` `00` for every slot and, with an SPGU, `SPST?` 0; on the simulator
   its own state, MFCMU DC bias and AC level, SPGU output and WGFMU state included) and every declared switch output
   at rest (`ERMOD?`, `ERSSP?` per port, `*LRN? 81`, `*LRN? 62`; recorded as `cleanup.switches_after`). On hardware
   the RSU relays have no read-back: the library's acceptance of every `disconnect` and of `close_session` is the
   evidence, and the FLEX link must be locked again.
8. On any step error: `device_clear` and one retry of the sequence. After a verified cleanup of an asynchronous run
   (or a recovery of one), `restore` puts the auto-calibration switch back; it touches no output.

**`LOP?` positive control (hardware).** An all-`00` answer proves the outputs off only if `LOP?` reports this
instrument's output switches at all, so every run that switches outputs on reads `LOP?` once right after `CN`, before
any level (the outputs force 0 V): each switched-on SMU, and the MFCMU of a C-V or correction run, must report a
non-`00` code (an MFCMU at 0 V DC bias: `TODO(verify)[L6.A2]`). The reading is audited and stored in the manifest
(`cleanup.positive_control`) next to the cleanup's answer. A slot that reads `00` stops the run before any level
(`PositiveControlFailed`) and the cleanup refuses to call its own all-`00` answer verified. `system.*` runs and
`safe_shutdown` switch nothing on and have no control.

**Fault latch.** If the safe state cannot be verified, a persistent fault latch (`data/state/fault.json`) is set: every
sourcing path refuses (R-FAULT-01) until a human runs `b1500 fault clear`, which succeeds only after a verified safe
shutdown and clears, in the same hold of the instrument lock, only the latch it read first. A transaction reads the
latch again once it holds the lock. An unreadable `fault.json` counts as latched, a corrupt in-flight marker as an
unfinished transaction; neither stops `safe_shutdown`, `fault clear` or `lock status`. When the latch cannot be written
(a file held open past the write retry, a permission error), the report says so (`latched_fault: false` with
`latch_error`), the process holds the latch in memory and refuses sourcing until a clear, writes it at its next
transaction or `safe_shutdown`, and the in-flight marker stays. An interrupt that arrives while a transaction ends (a
second Ctrl-C during an audit write) waits until the cleanup, the latch and the release have run.

**In-flight marker and recovery.** A transaction writes `data/state/inflight-<resource>.json` (the resource in its
canonical spelling: `GPIB0::17` and `GPIB0::17::INSTR` are one instrument) and removes it only after a verified cleanup
or a written latch. A crash leaves it; the next transaction or `safe_shutdown` on that resource runs the recovery
cleanup first and archives the dead run `aborted` from its start record `run.json` (plan, tier, summary and consent as
approved; never from the plan store). Lock and abort file are per resource too, while the fault latch holds every
resource of the data folder. The instrument lock is an OS file lock, released when its process dies.

**`safe_shutdown`** is never gated: not by a latched fault, a missing reason or an invalid configuration. With an
invalid configuration it runs on this process's last valid configuration or on the files that load (the settings; the
station when it loads; on the simulator the scenario), runs the recovery and names the files that do not load; only
settings that do not load (or that R-CFG-01 refuses on visa) leave it nothing to reach, and its refusal says outputs
may still be on. `station_status` then still reports the latch, the marker, the lock holder and a running run (file
reads only). A stale marker of this resource, or outputs on while no run holds the instrument, makes `station_status`
answer `fault` with `interrupted_run`. From another process `safe_shutdown` writes the abort request and waits up to
`segment_max_s` + 35 s for the lock; a one-segment run that lasts longer makes it answer `busy` while the run ends with
its own verified cleanup. In the server that runs a synchronous run it writes the request first and waits for the
run's tool call.

**The global invariant.** If any source command reached the transport, zero and disconnect follow the last one and the
simulated instrument is safe, or the fault latch is set; no source command outside the compiled envelope reaches the
transport; `blocked` and unconfirmed plans never open it. `tests/safety/test_global_matrix.py` checks it for every
registered kind (one body per family path) × every simulator fault, a Ctrl-C, a buggy body and a cancel × the positions
configure, route, pulse/AC on, execute, readback, checkpoint and cleanup; afterwards every SMU is at 0 V and off, the
MFCMU at DC 0 V and AC off, the HV-SPGU stopped, every WGFMU channel disconnected with the session closed, every
selector at rest, or the latch is set with `cleanup_unverified`; recoverable faults must not latch.
`tests/safety/test_refusals_open_no_bus.py` shows for every recipe that unconfirmed and blocked plans open neither the
VISA session nor the WGFMU library.

**Read-only probe and configuration bootstrap.** `b1500 doctor --probe` and `b1500 bringup propose-station` reach the
instrument only through `Session.read_only`: its `ReadOnlyTransport` passes a command only when it is one query and
refuses every setting command, a device clear and a serial poll, so neither can switch an output. The proposal goes to
`work/bringup/`; only the human adopts it (`config adopt`), which refuses a file that does not validate or would break
the configuration, writes nothing then, and keeps the replaced file as `<file>.bak`.

**WGFMU library binding.** `transport/wgfmu/dll.py` is the only module that imports `ctypes` and loads `wgfmu.dll`. It
loads nothing until the first library call, and only after a pure-Python read of the DLL says this 64-bit Python can
load it (x64 header, every export the binding needs); a 32-bit DLL is refused ("install library >= A.03.00"). Strings
that are not ASCII and numbers that are not finite C values are refused before the library.

## Residual risks

What the kernel does not prevent, in one place; each is accepted by the owner (D3, OD-3, OD21-5, OD30-10) or settled
on hardware at the named bring-up steps.

**Routes.**
- `ERSSP?` reports the commanded selector state: a relay welded without the B1500A noticing is found only by the
  human at the selector check (L7, LEDs and relay clicks; negative control `erssp_negative`, the settle time
  `relay_settle`). The RSU relays have no read-back (L8). An SCUU or ASU that does not answer is treated as not
  installed: nothing to restore, plans through it blocked.
- Wiring the human records wrongly is not detectable before the L7 scope check (`unverified_topology` keeps routed
  plans confirmed until `certainty: verified`). The RSU "From SMU" limit protects only the SMU recorded on each input:
  one cabled there but recorded otherwise is held only by the 42 V ceiling (L8).

**DUT envelope.**
- A DUT profile limits each pad to ground; two pads may see twice that between them unless the profile lists the pair
  (`pairs`, judged at \|Va\|max + \|Vb\|max). A pad the plan reaches nowhere is not bounded by the plan.
- Voltage compliance has no opposite-polarity limit (EX p354 (4-60)); the current compliance's opposite-polarity margin
  is counted at 12 % of the covering range until a real unit is measured (the simulator keeps compliance symmetric).
- A pad's DC `max_abs_v` also bounds pulse peaks, so a `pulse.max_abs_v` above it widens nothing (fails closed).
- One envelope, two tiers by design: a DC, SMU-pulse or WGFMU level outside the DUT profile asks for `dut_envelope`,
  while an HV-SPGU open-load level above a pad's pulse limit (R-SPGU-01) and an MFCMU AC level above `ac.max_vrms`
  (R-CMU-01) are blocked; the blocks are the stricter side.

**Sources without compliance.**
- **SPGU `high_z` residual (OD-3):** on a terminal the human declares `high_z` (an insulated gate, a capacitor plate)
  the short-circuit bound is not enforced; every summary shows it as `Isc<=X A residual`, so it is approved knowingly.
  A wrong `high_z` declaration (a leaky or broken gate) is the accepted risk; `SER` below 1 kΩ there is blocked.
- **WGFMU (no compliance):** its current is bounded only by its measurement range (about 10 mA; in PG mode about
  100 mA into a short, 5 V behind 50 Ω, WG p16 (1-4)) and the DUT profile's levels; R-GNDU-01 budgets the return. An
  over-range reading saturates and is flagged `V`, never trusted; the threshold on hardware is `TODO(verify)[L8.A12]`.
- SMU pulses keep their compliance; in pulsed mode auto ranging measures on the compliance range, so a generous
  compliance hides small currents in the noise.

**Measurement and stress.**
- The duration estimate counts integration time only; range changes and the high-speed ADC's own averaging add time
  the manuals do not quantify (EX p363 (4-69), PG p358 (4-40)). The sweep read timeouts add one line cycle per such
  reading until the bring-up measures it (`TODO(verify)[L2.A3, L4.A4]`); a slower sweep fails with `transport_error`.
- After an automatic abort the instrument returns `199.999E+99` in later source slots too; its status letter is
  `TODO(verify)[L3.A6]` (`V`, `W` or `E` accepted) and the table holds an empty source cell.
- Between instrument-timed hold blocks, from a hold to the next read's trigger and between WGFMU executions the output
  stays at the stress level for the host's round trip (milliseconds, unrecorded in `t_s`; that `WGFMU_update` keeps it
  there: `TODO(verify)[L9.A9]`); after an automatic abort in a hold the DC stress stays on, current-limited, until the
  cleanup's `DZ`.
- A plan that cycles 10^9 times holds the instrument for hours; R-RUN-02 blocks plans beyond `max_async_run_s`.

**Cancel latency.** A cancel (`safe_shutdown` from any process, Ctrl-C, the MCP shutdown hook) lands at the next
checkpoint: at most one segment (30 s; WGFMU within one 1 s status poll; a sampling block ≤ 25 s). Five kinds run as
**one segment without a cancel point**; they are synchronous only (R-RUN-02 blocks an asynchronous plan without
checkpoints), and a cancel waits for the segment to end. While it waits the run sources nothing beyond its approved
envelope:

| Kind | One segment is | Bound of the wait |
|---|---|---|
| `smu_staircase` | one staircase sweep (`XE`; `WM 2,1` aborts it at compliance, overflow or oscillation) | the plan's estimate, ≤ 300 s; read timeout 2 × estimate + 10 s + one line cycle (20 ms) per step and auto-ranged measured channel (`TODO(verify)[L2.A3, L4.A4]`) |
| `smu_search` | one linear/binary search or quasi-pulsed spot (`XE`, interrupted only by `AB`) | the estimate (= `max_segment_s`), ≤ 300 s; read timeout 2 × estimate + 10 s + 20 ms per monitor reading |
| `smu_qscv` | one quasi-static C-V sweep (`XE`; `QSM 2` aborts at compliance) | the estimate, ≤ 300 s; read timeout 2 × estimate + 10 s (fixed `QSR` ranges: no allowance) |
| `cmu_correction` | one open/short/load measurement over its frequency list (`CORR?`), or the phase compensation (`ADJ?`) | `CORR?`: 2 s + 0.5 s per frequency (≤ 34 s for the 64-frequency maximum), read timeout 10 s + 2 s per frequency; `ADJ?`: about 35 s, read timeout 90 s (estimates, `TODO(verify)[L6.A2]`) |
| `system` | one `*TST?`/`*CAL?` or the library's self-test/self-calibration call | `*TST?` 120 s, `*CAL?` 60 s (estimates, `TODO(verify)[L1.A3, L8.A2]`); read timeout 250 s / 130 s; the library's own call timeout 600 s |

**Ended processes.**
- A hard kill (SIGKILL, Task Manager, power loss) of the server or CLI during a run leaves the outputs, the routes and
  `CM 0` as they were until the next transaction: every new run is refused (R-FAULT-01, unrecovered in-flight marker)
  until `safe_shutdown` runs the recovery and archives the run `aborted` with its rows and consent record. Runbook
  `async-run-interrupted`; drills at L9.
- **Codex headless turn end:** codex-cli 0.170.0 in `codex exec` ends the MCP server at every turn end without its
  shutdown hook, a hard kill for a running asynchronous run; the next turn's `safe_shutdown` recovers it. In an
  interactive session the server stays up between turns.
- **Session end on Windows:** on macOS and Linux Claude Code ends its server with SIGTERM and the hook cancels the run.
  Windows has no SIGTERM, so until bring-up L10 records how each harness ends the server on the lab PC (L10.A2,
  `session_end_async`), closing a harness session during a run counts as a hard kill ([operator.md](operator.md)).

**Bus and library.**
- **Locked bus:** when another VISA client on this PC holds the instrument's exclusive lock, a run or snapshot is
  refused (`busy`), but `safe_shutdown` cannot reach the instrument: it reports `unverified`, latches the fault and the
  outputs stay as the other client left them. A program on another VISA library may not see the lock.
- EasyEXPERT runs on the B1500A itself and takes no lock, so it is never detected; only the human ends it before a
  session (bring-up S0, step R3; what a run meets while it runs: `TODO(verify)[L0.A8]`). During a WGFMU phase the FLEX
  lock is released and another VISA client could send commands.
- Without a loadable library `safe_shutdown` cannot reach a WGFMU another program left connected. That `initialize`
  resets the WGFMU only (an SMU bias survives) holds in the simulator and is `TODO(verify)[L8.A7]`; that opening a
  library session changes no output is `TODO(verify)[L0.A2]`. A library that crashes inside a call ends that call as a
  library error, but its effect on the instrument is the library's.
- `LOP?` reading `00` proves the outputs off only with its positive control (L1). `ADJ? ch,0` in the read-only probe
  re-applies the last phase compensation (`TODO(verify)[L6.A3]`, `adj_read_only`).

**Consent.** The summary echo is neither single-use nor dated: the same plan runs again on the same text (a die batch),
and an identical request validated again after its plan expired gets the same summary. A difference the summary does
not show (the list above) is not bound by the text.

**Harness and configuration (D3).** Human approval is the coding harness's own tool confirmation; what holds and what
does not:
- **Approvals off** is a supported mode (OD30-10): with Codex `approval_policy = "never"`, `danger-full-access` or
  `--yolo`, or Claude Code `bypassPermissions`, no harness prompt stands between the agent and its own calls. On Codex
  `run_confirmed_plan` then gets no prompt (whether an interactive session runs or refuses the call is not verified;
  headless `codex exec` refuses it), so consent rests on the agent's stop rule (`AGENTS.md` rule 3) and the
  server-checked echo; Claude Code still prompts, because the server flags the tool to require user interaction.
  Whether the guard hook runs in `bypassPermissions` is not verified (L10.P3). The deny and `forbidden` rules, the
  human-only commands' terminal check and the kernel hold in both modes; the acceptance runner pins its own non-bypass
  mode on every turn.
- **The agent's own code.** An agent with a shell can import the library, write a raw PyVISA script or answer the CLI's
  y/N itself; such code bypasses every software limit and only the open interlock (±42 V in hardware) still holds.
  Instructions, deny rules and the guard hook make this unlikely, not impossible.
- **Configuration edits.** An agent with write access to the clone can loosen soft limits, DUT profiles or pin maps in
  `config/local/`, or delete the fault latch in `data/state/`. The run manifest's configuration hashes show it, and no
  configuration exceeds the hard ceiling. Codex has no hook and no path rules: in `workspace-write` it can write any
  file of the clone, `scripts/hooks/`, `validation/hw/` and `recipes/` included; `hw_validated` still counts only with a
  reviewed record whose digest matches (R-REC-01; the commit review and `b1500 dev recipe-check` are the backstop),
  `b1500 doctor` lists every changed file outside `work/`, `data/` and `config/local/` (`clone files`), and
  `harness init --check`, `doctor` and `update` compare the guard hook with the committed one.
- **Harness built-ins outside the guard hook (OD21-5):** the `PreToolUse` hook runs for
  `Bash|PowerShell|Write|Edit|MultiEdit|NotebookEdit`; Claude Code also offers `Monitor` (a shell command in the same
  environment as `Bash`) and the schedule and remote tools `CronCreate`, `RemoteTrigger`, `ScheduleWakeup`,
  `EnterWorktree` and `PublishPlugin`. Neither the hook nor the deny rules see a command run through them; the boundary
  there is the kernel and the instructions. Every acceptance session and qualify report lists them as a `harness
  contract` WARN, plus a separate WARN when the agent calls one ([acceptance/README.md](acceptance/README.md)).
- **Interactive-only facts:** that the approval prompt of `run_confirmed_plan` displays the `summary` and that `/hooks`
  lists the guard hook are human checks (deployment steps 8.5, 9.4–9.5), listed in every qualify report and repeated
  on the lab PC after a version change.
- **Rules match text.** The Codex `forbidden` rules and Claude Code's deny rules stop the spellings they name (`b1500`,
  `uv run b1500`, the `.exe`, `uv run --frozen` and `env` forms); a variable, a quote trick, `xargs` or a `python -c`
  call passes them and meets the human-only commands' terminal check. The harness files and what they allow, ask and
  deny: [deployment-windows.md](deployment-windows.md) §"Harness permissions".

**Physical backstop.** Keep the interlock open: outputs then stay at or below 42 V in hardware (UG p142 (3-64); PG
p442 (4-124), `INTLKVTH` factory setting; no recipe works above it); every recipe sets a per-channel compliance; the
shield box encloses the DUT. On the development Mac only the simulator runs, so the tiers there are behaviour tests,
not protection.
