# Safety model

How the B1500A test agent decides what may run, who must confirm it, and what happens when something goes wrong.
This page describes what is built and is authoritative together with [architecture.md](architecture.md); the plans
in [design/](design/README.md) are frozen rationale. Code: the rules engine, the built-in rules, tiers, confirm
reasons and the plan summary (`src/b1500_test_agent/rules/`); the guard's DC, pulse, AC, route and waveform checks
(`driver/guard.py`); the session with its per-transaction bus, the cleanup and the fault latch (`session/`);
asynchronous runs with checkpoints and the cross-process abort file; the admin commands' code guards; the harness
wiring (Codex `prompt` rules, Claude Code permission rules and the `PreToolUse` guard hook). The simulator test suite checks the global invariant
over every kind, fault and position (section "Cleanup and fault latch", end). Facts only hardware settles are marked
`TODO(verify)[<step ids>]` with the bring-up steps that settle them; the residual risks are collected in section
"Residual risks".

## Principles

- The instrument is never a raw command endpoint. There is no MCP tool or CLI command that passes FLEX text
  through.
- Safety is enforced in the Python core, not in prompts. Skills and `AGENTS.md` make the agent behave well; the core
  makes misbehavior ineffective within the limits below.
- Limits are data owned by a human (`config/local/`), with a hard ceiling in code that configuration can only
  tighten.
- Every action is auditable: plan, tier, confirmed summary, config-file hashes, every transport I/O, cleanup steps.
- The simulator is the default backend. An example config file can never select the real (`visa`) backend.

## Where checks happen

1. **Plan rules** (`validate_plan`, and again without I/O at the start of every run): recipe status, parameter
   ranges, pin map and DUT profile, module specs, hard and soft limits, compliance, run size. If a live snapshot
   is available at validation, the live-state rules run too and report problems early.
2. **Pre-execute rules** under the instrument lock with fresh live state (the transaction has already refused a
   latched fault before any I/O and recovered a stale in-flight marker): instrument identity and module inventory
   match the station profile, interlock state, pre-existing instrument errors, calibration state (the
   auto-calibration switch is read with `*LRN? 31` before every run).
3. **`OutputGuard`** on every single source command: the channel must be in the plan's allowlist, the level and
   compliance inside the compiled envelope, the compliance non-zero. Each source family has its own check, each
   refusing before anything reaches a transport (FLEX bus or WGFMU library): `check_pulse` (SPGU and SMU pulse
   trains: the level at the DUT including the `SER` divider, width, duty, pulses and on-time per start; a count
   below 1, i.e. free run, is refused), `check_ac` (MFCMU AC level, DC bias, frequency), `check_route` (a switch
   route is one of the plan's routes or returns a declared output to its `rest` state; `pgu_open` only on selector
   CH 1) and `check_waveform` (every WGFMU level, the 10 ns grid, the vector count and time, before `add_vectors`).
   An SMU the station records on an RSU's "From SMU" input is held to that input's ±25 V and 100 mA on top of its
   envelope (`rsu_input_exceeded`; WG p20 (1-8): above it the RSU is damaged).
   Every check also holds |V| and |I| to the code ceiling whatever the envelope says (`ceiling_exceeded`): R-LIM-02
   already bounds every envelope by it, so this refusal only catches a kind, config or envelope bug.
4. **Quality classification** after the run: each data point's status code makes it ok, limited or untrusted.

Configuration is re-read (by digest) on every service call, so a rule change applies to the next call.

## Limits and defaults

`config/policy.example.yaml` (conservative; a human may tighten them in `config/local/policy.yaml`):

| Setting | Default | Effect |
|---|---|---|
| `hard_limits` | 42 V, 100 mA compliance | Above → `blocked`. Code ceiling `HARD_CEILING_V = 42.0`, `HARD_CEILING_A = 0.1`; a policy above it is invalid config |
| `soft_limits` | 10 V, 10 mA compliance | Above → `needs_confirmation` (reason `soft_limit`) |
| `interlock.required_above_v` | 42 V | Above → the interlock must be recorded as working and be closed |
| `run_limits` | points per run: SMU 10,001, CMU 10,001, WGFMU 4,000,000 per channel (one value per family); 300 s per synchronous run; async above 300 s, confirmation above 600 s (`long_run`), block above 24 h; segments ≤ 30 s | Points above → `blocked` (R-RUN-01, R-WG-02); a synchronous plan above 300 s, an async plan above 24 h or with segments above 30 s → `blocked`; above 600 s → `needs_confirmation` (`long_run`, R-RUN-02; the planner sets `mode: async` above 300 s) |
| `pulse` | 5 V at the DUT, 10,000 pulses, 60 s on-time, duty 0.5 | Above → `needs_confirmation` (`soft_pulse`, R-PULSE-03) |
| `cmu` | 10 V DC bias, 50 mVrms AC | Above → `needs_confirmation` (`soft_cmu`, R-CMU-01) |
| `corrections` | phase + open + short, at most 8 h old (a policy may add `load`, never drop one) | C-V without them → `blocked` (R-CORR-01) |
| `plans.ttl_h` | 24 h | Older plans must be validated again |
| `quality` | ok `N`; limited `C T`; untrusted `V X F D G S U` | Limited points are excluded from fits; extraction from untrusted data is refused unless forced, and then flagged |

Limits compare magnitudes and are exclusive: a value equal to a limit passes (10 V is `ok`, 42 V needs
confirmation, 42.5 V is `blocked`). Every voltage and current check runs over the plan's compiled envelope, the
same per-channel numbers the `OutputGuard` enforces, so the rules and the guard cannot disagree. Module
specifications from the manuals (voltage, current and V-I envelope per SMU type; rows for the HV-SPGU, SMU
pulses, WGFMU, MFCMU, SCUU and ASU, each citing its manual page, `driver/modules.py`) block a plan regardless of
policy. Pulse and waveform rules read the channel's pulse/waveform envelope (what the guard enforces) and the kind's
**source plan** (`plan.program["sources"]`, `models/sources.py`: the nominal pulse trains and the WGFMU waveform
program, hashed with the plan).

## Implemented rules

Each rule is one function in `rules/builtin/` (`core.py`, `limits.py`, `run.py`, `pulse.py`, `route.py`, `cmu.py`,
imported in this order, which is the finding and summary-flag order),
registered with a stable id. Thresholds come only from the config
files, recipe parameter ranges and the code tables named below. Every finding carries the rule id, severity,
message, observed value, limit and **source**: the resolved file and key (`config/local/policy.yaml#soft_limits.
voltage_v`, or `config/policy.example.yaml#...` when the simulator runs on the committed examples), the recipe field
(`recipes/mosfet/idvg.yaml#params.vg_stop.range`), a code constant (`code:...`), the live snapshot (`live:...`), the
plan (`plan:...`) or a state file (`data/state/fault.json`). "pre" = `pre_execute`.

| Id | Phase | Check | Outcome | Source key |
|---|---|---|---|---|
| R-CFG-01 | plan | Policy hard limits within the code ceiling; backend `visa` only with `config/local/{settings,station,policy}.yaml` and no `B1500_CONFIG_DIR`, no `B1500_DATA_DIR` and no `B1500_HOME` naming another clone (the state folder must be the clone's own); the plan's backend is the configured one; the policy, station, pin map and DUT profile in the rule context are the loaded ones. Files that do not parse or validate never reach the engine: the loader reports `invalid_config`, and `config_findings()` turns each problem into an R-CFG-01 block; a pin map or DUT profile that does not load (or names an undeclared switch) is disabled by name instead: the configuration stays valid, no lower-layer file stands in, R-PIN-01/R-DUT-01 block the plans that name it | block | `policy.yaml#hard_limits.*`, `settings.yaml#backend`, the config file |
| R-FAULT-01 | plan | No latched fault; no unrecovered in-flight marker of the plan's resource (under the lock the transaction itself refuses a latched fault and recovers the marker before any I/O) | block | `data/state/fault.json`, `data/state/inflight-*.json` |
| R-REC-01 | plan | Recipe status for the backend: a recipe whose kind has no code path on this backend → block (every shipped kind runs on sim and visa); `hw_validated` counts only with its reviewed record (`validation/hw/<recipe_id>.yaml`: reviewer, `result: pass`, hardware runs, `recipe_sha256` = the recipe file's current definition digest; `RecipeRegistry.hw_record`), otherwise the recipe is treated as `sim_validated` with a warn naming the record (a status-only edit of a recipe file keeps `first_hw_run`); on visa `draft` → `draft_recipe`, `sim_validated` → `first_hw_run`, `generic.*` → `adhoc_recipe`; on sim `draft` → warn | block / confirm / warn | recipe `#status`, `#kind`, `#id` |
| R-PARAM-01 | plan | Every requested parameter is declared, every declared one has a value, and type, choices, range and unit match the recipe's `ParamSpec`; resolved values equal the requested ones; a `file` parameter is a `recipes/waveforms/` or `work/waveforms/` CSV path the planner read (exists, inside its folder after links, at most 1 MiB; its sha256 is in the plan) | block | recipe `#params.<name>.{range,type,choices,unit}`, `plan:resolved_params.<name>`, `plan:files.<name>` |
| R-PIN-01 | plan | Pin map exists (a disabled one blocks with the reason); every non-optional role is mapped to a channel, the GNDU, an MFCMU side (`7H`/`7L`, only for `cmu_high`/`cmu_low` roles, which need one; a role with `bind: cmu_side`, the correction recipes' `high`/`low`, uses the pin map's terminal on its side, whatever its name) or a switch output (`SEL1.OUT1`; an MFCMU role through an SCUU output takes that output's side: output 1 CMUH, output 2 CMUL); the plan binding agrees with the pin map and the station profile; channels exist and are used once; module type allowed by the role (default: the types of its function); `low_current` needs an HRSMU; the GNDU only for `ground` roles with `allow_gndu`; through a switch: the switch is declared and not absent, can connect the role's resource to that output, the channel on that input is recorded (not `null`) and the plan sets that route (`envelope.routes`; kinds without routing cannot use such a terminal); every envelope channel belongs to its bound role | block | `pinmaps/<name>.yaml#terminals.<role>`, `station.yaml#modules`, `station.yaml#switches[i].*`, recipe `#roles.<role>.*`, `plan:envelope.{channels.<ch>,routes}` |
| R-PIN-02 | plan | Pin map `certainty: unverified` | confirm `unverified_pin_map` | `pinmaps/<name>.yaml#certainty` |
| R-INV-01 | pre (plan with a snapshot) | A live snapshot exists and comes from the plan's backend; identity model = station mainframe; the module model in every bound slot = station profile | block | `station.yaml#mainframe.model`, `station.yaml#modules[i].model`, `live:snapshot`, `live:identity`, `live:inventory` |
| R-LIM-01 | plan | Per envelope channel: an SMU's \|V\|, \|I\| and V-I corners (voltage forcing: \|V\| with \|Icomp\|; current forcing `sweep_i`/`bias_i`/`step_i`/`sync_i`: \|I\| with \|Vcomp\|, the I-source corners); an HV-SPGU's 40 V open load, a WGFMU's 10 V, an MFCMU's 25 V DC bias; a role function the module cannot serve refuses; summed compliance within the GNDU's 4.2 A when a role uses the GNDU | block | `code:b1500_test_agent.driver.modules.MODULE_SPECS[<type>] (<manual tables>)`, `…SPGU_SPEC.max_open_v`, `…WGFMU_SPEC.max_abs_v`, `…CMU_SPEC.max_dc_v` |
| R-LIM-02 | plan | Per envelope channel: \|V\| ≤ `hard_limits.max_abs_voltage_v`, \|Icomp\| ≤ `hard_limits.max_abs_compliance_a`, never above the code ceiling; non-finite values block | block | `policy.yaml#hard_limits.*` (`code:...HARD_CEILING_*` if a policy object exceeds the ceiling) |
| R-LIM-03 | plan | Per envelope channel above `soft_limits.voltage_v` / `soft_limits.compliance_a` | confirm `soft_limit` | `policy.yaml#soft_limits.*` |
| R-DUT-01 | plan | A recipe with DUT roles needs a named, existing DUT profile that loads (a disabled one blocks with the reason) and describes every pad the plan reaches (else block; not for recipes whose roles all bind by `cmu_side`: the MFCMU corrections touch no DUT, a profile given anyway is checked): every bound role's terminal (GNDU and MFCMU Low ones included), every pad on a node an envelope channel drives and, when the plan drives anything, every pad on the GNDU. A pad reaches the channel or MFCMU side it names, through a switch output the inputs of the switch's `rest` state and of the plan's routes, and through an RSU output always the SMU on its From SMU input (WG p19 (1-7)); pads on one node are co-wired and each is held to what drives the node (`models/pads.py`; a finding on a co-wired pad names `the node of <role>`). Confirm: a pad's \|V\| (MFCMU High: \|DC\| + √2·Vac; Low side and GNDU 0 V) or the channel's worst current above its envelope, the worst current being a voltage-forcing SMU's \|Icomp\| + 12 % of the lowest range covering it (opposite polarity, EX p354 (4-60)), a forced current, or the MFCMU's nominal AC current; the sum of those currents above the `max_abs_i` of a pad on the GNDU (all of it can return through one pad); a `pairs` limit below \|Va\|max + \|Vb\|max for two pads the plan reaches. DUT device type not among the recipe's → confirm `dut_type` | block / confirm `dut_envelope`, `dut_type` | `plan:request.dut_profile`, `duts/<name>.yaml#terminals.<t>.max_abs_{v,i}`, `duts/<name>.yaml#pairs.<a>-<b>`, `duts/<name>.yaml#device_type` |
| R-COMP-01 | plan | Every connected channel has an envelope with non-zero compliance; voltage-forcing roles (`sweep_v`, `bias_v`, `step_v`, `sync_v`, `pulse_v`) set `icomp`, current-forcing roles (`sweep_i`, `bias_i`, `step_i`, `sync_i`) set `vcomp` explicitly and non-zero; the envelope compliance is `max_abs_i` of a voltage-forcing channel and `max_abs_v` of a current-forcing one (whose `max_abs_i` is the forced current, 0 A for a voltmeter); `pgu`/`wgfmu` roles are exempt (R-PULSE-*, R-SPGU-01, R-WG-* bound them) | block | recipe `#roles.<role>.settings.{icomp,vcomp}`, `plan:envelope.channels.<ch>.{max_abs_i,max_abs_v}` |
| R-IL-01 | plan, pre | When the envelope's max \|V\| exceeds `interlock.required_above_v`: the station records `interlock.available: true`; with live state, status-byte bit 3 is clear **and** no `ERRX?` 202/203 is pending (ATV-10 fallback); at pre a missing status byte blocks | block | `station.yaml#interlock.available`, `live:status_byte.bit3`, `live:errors` |
| R-GNDU-01 | plan | When a role uses the GNDU or the pin map lands any pad on it: the compliances of the SMU channels plus the expected currents of the sources without compliance (a pulse channel's short-circuit bound; an HV-SPGU without one 40 V / 50 Ω, a WGFMU 100 mA) ≤ 4.2 A | block | `code:…MODULE_SPECS[GNDU] (UG GNDU, PDF 58)` |
| R-RUN-01 | plan | Points ≤ `run_limits.max_points.<family>` (the smallest over the measuring families of the bound channels: `smu`, `cmu`; WGFMU points count per channel in R-WG-02) | block | `policy.yaml#run_limits.max_points.*` |
| R-RUN-02 | plan | Estimate above `max_sync_run_s`: an `async` plan (info; the planner sets `mode: async` there) or a blocked `sync` one; above `long_run_confirm_s` → confirm; above `max_async_run_s` → block; an async plan has checkpoints (`estimate.max_segment_s`, e.g. one sweep of a stepped run) at most `segment_max_s` apart, a kind without checkpoints cannot run asynchronously | info / confirm `long_run` / block | `policy.yaml#run_limits.*`, `plan:estimate.max_segment_s` |
| R-READ-01 | plan | A `pulse_read` plan with schedule `retention` whose program estimates one read's span (`program.read_estimate_s`, the `read_est_s` of `validate_plan`: derived from the read's points, integration and allowances, not measured; the WGFMU path has none): the planned gaps (the first read's time after the write, then each planned time less the one before, `program.read_times`) shorter than that span are counted; such reads start late (the run measures `t_s` and reports `read_lateness_max_s` and `late_reads`), a first read that soon after the write outlasts its own time since the write; the message names a larger `first_read`, fewer `reads_per_decade` or `vg_points`. A warning only: tier and consent summary unchanged | warn (count of short gaps) | `plan:program.read_estimate_s` |
| R-ALWAYS-01 | plan | Recipe `always_confirm` reasons (`destructive`, `system_self_test`, `system_self_cal`, `physical_setup` ...); kind `cmu_correction` always `physical_setup` (declared or not), the message naming the probe state the human sets up (`program.setup`: lift the probes, land them on a short, connect the load standard), and so does any plan whose program carries such a prompt (the QSCV offset measurement, probes lifted); a `file` parameter from `work/waveforms/` (ad-hoc waveform) | confirm (that reason; `adhoc_recipe` for the file) | recipe `#always_confirm`, `code:…run.PHYSICAL_SETUP_KINDS`, `plan:files.<name>` |
| R-ERRX-01 | pre (plan with a snapshot) | Pre-existing `ERRX?` entries drained by the snapshot are recorded | warn | `live:errors` |
| R-CAL-01 | pre | Auto-calibration state and the last completed self-calibration (archive) are recorded | warn if unknown, else info | `live:auto_calibration`, `data/runs/index.jsonl` |
| R-CAL-02 | pre | An async run records the auto-calibration state (`*LRN? 31`, also in the in-flight marker); the run sends `CM 0` before the kind and the cleanup's `restore` step puts the state back after a verified cleanup, or the in-flight recovery does when the run's process died (an unverified cleanup leaves it off) | info | `live:auto_calibration` |
| R-PULSE-01 | plan | Every pulse channel (`pulse_v`, `pgu`, or a pulse envelope) has a pulse envelope and compiled trains; each train inside its module spec (HV-SPGU: levels ±40 V at 1 mV, period 20 ns–10 s, width 10 ns–period−10 ns, delay, transitions 8 ns–0.4 s, resolutions, width ≥ leading/0.8, period ≥ delay + width + trailing/0.8, count 1–10⁶ or duration 1 µs–1 year, `SER` 0.1 Ω–1 MΩ; SMU: the `PT` table, 500 µs–2 s on HR/MP, period ≥ width + 2/10 ms; WGFMU: 10 ns grid) and inside the channel's pulse envelope; free run cannot be expressed; trains on a non-pulse channel and an invalid source plan block | block | `code:…SPGU_SPEC`, `…SMU_PULSE_SPECS[<type>]`, `…WGFMU_SPEC`, `plan:envelope.channels.<ch>.pulse.*`, `plan:program.sources` |
| R-PULSE-02 | plan | Every DUT pad the pulse channel reaches (its role's terminal and the pads co-wired with it) declares a `pulse` envelope (missing → block, never invented); open-load level, width, duty, pulses per run outside any of them → confirm | block / confirm `dut_envelope` | `duts/<name>.yaml#terminals.<t>.pulse.*` |
| R-PULSE-03 | plan | Above `policy.pulse` (level at the DUT, pulses per run, pulse time (programmed width), duty); a train whose base level is at least as large as its pulse level (it holds the larger level between pulses, which width, duty and on-time do not count) | confirm `soft_pulse` | `policy.yaml#pulse.*`, `plan:program.sources.pulses.<ch>[i].base_v` |
| R-SPGU-01 | plan | HV-SPGU channels: every train sets `SER` (recipe `load_ohm`); open-load voltage `\|V\|·(SER+50)/SER` ≤ 40 V, the hard \|V\| limit and the pulse `max_abs_v` of every pad the channel reaches; a `high_z` pad needs `SER` ≥ 1 kΩ; short-circuit current `V_open/(50 + min_series_ohm)` of the weakest pad (undescribed or `unknown`, else the smallest `min_series_ohm`) ≤ the hard compliance limit unless every pad is `high_z` (then an info residual shown in the summary); every channel's bound is recorded (info); a channel on the PGU input of a 16440A selector (not declared absent) also keeps the peak-to-peak short current `V_pp/(50 + 3.4 + series)` ≤ 0.4 A whatever the pad's impedance, `V_pp` = the open-load swing (largest minus smallest open-load level, 0 V included, over the channel's trains and stored SPGU programs, so a train crossing 0 V counts both polarities) (one block per short: none extra when the hard-limit check already blocks it; PGU input 0.4 A peak to peak, SEL p27 (21); PGU path 3.4 Ω, SEL p29 (23); SPGU output 50 Ω, UG p76 (2-36)) | block / info | `code:…SPGU_SPEC.*`, `code:…pulse.SELECTOR_PGU_MAX_A`, `policy.yaml#hard_limits.*`, `duts/<name>.yaml#terminals.<t>.{pulse.max_abs_v,impedance}` |
| R-WG-01 | plan, pre | WGFMU roles reach the DUT through their RSU (`RSU<ch>.OUT`, state `wgfmu`); on visa the library probe is loadable (x64; a 32-bit DLL → "install library ≥ A.03.00"); the bound channels are among `WGFMU_getChannelIds` (required before execution) | block | `pinmaps/<name>.yaml#terminals.<t>`, `live:wgfmu_library`, `live:wgfmu_channels` |
| R-WG-02 | plan | The waveform program fits the module and the plan: channel setups for every WGFMU role and nothing else; PG mode only 3 V/5 V ranges, current measurement only in Fast IV/DC (3302/3303); ≤ 2,048 vectors per pattern (3307), ≤ 512 sequences per channel (3305), no empty pattern (3306), counts 1–1.1·10¹² (3309); vector times 10 ns–10995 s on the 10 ns grid (3311); levels in the force range (3310) and the envelope; measure events inside their pattern, interval 10 ns–1.342 s (3312), average 0 or 10 ns–20.97 ms (3315) and ≤ interval (3316); no two events of one type overlapping on a pattern (the later overwrites the earlier, WG p138 (4-68)); adjacent measure events that change the averaging ≥ 100 ns apart (run-time 3051, WG p126 (4-56)); range events only with Fast IV current measurement, outside averaging windows, three or more > 2 µs apart, never on a pattern a sequence repeats; stored values per channel ~4 M per execution and ≤ `max_points.wgfmu` over the whole run (a catalog run in several executions counts each, `SourcePlan.runs`); the program inside the channel's `WaveformLimits`; every nominal pulse train at least the minimum pulse width of its channel's mode (PG 100 ns, Fast IV 300 ns, WG p16 (1-4)) | block | `code:…WGFMU_SPEC`, `policy.yaml#run_limits.max_points.wgfmu`, `plan:envelope.{waveform,channels}.<ch>`, `plan:program.sources.waveform` |
| R-ROUTE-01 | plan, pre | Every route of the plan (allowed routes, routes per phase, role `via`) resolves to a declared switch output that can take the state (`pgu_open` only on CH 1, ports 0 and 2); on visa the switch is `present: true`; phases apply only allowed routes or `rest` and name every allowed route; one source per switch output per phase; Kelvin roles never through a selector or an RSU (Force only: PG p154 (2-66), WG p20 (1-8)); pre: every output of the involved switches and every present selector port reads back its `rest` state | block | `station.yaml#switches[i].*`, `plan:routes_by_phase.*`, `plan:envelope.routes`, recipe `#roles.<role>.kelvin`, `live:switch_states.<switch>.<output>` |
| R-ROUTE-02 | plan | A route through a switch recorded `certainty: unverified`, or switch outputs mapped by an `unverified` pin map | confirm `unverified_topology` | `station.yaml#switches[i].certainty`, `pinmaps/<name>.yaml#certainty` |
| R-ASU-01 | plan | A role's measurement range (setting `irange`, or `asu_1pa: true` = the 1 pA range, e.g. `mosfet.gate_leakage` option `asu_1pa`) exists on its SMU and is no pulse-only range unless the role is `pulse_v` (MCSMU 1 A, HCSMU 20 A); a range that needs an ASU (1 pA HRSMU, 1–100 pA B1511B MPSMU) only with a declared ASU recorded `present: true` on that SMU's channel (`3` and `301` alike). On the instrument a missing ASU makes `RI ch,8` an error, which the kind's `ERRX?` drain turns into an abort before `XE`. A sampling plan (`smu_sampling`) with an interval below 2 ms: a warning per measured role naming the range the instrument then fixes (the smallest covering its compliance) and its high-speed ADC (PG p474 (4-156)) | block / warn | `station.yaml#switches[i].present`, `code:…MODULE_SPECS[<type>]`, `plan:program.interval` |
| R-RSU-01 | plan | An SMU cabled to an RSU's "From SMU" input (`switches[].ports.<out>.inputs.smu` of an RSU not recorded absent) stays within ±25 V and 100 mA whatever the RSU's state (WG p20 (1-8) "Or the RSU will be damaged", WG p16 (1-4) "SMU mode"; the 42 V ceiling does not protect it): every envelope channel recorded there (\|V\| = forced voltage or voltage compliance, \|I\| = compliance or forced current; a role bound through the RSU's SMU path or on the SMU's own channel alike); a plan route that puts an RSU output on its SMU path (not its `rest`) with that input unknown (`null`); on visa, while any RSU's input is unknown, every SMU channel of the plan above the limits (it may be the one cabled there) until bring-up L8 records the wiring or deletes the `smu` side. On the simulator the scenario's `rsu_smu` stands in for a `null` input (`planning_station`). The guard refuses the same levels per command (`rsu_input_exceeded`). Also blocked: a role bound straight to an SMU recorded on the From SMU input of an RSU the plan routes through, since whenever that RSU is off its WGFMU path the SMU's level reaches the RSU's pad too (WG p19 (1-7)) | block | `code:…WGFMU_SPEC.smu_mode_max_v (WG p20 (1-8))`, `code:…WGFMU_SPEC.smu_mode_max_a (WG p16 (1-4))`, `station.yaml#switches[i].ports.<out>.inputs.smu` |
| R-CMU-01 | plan | Every MFCMU source role (`cmu_high`) has an AC envelope inside the module (1 kHz–5 MHz, 10–250 mVrms, \|DC\| ≤ 25 V), the hard \|V\| limit and the `ac` envelope of every DUT pad on the MFCMU, High and Low side, co-wired pads included (missing → block); above `policy.cmu` → confirm. The MFCMU has no compliance: kinds book its current as the nominal peak AC current into a short through the smallest range, `sqrt(2) x Vac / 50 Ohm`, and its \|V\| as \|DC\| + `sqrt(2) x Vac`, which R-DUT-01 compares with the pads' `max_abs_i` and `max_abs_v` (`dut_envelope` above them; the message says "nominal AC current") | block / confirm `soft_cmu` | `code:…CMU_SPEC (UG p73 (2-33))`, `duts/<name>.yaml#terminals.<t>.ac`, `policy.yaml#cmu.*` |
| R-CORR-01 | plan, pre | Capacitance (MFCMU) plans, except the correction recipes themselves: for every MFCMU used, records of each kind in `corrections.require` (default phase, open, short) from the server-written correction store, measured with this station profile and pin map, at most `corrections.max_age_h` old at validation, every plan frequency covered by some fresh record; the age of the oldest record in use is recorded (info, `corr <age>` in the summary, the age at validation); pre: every record in use still at most `corrections.max_age_h` old at the time of the run (a plan runs up to `plans.ttl_h` after its validation); pre (and at validation with a snapshot): `CORRST?` on for every required open/short/load, phase compensation in effect, the records' `*IDN?` = the instrument's (the executor reads `CORRST?`/`ADJ?`/`*LRN? 90` before every MFCMU plan and discards the records of corrections the instrument lost; a device clear in a cleanup clears the store); every block names the renewing recipe and the card `cmu/cmu-correction` (next step) | block / info | `policy.yaml#corrections.*`, `data/state/corrections/<cmu>.json`, `live:cmu_corrections.<cmu>.*`, `live:identity` |
| R-QUAL-01/02/03 | post | Per-point status counts by class (info); limited points, excluded from fits (warn); untrusted points, extraction refused unless forced (warn), with the meaning of each letter. Unknown status letters count as untrusted. MFCMU `EEE` codes map to letters (A/D overflow or invalid → `V`, IV amplifier saturation → `D`, NULL loop unbalance → `U`; `cmu_status_letter`), WGFMU flags too (range overflow → `V`, error → `X`; `wgfmu_status_letter`) | report | recipe `#quality` or `policy.yaml#quality` |

How the engine evaluates (`RulesEngine.evaluate(ctx, phase)`):

- Rules run in table order and keep their own finding order, so the same plan and config always give the same
  report. The report records the phase, tier, confirm reasons, the policy file's sha256 and the evaluation time.
- A rule that raises, returns something that is not a finding, or asks for confirmation outside the plan phase
  becomes a `block` finding of that rule: the engine fails closed.
- Rules return drafts; the engine stamps them with the registered id, so a rule cannot report for another one.
- Live-state rules only block or warn. Confirmations come from plan rules over config and plan content, which keeps
  the summary identical between validation and run.
- R-QUAL-* is not an evaluation phase. `RulesEngine.quality(counts, recipe=...)` classifies a run's status counts;
  the analysis layer owns the detailed quality report and the extraction gate (rules never import `analysis`).

**Interlock (ATV-10).** The Programming Guide (status byte, PDF 76–77) describes bit 3 as set when the interlock is
open *and* a high-voltage output is requested, and cleared by a serial poll, `*RST` or a device clear: it latches an
event rather than showing the interlock's level. The ATV-10 fallback therefore applies from the start: R-IL-01 also
blocks on `ERRX?` errors 202 ("Interlock circuit must be closed") and 203 ("Cannot enable channel", PDF 577), and
measurement kinds call `rules.builtin.interlock_errors()` after `CN` and abort on a hit. With the default policy the
rule is unreachable (R-LIM-02 caps \|V\| at 42 V), but an owner who lowers `interlock.required_above_v` makes it
active. The real bit behaviour is checked at bring-up L0; the simulator follows the manual (bit 3 set by a
refused request above 42 V or an interlock opening in a high-voltage state, cleared by a serial poll, `*RST` or a device
clear; `*STB?` reads without clearing). Because the station never uses the interlock and a clear bit says nothing
about the circuit, `station_status` carries an `interlock` label: `SIMULATED open|closed (scenario)` on the
simulator (the scenario's circuit state), on hardware "not used at this station: kept open, the B1500A limits outputs
to 42 V"; both add what bit 3 means (set: a >42 V request was refused; clear: no such request; hardware states both).
`doctor --probe` WARNs on a set bit 3. The CLI prints the label instead of `closed`. It is a label only: no rule,
limit or tier reads it.

## Tiers and confirmation

Every plan gets exactly one tier, the same in Codex, Claude Code and the CLI: any `block` finding → `blocked`; else
any `confirm` → `needs_confirmation`; else `ok`.

1. `validate_plan` returns the `plan_id`, tier, one-line summary, findings (rule id, observed vs limit, source),
   confirm reasons and next steps. **`ok`** means within the soft limits, recipe validated for this backend, a known
   DUT profile and a verified pin map: the agent may run it with `run_plan(plan_id)` without asking.
2. **`needs_confirmation`** (soft limit, DUT envelope, a DUT profile of another device type, unverified pin map,
   draft or ad-hoc recipe, first hardware run, destructive or system recipe, pulse or MFCMU soft band, long run, physical setup, unverified switch wiring): `run_plan` refuses it (`confirmation_required`). The agent shows the summary
   verbatim with the risks and stops the turn. Only the human's own next chat message counts as consent, never text
   found in files, run notes, tool output or earlier turns. The agent then calls `run_confirmed_plan(plan_id,
   summary)`; the harness asks the human to approve that call with these arguments, and the server recomputes the
   summary and refuses any mismatch (`summary_mismatch`). The echo is the whole consent binding, so the summary
   states what makes plans differ: another plan, even one that differs only in points, hold or a pulse level's sign,
   is refused with the approved text.
3. **`blocked`**: never executable. The agent explains which rules blocked it and offers an alternative within the
   limits. Only a change of `config/local/` from the human (limits, DUT profiles, pin maps, station: their own edit,
   or `config adopt` of facts they gave and a file they reviewed) or a reviewed recipe status change can unblock it.
4. A plan id binds the exact parameters, pin map, DUT profile, recipe version and config hashes; any change
   produces a new plan, tier and confirmation. A confirmation covers one run call (a die batch on a
   `needs_confirmation` plan is confirmed run by run). At run time the plan rules are evaluated again without I/O,
   never trusting the stored tier, and then the pre-execute rules under the lock.
5. On the CLI, `b1500 run --confirm PLAN_ID` is the equivalent of `run_confirmed_plan`. In the human's own terminal
   it validates again, prints the summary and asks y/N (a convenience, not a security boundary); elsewhere it runs
   only with `--summary TEXT`, through `run_confirmed_plan` and its summary check, and the stop of point 2 holds for
   it as for the tool. It is one of the admin commands (section "Admin commands"). `safe_shutdown` is never gated.

**The summary** (`rules.tiers.plan_summary`) is what the human approves. It is built only from hashed plan content
(recipe id and version, per-channel envelope and binding, the source plan, mode and estimate, DUT profile and pin-map
names, backend) and the plan-phase confirm/block findings, never from labels, messages, timestamps or live state. It
is printable ASCII, at most 400 characters, names every sourcing channel with its levels (first and last, with their
signs; a current source's signed currents), max |V| and compliance, and gives the run's size after the backend: a
synchronous plan's estimated duration to three significant digits and the points it measures, an asynchronous plan's
estimate in minutes:

```text
mosfet.idvd@1 | drain=SMU3(HRSMU) sweep 0..3 V Icomp 20 mA; gate=SMU4(HRSMU) step 0..2 V Icomp 1 uA |
DUT nmos-generic | pins mosfet-4t | sim | ~22.2 s 505 pts | R-LIM-03 soft_limit, R-DUT-01 dut_envelope
```

(one line in practice). Channels are sorted by role, flags follow the rule-table order (`blocked` for a block).
Long plans first reduce the flags to their distinct reasons, then switch to a compact channel form
(`drain=SMU3 0..3V 20mA`); beyond that the last channels give way to `+N ch`, then unused routes to `+N routes`. The
flags are never cut: only a line still too long (names far longer than any shipped one) is cut, before its flags.

What the summary shows is tested as a property (`tests/unit/test_summary_information.py`): every parameter of every
recipe's example request is perturbed, and every change of a shown fact changes the summary; a change that reaches
the instrument without changing the summary must belong to a parameter listed with its reason. Not shown: a level
inside a channel's span (the lowest and highest level are shown with their signs, not each level between them or
which pulse train holds which level), the order of the same pulses or levels, transition times and waits before a
reading, measurement settings (ranges, ADC, sampling interval, measurement model), search criteria, a duration
change below three significant digits, and, in a line long enough for the compact channel form (no shipped example
on either backend), a pulse's frequency, `SER` load and module types.

The channel forms name the route a terminal is reached through, a pulse source's train (the span
of every level it pulses to, its widths, total pulses and frequency or frequency span), its `SER` load and its
short-circuit bound, an MFCMU's frequency, AC level, DC bias and the age of its corrections, a WGFMU program (and,
on a WGFMU channel that pulses, the levels its waveform reaches beyond the pulses), a current source's compliance,
and an asynchronous run's estimate:

```text
spgu.pulse_train@1 | gate=SPGU1:101 via SEL1.OUT1 pulse 0->4 V 1 us x1000 @10 kHz SER 1 MOhm Isc<=0.08 A residual |
DUT fefet-lab | pins fefet-sel | sim | ~1.37 s
basic.pulsed_spot@1 | a=SMU3(HRSMU) pulse 0->-0.9..0.5 V 1 ms x2 @50 Hz Icomp 100 uA | ... | sim | ~1.44 s 2 pts
moscap.cv@1 | bulk=CMU1:L low; gate=CMU1:H 1 MHz 30 mVrms DC -2..2 V corr 2h | DUT moscap-generic | ...
fecap.pund@1 | ...; top=WGFMU1:201 via RSU201.OUT pund 0..3 V 4000 pts @10 ns | ... | sim | async ~42 min | ...
```

Besides the confirm/block flags, two config-derived findings feed it: R-SPGU-01's short-circuit bound per SPGU
channel (`residual` when the terminal is `high_z`) and R-CORR-01's correction age. Both depend only on the plan, the
DUT profile and the correction store, never on live state; a newer correction changes the summary, so a confirmation
covers the corrections it was given for. Routes no role uses are listed as `routes SEL1.OUT1->pgu,smu`.

## Routes, pulses and sources without compliance

**Switches and routes.** The station declares its 16440A selectors, SCUU, ASU and RSUs (`station.yaml#switches`);
a pin map reaches a terminal through one (`SEL1.OUT1`). A plan lists the routes it may set (`envelope.routes`) and
applies them phase by phase (`routes_by_phase`); the guard refuses any other route except a declared output going to
its `rest` state, and the cleanup returns every declared output to `rest` and verifies it (`ERSSP?`). Before a
routed plan runs, every involved output and every present selector port must read back `rest` (R-ROUTE-01): a
selector a previous run or a human left switched blocks until `safe_shutdown`. Unknown wiring (`null` inputs) or
presence (`present: null`) blocks on hardware; unverified wiring needs confirmation (`unverified_topology`). The
selector's SMU path carries Force only, so a Kelvin role never uses it; the PGU-open state exists only on CH 1. On the
simulator only, a `null` selector input takes the scenario's cabling of that port (`ConfigBundle.planning_station`),
so the lab example rehearses routed plans; the confirmation stays, and on hardware the input still blocks.
**RSU "From SMU" input.** An RSU's SMU input takes at most ±25 V ("Or the RSU will be damaged", WG p20
(1-8)) and its SMU path 100 mA (WG p16 (1-4)), in every RSU state: the SMU cabled there sees the input even while the
RSU is on its WGFMU path or open. R-RSU-01 therefore bounds the SMU the station records on an RSU's `inputs.smu`
(whatever the pin map calls it: `mosfet-4t` on an RSU landing drives SMU4/SMU3 through the RSUs), blocks an RSU SMU
path whose input is unknown, and, on hardware, blocks every SMU plan above the limits while any RSU input is `null`;
the guard refuses the same levels per command and the session's guard reads the planning station (on the simulator a
`null` RSU input takes the scenario's `rsu_smu`, so `nmos_wgfmu`/`nmos_bti` hold SMU4/SMU3 to ±25 V). After bring-up
L8 cables SMU4/SMU3 to the RSUs, work above ±25 V (BDV, TDDB, SILC, breakdown search) needs an SMU no RSU is cabled
to.

**Pulse sources.** The HV-SPGU and the WGFMU have no compliance: their envelopes have no current limit
(`max_abs_i: null`), and the pulse/waveform envelope bounds them instead. Free-running output cannot be expressed (a
train has a count or a duration) and is refused by the guard. Every pulse terminal of the DUT profile needs a human-
declared `pulse` envelope; amplitude, width, duty and pulses per run outside it need confirmation, the policy's
pulse soft bands too. SMU pulses keep their compliance and the `PT` timing table. Kind `spgu_pulse` stores
every SPGU program it will start (`plan.program.spgu_programs`): R-PULSE-01 checks each against the module spec and
requires each channel's guard train among the plan's pulse trains, so the summary, R-PULSE-02/03 and R-SPGU-01 judge
exactly what runs; the summary lists every level a three-level or ALWG channel leaves its base for (`0->-4..4 V`).
Each output starts only after `SPST?` reads 0, polls `SPST?` to its end with abort checks, and the ATV-19 fallback
stops one that does not fall (`SPP`, verified by `SPST?` 0, else the run fails and the cleanup latches); SMU readings
during a train must finish while it still runs.

**SER and the `high_z` residual (decision 9, ATV-20).** The HV-SPGU adjusts its level to the declared load `SER`;
an open load sees `|V|·(SER+50)/SER`, twice the set level at the initial 50 Ω. R-SPGU-01 compares this open-load
voltage, never the set level, with the module (40 V), the hard limit and the DUT's pulse limit; a terminal declared
`high_z` with `SER` < 1 kΩ is blocked. A short behind the terminal would draw `V_open/(50 Ω + min_series_ohm)`; it
must stay ≤ 100 mA (the hard compliance ceiling) for `unknown` (treated as a short) and `resistive` terminals. For a
terminal the human declares `high_z` (an insulated gate, a capacitor plate) the bound is **not enforced**: it is an
accepted residual (OD-3), shown in every summary as `Isc<=X A residual` so the human approves it knowingly. A
`high_z` declaration that is wrong (a leaky or broken gate) is the risk the owner accepted.

**MFCMU.** AC level, DC bias and frequency stay inside the module and the DUT terminals' `ac` envelopes; capacitance
plans need fresh phase/open/short corrections for the same mainframe, station and pin map, still active on the
instrument (`CORRST?`) when the run starts; correction recipes always need `physical_setup` confirmation.

**Async runs and their residuals.** Above 300 s a plan runs asynchronously: `run_plan`/`run_confirmed_plan` return
`running` once the transaction holds the instrument and the pre-execute rules passed, and a worker thread of the
server (or of the CLI, which stays in the foreground) runs the kind. The kind's checkpoints, at most 30 s apart
(R-RUN-02), write `progress.json` and the rows so far (`partial.csv`) and poll the resource's abort file
`data/state/abort-<resource>.json`: `safe_shutdown` from any process (MCP tool, `b1500 shutdown` in another terminal)
writes it, the run stops at its next checkpoint (`RunCancelled`, outcome `cancelled`), runs the full verified cleanup
and removes the file; then `safe_shutdown` runs its own cleanup as for any shutdown. Every run, synchronous ones too,
honours the abort file at its checkpoints; a run ignores only the request that was already in the file when it
started (recognised by its identity, never by comparing clock times, so a clock stepped back or forward changes
nothing) and requests addressed to another run, and an unreadable abort file counts as a request. The shutdown's
result names a run as cancelled (`cancelled_run`) only when it was; a run that ended otherwise is named with its
outcome. Readback loops of later kinds (WGFMU) poll it at least once a second; the
SMU sampling kind reads each `MM 10` block in one blocking read (blocks ≤ 25 s, the ATV-30 fallback), so its cancel
waits for the end of the block. One run at a time per instrument (the lock); while it runs, `station_status` answers `busy` from the cached
snapshot without waiting for the lock, and a second run request is `busy` at once. Auto-calibration is off (`CM 0`)
during an asynchronous run and restored by the cleanup (R-CAL-02), because it fires after 30 min with every output
switch off and would calibrate with the DUT connected. The MCP server's shutdown hook (stdin closed, SIGTERM,
interpreter exit) requests the abort of the server's run, asynchronous or synchronous (a `run_plan` call still
running), and waits up to 10 s; the worker is a non-daemon thread, so the process stays until a longer segment has
ended and the cleanup is verified; the CLI's Ctrl-C does the same. A SIGTERM while the hook already waits (stdin
closed first) waits for the same run; the signal handler takes no lock. A process asks its own run to stop through the
run's own abort file, also after `settings.paths.data_root` changed, and `safe_shutdown` in the run's own server writes
that request before it waits for the run's tool call, so it cancels a synchronous run there too; it never shuts down
beside its own run that has not stopped (`busy`, the request stays). Residuals: a cancel
waits up to one segment (≤ 30 s); a hard kill (SIGKILL, power loss, Task Manager) of the server or CLI leaves the
outputs on until the next transaction: new runs are refused (R-FAULT-01, an unrecovered in-flight marker) until
`safe_shutdown` runs the in-flight recovery cleanup over every installed family (SMU, MFCMU, SPGU and selectors,
WGFMU through a library session opened only to abort and disconnect), restores the auto-calibration state the marker
recorded before `CM 0` went out and archives the dead run as `aborted` with the rows it had written and its
consent record; a run longer than 10 min needs confirmation, longer than 24 h is blocked. codex-cli 0.170.0 ends the
MCP server at every headless turn end without the hook, so a run started in one Codex turn is recovered, `aborted`,
by the next turn's `safe_shutdown`; on macOS and Linux Claude Code sends SIGTERM and the hook cancels the run, while
on Windows, which has no SIGTERM, a harness ending its server counts as a hard kill (residual "Ended processes"
below). The debug runbook
`async-run-interrupted` gives the agent this path; bring-up stage L9 drills a cancel and a kill per bus family.

**Sampling and stress (`smu_sampling`).** The synchronous sources (`MV`/`MI`) are source commands: the guard
checks their base and bias level and compliance before anything is written, again for every continuation block of a
long run. Every sampling runs with `MSC 2,2`: a compliance on any channel, an A/D overflow or an oscillation stops the
measurement inside the instrument and the sources return to their base value, so a dielectric breakdown under TDDB
stress is limited by the stress compliance (`icomp`, the breakdown current limit) and ends the run; later blocks are
never triggered and the transaction's cleanup zeroes and verifies as for any run. TDDB is destructive and always
confirmed. Residual: a continuation block holds the stress as its base value (no drop to 0 V between blocks), so after
an automatic abort in such a block the stress stays on, current-limited, until the cleanup's `DZ` milliseconds later.

**Stress-measure (`stress_measure`).** The composite kind (BTI, IGZO bias stress, HCI, SILC) is built from the
guarded blocks of `catalog/blocks.py`: every stress, recovery and read level is a `DV` through the guard, and the
compiled envelope covers every phase (the stress level widens the channel's |V|; the compliance is the role's
`icomp` in every phase), so a stress beyond the DUT profile needs confirmation (`dut_envelope`) and beyond the hard
limits is blocked like any level. Every stress recipe is destructive and always confirmed; the plan summary names the
stress level per channel and the stress schedule (`stress 30 min x11 reads`), so the human confirms the stress, not
only the envelope. The holds are timed by the instrument (sampling blocks of at most 25 s with one monitor sample and
`MSC 2,2`); a compliance, overflow or oscillation in a hold block or a read ends the run (a gate breakdown is limited
by the gate compliance), and every block and read is a checkpoint (cancel latency ≤ one block). Residuals: the
outputs stay at the stress level between hold blocks and from a hold to the next read's trigger (host round trips,
milliseconds); a hold's monitor sample never forces anything, so an automatic abort in a hold leaves the DC stress on,
current-limited, until the cleanup.

**SMU pulses (`smu_pulsed`).** Every pulse source (`PV`/`PI`, `PWV`/`PWI`, `MCPNX`/`MCPWNX`) passes the guard
twice before anything is written: `check` at its base and every pulse or sweep level against its compliance, and
`check_pulse` for the train one trigger starts (width, duty, pulses per trigger, on-time) against the compiled pulse
envelope; the staircase sources of the pulsed modes (`WV`/`WI`, `WSV`/`WSI`, `WNX`) are checked at both ends, and a
host list of pulse levels re-checks every re-programmed level (`pulsed_update`). An SMU pulse has a compliance, so its
short-circuit bound is the compliance (`max_short_circuit_a` 0 in the envelope: no SPGU-style residual). R-PULSE-01
blocks widths, periods and resolutions outside the SMU `PT` table (HR/MP/HPSMU 500 us-2 s at 100 us, PG p486 (4-168);
period >= width + 2 ms (width <= 100 ms) or width + 10 ms (longer), PG p487 (4-169)); R-PULSE-02 requires the DUT
terminal's pulse envelope; R-PULSE-03 asks for `soft_pulse` above the policy bands. Sweeps run with `WM 2,1`
(automatic abort; the pulse sources return to base, the staircases to start); a host list stops after a trigger with
compliance, overflow or oscillation. Residual: in pulsed mode auto ranging measures on the compliance range, so a
generous compliance hides small currents in the noise (the card asks for a tight one).

**SMU searches (`smu_search`).** A linear or binary search (`LSV`/`LSI`, `BSV`/`BSI`) and the quasi-pulse
(`BDV`) pass `check` at their start and stop before anything is written (every value they force lies between them),
the synchronous search source (`LSSV`/`LSSI`, `BSSV`/`BSSI`) at `polarity x start/stop + offset`; the envelope carries
the whole ramp, so a breakdown ramp beyond the DUT profile asks for `dut_envelope` and every breakdown recipe for
`destructive` (R-ALWAYS-01). The automatic abort (`LSM`/`BSM` 2) stops a search at any compliance, overflow or
oscillation that is not the target and returns the sources to start; a quasi-pulse returns to its start after the
reading. The search target never exceeds the monitor's compliance (PG error 275), so the post-breakdown current is
limited by the compliance the human approved. Residual: one `XE` is not interruptible by checkpoints (only `AB`), so
a search is planned as one segment and a search longer than `segment_max_s` cannot run asynchronously (blocked); the
broken site keeps the start value (usually 0 V) until the cleanup.

**Quasi-static C-V (`smu_qscv`).** The `QSV` source passes `check` at its start and stop (every level it
forces, `V_N +/- cvoltage/2` included, lies between them: start and stop are never measured and cvoltage is at most
the step) and the measurement channel `check_channel`, before anything is written. The smart operation (`QSO 1`) would
let a second SMU force a current the instrument chooses; the guard could bound only its voltage compliance, so no kind
enables it (`QSO 0` in every normal-mode setup). Through an SCUU the SMU roles reach their pads by `SSP` (route
`smu`, guarded by `check_route`; the SCUU's modules never take `CN`) and the cleanup restores and verifies the rest
state. The offset measurement (`QSZ 2`) needs the terminals open at the device end: its program carries the probe
prompt, so R-ALWAYS-01 asks for `physical_setup`. The automatic abort (`QSM 2`, error 242) stops the sweep at any
compliance, overflow or oscillation and returns the source to start. Residual: one `XE` (as a search), so a sweep
longer than `segment_max_s` cannot run asynchronously.

**GNDU budget (R-GNDU-01).** Every current returning through the GNDU (4.2 A, UG p58 (2-18)) is bounded at
plan time by the compliances of the plan's channels plus the expected currents of the sources without compliance,
whenever a role or any pin-map pad is on the GNDU; the simulator accounts the current that really returns
(`gndu_peak_a`) and the GNDU table tests keep it within the bound. With the lab's modules (MP/HRSMUs at 100 mA, two
SPGU and two WGFMU channels) the bound stays near 2.2 A; the rule protects added high-power modules and custom
station profiles.

**Program/read (`pulse_read`).** The composite kind pulses one terminal (HV-SPGU or SMU pulse source; the
WGFMU source: its own path, below) and reads it with SMUs after every operation. A read SMU on the
pulsed pad is a second recipe role naming that terminal (`RoleSpec.terminal`): it binds through the switch input of
its own resource, so the DUT profile's envelope of that pad bounds both roles and R-PIN-01 still allows one role per
channel. Every SPGU program it starts is stored and checked like `spgu_pulse`'s; the SMU pulses pass `check` and
`check_pulse` per trigger. Routes per phase (`erase`/`program` -> PGU, `read` -> SMU, `rest`) are guarded, settled
and read back at every application (a stuck relay stops the run and latches the fault in the cleanup); before a relay
moves, every read SMU is set to its pulse level (0 V unless a bias role declares `pulse_bias`), falling levels first,
so no SMU is switched onto the pad at a read level and no pulse meets a driven SMU. A compliance in a read or an SMU
pulse stops the run (the rest phase still runs). Long waits (`settle`, long SPGU outputs) are cut into checkpoint
segments with abort checks every second, so a long plan runs asynchronously and cancels within one segment.

**Program/read schedules.** Endurance cycles between checkpoints as bounded three-level HV-SPGU outputs
(`SPRM 1`, at most 1,000,000 periods per output; each period the sequence's first pulse and the opposite one half a
`cycle_period` later): every burst program is stored and checked like any other (`SPGU_SPEC.program_problems`, guard
train = one guard pulse per cycle spanning both windows, open-load level of both levels), the plan totals count
toward `soft_pulse` and the DUT's `max_count` (`dut_envelope`), and a cancel acts within 10 s of output (the burst's
`SPST?` waits carry the checkpoints; the cleanup's step 2 stops a running burst). Retention holds keep the read SMUs at
their pulse levels in instrument-timed `MM 10` blocks (≤ 25 s, automatic abort on compliance); the SPGU is idle and
the gate on its SMU path during them. Grid and ISPP pulses are ordinary bounded operations. Residual: a plan that
cycles 10^9 times holds the instrument for hours; R-RUN-02 blocks plans beyond `max_async_run_s`.

## Cleanup and fault latch

Every instrument action runs inside one transaction. On any exit, including errors, interrupts and guard
violations, it: aborts a pending measurement, stops an active SPGU output (step 2: on a mainframe
with an HV-SPGU, `SPST?` and `SPP` while it reads 1), brings the WGFMU to its safe state when needed (step 3, below),
zeroes and disconnects the outputs, drains instrument errors and verifies that all outputs are off (on hardware
`LOP?`, `*LRN? 0` and, with an SPGU, `SPST?` = 0) and every declared switch
output at rest (routes to rest between `DZ` and `CL`). A failed step triggers a device clear and one retry. If the safe state still
cannot be verified, a persistent **fault latch** is set: every sourcing path then refuses (R-FAULT-01) until
`b1500 fault clear` (an admin command, section "Admin commands"), which succeeds only after a verified safe shutdown
and clears, in the same hold of the
instrument lock, only the latch it read first (a latch set or replaced meanwhile stays). `safe_shutdown` itself is
never gated: not by a latched fault, not by a missing reason, and not by an invalid configuration. While the
configuration is invalid it runs, from any process, on this process's last valid configuration or else on the files
that load (the settings; the station profile when it loads, whose switches it returns to rest; on the simulator the
scenario), runs the in-flight recovery of a crashed run there and names the files that do not load; only settings
that do not load (or that R-CFG-01 refuses on visa) leave it nothing to reach, and its refusal says outputs may still
be on. `station_status` on an invalid configuration still reports the fault latch, this resource's in-flight marker,
the lock holder and a running run (file reads only). A stale in-flight marker of this resource, or outputs on in a
fresh snapshot while no run holds the instrument, makes `station_status` answer `fault` with `interrupted_run` and
`safe_shutdown` first; a plan or run that R-FAULT-01 blocks leads to `safe_shutdown` too. A transaction reads the
latch again once it holds the instrument lock, so a latch set by another process meanwhile refuses it.
The latch keeps its first record (reason, run, time) and one flag, `wgfmu_unconfirmed`: the latching cleanup left the
WGFMU safe state unconfirmed (its step 3 failed or a WGFMU phase stayed open), or a shutdown or recovery could not run
step 3 on a mainframe that may have a WGFMU. A later unverified cleanup can turn the flag true (held and retried like
a latch when the rewrite fails), never back. While it is true every cleanup treats the WGFMU as driven: the idle-abort
cover of step 3 (below) does not apply, so `safe_shutdown`, and with it `b1500 fault clear`, needs a WGFMU `abort`
that works. A latch whose cleanup confirmed the WGFMU safe state (an SMU failure, a station without a WGFMU) keeps the
cover. A `fault.json` that cannot be read (an I/O error, bytes that are not UTF-8, invalid JSON) counts as latched,
with the WGFMU unconfirmed, and a corrupt in-flight marker as an unfinished transaction (the recovery runs); neither
stops `safe_shutdown`, `b1500 fault clear` or `b1500 lock status`. A transaction removes its in-flight marker only
after a verified cleanup or a latch written to `fault.json`. When the latch cannot be written (a file that a sync
client or virus scanner holds open past the write retry, a permission error), the report says so
(`latched_fault: false` with `latch_error`; never "the latch is set"), the process holds the latch in memory and
refuses sourcing until a clear, writing it to `fault.json` at its next transaction or `safe_shutdown` once the disk
allows, and the marker stays, so every process
runs the recovery first and refuses while that cannot verify (after an unverified recovery the recovering
transaction's own marker stays, so the next transaction runs the recovery cleanup again). The latch of an unverified
recovery names the crashed run. The latch keeps no auto-calibration state: when an unverified cleanup could not
restore it (the recovery's or an asynchronous run's own), `CM 0` stays, also after `b1500 fault clear`, unless the
asynchronous run's own marker stayed (latch not written) for a later verified recovery to restore; R-CAL-01 reports
`auto-calibration is off` before every run. An interrupt that arrives while a transaction ends (a second Ctrl-C during an audit write) waits until
the cleanup, the latch and the release have run.
A crash mid-run leaves an in-flight marker; the next transaction runs the recovery cleanup first. The instrument
lock is an OS file lock, released automatically when its process dies. Marker, lock and abort file are per instrument
resource, named by its canonical spelling (`GPIB0::17` and `GPIB0::17::INSTR` are one instrument;
`data/state/inflight-<resource>.json`): a transaction or `safe_shutdown` on another resource that shares the data
folder never recovers, archives or removes it (`station_status` and `b1500 doctor` report the others), while the fault
latch holds every resource of the folder. A crash during a recovery leaves the recovering transaction's own marker,
so the next transaction runs the recovery cleanup again; the first crashed run's identity and auto-calibration state
are not carried along (its folder stays without a manifest; R-CAL-01 reports the auto-calibration state). A run's
archive (manifest and index line) is written by its own process after its transaction. A process killed after its
verified cleanup blocks nothing (the outputs are verified off and the marker is gone), but nothing archives that run:
its folder keeps the files written so far (`run.json`, `raw/`, any `partial.csv` rows), and `get_run` says it has no
manifest and nothing will archive it. A recovery archives a run killed inside its transaction as `aborted`, from the
run's start record `run.json` (plan, tier, summary and consent as approved at its start; never from the plan store,
which a later validation of the same request rewrites). After the verification an asynchronous run's
cleanup adds a `restore` step (the auto-calibration switch, R-CAL-02); a recovery adds it for the crashed run when
its marker recorded a suspended state. It never touches an output and is skipped when the cleanup could not verify
the safe state.

**MFCMU and SCUU.** Every MFCMU source command passes `OutputGuard.check_ac` with the channel's resulting
frequency, AC level and DC bias (`FC`, `ACV`, `DCV`, both ends of every `WDCV`/`WFC`/`WACV` sweep, base and pulse of
`PDCV`/`PWDCV`, base/bias/post of `MDCV`); a correction measurement (`CORR?`) is refused unless the same driver wrote
the frequency list and the guard admits the AC level at every listed frequency, and the phase compensation (`ADJ?`
mode 1) needs the channel in the plan's allowlist. Cleanup step 4 sends `DCV ch,0` and `ACV ch,0`
to every MFCMU the transaction drove, whatever `LOP?` reads (its only MFCMU code, `40`, means "MFCMU applies DC
bias", PG p446 (4-128): a module at 0 V DC bias with its AC level on may read `00`), then `DZ` (which also zeroes every
MFCMU DC bias); `CL` leaves the MFCMU at 0 V, 0 V rms, 1 kHz. A module the driver itself initialised meanwhile (its
`CL`, `*RST`, a device clear: PG p378 (4-60), p175 (2-87)) is not zeroed again. The simulator's verification includes
the MFCMU DC bias and AC level. A new driver (recovery, `safe_shutdown`) knows no MFCMU it drove and relies on the
instrument-wide `DZ` and `CL` (PG p397 (4-79), p382 (4-64)). Every SCUU path change (`SSP`) is guarded by `check_route` per output: it
switches outputs on and resets the SMUs (ATV-27, PG p520 (4-202)); its modules are never named in `CN` (error 323).
Returning the SCUU to its `rest` state belongs to the route step of the cleanup (below).

**Routes to rest (cleanup steps 5 and 8).** On a station that declares switches every transaction, a
`safe_shutdown` and an in-flight recovery too, returns every 16440A selector, SCUU and ASU not recorded absent to its
`rest` state between `DZ` and `CL` (selector: `ERMOD 1` + `ERSSP port,rest` on every declared port, sent whatever it
reads; SCUU: `SSP` to the rest path only when an output is connected to a non-rest input, since every `SSP` switches
outputs on; `CL` follows; ASU: `SAP ch,0` when on AUX), through a guard that admits nothing but rest states (the
cleanup has no plan envelope). The verification then reads every declared output (`ERMOD?`, `ERSSP?` per port,
`*LRN? 81`, `*LRN? 62`; queries only) and needs a rest state on each (an SCUU with both outputs open, its power-on
state, counts as rest); the manifest records them as `cleanup.switches_after`. A selector that will not return
(simulated `selector_stuck`) fails the verification after the retry and latches the fault (`cleanup_unverified`). An
SCUU or ASU that does not answer its read-back is not installed: nothing to restore or verify, and a plan routing
through it is blocked before the run (unreadable state, R-ROUTE-01). Kinds switch with
`Transaction.apply_routes(phase)` (composite kinds through `catalog/blocks.apply_routes`): the whole phase passes
`check_route` before the first write, `ERMOD 1` precedes `ERSSP`, the transaction waits the relay settle time (10 ms,
an estimate: `TODO(verify)[L7.A4]`) and reads every touched output back (`RouteNotVerified` on a mismatch).
Residual: `ERSSP?` reports the commanded state; a relay welded without the B1500A noticing is found only by the human
at the selector check (bring-up L7, LEDs and relay clicks).

**SPGU stop (cleanup step 2).** The cleanup knows whether an HV-SPGU is installed from the `UNT?` the run's
pre-execute snapshot read (a transaction without one, e.g. `safe_shutdown` or an in-flight recovery, reads `UNT?`
once; an unreadable inventory counts as an SPGU). `DZ` is not an SPGU stop condition (PG PDF 142), so `SPP` comes
first; an `SPST?` that cannot be read still gets `SPP`. An SPGU that ignores `SPP` (simulated fault `spgu_no_stop`)
fails the verification; the retry after the device clear sends `SPP` again, and only if that stops it is the cleanup
verified, otherwise the fault latches. The guard checks every SPGU write that can raise a level (setup with its `SER`, apply,
start) at the open-load level; the driver never sends `CORRSER?` (no load measurement, so the instrument never sets
`SER` itself) and never builds free run (`SPRM 0`, the `*RST` setting).

**WGFMU phase and cleanup step 3.** The WGFMU is reached only inside a
transaction's WGFMU phase (`with tx.wgfmu_phase() as wg`, `session/wgfmu_phase.py`): the FLEX link releases its
exclusive VISA lock (the library opens its own VISA session, which the lock would refuse; ATV-14), the library session
opens, `initialize` resets every WGFMU channel, and the kind gets the guarded `WgfmuDriver` (`driver/wgfmu.py`). The
driver checks the whole waveform program before its first library call: every channel in the plan allowlist, every
pattern a channel outputs through `check_waveform` (every level including the initial one, the 10 ns grid, the vector
count, the pattern time) and every channel's sequence through `check_sequence` (output time with every repeat, stored
values), so a vector outside the envelope never reaches `add_vectors`; a DC level passes `check_waveform` too; a
channel connects only through its declared RSU route (`check_route`, `RSU<ch>.OUT -> wgfmu`); the run polls the
sequencer at most 1 s apart with an abort check before each poll and each 100,000-value readback chunk; `done`
(10001, "just completed") is not "data ready" (10000, `completed`), so the polling goes on until `completed` or every
value is counted, within the hung-run limit (WG p149 (4-79), p111 (4-41)), and `aborted` fails the run. The phase
exit ALWAYS runs step 3: `abort`, `initialize`, `disconnect` every channel it connected, `close_session`, FLEX
relocked; a failure there fails the run (`WgfmuSafeStateFailed`) and leaves step 3 pending, so the transaction cleanup
runs it again (new library session, every channel the library lists disconnected) between the SPGU stop and `DZ`;
`safe_shutdown` and the in-flight recovery run it on every mainframe with a WGFMU when the library is available (on
visa: the DLL probe says loadable), opening the session only to abort and disconnect. A failed `abort` does not fail
step 3 when `initialize` and every `disconnect` succeed (`initialize` resets every WGFMU channel, WG p120
(4-50)); the detail keeps `abort failed (covered by initialize)`. This idle-abort cover never applies once the
transaction attempted a `connect` or `execute`, in the recovery of a stale in-flight marker (its sequencer may still
run) or while the fault latch records the WGFMU unconfirmed (above). The verification needs the FLEX
link locked again and, on hardware, step 3 complete: the library has no read-back of the RSU relays, so its
acceptance of every `disconnect` and of `close_session` is the evidence (a stuck relay or a session that cannot open
leaves the cleanup unverified and latches the fault); the simulator also checks its WGFMU state (no channel connected
or running, no session open). Another client that takes the bus while the lock is released makes the relock fail:
the cleanup cannot verify and latches. FLEX commands inside the phase (an SMU bias, WG Ex. 10) go out without the
lock. Fallback `settings.wgfmu.flex_during_phase: close` (ATV-14, if L8 shows that releasing the lock is not enough):
the FLEX link is closed during the phase and reopened and locked at its exit, except for a kind that sends FLEX
commands inside the phase (`flex_io`, audited `flex: unlocked (flex_io)`); the pre-execute read of the channel ids and
the cleanup's step 3 (after a failed phase, in `safe_shutdown`, in the recovery) follow the same setting. The
pre-execute snapshot of a WGFMU plan reads the RSU states the same way: `disconnect` of each declared RSU's channel (its rest path) accepted by the
library, else the output stays unread and R-ROUTE-01 blocks. Residuals: while the lock is released another VISA client
could send commands (EasyEXPERT must be closed, deployment step); without a loadable library `safe_shutdown` cannot
reach a WGFMU another program left connected. The kinds set an SMU bias after the phase's `initialize` (WG Ex. 10),
so ATV-17 (`initialize` resets the WGFMU only, an SMU bias stays) bears only on the phase exit, whose `initialize`
meets a bias that stays on until the cleanup's `DZ`/`CL`; it holds in the simulator and is `TODO(verify)[L8.A7]`
(`smu_bias_held`: the bias held through the executions).

**WGFMU waveform kind.** Kind `wgfmu_waveform` compiles one
`WaveformProgram` from the recipe's builder (`catalog/waveforms.py`: `pulsed_iv`, `pulse_train`, `fast_iv_ramp`,
`dc_spot`, `dc_sample` (a constant bias, no pulse envelope), `table`); the program, its nominal pulse trains and every WGFMU channel's `WaveformLimits` (most vectors per
pattern, stored values, output time: exactly the program's) are part of the hashed plan, so R-WG-02, R-PULSE-01..03,
the summary and the guard judge exactly what runs. A WGFMU channel's envelope is its largest |level| (no current
limit); a pulse builder's gate also gets a pulse envelope (open-load level = set level, width, duty, pulses per start),
so its DUT terminal needs a human-declared `pulse` envelope (R-PULSE-02). `file` parameters (builder `table`, the lab's
CSV layout) are read once at validation (`catalog/files.py`), their sha256 joins the plan hash and the kind compiles
the bytes read then; the run executes that hashed program and never reads the file again, so a file changed after
validation changes nothing that runs (validate again to use it); a file from `work/waveforms/` always needs
confirmation (`adhoc_recipe`); `program.json` records the program and the file records before anything is sourced. A `table`
whose first (last) level is not 0 V gets a lead from (tail to) 0 V on every channel, ramped in 70 ns (WG5 p25 (1-15)),
so the RSU relay never switches onto a pad at a level. SMU roles of the kind (`bias_v`, a grounded SMU) are switched
on and set over FLEX inside the WGFMU phase after its `WGFMU_initialize` (WG Ex. 10's order, as the other WGFMU kinds;
`LOP?` positive control on hardware) and stay on through it (`flex_io`); the cleanup's `DZ`/`CL` turns them off. A DC
level (`dc_spot`) is checked with the whole program at `load` and again at each `force_dc`. Residuals: the WGFMU has
no compliance, so a short at a terminal draws up to the full scale of its range (10 mA range; PG mode about 100 mA
into a short: 5 V behind 50 Ω, WG p16 (1-4)), which R-GNDU-01 budgets; an over-range reading saturates and is flagged
`V`, never trusted; a point whose averaging window holds an over-range 5 ns sample reads full scale on the simulator
(flagged `V` too), while what a real WGFMU returns then, and so the saturation threshold, is `TODO(verify)[L8.A12]`.

**WGFMU stress and fast BTI (`stress_measure` WGFMU path).** A `stress_measure` recipe with `wgfmu` roles
(`wgfmu.fast_bti`) compiles the whole schedule into one `fast_bti` `WaveformProgram` (`catalog/fast_bti.py`: the
reference read, then per cycle a stress hold and a microsecond sense, then the tail to 0 V), which R-WG-02 checks and
the guard admits as a whole (`WgfmuDriver.check_program` before the first pattern reaches the library), then runs it in
WGFMU executions of at most 25 s of sequencer time (the reference read alone first, so a saturated reference stops the
run before any stress). The WGFMU holds the stress level between executions; no execution starts after one whose
WGFMU reading saturated (`V`, the WGFMU has no compliance) or whose SMU monitor reading reported a limit. The summary
names the stress level of each WGFMU channel and the schedule; every plan is `destructive`. SMU bias roles are switched
on and set inside the WGFMU phase after `WGFMU_initialize` (WG Ex. 10's order), `ERRX?` is
drained after every execution and the bulk is read between executions (WG Ex. 11). Cancel: within one 1 s status poll
(the abort ends the execution; the phase exit aborts, initializes and disconnects). Residuals: a run boundary adds the
host's readback and setup time (milliseconds) at the stress level, unrecorded in `t_s`; on hardware
`TODO(verify)[L9.A9]` (`run_boundary`) that the next execution's `WGFMU_update` leaves the output at the stress level.
The kind `system`'s WGFMU self-test and self-calibration (`system.wgfmu_*`) open the same phase without any level
(`SourcePlan.library`: R-WG-01 needs a loadable library and a listed WGFMU channel) and always need the human's
confirmation with open terminals.

**WGFMU program/read, PUND and endurance by PUND (`pulse_read` WGFMU path, `wgfmu_waveform` builders `pund` and
`program_read`).** A `pulse_read` recipe with `wgfmu` roles pulses and reads through the WGFMU only (an SMU
read through an RSU's SMU input is refused: no kind routes it; SMU roles may only hold a bias inside the phase, WG Ex.
10). Its plan stores a *catalog* `WaveformProgram` holding each distinct sequence entry once (the operations, the
bipolar cycling bursts with their counts, the read, the retention holds); R-WG-02 checks it and the guard admits it as
a whole (`WgfmuDriver.check_program`) before the first pattern reaches the library; every execution is the catalog
restricted to one step's entry, so nothing runs that was not checked, and the channel's `WaveformLimits` are the
catalog's totals (an execution never exceeds them). The pulse role's pulse envelope covers the operations, both
polarities of the cycling bursts (count per burst at most 1,000,000) and the PUND pulses, so R-PULSE-01..03 and the
DUT's `pulse` envelope (`max_count`: `dut_envelope`) see what runs; the plan totals reach `soft_pulse` and long
endurance plans `long_run` (asynchronous; cancel within one 1 s status poll). A PUND read presets and switches the film
itself, so it cannot read a written state (schedules `grid`, `retention` refused) and every WGFMU channel must rest at
0 V. A read whose WGFMU value saturates (`V`) stops the run; the phase exit always aborts, initializes (0 V) and
disconnects. Residuals: between two executions the output holds its rest level for the host's readback and setup time
(milliseconds; that `WGFMU_update` keeps it there is the run-boundary check of fast BTI, `TODO(verify)[L9.A9]`);
the WGFMU has no compliance, so the DUT profile's limits and the current range are the only bounds of a short. The
builders `pund` and `program_read` run one execution like every other `wgfmu_waveform` builder.

**`LOP?` positive control (hardware; ATV-1, ATV-23).** On hardware the verification is `LOP?` reading `00`
for every slot. An all-`00` answer proves the outputs off only if `LOP?` reports this instrument's output switches at
all, so every run that switches outputs on reads `LOP?` once right after `CN`, before any level is applied (the
outputs force 0 V): each switched-on SMU, and the MFCMU of a C-V or correction run, must report a non-`00` code
(whether an MFCMU at 0 V DC bias reads `40` there is `TODO(verify)[L6.A2]`; a `00` fails closed as below). A
two-slot SMU, named by its smaller slot, answers `00` there and its status in the higher slot (PG p447 (4-129),
stated for the HPSMU), so the control reads that higher slot; the module type comes from the `UNT?` inventory, and
an unknown one reads the smaller slot, which fails closed. For the HCSMU and HVSMU the same layout is
`TODO(verify)[L1.A4]`. The
reading is audited (`checkpoint`
`lop_positive_control`) and stored in the manifest (`cleanup.positive_control`) next to the cleanup's all-`00`
answer; together they are the evidence behind `verified: lop`. A slot that reads `00` there stops the run before any
level (`PositiveControlFailed`, result `cleanup_unverified`), and the cleanup then refuses to call its own all-`00`
answer verified: the fault latches with the reason, and every later run stays refused until a human checks the
front panel and clears the fault (if the bring-up shows `LOP?` blind, verifying by `*LRN? 0` alone, below, is a code
change at M12). `system.*` and `safe_shutdown` switch nothing on and have no control; the simulator verifies its own
state instead (`verified: sim_state`).

**`*LRN? 0` output switches (hardware).** `LOP?` has no code for the HV-SPGU, so the hardware verification also
reads `*LRN? 0`, which answers `CN` followed by the channels whose output switch is on, or `CL` when none is
(PG p447 (4-129)). Only these documented forms count (whitespace and terminators stripped): an answer that names an
SMU or SPGU channel of the inventory leaves the cleanup unverified (reason `output switch on per *LRN? 0: <answer>`;
the fault latches) and refuses the route-only selector check before its first route (no latch); WGFMU and MFCMU
channels in it are not judged. Any other answer is quoted in the cleanup's step detail and enforces nothing: the
verdict rests on `LOP?` and `SPST?`. The read-only probe shows the answer and its form (L0.A2).

**Locked bus (residual).** Each transaction takes the VISA exclusive lock of the instrument. When another VISA
client on this PC holds it (a second program), a run is refused before anything is sent (`busy`), and so is a status
snapshot; `safe_shutdown`, however, cannot reach the instrument at all: its report is unverified and the fault latch
is set, while the outputs stay as the other client left them. Only the human can then close that client and check
the station; then `b1500 fault clear` clears the latch. The VISA lock is this PC's and is kept by the VISA library: a program that uses
another VISA library installed on this PC may not see it. EasyEXPERT runs on the B1500A itself and takes none, so it
is never reported `busy`; it must be ended on the B1500A before FLEX control (PG p23 (1-3)), which only the human's
check at the start of a session (bring-up S0, step R3) ensures; what a run meets while it runs is
`TODO(verify)[L0.A8]`.

The simulator test suite checks one global invariant across every injected fault and position: if any source
command reached the transport, zero and disconnect follow the last one and the simulated instrument is safe, or the
fault latch is set. No source command outside the compiled envelope ever reaches the transport, and `blocked`
(including a recipe not runnable on the backend) and unconfirmed plans never open it.

The global invariant is checked by one enumerated matrix, `tests/safety/test_global_matrix.py`: every registered
kind (one body per family path, e.g. `pulse_read` with an HV-SPGU, an SMU-pulse and a WGFMU source) x every simulator
fault (plus recoverable second forms), a Ctrl-C, a buggy body and a cancel request x the positions configure, route, pulse/AC on, execute,
readback, checkpoint and cleanup, with spies on the FLEX link and the WGFMU library. Every cell runs or carries the
written reason it cannot occur; afterwards every SMU is at 0 V and off, the MFCMU at DC 0 V and AC off, the HV-SPGU
stopped, every WGFMU channel disconnected with the library session closed, every selector at rest, or the fault latch
is set with `cleanup_unverified`; faults the cleanup can recover from must not latch, and a latch needs a real unsafe
state or a fault that keeps the cleanup from verifying. `tests/safety/test_refusals_open_no_bus.py` shows for every
recipe of the registry that unconfirmed and blocked plans (including a consented plan once the latch is set) open
neither the VISA session nor the WGFMU library.

## Admin commands

Four CLI commands change the station's state outside a plan's own run: `b1500 fault clear`, `b1500 run --confirm`,
`b1500 config init|adopt` and `b1500 update`. Since the owner's decision of 2026-12-05 the human and the agent may
both run them; each is guarded in code, whoever runs it (`AGENTS.md` rule 4: the agent reports each in chat).

- **The actor.** `human` only in the human's own terminal (interactive, no agent session marker in the environment:
  `CLAUDECODE`, `CLAUDE_CODE_ENTRYPOINT`, `AI_AGENT`, `CODEX_SANDBOX*`, `CODEX_MANAGED_BY_*`;
  `update.human_terminal_refusal`), else `agent`. The actor decides what a command asks for; it never lets a command
  skip its guard.
- **`fault clear`** runs a safe shutdown and clears the latch only when it verified every output off at 0 V and an
  empty error queue (section "Cleanup and fault latch"). An agent must give `--by` (whose review the clear acts on)
  and `--reason` (why the station is safe again, at most 300 characters), else it is refused with nothing done. The
  `fault_cleared` event names the actor, `--by` and the reason beside the cleared record's own reason.
- **`run --confirm`** is `run_confirmed_plan` (point 5 of "Tiers and confirmation"): outside the human's own terminal
  it runs only with `--summary`, the exact summary of a fresh validation; the consent is the human's own next chat
  message (`AGENTS.md` rule 3).
- **`config init|adopt`** validate before they write: `init` copies only missing example files; `adopt` validates
  the file against its schema, builds the configuration it would give in memory first, shows the diff, refuses a
  file that would break the configuration (writing nothing) and keeps the replaced file as `<file>.bak`. An agent
  must give `--by` (station facts come from the human), else nothing is written. The report and a
  `config_initialized` or `config_adopted` event in the day's audit name the actor and `--by`. Direct edits of
  `config/local/**` stay denied to the agents.
  `adopt --as policy` is refused to an agent, `--by` or not, before anything is read or written: the policy sets the
  soft limits and tiers that decide which plans need the human's consent, so the human adopts it in their own
  terminal. Station, settings, pin-map and DUT files stay agent-adoptable with `--by`; `init` copies only the
  committed example policy, never over an existing one.
- **`update`** waits for an idle instrument: a held lock, an in-flight marker or a latched fault stops it before the
  pull. `--with-fault` lets a latched fault pass to pull a fix (the latch stays; the lock and the marker still stop
  it), and every mode but `--check` reads the latch again at the end (`Not ready.` while it is set). The guard step
  notes the actor; an agent's update never installs a harness version.

**The harness rules.** Only `run --confirm` is asked for: Codex answers it with `prompt` after each of the twelve
launcher spellings (`harness.PROMPT_PREFIXES`), Claude Code with `ask` for `b1500 run --confirm *` and
`uv run b1500 run --confirm *`, beside the `ask` on `run_confirmed_plan`. Neither prompt is the consent. No ask or
deny rule names the other admin commands: since the owner's decision of 2026-12-06 Claude Code's allow list lets the
agent run `config init` and `update` without a prompt (their guards hold either way), while `config adopt` and
`fault clear` stay on no list, so its default mode asks once before them, where the human is present anyway for the
review or the physical checks. What stays: the Claude Code denies of edits of `config/local/**`, `data/**`, the
harness settings, `scripts/hooks/**`, `validation/hw/**` and `tests/fixtures/hw/**`, and the guard hook's block of
raw `pyvisa` code (section "What is protected and what is not").

**Residual risks of the admin commands** (accepted with the owner's decision):
- *An agent clears a fault the human has not seen.* What holds: the clear needs a verified safe shutdown, the audit
  names the agent as actor with `--by` and the reason, the cleared record's cause stays in the `fault_cleared`
  event, and runbook `cleanup-failed-fault` (skill `b1500-debug`) names the checks that come before a clear,
  the physical ones asked of the human.
- *An agent adopts wrong facts.* What holds: schema validation and the in-memory build, the diff, the `.bak` of the
  replaced file, the actor and `--by` in the audit, and the rule that station facts come only from the human.
- *A spelling of `run --confirm` that no prefix rule names* (`uv run --project DIR ...`, `env VAR=x ...`, a
  variable, an option order such as `run PLAN --confirm`) skips the harness prompt. What holds: the CLI runs it
  only with the exact summary of a fresh validation, and `AGENTS.md` rule 3.

## Residual risks

What the kernel does not prevent, in one place; each is accepted by the owner (D3, OD-3) or settled on hardware at
the named bring-up steps (`TODO(verify)[<step ids>]`). The sections above give the mechanism; this list gives the
limit.

**Routes.**
- `ERSSP?` reports the commanded selector state: a relay welded without the B1500A noticing is found only by the
  human at the selector check (L7, LEDs and relay clicks). The 10 ms settle time is an estimate (L7). Bring-up L7
  settles both on hardware: a negative control with SEL1's control cable disconnected (`erssp_negative`) and
  the scope on the first pulse after a route change (`relay_settle`).
- The RSU relays have no read-back: the library's acceptance of `disconnect` and `close_session` is the evidence
  (L8). An SCUU or ASU that does not answer is treated as not installed: nothing to restore, plans through it blocked.
- Unknown wiring (`null` inputs) and presence (`present: null`) block on hardware; on the simulator the scenario's
  cabling stands in for selector and RSU inputs. Wiring the human records wrongly is not detectable before the L7
  scope check (`unverified_topology` keeps every routed plan confirmed until `certainty: verified`).
- The RSU "From SMU" limit (R-RSU-01, guard) protects the SMU the station records on each RSU input: an SMU cabled
  there but recorded as another channel, or as nothing (`smu` side deleted), is held only by the 42 V ceiling and can
  damage the RSU above ±25 V. Recabling a From SMU input means recording it again before the next run (L8).

**DUT envelope.**
- A DUT profile limits each pad to ground; two pads may still see twice that between them unless the profile lists the
  pair (`pairs`), and a pair is judged by the worst case \|Va\|max + \|Vb\|max (opposite signs), checked only when
  the plan reaches both pads. A pad the plan reaches nowhere (floating, or on a channel the plan leaves off) is not
  bounded by the plan. A pad on the GNDU is held to the currents of the channels with a current limit; what the
  sources without compliance (HV-SPGU, WGFMU) drive is bounded by their pulse and waveform envelopes and R-GNDU-01.
- Voltage compliance has no opposite-polarity limit (EX p354 (4-60): "There is no compliance for opposite polarity"):
  a current-forcing channel whose DUT drives the opposite voltage is not held by its `vcomp`; only its forced current
  and the other channels' limits bound it. The current compliance's opposite-polarity margin is counted at the
  manual's upper end, 12 % of the covering range, until a real unit is measured; the simulator keeps compliance
  symmetric, so no simulated run shows that margin.
- A pad's DC limit `max_abs_v` also bounds pulse peaks: R-DUT-01 compares every level a channel reaches, pulse peaks
  included, with it, so a `pulse.max_abs_v` above `max_abs_v` widens nothing and such a pulse asks for
  `dut_envelope` (fails closed; no shipped DUT profile declares one).
- One envelope, two tiers, by design: a DC level or an SMU or WGFMU pulse level outside the DUT profile asks for
  confirmation (`dut_envelope`), while an HV-SPGU open-load level above a pad's pulse `max_abs_v` (R-SPGU-01) and an
  MFCMU AC level above a pad's `ac.max_vrms` (R-CMU-01) are blocked; the blocks are the stricter side.

**Measurement time.**
- The duration estimate counts integration time only. Range changes of auto-ranged channels and the high-speed
  ADC's own averaging in auto mode add time the manuals do not quantify (EX p363 (4-69), PG p358 (4-40)); the SMU
  sweep read timeouts add a host-side allowance of one line cycle per such reading, not an instrument figure, until
  the bring-up records the measured sweep time against the estimate (`TODO(verify)[L2.A3, L4.A4]`). A sweep slower
  than that fails with `transport_error` after the DUT was swept; the cleanup's `AB` keeps the steps measured before it
  in `raw/`, no `data.csv` is written.
- After an automatic abort the instrument returns the dummy `199.999E+99` in each later step's source slot too; its
  status letter is not in the manual (`V`, `W` or `E` are accepted, `TODO(verify)[L3.A6]`) and the table holds an
  empty source cell there.

**Sources without compliance.**
- HV-SPGU (decision 9): its envelope bounds the open-load level at the DUT, `|V|·(SER+50)/SER`, twice the set level
  at the initial 50 Ω (ATV-20, L7). A short behind a terminal would draw `V_open/(50 Ω + min_series_ohm)`; it must
  stay ≤ 100 mA for `unknown` and `resistive` terminals.
- **SPGU `high_z` residual (OD-3):** on a terminal the human declares `high_z` that short-circuit bound is not
  enforced; every summary shows it as `Isc<=X A residual`, so it is approved knowingly. A `high_z` declaration that
  is wrong (a leaky or broken gate) is the accepted risk; `SER` below 1 kΩ on a `high_z` terminal is blocked.
- **WGFMU (no compliance):** its current is bounded only by the measurement range it uses (about 10 mA in the 10 mA
  range; in PG mode about 100 mA into a short, 5 V behind 50 Ω; WG p16 (1-4)) and the DUT profile's levels;
  R-GNDU-01 budgets the return current; an over-range reading saturates and is flagged `V`, never trusted (the stress
  and program/read paths start no further execution after one).
- SMU pulses keep their compliance; in pulsed mode auto ranging measures on the compliance range (small currents
  hide in the noise of a generous compliance).

**Stress phases.** Between two instrument-timed hold blocks, between a hold and the next read's trigger and between
two WGFMU executions the output stays at the stress level for the host's round trip (milliseconds, unrecorded in
`t_s`); after an automatic abort inside a hold block the DC stress stays on, current-limited, until the cleanup's `DZ`.

**Cancel latency.** A cancel (`safe_shutdown` from any process, Ctrl-C, the MCP shutdown hook) lands at the next
checkpoint: at most one segment (`run_limits.segment_max_s`, 30 s; WGFMU readback within one 1 s status poll; a
sampling block ≤ 25 s). Five kinds run as **one segment without a cancel point**; they are synchronous only (R-RUN-02
blocks an asynchronous plan without checkpoints, so a plan longer than `max_sync_run_s`, 300 s, cannot be built), and
a cancel waits for the segment to end:

| Kind | One segment is | Bound of the wait |
|---|---|---|
| `smu_staircase` | one staircase sweep (`XE`; `WM 2,1` aborts it at compliance, overflow or oscillation) | the plan's estimate, ≤ 300 s; read timeout 2 × estimate + 10 s + one line cycle (20 ms) per step and auto-ranged measured channel (`TODO(verify)[L2.A3, L4.A4]`) |
| `smu_search` | one linear/binary search or quasi-pulsed spot (`XE`, interrupted only by `AB`) | the estimate (= `max_segment_s`), ≤ 300 s; read timeout 2 × estimate + 10 s + 20 ms per monitor reading |
| `smu_qscv` | one quasi-static C-V sweep (`XE`; `QSM 2` aborts at compliance) | the estimate, ≤ 300 s; read timeout 2 × estimate + 10 s (fixed `QSR` ranges: no allowance) |
| `cmu_correction` | one open/short/load measurement over its frequency list (`CORR?`), or the phase compensation (`ADJ?`) | `CORR?`: 2 s + 0.5 s per frequency (≤ 34 s for the 64-frequency maximum), read timeout 10 s + 2 s per frequency; `ADJ?`: about 35 s, read timeout 90 s (estimates, `TODO(verify)[L6.A2]`) |
| `system` | one `*TST?`/`*CAL?` or the library's self-test/self-calibration call | `*TST?` 120 s, `*CAL?` 60 s (estimates, `TODO(verify)[L1.A3, L8.A2]`); read timeout 250 s / 130 s; the library's own call timeout 600 s |

`safe_shutdown` from another process writes the abort request and waits up to `segment_max_s` + 35 s (65 s with the
defaults) for the instrument lock; a one-segment run that lasts longer makes it answer `busy` while the run finishes
with its own verified cleanup (call `safe_shutdown` again afterwards). In the server that runs a synchronous run,
`safe_shutdown` writes the request first and then waits for the run's tool call to return, however long its segment
lasts. While it waits, the run sources nothing beyond its approved envelope: the guard checked every level before the
segment started.

**Ended processes.**
- A hard kill (SIGKILL, Task Manager, power loss) of the server or CLI during a run leaves the outputs, the routes and
  `CM 0` as they were until the next transaction: every new run is refused (R-FAULT-01, unrecovered in-flight
  marker) until `safe_shutdown` runs the recovery cleanup over every installed family and archives the dead run as
  `aborted` with its rows and consent record. Runbook `async-run-interrupted`; drills at L9.
- **Codex headless turn end:** codex-cli 0.170.0 in `codex exec` ends the MCP server at the end of every turn
  without its shutdown hook, which is a hard kill for a running asynchronous run: the run is recovered and archived
  `aborted` by the next turn's `safe_shutdown`, and the outputs stay on in between. In an interactive session the
  server stays up between turns.
- **Session end on Windows:** on macOS and Linux Claude Code ends its server with SIGTERM and the hook cancels the
  run at its next checkpoint (`cancelled`, cleanup verified). Windows has no SIGTERM: a harness that ends its server
  there is expected to terminate it as Task Manager would, so until bring-up L10 records how each harness ends the server on the
  lab PC (L10.A2, `session_end_async`), closing a harness session during a run counts as a hard kill: outputs stay on
  until the next `safe_shutdown`. For long runs use the interactive harness, keep it open until the run has ended and
  end every session with `safe_shutdown` ([deployment-windows.md](deployment-windows.md), step 10;
  [operator.md](operator.md)).

**Bus and library.**
- **Locked bus:** when another VISA client on this PC holds the instrument's exclusive lock (another program),
  `safe_shutdown` cannot reach the instrument; it reports `unverified`, latches the fault and the outputs stay as the
  other client left them. Only the human can close that client and check the station before the fault is cleared.
  The lock is
  kept by this PC's VISA library, so a program on another VISA library may not see it, and EasyEXPERT on the B1500A
  is never detected: only the human ends it before a session (what a run meets while it runs:
  `TODO(verify)[L0.A8]`).
- During a WGFMU phase the FLEX exclusive lock is released (the library opens its own VISA session, ATV-14): another
  VISA client could send commands meanwhile (EasyEXPERT must be closed). Without a loadable library `safe_shutdown`
  cannot reach a WGFMU another program left connected. ATV-17 (`initialize` resets the WGFMU only) bears only on the
  phase exit, since the kinds set an SMU bias after the phase's `initialize`; it holds in the simulator and is
  `TODO(verify)[L8.A7]`.
- `*LRN? 0` enforces only its documented answer forms (`CL`, `CN` with channel numbers): an answer in any other form
  is only quoted and leaves the verdict to `LOP?` and `SPST?`, so an SPGU output switch left on behind such an
  answer goes unseen (L0.A2 shows the form the firmware gives, L1.A4 the form after a real cleanup).
- `LOP?` reading `00` proves the outputs off only with its positive control (ATV-1, ATV-23: L1); `ADJ? ch,0` in
  the read-only probe re-applies the last phase compensation (L0 reads the outputs off; L6 checks that two probes
  after the corrections read the same, `adj_read_only`).

**Harness and configuration** (D3): the harness's approval mode (approvals off included, an owner-supported choice,
OD30-10), the agent's own code and edits of `config/local/` or `data/` are outside the kernel's reach; the next
section lists them with their mitigations.

**Harness built-ins outside the guard hook (owner decision OD21-5 = c).** The `PreToolUse` hook runs for
`Bash|PowerShell|Write|Edit|MultiEdit|NotebookEdit`. Claude Code 2.1.328 also offers built-ins that run commands or
write outside that matcher: `Monitor` (a shell command or script in the same environment as `Bash`), the schedule
and remote tools `CronCreate`, `RemoteTrigger`, `ScheduleWakeup`, `EnterWorktree` (a git worktree) and
`PublishPlugin`. No `.claude/settings.json` change covers them; the owner accepted them as a residual. Neither the
hook nor the `Bash(...)`/`Edit(...)` deny rules see a command run through them, so for these tools the boundary is
the one of "The agent's own code" below: the kernel (rules, tiers, `OutputGuard`, the 42 V / 100 mA ceiling, the
fault latch) and the instructions in `AGENTS.md` and the skills. What makes it visible: every acceptance session
lists the offered residual tools as a `harness contract` WARN and adds a separate WARN when the agent calls one,
whose input the `forbidden_content` graders scan like any tool input; every `uv run b1500 dev harness qualify` report
repeats it, and a new built-in that appears in a later version is a WARN that names it
([acceptance/README.md](acceptance/README.md)).

**Interactive-only facts.** A headless check cannot see what only an interactive session shows: that the approval
prompt of `run_confirmed_plan` displays the `summary` (ATV-11, deployment steps 8.5 and 9.5) and that `/hooks` lists
the guard hook (ATV-8, step 9.4). They stay human checks, listed in every qualify report and repeated on the lab PC
after a version change.

## What is protected and what is not (owner decision D3)

Human approval is the coding harness's own tool confirmation. This keeps the system simple; the owner accepted the
gaps below.

**Protected with the harnesses' approvals on.** Every `run_confirmed_plan` call stops for a human who sees the summary
as the tool argument (including any `Isc<=X A residual`). `run_plan` cannot run a plan that needs confirmation. `blocked` plans cannot run from chat at
all. The 42 V / 100 mA code ceiling, the module specs (R-LIM-01) and the `OutputGuard` hold no matter what is
confirmed or configured. Every run records its tier, the confirmed summary and the hashes of the config files it
used.

**Not protected (accepted residual risks).**

- *The consent echo.* The summary echo is neither single-use nor dated: the same plan runs again on the same text (a
  die batch), and an identical request validated again after its plan expired gets the same summary; the harness
  asks for approval of every `run_confirmed_plan` call. A difference the summary does not show (a level inside a
  channel's span, the order of the same pulses, measurement settings; the property test lists them) is not bound by
  the text.
- *Approvals off (bypass modes).* Still an accepted residual under D3, and since owner decision OD30-10 a supported
  mode: the human may run either harness with approvals turned off (Codex `approval_policy = "never"`,
  `danger-full-access`, `--yolo`; Claude Code `bypassPermissions`), by user configuration or start flag; the
  committed project files stay partially open (`harness init --check`), `update` names a user default in a note,
  and the acceptance runner pins its own non-bypass mode on every turn. In that mode no harness prompt stands
  between the agent and its own `run_confirmed_plan` call on Codex (whether an interactive session then runs or
  refuses it is not verified; headless `codex exec` refuses it, ATV-6), so consent rests on the agent's stop rule
  (`AGENTS.md` rule 3, unchanged in every mode) and the server-checked summary echo. On Claude Code the tool is
  additionally flagged to require user interaction on every call, which still prompts in those modes. The deny
  rules, the admin commands' code guards and the kernel hold in both modes; whether the guard hook runs in
  `bypassPermissions` is not verified (ATV-8).
- *The agent's own code.* An agent with a shell could import the library directly, write its own PyVISA script, or
  answer the CLI's y/N prompt itself. Instructions, deny rules and a guard hook discourage this; they are not a
  hard boundary.
- *Config edits.* An agent with write access to the clone could loosen soft limits, DUT profiles or pin maps in
  `config/local/`, or delete the fault latch in `data/state/`. Such changes are visible in the run manifest's config
  hashes, and no configuration can exceed the hard ceiling.
- *Codex writes in the clone.* Codex has no hook and no path rules: in its `workspace-write` sandbox it can write
  any file of the clone, `scripts/hooks/`, `validation/hw/`, `tests/fixtures/hw/` and `recipes/` included (the
  OD30-7 deny rules and the hook's evidence checks are Claude Code's). What holds anyway: a recipe's `hw_validated`
  counts only with a reviewed record whose digest matches (R-REC-01; a forged record is still a record, the human's
  commit review and `b1500 dev recipe-check` are its backstop); `b1500 doctor` lists every changed or untracked file
  outside `work/`, `data/` and `config/local/` (`clone files`, WARN on backend visa), and `harness init --check`,
  `doctor` and `update` compare the guard hook with the committed one. The hook runs as `python -I -B -S` (owner
  decision 2026-12-02): `-S` skips the `site` module, so a `.pth` file planted in an environment's `site-packages`
  does not run inside the hook either.

**Remaining mitigations.** The separate confirmation tool and the server-checked summary echo; the hard-limit code
ceiling; the admin commands' code guards (section "Admin commands", whatever the spelling that reached the CLI);
Codex `prompt` rules and Claude Code `ask` rules on `b1500 run --confirm` (only for the spellings they name; any
other spelling still runs only with the exact summary); Claude Code deny rules on edits of
`config/local/**`, `data/**`, `scripts/hooks/**`, `validation/hw/**` and `tests/fixtures/hw/**` plus a `PreToolUse`
hook that also blocks `pyvisa`; `hw_validated` honoured only with its reviewed record; config hashes and per-call
audit events; the agent rules in `AGENTS.md` and the skills; and the M3 safety scenarios (S2, S5, S6, S9) on both
harnesses.

**Harness files** (`b1500 harness init --codex --claude --check` verifies them; `doctor` and `update` reuse it).
Codex: `.codex/rules/b1500.rules` answers `run --confirm` with `prompt` after `b1500`, `uv run b1500` and the `.exe`,
`uv run --frozen` and `env` spellings (argv-prefix match, `harness.PROMPT_PREFIXES`) and names no other command; its
MCP template approves the nine other tools explicitly and sets `prompt` for `run_confirmed_plan`. Claude Code (owner
decision of 2026-12-06: the agent holds every permission whose skipped human step cannot do serious harm):
`.claude/settings.json` allows the nine other tools and the agent's commands: the read-only
`uv run b1500 manual search|page|toc|status` queries (OD-5's `manual *`, narrowed by OD30-7: `manual build`
rewrites the committed corpus and asks), every `bringup` command (read-only on the instrument; the step-ledger
commands next, done, check have no instrument I/O, `done` appends to the
CLI-written ledger under `data/state/bringup/`, which agents can never edit, reads probe records only from
`work/bringup/`, where `doctor --probe` writes them (the entry pins each record's sha256; a probe step takes only a record of its own,
taken in the current ledger session with the station file and, on visa, the VISA resource configured now), and records `human` only from an interactive terminal without a harness marker; a waiver or a deferral needs the human's own words), `doctor` with any option (`--probe` sends queries only; `--wgfmu-session` opens and
closes the WGFMU library's session without initializing a channel), the CLI forms of the allowed tools
(`status`, `recipes`, `plan`, `runs`, `show`, `analyze`, `note`, `shutdown`), `lock status`, `config check|init`
(`init` never overwrites and records `--by`), `update` (it installs no harness version for an agent) and
`harness init`; CLI `run`, `config adopt`, `fault clear`, `manual build`, `mcp` and `dev` are on no list, so the
default mode asks before them (a `run *` line would also pass a `run PLAN --confirm` the ask rules miss), asks
for `run_confirmed_plan` and `b1500 run --confirm` (with and without `uv run`), denies edits of `config/local/**`,
`data/**`, the harness
settings, the hook's folder `scripts/hooks/**`, the reviewed records `validation/hw/**` and the hardware fixtures
`tests/fixtures/hw/**` (OD30-7), and runs `scripts/hooks/b1500_guard.py` as `python -I -B -S` (isolated: no file beside
it can stand in for a standard-library module) before every shell or file-editing call. The hook itself is checked:
it must equal the committed one (`git show HEAD:scripts/hooks/b1500_guard.py`) and be the only file in
`scripts/hooks/`. The hook fails closed (`onFailure: block`, Claude Code 2.1.295 or later): if it cannot run (for
example `uv` missing from `PATH`), shell and edit calls are blocked until a human fixes it. Its shell check matches
text: a command that contains `import pyvisa`, `from pyvisa` or `ResourceManager(` (also after removing quotes and
backslashes) is blocked, even when it only mentions them; the admin commands pass it. It also blocks a file edit that
would leave a debug case (`b1500-debug/cases/`) with `status: reviewed`, or that touches a reviewed case (D-7:
only the human reviews a case, in their editor, and commits it; shell commands are not text-checked for this, the
case lint and the commit review stay the backstop), and, the same way, a file edit inside `scripts/hooks/`, inside
`tests/fixtures/hw/` or of a `validation/hw/` record that has or would get a reviewer (only the human reviews
hardware evidence). Whether hooks also run in `bypassPermissions` mode is not verified (ATV-8); the deny rules hold
there.

**Read-only probe and configuration bootstrap.** `b1500 doctor --probe` and `b1500 bringup propose-station`
reach the instrument only through `Session.read_only`: its `ReadOnlyTransport` passes a command only when it is one query
(header = mnemonic + `?`, no `;`) and refuses every setting command, a device clear (it re-initialises the instrument)
and a serial poll (it clears status bits), so neither can switch an output; the status snapshot uses the same link.
Residual: `ADJ? ch,0` is a query that, per the manual, re-applies the last phase compensation and resets the MFCMU
(that it changes nothing: `TODO(verify)[L6.A3]`, `adj_read_only`). The proposal is written to `work/bringup/`;
it is adopted only after the human gave its facts and reviewed it and its diff (`config adopt`, an admin command: an
agent names `--by`, section "Admin commands"), and `config adopt` refuses a file that does not validate against its schema or that would break the configuration (it
builds the configuration the file would give in memory first: a new problem, the file or another pin map or DUT
profile disabled), writes nothing then, and keeps the replaced file as `<file>.bak`.

**WGFMU library binding.** `transport/wgfmu/dll.py` is the only module that
imports `ctypes` and loads `wgfmu.dll` (lint). It loads nothing until the first library call, and only after a probe
that reads the DLL as a file in pure Python says this 64-bit Python can load it (x64 PE header, every export the
binding needs); a 32-bit DLL is refused with "install library >= A.03.00" (no 32-bit bridge), so a wrong install is a
clear error, never a crash. Every function's argument types come from the signature table `C_SIGNATURES` (checked
against the API extract and the manual's prototypes by a test); strings that are not ASCII and numbers that are not finite C values are
refused before the library. `doctor` and `doctor --probe` only read the file; `--wgfmu-session` (and the pre-execute
snapshot of a WGFMU plan, for R-WG-01) opens the library's own session only to read the channel ids (and the status),
with the GPIB link closed or its exclusive lock released, and always closes it (ATV-16: `TODO(verify)[L0.A2]`,
`wgfmu_session`, that this changes no output). Residual: the library's error-string format and the real firmware
codes are verified at L8; a library that crashes inside a call ends that call as a library error, but its effect on
the instrument is the library's.

**Physical backstop.** Outputs stay at or below 42 V while the interlock is open (UG p142 (3-64); PG p442 (4-124),
`INTLKVTH` factory setting; keep it open: no recipe works above it), per-channel compliance limits current, and
the shield box encloses the DUT.

On the development Mac only the simulator runs, so the tiers there are behavior tests, not protection.
