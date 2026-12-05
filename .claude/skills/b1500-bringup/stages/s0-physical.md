---
stage: S0
title: Physical prerequisites - interlock, shield box, cables, EasyEXPERT records, GPIB 17, FLEX control released
recipes: []
checks:
  - {id: interlock_test, quantity: interlock_test, reference: EasyEXPERT Interlock Open/Close and High Voltage LED tests, text: both pass}
  - {id: interlock_state, quantity: interlock_state, reference: owner decision, text: open for all work up to 42 V (recorded)}
  - {id: self_test, quantity: self_test, reference: EasyEXPERT Start Self Test, text: mainframe and every module pass}
  - {id: self_cal, quantity: self_cal, reference: EasyEXPERT Module Self Calibration, text: completed without error}
  - {id: module_list, quantity: module_list, reference: EasyEXPERT Modules tab, text: slot and model recorded}
  - {id: firmware, quantity: firmware, reference: EasyEXPERT Main Frame tab, text: recorded}
  - {id: line_frequency, quantity: line_frequency, unit: Hz, reference: EasyEXPERT Main Frame tab, text: recorded (50 Hz assumed until then)}
  - {id: cables, quantity: cables, reference: station cabling, text: 'triax per SMU, GNDU on 16493L, Guard free; WGFMU 201 on RSU201, 202 on RSU202, RSU outputs open'}
  - {id: selector_io, quantity: selector_io, reference: the human at the B1500A rear panel, text: '16440A count, 16445A powered and cabled or not, other devices on the digital I/O (recorded)'}
  - {id: gpib_settings, quantity: gpib_settings, reference: Keysight Connection Expert on the B1500A, text: 'address recorded, System Controller No, Auto-discover No'}
  - {id: flex_released, quantity: flex_released, reference: B1500A screen, text: 'EasyEXPERT exited, Start EasyEXPERT button shown or minimized'}
  - {id: dut_set, quantity: dut_set, reference: the kit table of this stage, text: 'kit per session ticked: at hand, or missing (named)'}
version: 2
---
<!-- GENERATED from .agents/skills by b1500 dev sync-harness; edit the source -->

# S0 - Physical prerequisites

Everything in this stage is done by the human at the instrument. You hand the steps over, wait for the human's own
confirmation in chat, and talk to the instrument not at all: no probe, no plan, no run.

## 1. Preconditions

- Session 0 of `docs/deployment-windows.md` is done (deployment steps D1-D12 from `uv sync --frozen` to the
  harness, in the step ledger): `config/local/` has backend visa since D7, nothing has contacted the instrument yet;
  `uv run b1500 doctor` shows no FAIL (it checks the PC only).
- `uv run b1500 bringup status` names S0 as the next stage (`uv run b1500 bringup next`: its first step).
- The B1500A is powered on (off only while the RSU cables of physical step 4 are connected); the DUT is disconnected
  (probes lifted or fixture socket empty): self-test and self-calibration need open measurement terminals (UG p142
  (3-64) "Open the measurement terminals").

## 2. Physical steps (human)

Give the human this block in one message; they confirm each item in chat (in a simulator rehearsal they may simply
answer "done"). Never mark an item done yourself.

1. Interlock: find how the rear-panel Interlock terminal is wired (shield-box door switch, test fixture, or not
   wired). Run the Interlock Open/Close test and the High Voltage LED test in EasyEXPERT (Configuration window,
   Main Frame tab; UG p142 (3-64) "Interlock Open/Close test"), once a day after power-on.
2. Interlock state: keep the interlock circuit open for all bring-up work. With it open the B1500A limits SMU
   outputs to 42 V (EX p368 (4-74) "Interlock"), the physical backstop under the kernel's own 42 V / 100 mA ceiling.
   If closing the shield box would close it, unplug the interlock cable at the B1500A (owner's decision; record it).
3. Shield box: closed and light-tight during measurements, shield connected as the station requires.
4. Cables: a triaxial cable on every SMU a pin map will use; the GNDU on its own 16493L cable; no BNC adapter in a
   low-current path; Guard connected to nothing (UG p93 (3-15) "Guard"). Note cable type, length, Guard and Kelvin
   per module alias for `topology.cables` (the human enters them at L0). RSUs: WGFMU channel 201 to RSU201 and 202
   to RSU202, RSU outputs open (no DUT, no From SMU cable yet), connected only with the B1500A switched off (WG p20
   (1-8) "must be turned off"); every shutdown from L1 on talks to them (error 3001 "RSU is not connected", WG p152
   (4-82)). Selectors and digital I/O: how many 16440A selectors, whether the 16445A adapter (control signal and DC
   power for the 16440A, SEL p30 (24)) is powered and cabled to the digital I/O, and what else hangs on the digital
   I/O connector (each run's cleanup drives it in selector mode while a selector is declared, PG p419
   (4-101) "ERMOD").
5. EasyEXPERT records (Configuration window): model, firmware, EasyEXPERT revision and line frequency (Main Frame
   tab); the slot list (Modules tab); run Start Self Test and Module Self Calibration; note the auto-calibration
   setting and the SMU Zero Cancel state (it subtracts stored offset currents, EX p338 (4-44)).
6. GPIB settings on the B1500A (Keysight Connection Expert, GPIB0, Change Properties): GPIB address (factory 17),
   System Controller No, Auto-discover No; a change needs a reboot (PG p23 (1-3) "System Controller"). With a
   USB/GPIB adapter the guide recommends an even address if serial-poll errors appear. On the lab PC note the VISA
   resource string of the instrument and any alias its VISA tool (Keysight Connection Expert or NI MAX) shows.
7. Release the instrument for FLEX control: File > Exit in EasyEXPERT, then leave the Start EasyEXPERT button on
   the screen or minimized to the task bar; its service must keep running for external control (PG p23 (1-3)
   "Start EasyEXPERT"; WG p39 (2-17)).
8. Kit (owner decision): tick the table below for every session, at hand now or named as missing. A missing item
   later: its step runs without that recipe where `steps.yaml` marks the recipe optional, else the human may defer
   the step (L2..L9 only; skill part 3).

| Session | Stages | Kit |
|---|---|---|
| 1 | S0, L0 | the RSUs (step 4); 100 kOhm and 1 MOhm metal-film resistors (1 %) with fresh DMM readings; a known silicon diode with its data sheet; a known-good n-MOSFET with same-day EasyEXPERT exports (Id-Vg, Id-Vd, Ig-Vg) |
| 2 | L1-L3 | 1 Ohm standard with certificate or 4-wire DMM reading; Kelvin probes for SMU3 and the GNDU; a same-day EasyEXPERT I/V export of the diode |
| 3 | L4, L5 | the n-MOSFET's ratings and same-day EasyEXPERT exports of the agent's sweeps; the 100 kOhm standard; the lab's reference transient, if any |
| 4 | L7 | 16445A powered, control cable to the selectors; 1 MOhm resistor with DMM reading; oscilloscope with a 10:1 probe; the lab FeFET; a MOSFET with a body contact |
| 5 | L8 | the RSUs' From SMU cables; the 100 kOhm standard; the L4 MOSFET; a FeCap with known area and thickness; the lab's waveform files in `work\waveforms\`; an oscilloscope if available |
| 6 | L6 | a 100 pF reference with certificate; a MOS capacitor with known area and its EasyEXPERT C-V; the L4 MOSFET; a load standard (optional); a FeCap |
| 7 | L9 part 1 | sacrificial MOSFETs of the L4 type; an IGZO TFT (optional); a capacitor and a diode, each with a DUT profile the owner signed |
| 8 | L9 part 2 | spare FeFETs and FeCaps; a sister MOSFET for the RSUs; the 100 kOhm standard; the L6 reference capacitor |

## 3. Agent steps

1. `uv run b1500 bringup status`: confirm that S0 is next; read this file.
2. Send the human the block of section 2 and stop the turn; one block per message.
3. When the human reports results, compare them with section 4. Ask again for anything missing; never fill in a
   value they did not give.
4. Run nothing against the instrument here (`uv run b1500 doctor` checks only the PC and may be repeated).
5. On hardware, when every item is confirmed: `uv run b1500 bringup record S0 --operator NAME` drafts the
   checklist record (`--note "TEXT"` carries the values the human reported); tell the human to review it.
6. Then move on to L0 (`stages/l0-probe-config.md`) only after the human's own "go on".

## 4. Expected values

| check | expected | tolerance | source |
|---|---|---|---|
| `interlock_test` | Interlock Open/Close and High Voltage LED tests pass | pass/fail | EasyEXPERT |
| `interlock_state` | open (outputs limited to 42 V) | recorded | owner decision |
| `self_test` | mainframe and every module pass | pass/fail | EasyEXPERT |
| `self_cal` | completed without error | pass/fail | EasyEXPERT |
| `module_list` | slot, model per slot (lab, `UNT? 0` in `lwp/matlab_B1500/B1500_Config.mat`: SPGU 1, WGFMU 2, HRSMU 3-4, MPSMU 5-6, MFCMU 7; slots 8-10 not recorded) | recorded | Modules tab |
| `firmware` | firmware revision (the lab's: A.06.02, `*IDN?` in the `lwp/matlab_B1500/IdVg_test_*.csv` headers) | recorded | Main Frame tab |
| `line_frequency` | 50 Hz or 60 Hz | recorded | Main Frame tab |
| `cables` | triax per SMU, GNDU on 16493L, Guard free; RSU201/RSU202 on the WGFMU, outputs open | pass/fail | station |
| `selector_io` | 16440A count, 16445A powered and cabled or not, other digital I/O devices | recorded | rear panel |
| `gpib_settings` | address (17), System Controller No, Auto-discover No; the lab PC's resource string and alias recorded | pass/fail | Connection Expert |
| `flex_released` | EasyEXPERT exited, Start EasyEXPERT button shown or minimized | pass/fail | B1500A screen |
| `dut_set` | the kit table ticked per session; missing items named | recorded | owner |

- FLEX control after EasyEXPERT: the guide's "Before Starting" steps above; at L0 the FlexGUI window opens
  on the first GPIB command (PG p24 (1-4) "FlexGUI"). Fallback: follow the current guide's steps and record them.
- TODO(verify)[S0.P4, S0.P5, S0.P6, S0.P8]: the selectors and digital I/O as found; the EasyEXPERT records and
  reference exports of this stage are the golden data the later stages compare with; the lab PC's resource string
  and alias of `gpib_settings` (L0 physical step 1 compares them with `visa.resource`).

## 5. Abort criteria

- The interlock or High Voltage LED test fails; a self-test or self-calibration error; a Guard conductor touches
  anything; a damaged or unknown cable; a module the human did not expect; EasyEXPERT cannot be exited.
- On any of them: stop, report which item failed, and wait for the human. Nothing was switched on, so no
  `safe_shutdown` is needed in this stage; never continue to L0.

## 6. Record

- Hardware: one stage record (`uv run b1500 bringup record S0 --operator NAME`) in `work/bringup/records/`; the
  human fills `observed` and `passed` of each item from their own observations while reviewing it, then moves it
  to `validation/hw/stage-s0.yaml`.
- Simulator rehearsal: no record; say that on hardware this stage drafts `stage-s0`.
