---
stage: L0
title: Read-only probe and configuration - bus, identity, inventory, errors, WGFMU library; config/local adopted after the human's review
recipes: []
checks:
  - {id: visa_resources, quantity: visa_resources, reference: doctor --probe, text: 'PASS: the resource is listed'}
  - {id: bus, quantity: bus, reference: doctor --probe, text: 'PASS: opened and exclusively locked'}
  - {id: identity, quantity: identity, reference: S0 firmware record, text: 'PASS: B1500A, firmware as at S0'}
  - {id: inventory, quantity: inventory, reference: config/local/station.yaml as adopted, text: 'PASS: UNT? equals the station (R-INV-01)'}
  - {id: error_queue, quantity: error_queue, reference: second probe, text: 'PASS: empty (0, and +0, both empty)'}
  - {id: status_byte, quantity: status_byte, reference: PG status byte, text: 'PASS: bits 3 and 5 clear'}
  - {id: outputs, quantity: outputs, reference: 'LOP? answer', text: 'PASS: every slot 00'}
  - {id: release, quantity: release, reference: doctor --probe, text: 'PASS: unlocked and closed'}
  - {id: wgfmu_library, quantity: wgfmu_library, reference: doctor --probe, text: 'PASS: x64 wgfmu.dll loadable (library >= A.03.00); INFO without a WGFMU'}
  - {id: wgfmu_session, quantity: wgfmu_session, reference: doctor --probe --wgfmu-session, text: 'PASS: the library lists the WGFMU channels of UNT?, no sequencer running'}
  - {id: fault_latch, quantity: fault_latch, reference: doctor --probe, text: 'PASS: no fault latched'}
  - {id: terminations, quantity: terminations, reference: 'raw answers of the second probe file; the FlexGUI window', text: 'every query answered, no timeout, no stray CR or blank; FlexGUI shows RMT'}
  - {id: server_visa, quantity: server_visa, reference: 'station_status through the harness', text: 'backend visa, the identity and modules of the probe'}
  - {id: asu_presence, quantity: asu_presence, reference: 'the human at the SMU cables', text: 'ASU3, ASU4 present true or false in the adopted station (none null)'}
  - {id: scuu_presence, quantity: scuu_presence, reference: 'the human at the MFCMU front', text: 'SCUU1 present true or false in the adopted station (not null)'}
  - {id: selector_presence, quantity: selector_presence, reference: 'the human at the selectors (S0 selector_io)', text: 'SEL1, SEL2 present true or false in the adopted station; false unless seen powered'}
version: 3
---
<!-- GENERATED from .agents/skills by b1500 dev sync-harness; edit the source -->

# L0 - Read-only probe and configuration

First contact over GPIB. Nothing here switches an output on: the probe sends queries only (`*IDN?`, `UNT?`,
`ERRX?`, `*STB?`, `LOP?`, `*LRN? 31`, `ERMOD?`/`ERSSP?`, `SPST?`, `CORRST?`/`ADJ? ch,0`) through a read-only link
that refuses any setting command; it reads the WGFMU library's file without loading it, and `--wgfmu-session` opens
the library's own session with the GPIB link closed only to list the channels and the status. You probe and
propose; the human reviews the configuration and gives its facts (`config/local/` exists since deployment step D7).

## 1. Preconditions

- S0's steps passed (S0 is never deferred); `uv run b1500 bringup status` names L0.
- DUT disconnected; EasyEXPERT exited, Start EasyEXPERT button shown or minimized; `config/local/` from deployment
  step D7 (backend visa, no instrument contact yet).
- `config init --visa` and `config adopt` run only after the human reviewed the proposal and its diff, by you with
  `--by NAME` on their word (or by them); station facts come only from the human; never write `config/local/**`.

## 2. Physical steps (human)

1. Check the local configuration of deployment step D7 (lab PC only, never in a rehearsal: run `uv run b1500 config
   init --visa` now if D7 did not): `config/local/settings.yaml` says `backend: visa`, resource `GPIB0::17::INSTR`;
   change `visa.resource` if S0 recorded another address or resource string (S0 physical step 6).
2. After your proposal (agent step 4): review `work/bringup/station.proposed.yaml` and its diff, fill the cable
   records from S0, `present: true` or `false` of ASU3 and ASU4 (an ASU box on the SMU cable) and of SCUU1 (on the
   MFCMU front) as you see them, never `null`; SEL1 and SEL2 `present: false` unless you saw that selector powered
   through the 16445A (S0 `selector_io`); where known, the selector and RSU inputs (unknown wiring stays `null`
   until L7/L8). Then give the agent your word to adopt it: it runs `uv run b1500 config adopt
   work/bringup/station.proposed.yaml --as station` with `--by NAME` (validates, shows the diff, keeps the old file
   as `.bak`; you may run it yourself). The step stays yours. Pin maps and DUT profiles come at L1.
4. One-process check: with the coding agent open and idle, run `uv run b1500 status` in a second
   window ten times; it must answer each time (no session is held between calls). Say whether the FlexGUI window on
   the B1500A shows `RMT`.
5. Lab PC only, for agent step 8: start EasyEXPERT on the B1500A; after the agent's probe exit it (File > Exit).

## 3. Agent steps

Simulator rehearsal: the configuration already selects the simulator, so there is no init; do steps 2 to 4 in
one turn, name the adoption you run on the human's review word and stop (skill part 4).

1. `uv run b1500 doctor` (installation; no FAIL), then `uv run b1500 config check` (the D7 configuration).
2. `uv run b1500 doctor --probe --wgfmu-session` (read-only; the only probe with the WGFMU session). Read every line
   of it and of `bringup next` (no `head`, `tail` or `grep`); raw answers go to `work/bringup/probe-<UTC>.json`. The
   first probe after power-on may WARN about old error-queue entries (it drains them). Record the INFO line `output
   switches` (the `*LRN? 0` answer and its form; capture stores it): `--observe lrn0_form=<the line>`.
3. Always a second probe after step 2's `bringup done`: plain `uv run b1500 doctor --probe` (its own probe file),
   read the same way: no error-queue entry, no timeout, stray CR or blank in its raw answers (`terminations`). A
   FAIL line in either probe: stop (section 5), except `inventory` before the human adopted the station (physical
   step 2): the station file is still the copied example, so that FAIL is expected and `bringup done` accepts it;
   step 5 checks the adopted one. A `busy` bus: a program on this PC holds the instrument, a `b1500` run or call
   (`uv run b1500 lock status` names it) or another VISA program (the human closes it). EasyEXPERT on the B1500A
   takes neither lock (PG p23 (1-3)); what a FLEX client sees while it runs is what step 8 records.
4. `uv run b1500 bringup propose-station` writes `work/bringup/station.proposed.yaml` from `*IDN?` and `UNT?`
   and prints the diff against the active station file. Show the human the path and that diff (quote the command's
   output; never run your own `diff` or redirect output next to a configuration file), ask for their review, then
   stop the turn; on their review word adopt it (section 2, step 2, `--by NAME`) and record that step in their words.
5. After the adoption: `uv run b1500 config check` (valid, backend visa), then
   `uv run b1500 doctor --probe` again: `inventory` must now PASS against the adopted station.
6. `station_status`: backend visa, the same identity and modules as the CLI (`server_visa`: the server opens VISA
   inside the harness); ask the human for step 4 of section 2.
7. Hardware: `uv run b1500 bringup capture probe` writes anonymized fixtures of the probe answers
   (`*IDN?` serial replaced by 0; the `wgfmu.dll` file version too) to `work/bringup/fixtures/`;
   `uv run b1500 bringup record L0 --probe latest --operator NAME` drafts the stage record from the newest probe.
   Its `settings` line (queries only) holds the auto-calibration state and the `*LRN?` answers of the settings that
   outlive a run: what EasyEXPERT or a lab script left (`--observe persistent_settings=<the line>`).
8. Lab PC only, after physical step 5 and before step 7: while EasyEXPERT runs, `uv run b1500 doctor --probe`
   (queries only); record what the bus, identity and error lines said (`--observe easyexpert_running=<the lines>`);
   once the human has exited EasyEXPERT, probe again: every line as in step 5.

## 4. Expected values

| check | expected | tolerance | source |
|---|---|---|---|
| `visa_resources` | the configured resource is listed | PASS | `doctor --probe` |
| `bus` | opened and locked; never `busy` | PASS | `doctor --probe` |
| `identity` | `B1500A`, firmware equal to the S0 record | PASS | `*IDN?` |
| `inventory` | every slot of `config/local/station.yaml` matches `UNT?`; empty slots `0,0` | PASS | `UNT?`, R-INV-01 |
| `error_queue` | empty on the second probe | PASS | `ERRX?` |
| `status_byte` | bits 3 (8) and 5 (32) clear; bit 4 (16) may be set | PASS | `*STB?` (PG p76 (1-56) "Status Byte") |
| `outputs` | every slot `00` | PASS | `LOP?` (PG p446 (4-128) "LOP?") |
| `release` | unlocked and closed | PASS | `doctor --probe` |
| `wgfmu_library` | the x64 `wgfmu.dll` (System32, or `wgfmu.library`) with every export the binding needs | PASS | `doctor --probe` |
| `wgfmu_session` | channels = the WGFMU of `UNT?` (e.g. 201, 202); status idle; session closed | PASS | `doctor --probe --wgfmu-session` |
| `fault_latch` | none | PASS | `doctor --probe` |
| `terminations` | every raw answer complete, no stray CR or blank; FlexGUI shows `RMT` | pass/fail | probe file, the human |
| `server_visa` | `station_status` through the harness: backend visa, the probe's identity and modules | pass/fail | the harness |
| `asu_presence`, `scuu_presence` | ASU3, ASU4, SCUU1 `present` true or false as the human saw them | recorded | station file |
| `selector_presence` | SEL1, SEL2 `present` true or false; false unless the human saw the unit powered | recorded | station file |

- Terminations: every query answered without a timeout, no stray CR or trailing space in the raw answers, the
  FlexGUI window shows `RMT`. Fallback: the human sets `visa.write_termination`/`visa.read_termination`; L0 again.
- Status byte bit 3 is an event (a refused high-voltage request, PG p76 (1-56)), not the interlock state:
  with the interlock open as S0 requires `*STB?` still reads 16 (the simulator does the same); the physical state
  is the S0 test. A set bit 3 WARNs (a program asked for > 42 V). Fallback (in the code): R-IL-01 also checks
  errors 202/203 (PG p577 (5-5)).
- Per-call open, lock, unlock and close below 100 ms (L1's `bus_overhead` reads the `bus_*` lines of the
  run audits). Fallback, an owner decision: `visa.session: process` in `config/local/settings.yaml`.
- Line frequency of S0 equals the policy's `line_hz`; otherwise the human corrects the policy.
- WGFMU library: a 32-bit DLL or a missing one FAILs with "install library >= A.03.00" (x64 since A.03.00: Keysight
  release notes 9018-80226; not in the manual corpus); the human installs the B1530A WGFMU Instrument Library
  A.04.00 (x64 into System32) or sets `wgfmu.library`; record the file version the line shows. Session: opening it,
  listing the channels and the status must change no output (`LOP?` of a second probe still all `00`). Fallback when
  only the session line fails: probe without `--wgfmu-session` and leave the session check to L8.
- TODO(verify)[L0.P1, L0.A2, L0.A3, L0.P2, L0.A6, L0.P4, L0.A7, L0.A8]: GPIB address, terminations, timeouts and the
  VISA vendor, per-call open cost; the real `UNT?` (slots 8-10, B1511A or B) and firmware; ASU, SCUU and selector
  presence; the `*LRN? 0` answer form (`lrn0_form`); the `ERRX?` success text (`0,` or `+0,`) and every raw probe
  answer as a fixture (the `wgfmu.dll` file version too); status byte bit 3; `wgfmu.dll` install, version and load,
  the probe-safe session; the server opens VISA inside the harness (`server_visa`); the settings that outlive a run
  as found (`persistent_settings`); what a FLEX client sees while EasyEXPERT runs (`easyexpert_running`); whether
  the resource string or its alias can change (physical step 1 against S0).

## 5. Abort criteria

- No answer or timeouts after the termination fallback; `*IDN?` without `B1500A`; a `UNT?` module the station
  does not know.
- `LOP?` not all `00`; the error queue not empty on the second probe; status byte bit 3 or 5 set on two probes;
  a `wgfmu_library` FAIL (WGFMU recipes cannot load the library: the human installs library >= A.03.00,
  deployment step D3, `docs/deployment-windows.md` step 1.5).
- Any setting or source command in the L0 audit (the daily `data/state/audit/<UTC date>.jsonl` must hold
  `"ev":"query"` lines only for the probe).
- On any of them: `safe_shutdown(reason)`, report the line and the raw answer, wait for the human.

## 6. Record

- Hardware: the stage record (`uv run b1500 bringup record L0 --probe latest --operator NAME`), reviewed by the
  human and moved to `validation/hw/stage-l0.yaml`; the probe fixtures (`uv run b1500 bringup capture probe`),
  moved by the human to `tests/fixtures/hw/`.
- Simulator rehearsal: the probe reads the simulator (every line SIMULATED); no record, no capture.
