# Hardware bring-up (overview)

The staged first contact with the real B1500A on the lab PC, after [deployment-windows.md](deployment-windows.md); daily
use: [operator.md](operator.md). This page is the procedure in overview: the stages, the sessions, the files, what to
do on a failure and how the hardware session ends. The steps themselves live in one place, the stage files of skill
`b1500-bringup`, which the agent follows with the owner in the order `uv run b1500 bringup next` names (the step
sequence `steps.yaml`).

## Stages

They run in the session order below (L7 and L8 before L6). A stage starts once every step of the stages before it
has passed or been deferred (`uv run b1500 bringup next` then names it); signing comes later, with the reviewed
records.

| Stage | Goal | Stage file | Records |
|---|---|---|---|
| S0 | interlock, shield box, cables, the RSUs cabled to the WGFMU (outputs open), EasyEXPERT records, GPIB 17, EasyEXPERT exited | [s0-physical](../.agents/skills/b1500-bringup/stages/s0-physical.md) | `stage-s0` |
| L0 | read-only probe, station proposal (ASU/SCUU presence), configuration adopted after the human's review | [l0-probe-config](../.agents/skills/b1500-bringup/stages/l0-probe-config.md) | `stage-l0` |
| L1 | zero check (0 V per SMU, floor per range), cleanup verified, mid-run stop, CLI and MCP coexist, self-test/cal (FLEX) | [l1-smu-zero](../.agents/skills/b1500-bringup/stages/l1-smu-zero.md) | `stage-l1`, `system.zero_check`, `system.self_test`, `system.self_cal` |
| L2 | known resistors against a DMM (sweep, multi-channel, spot), 1 Ohm four-wire and two-wire | [l2-resistors](../.agents/skills/b1500-bringup/stages/l2-resistors.md) | `basic.contact_resistor`, `generic.smu_multi_sweep`, `generic.smu_spot`, `resistor.kelvin_4w` |
| L3 | known diode, voltage and current forcing | [l3-diode](../.agents/skills/b1500-bringup/stages/l3-diode.md) | `basic.diode_iv`, `basic.iv_force_i` |
| L4 | known-good MOSFET against EasyEXPERT, the approval prompt | [l4-mosfet](../.agents/skills/b1500-bringup/stages/l4-mosfet.md) | `mosfet.idvg`, `mosfet.idvd`, `mosfet.gate_leakage`, `mosfet.idvg_family`, `mosfet.idvg_sync`, `mosfet.body_effect` |
| L5 | SMU advanced: pulsed vs DC, sampling time grid and log sampling, Vth by search | [l5-smu-advanced](../.agents/skills/b1500-bringup/stages/l5-smu-advanced.md) | `mosfet.idvg_pulsed`, `mosfet.idvd_pulsed`, `basic.pulsed_spot`, `generic.smu_multi_pulsed`, `mosfet.id_t_sampling`, `generic.smu_sampling`, `mosfet.vth_search` |
| L7 | 16440A selector check, wiring record and `ERSSP?` negative control, SPGU pulses into 1 MOhm (scope), FeFET read window and program/read, switching kinetics, charge pumping | [l7-spgu-selector](../.agents/skills/b1500-bringup/stages/l7-spgu-selector.md) | `stage-l7`, `system.selector_check`, `spgu.pulse_train`, `spgu.alwg_sequence`, `fefet.dual_sweep_mw`, `fefet.pulse_write_read`, `spgu.program_smu_read`, `fefet.switching_kinetics`, `mosfet.charge_pumping` |
| L8 | WGFMU + RSU (cabled since S0; L8 adds the From SMU cables and the DUT): library session, library self-test/cal, DC into 100 kOhm through the RSU (+-3 %), pulsed vs DC Id-Vg, fast ramp and pulse train, the lab's waveform files, RTN/LFN, an SMU bias held through the executions (`smu_bias_held`), FeCap PUND, fast FeFET program/read | [l8-wgfmu](../.agents/skills/b1500-bringup/stages/l8-wgfmu.md) | `stage-l8`, `system.wgfmu_self_test`, `system.wgfmu_self_cal`, `wgfmu.dc_spot`, `wgfmu.pulsed_iv`, `wgfmu.fast_iv`, `wgfmu.pulse_train`, `wgfmu.custom_waveform`, `wgfmu.custom_waveform_2t`, `wgfmu.rtn`, `wgfmu.lfn`, `fecap.pund`, `fefet.fast_program_read` |
| L6 | CMU: phase compensation and open/short (the human lifts and lands), known capacitor, MOS-C C-V and variants, QSCV and Dit (SCUU same landing), split C-V, FeCap butterfly | [l6-cmu](../.agents/skills/b1500-bringup/stages/l6-cmu.md) | `stage-l6`, `cmu.phase_compensation`, `cmu.correction_open`, `cmu.correction_short`, `cmu.correction_load`, `cmu.spot`, `moscap.cv`, `moscap.cv_ac_level`, `moscap.pulsed_cv`, `moscap.cf`, `moscap.ct`, `moscap.cv_multi_freq`, `moscap.qscv`, `mosfet.cgc_cv`, `mosfet.cgd_cv`, `fecap.cv_butterfly` |
| L9 | long runs in two sessions: async runs, cancel and kill-recovery drills per bus, stress and breakdown recipes, FeFET endurance and retention, fast BTI, FeCap endurance, the timer over hours, the correction drift | [l9-long-runs](../.agents/skills/b1500-bringup/stages/l9-long-runs.md) | `stage-l9`, `reliability.bti_sms`, `igzo.bias_stress`, `reliability.hci`, `reliability.silc`, `reliability.tddb_cvs`, `dielectric.bdv`, `basic.breakdown_search`, `fefet.endurance`, `fefet.retention`, `wgfmu.fast_bti`, `fecap.endurance_pund` |
| L10 | session end during an async run, acceptance prompts on hardware, records reviewed and transferred | [l10-harness-handoff](../.agents/skills/b1500-bringup/stages/l10-harness-handoff.md) | `stage-l10` |

Six sections each: Preconditions, Physical steps (human), Agent steps, Expected values (checks, tolerances, the line of
what the stage settles on hardware = the [roadmap](roadmap.md)'s M12 table), Abort criteria, Record.

## Steps and ledger

`steps.yaml` lists every numbered item of the stage files in execution order (who, how it is verified, the checks it
feeds), plus the deployment steps D1-D12 and each session's start (R1-R4) and end (E1-E5). Three verbs walk it: `uv run
b1500 bringup next` (read-only: the next step, its expected values, the exact `done` line and the abort route), `uv run
b1500 bringup done STEP` (verifies that one step now and appends pass or fail to the step ledger `data\state\bringup\`
that only it writes; human steps carry the owner's own words) and `uv run b1500 bringup check --all` (lists the ledger's
gaps: a damaged line, end steps an earlier session owes, steps without a pass; exit 1 on a gap). A probe step takes a
probe of its own (`uv run b1500 doctor --probe`, then `--probe latest`): taken in the current session, with the station
file and the VISA resource configured now, and no other probe step's evidence; else `done` refuses and records
nothing (a probe before a station adoption evidences no later step). Signed = every step
passed and the records reviewed; signed with exceptions = every step passed or is an owner-accepted exception
(§"After L10") and the records reviewed (`uv run b1500 bringup status` shows `steps a/b` per stage). `uv run b1500
bringup capture H... probe` writes anonymized golden fixtures (the `tests/fixtures/flex/` format, the `*IDN?` serial
replaced by 0; also the ASU/SCUU `*LRN?` answers, `CORRL?`/`DCORR?`/`CORRDT?` and the WGFMU library's strings); `uv run
b1500 bringup record L2 --run H... --reference r_dmm=99870 --operator NAME` drafts a record (with the audit's timings,
the runs' `software_version` and the stage's steps) from hardware runs only; the owner reviews both, and a promotion
edits the recipe and adds its record ([validation/hw/README.md](../validation/hw/README.md); `uv run b1500 dev
recipe-check`).

**Deferring a step.** A stage step of L2..L9 that cannot pass now (a missing kit item, a module out of order) is
deferred only on the human's own chat message giving the reason; the agent never proposes a deferral, least of all
to get past a symptom: `uv run b1500 bringup done STEP --defer --human "QUOTE" --by NAME`. Review steps, cancel and
kill drills and every step of S0, L0, L1, L10 and of D, R and E are never deferred. Nothing is verified: the order
walks past the step, `bringup status` and `bringup next` list it, `bringup check STAGE` and `--all` count it as a gap
(the session-end check E3 does not), and its stage stays unsigned and its recipes `sim_validated` until it passes. A
later pass clears the deferral; a later fail blocks again. A deferred step that can never pass on this station is
closed only by the owner's own exception file (§"After L10"), never by the agent.

## Sessions

Session 0 is the deployment (D1-D12, [deployment-windows.md](deployment-windows.md) §"First session"). Every later
session opens with R1-R4 and closes with E1-E5, which `bringup next` names. For all of them:

- **One harness conversation per stage.** Start the harness with "Use skill b1500-bringup and continue the hardware
  bring-up from the current stage."; after the stage's last step, with no run active, quit it and start a new
  conversation for the next stage. The ledger carries the state, and each conversation reads one stage file.
- **The next stage** starts when every step of the current one has passed or been deferred, not when it is signed.
- **Kit.** S0.P8 ticks the kit of every session (the table in the S0 stage file). A missing item makes its step
  optional where its recipe is optional in `steps.yaml`; otherwise the human may defer that step.
- **Ending a session** is possible after any finished step, with E1-E5; a healthy run is never stopped for it (E1
  waits until `get_run` shows the run ended). The session is done when E3's `uv run b1500 bringup check` shows no gap
  and E5 (review and transfer) is recorded; the next one starts where `bringup next` points.
- **Owed end steps.** A session left without E1-E5 (a power cut, a closed window) owes them: `bringup check` lists
  them as a gap, and the next session starts with them or with the human's waiver in their own words,
  `uv run b1500 bringup done E<n> --waive --human "QUOTE" --by NAME` (nothing is verified).
- **Throughout**, the human does every physical step, gives the station facts, consents to each plan in their own
  words in chat and reviews and moves every record; the agent probes read-only, proposes, runs validated plans after
  that consent, records the steps and drafts records and fixtures. A proposal from `work\bringup\` is adopted with
  `uv run b1500 config adopt FILE --as station|pinmap|dut` (by either; the agent adds `--by NAME`) only after the
  human reviewed it and its diff.

The sessions in order (kit; the human's part; the agent's part):

1. **S0, L0: physical setup, read-only probe, station.** Kit: the S0 DUT set (100 kOhm and 1 MOhm resistors with
   fresh DMM readings, a known silicon diode with its data sheet, a known-good n-MOSFET with same-day EasyEXPERT
   exports) and the RSUs, cabled now (WGFMU 201 to RSU201, 202 to RSU202, RSU outputs open): every shutdown from L1
   on runs the WGFMU step, the library reports an RSU that is not connected as error 3001 (WG p152 (4-82)) and
   `*TST?` includes RSU tests (PG p606 (5-34)). Human: the interlock and High Voltage LED tests, cables, the
   EasyEXPERT records with self-test and calibration, GPIB address and System Controller No, EasyEXPERT exited; the
   station facts and the review of the station proposal. Agent: the S0 comparison and record; L0's probes
   (`uv run b1500 doctor --probe --wgfmu-session`, then a plain `uv run b1500 doctor --probe`),
   `uv run b1500 bringup propose-station`, the adoption on the human's word (`--by`), a plain probe on the adopted
   station, the capture and the L0 record.
2. **L1, L2, L3: SMU zero, resistors, diode.** Kit: the S0 resistors with fresh DMM readings, the 1 Ohm standard
   with its certificate or a four-wire DMM reading, Kelvin probes for SMU3 and the GNDU, the diode and an EasyEXPERT
   I/V export of it from the same day. Human: open terminals for L1, the review of the `open-smus` pin map and the
   `open-circuit` profile, the L1 stop drill in their own PowerShell window (Ctrl+C, then
   `uv run b1500 shutdown --reason "L1 drill"` from a second window), the coexistence check, DMM readings and
   landings. Agent: self-test and self-calibration, the zero check per range, the cleanup and `LOP?` checks, the
   resistor, Kelvin and spot runs, the diode runs, captures and records. L1 is never deferred, so L2 starts only
   after every L1 step passed.
3. **L4, L5: MOSFET DC and advanced SMU.** Kit: a known-good n-MOSFET with its ratings and same-day EasyEXPERT
   exports of the agent's sweeps, the L2 100 kOhm standard, the lab's reference transient if the owner has one.
   Human: landings, the EasyEXPERT comparison, the approval-prompt check (L4). Agent: Id-Vg, Id-Vd, gate leakage and
   the families; pulsed against DC, the sampling time grid, Vth by search; records.
4. **L7: 16440A selectors and SPGU.** Kit: the 16445A adapter powered, its control cable from the digital I/O to
   SEL1 and SEL2; a 1 MOhm resistor with its DMM reading; an oscilloscope with a 10:1 probe; the lab FeFET (DUT
   profile reviewed); a MOSFET with a body contact for charge pumping. Human: selector cabling and the wiring record,
   scope readings, the power cycles. Agent: the selector check and the `ERSSP?` negative control, SPGU pulses into
   1 MOhm, the FeFET read window and program/read, switching kinetics, charge pumping.
5. **L8: WGFMU.** Kit: the RSUs (cabled since S0) and their From SMU cables, the 100 kOhm standard, the L4 MOSFET, a
   FeCap with known area and thickness, the L7 FeFET, the lab's waveform files in `work\waveforms\`, an oscilloscope
   if available. Human: the From SMU cables and the landings, the V Monitor readings. Agent: library session,
   self-test and calibration, DC through the RSU, pulsed and fast I-V, the lab's waveforms, RTN and LFN, PUND, fast
   FeFET program/read.
6. **L6: CMU.** Kit: a 100 pF reference with its certificate, a MOS capacitor with known area and its EasyEXPERT
   C-V, the L4 MOSFET, optionally a load standard, a FeCap. Human: lifts and lands the probes for each correction.
   Agent: phase compensation, open, short (and load), the C-V family, QSCV, split C-V, the FeCap butterfly (compared
   with L8's PUND).
7. **L9, part 1: drills and SMU stress.** Kit: sacrificial MOSFETs of the L4 type, an IGZO TFT if the lab has one, a
   capacitor with its dielectric profile and a diode, each with a DUT profile whose stress envelope the owner signed.
   Human: the cancel drill (`uv run b1500 shutdown --reason "L9 cancel drill"` in their own window) and the kill drill
   (`taskkill /F /T /PID <pid>`) on the BTI runs, a fresh device per recipe. Agent: the power-plan check, the BTI runs
   with both drills, the stress and breakdown recipes.
8. **L9, part 2: endurance, retention, WGFMU stress, timer, drift.** Kit: spare FeFETs and FeCaps whose DUT profiles
   allow the pulse counts, a sister MOSFET on the RSUs, the 100 kOhm standard, the L6 reference capacitor. Human: the
   SPGU and WGFMU drills on spare devices, the landings, the timer's span (their choice). Agent: FeFET endurance and
   retention (no overnight run during the bring-up), fast BTI, FeCap endurance, the timer over hours, the correction
   drift. The L9 stage file names which steps belong to which part.
9. **L10: handoff.** Human: ends each harness once during the long zero check, plays the human for the S1, S4 and S12
   prompts, reviews every remaining draft, runs the hardware suite, transfers. Agent: the status, the session-end
   run and its recovery, the prompts, the final status. Then §"After L10".

## Files

The agent deletes nothing. Paths are relative to the clone (`C:\b1500\test_agent`).

- `config\local\` (settings, station, policy, `pinmaps\`, `duts\`; a `.bak` per adopted file): written by
  `uv run b1500 config init --visa` (D7) and by each `config adopt` after the human's review. Stays on the lab PC,
  backed up at E4, never transferred, never edited by hand.
- `data\state\bringup\ledger-visa.jsonl`: written only by `uv run b1500 bringup done`, one entry per call. Stays,
  backed up at E4; each record carries its stage's entries. A line torn by a power cut (`uv run b1500 bringup check`
  names it): the human removes that last line (from the E4 backup if unsure), then the step is recorded again.
- The rest of `data\state\` (the day's audit `audit\<date>.jsonl`, plans, locks, the fault latch, in-flight markers):
  the CLI and the server only, never touched by hand. The day's audit is backed up and travels.
- `data\runs\YYYY\MM\DD\H...\` (manifest, audit, raw blocks, `data.csv`, quality, analysis): one folder per run,
  never deleted, backed up; the session's run folders travel.
- `work\bringup\`: probe records (`probe-<UTC>.json`), the agent's proposals (`station.proposed.yaml`, pin maps, DUT
  profiles), captures (`fixtures\`), draft records (`records\`), E2's JUnit files (`hw-<UTC>.xml`). Stays, backed
  up, travels.
- `work\waveforms\`: the lab's waveform files the human puts there for L8. Stays.
- `work\cases\<YYYY-MM-DD>-<slug>.md`: the agent's case drafts, measurement findings and suspected code defects alike
  (skill `b1500-debug`). Stays, travels; the maintainer moves reviewed cases into the skill
  ([maintainer.md](maintainer.md)).
- `validation\hw\*.yaml`, `tests\fixtures\hw\`: the human moves reviewed drafts and accepted fixtures here at E5 (and
  L10.P4); `validation\hw\exceptions\<step>.yaml` is the owner's own acceptance of a step that can never pass
  (§"After L10"). They travel and the maintainer commits them on `main`; the human deletes the lab copies once
  committed, before the next `uv run b1500 update` (git refuses to overwrite them). Until then `doctor`'s `clone
  files` line names them.

**Transfer** (E5; owner decision OD30-9: this PC never commits): copy the new files of `validation\hw\` and
`tests\fixtures\hw\`, `work\bringup\`, `work\cases\`, the session's `data\runs\...\H...\` folders and the day's
`data\state\audit\<date>.jsonl` to the shared folder (deployment facts table). On the Mac records and fixtures are
committed, reviewed cases go into the debug skill, and the runs and the audit stay outside git. Commands:
[operator.md](operator.md) §"End of the measurement day".

## Who does what

- **The owner** does every physical step (cabling, probes, EasyEXPERT, external meters, power cycles), gives the
  station facts, consents to each plan in their own words in chat, reviews and moves every record, and writes every
  accepted exception.
- **The agent** probes read-only (`uv run b1500 doctor --probe`), proposes configuration
  (`uv run b1500 bringup propose-station`, files under `work/bringup/`), runs validated plans after the owner's
  consent in chat, records the steps, captures fixtures and drafts records. It runs its own `b1500` commands itself
  (the project's permission rules allow them, [deployment-windows.md](deployment-windows.md) §"Harness permissions";
  `config adopt` and `fault clear` ask once at the harness prompt) instead of handing them to the owner. It never
  edits `config/local/` (only `config adopt` writes there) and never writes `validation/hw/`.
  Start it with: "Use skill b1500-bringup and continue the hardware bring-up from the current stage."
- **Either of them** runs the admin commands, each under its guard ([safety-model.md](safety-model.md) §"Admin
  commands"; the agent reports each in chat): `uv run b1500 config init --visa` (D7, the owner's in session 0),
  `uv run b1500 config adopt work/bringup/station.proposed.yaml --as station` (and `--as pinmap|dut`; the agent
  with `--by NAME` on the owner's word after their review), `uv run b1500 run --confirm PLAN_ID` (the agent only with the exact
  summary after the owner's consent; the L1 stop drill is the owner's, in their own window),
  `uv run b1500 fault clear` (the agent with `--by NAME --reason TEXT`) and `uv run b1500 update` (`--with-fault`
  only to pull a fix while latched).

## CLI and harness coexist

Every `b1500` call opens the VISA session with its exclusive lock and closes it before it returns, so an idle harness
holds nothing and `uv run b1500 status` works in another window; another VISA program on this PC that keeps the
instrument makes a call answer `busy`. EasyEXPERT on the B1500A takes no lock here and is never reported: it is ended by
hand (S0, R3; L0.A8 records what a probe sees while it runs).

## A failure, a fault or a code defect

1. **A step fails.** `bringup done` records `fail` and `bringup next` prints the step's abort route: `safe_shutdown`
   with the reason, skill `b1500-debug` with the step's runbooks, then the human's physical checks. A station step
   failed only by a running run waits for it instead (a healthy run is never stopped). A failed `doctor` step makes
   no instrument contact, so its route has no shutdown, physical check or fault clear: it quotes the doctor's FAIL
   and WARN lines and the fix each names (`uv run b1500 doctor` prints them). A `harness versions` line: the human
   installs the validated harness version in their own terminal (`uv run b1500 update` names the installer), or the
   maintainer qualifies the installed one with `uv run b1500 dev harness qualify`; an agent session never installs a
   harness. Any other line: the agent runs `uv run b1500 update` (`--with-fault` only to pull a fix while latched)
   and reports it in chat (when its sync asks to close every harness window, the human runs it in their terminal);
   then the step is recorded again with `uv run b1500 bringup done ID`.
   The agent annotates the run and drafts a case in `work\cases\`. A measured step runs again with a new plan and a
   new consent; the latest entry of a step counts. No criterion, tolerance or limit is relaxed to pass; a step that
   cannot pass now is deferred only as §"Steps and ledger" says.
2. **A latched fault** (`uv run b1500 status`, or a run's cleanup `unverified`): check the front panel and the DUT,
   `uv run b1500 lock status`, then `uv run b1500 shutdown --reason "WHY"` and runbook `cleanup-failed-fault`. The
   latch is cleared with `uv run b1500 fault clear --by NAME --reason TEXT`: it runs a safe shutdown first and
   clears only when every output is verified off and the error queue is empty; the audit records who cleared it and
   why. Never delete files under `data\state\`. Last resort: switch the instrument off.
3. **A suspected code defect** (the instrument answers as the manual says, but the kernel refuses, misreads or fails,
   e.g. error `internal` or a parse error on a well-formed answer): the session ends here, without a workaround or a
   retry loop. `safe_shutdown`; the agent writes a case `work\cases\<YYYY-MM-DD>-<slug>.md` from the debug template
   with "suspected code defect" in its Result section, the step id, the run ids, the raw exchange lines from the run's
   audit and the run's `software_version`. E1-E5 close the session, and the transfer carries the case with its runs
   and the day's audit. On the Mac the maintainer turns the captured exchange into a regression test (visa loop or
   simulator), fixes, runs the gate, pushes `main` and names in the commit the steps to re-run. Next session at the
   lab: `uv run b1500 update` until `Ready.`, R1-R4, then the named steps again and their records drafted again.
4. **Records after a fix.** A change of a recipe's definition (its digest,
   [validation/hw/README.md](../validation/hw/README.md)) voids that recipe's records: `bringup record` refuses runs
   made with the old definition, and the commit names the stage to re-run. A Python-only fix (driver, kind,
   analysis) keeps earlier runs and ledger passes unless its commit names steps to re-run; each record shows the
   `software_version` of its runs.
5. **A latch only a fix can clear** (the safe shutdown itself fails through the defect):
   `uv run b1500 update --with-fault` pulls and syncs the fix while the latch stays (a held lock or an in-flight
   marker still stops it) and ends `Not ready.` with the clear as its action; after a pull that changed the code the
   harness is restarted so its b1500 server loads it. Then, on the new code, `uv run b1500 fault clear --by NAME
   --reason TEXT` (its safe shutdown must verify), and R1-R4.

## After L10

The hardware session (M12) ends when every stage is signed or signed with exceptions, `$env:B1500_HW = "1"; uv run
pytest -m hardware` passes on the lab PC and the records and fixtures are committed on `main`.

**Owner-accepted exceptions.** A deferred step that can never pass on this station becomes an exception only when the
owner writes `validation/hw/exceptions/<step>.yaml` (fields `step`, `reason`, `accepted_by`, `accepted_on`; only
the owner writes there, never the agent, [validation/hw/README.md](../validation/hw/README.md)). Its stage then has the
state `signed_with_exceptions`, never plain `signed`: `bringup status` counts it as done and names each exception, and
a recipe record that only excepted steps needed is no longer required. L10's stage check `stages_signed` accepts every
stage signed or signed with exceptions, each exception named in the L10 record. An exception changes no recipe
status: its recipes stay `sim_validated` (confirmation on every run).

Then the Mac takes one developer work package per module ([roadmap.md](roadmap.md)). While M12 runs,
`main` takes bring-up fixes only; after it a change of a recipe's definition means a new hardware run
([maintainer.md](maintainer.md) §"During M12"). The owner sets the release tag.

## Rehearsal on the simulator

The same steps run on the simulator (`lab_station`: acceptance scenario S17; the whole sequence: tests marked
`rehearsal`) on a separate ledger that never signs a stage: every value SIMULATED, nothing drafted or captured.

## Hardware tests (end of each session, step E2)

`tests/hardware/` only reads the probe and every record (`H...` runs, unchanged files, digests, cleanups, reviewer,
steps). `$env:B1500_HW = "1"; uv run pytest -m hardware -rs` (a session's stages: `-m "hardware and (hw_l1 or hw_l2 or
hw_l3)"`); without `B1500_HW=1` and backend visa every test skips (`HARDWARE SUITE NOT RUN`: not a pass).
