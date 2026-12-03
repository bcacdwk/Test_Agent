# Roadmap

Where the project stands and what comes next; updated at milestone boundaries. The result tables of the finished
milestones (M0–M11, v2.1) are in [design/history.md](design/history.md); the work-package logs are
[design/progress-v3.md](design/progress-v3.md) (v3) and [design/progress.md](design/progress.md) (v1–v2.1, frozen);
the plans and every plan id: [design/README.md](design/README.md).

| Milestone | Goal | Status |
|---|---|---|
| M0 Re-baseline | Plan promoted, legacy archived and pruned, tooling, docs | **done** (2026-11-17) |
| M1 Runnable skeleton | One vertical path on the simulator: status → validate → staircase Id-Vg → archive → Vth | **done** (2026-11-18) |
| M2 Skill system | Six SMU test cards with recipes that run on the simulator; knowledge files; debug skill | **done** (2026-11-18) |
| M3 Harness acceptance | Ten scenarios on Codex and Claude Code against the simulator | **done** (2026-11-18; [reports](acceptance/)) |
| M4 Hardware bring-up | Checklists for the Windows lab PC and staged hardware validation | **done as documents** (2026-11-18); v2 turned them into the bring-up stage files, executed in M12 |
| M5 Foundations | v2 plan, package split, models/config v2, guard + rules v2, per-transaction VISA + visa-loop, async runs, archive v2, manual corpus, device models v2, skills v2 structure | **done** (2026-11-18) |
| M6 Lab-ready core | Read-only probe, station proposal and config adoption, visa completeness, bring-up skill, hardware suite, Windows readiness, acceptance v2 | **done** (2026-11-19) |
| M7 SMU complete | Spot/Kelvin/ASU, sweeps v2, pulsed, sampling + TDDB, search + BDV, stress-measure, compact models | **done** (2026-11-24) |
| M8 MFCMU, SCUU, GNDU | CMU driver + simulator, corrections, C-V core and variants, QSCV, Dit, GNDU budget | **done** (2026-11-25) |
| M9 HV-SPGU + 16440A | SPGU driver + simulator, selector routes, pulse kind, program/read, kinetics, endurance, retention | **done** (2026-11-25) |
| M10 WGFMU | Library protocol + simulator, DLL binding, driver + phase, waveform kind, noise, FeCap PUND, fast BTI | **done** (2026-11-26) |
| M11 Integration and closure | Async/debug completeness, coverage ledger closure, full safety + visa-loop, docs and plug-in-and-go closure, final acceptance S1–S18 | **done** (2026-11-26; S1–S18 PASS on both harnesses, [reports](acceptance/)) |
| M12 Hardware session | Owner at the lab PC: staged bring-up S0–L10, validation records, then per-module developer WPs | owner (outside the v2 goal; section M12 below) |
| v2.1 Update, debug cases, step-by-step bring-up | Operator `update` and maintainer `qualify`, infra stop, debug cases with simulator reproductions, the bring-up step sequence and ledger, knowledge provenance, RSU input limit | **done** (2026-11-27; acceptance: Codex 6/6, Claude Code 5/6 with S17 an owner-accepted headless limitation; results in [design/history.md](design/history.md)) |
| v3 Correctness before M12, layout, docs | Fail-closed and lifecycle fixes before the hardware session, a package layout that tells the truth, one gate command, docs by audience | **done** (2026-12-03; version 3.0.0; final acceptance PASS on both harnesses: Claude Code 7/7, Codex 8/8, [reports](acceptance/); section v3 below) |

## v3 — Correctness before M12, a truthful layout, docs by audience (done)

Plan: [design/plan-v3.md](design/plan-v3.md); log: [design/progress-v3.md](design/progress-v3.md). On `main`, one
commit per work package; nothing in it needs the instrument. The safety rules, limits and tiers, the ten MCP tools
and the human-only commands keep their meaning; each fixed bug has a regression test.

| Phase | Work packages | Content | Status |
|---|---|---|---|
| 1 Correctness and M12 readiness | WP30.1–30.10 | plans and ids in the repository; atomic file writes; fail-closed transaction exit and fault latch; one in-flight marker per resource; runs under interrupts; shutdown paths; consent-summary flags and the guard's code ceiling; recipe, ledger and evidence digests independent of the schema; promotion-ready status and tests | done (2026-12-01) |
| 1b Review fixes before M12 | WP30.21–30.32 | emergency stop without a valid configuration; the DUT envelope over every bound terminal; mainframe state between runs; consent summary and run admission; human-only commands, recipe status and hook integrity in the core; unfinalized runs; archive files and readers; WGFMU status and fallbacks; SMU readback on hardware; configuration robustness; analysis gates; bring-up ledger and evidence | done (2026-12-03); its end is the minimum code for M12 (D30-23) |
| 2 Maintainability | WP30.11–30.17 | acceptance selection; plan-closure machinery retired; invariants instead of inventory pins; packages `bringup/` and `deploy/`; code hygiene; one gate (`uv run b1500 dev gate`) and one regeneration (`uv run b1500 dev regen`); shared test support | done (2026-12-03) |
| 3 Docs | WP30.18–30.19c | this page with the history moved out, the README by audience; the architecture as built, maintainer and operator guides; acceptance evidence and turns attributed by provenance, not by the clock | done (2026-12-03) |
| 4 Closure | WP30.20a, WP30.20b | one batched edit of the agent-read text (AGENTS.md, CLAUDE.md, the three skills, the bring-up order of the landings), version 3.0.0; then the final acceptance on both harnesses (S1, S15 ★ and the scenarios whose text or flow changed) and the tags `v2`, `v2.1`, `v3` | done (2026-12-03): Claude Code 2.1.333 qualified ([report](acceptance/2026-12-03-claude-2.1.333-qualify.md)); S1, S4, S7, S11 ★, S12 ★, S13, S15 ★ PASS on Claude Code 2.1.333 ([report](acceptance/2026-12-03-claude-2.1.333-v3.md)), the same and S17 ★ on Codex 0.172.0 ([report](acceptance/2026-12-03-codex-0.172.0-v3.md)); tags `v2`, `v2.1`, `v3` at the close |

## M12 — Hardware session (owner)

Outside the v2 `/goal`: the owner at the lab PC with the instrument, then one developer work package per module on
the Mac. Nothing below can be done or faked without the hardware (blueprint v2 §7.6, §10.0 guardrail 6).

1. **First session** = session 0, deployment steps D1–D12 ([deployment-windows.md](deployment-windows.md)
   §"First session"; v2.1 replaces blueprint v2 §7.5's script): install the prerequisites (WGFMU library A.03.00 or
   later, x64), clone, `uv sync --frozen`, the local configuration (`config init --visa`, no instrument contact),
   wire the harness, `uv run b1500 update` until `Ready.`, the interactive checks; recorded in the step ledger.
2. **Bring-up S0–L10** with the coding agent in eight more sessions ("Use skill b1500-bringup and continue the
   hardware bring-up from the current stage."; [hardware-bringup.md](hardware-bringup.md)): every step through
   `uv run b1500 bringup next` and `bringup done` (the ledger), every stage signed off, draft records reviewed into
   `validation/hw/`, fixtures into `tests/fixtures/hw/`, transferred (OD-7).
3. **Developer work packages per module** on the Mac: fixture parser tests, simulator recalibration from the
   measured floors and devices, the ATV outcomes, recipe promotions to `hw_validated` (blueprint v2 §7.2).

What each stage settles (the `TODO(verify) (blueprint v2 7.6 items …)` line of each stage file):

| §7.6 item | Settled at |
|---|---|
| 1 GPIB address, terminations, timeouts, VISA vendor; exclusive lock vs library session (ATV-14); per-call open cost (ATV-13) | L0, L1, L8 |
| 2 real `UNT?` (slots 8–10, B1511A or B), firmware; ERMOD/ERSSP after power-on and device clear (ATV-18; no tool sends `*RST`) | L0, L7 |
| 3 real data blocks of every family as fixtures; the `ERRX?` success text | L0, L1, L2, L3, L5, L6, L7 |
| 4 interlock bit (v1 ATV-10); `LOP?` as the verification (v1 ATV-1, ATV-23) | L0, L1 |
| 5 `wgfmu.dll` install, version, load (ATV-15, ATV-16), error codes, readback timing, RSU switching, bandwidth (ATV-17) | L0, L8 |
| 6 16440A wiring map, SCUU/ASU presence (ATV-28) | L0, L4, L6, L7 |
| 7 MFCMU correction values, phase compensation, drift (ATV-21) | L6, L9 |
| 8 noise floors per module, range and integration; settling; simulator noise calibration | L1, L2, L5, L8, L9 |
| 9 SPGU pulse fidelity into real loads, overshoot, SER (ATV-20); WGFMU fast-IV timing | L7, L8 |
| 10 self-test/calibration durations; auto-calibration over hours | L1, L8, L9 |
| 11 EasyEXPERT golden comparisons; every `hw_validated` promotion | S0, L4, L10 |
| 12 harness facts on the lab PC (v1 ATV-4, ATV-7, ATV-8, ATV-11; ATV-25) | L0, L4, L10 |
| 13 real device physics behind defaults and tolerances (FeFET kinetics, IGZO drift, RTN statistics; left blank in the knowledge files and cards, each blank marked for a bring-up step, an owner question or a citation) | L7, L8, L9 |
| 14 Windows CI (only without the push) | resolved: the CI runs on `windows-latest` since the owner allowed the push (OD-4); no stage |

## Next

1. **M12 at the lab PC** (section M12): the first session, then the bring-up S0–L10 with the agent, each step named by
   `uv run b1500 bringup next` and recorded by `uv run b1500 bringup done`. The lab clone runs at least the code of
   v3 phase 1b's end; `uv run b1500 update` brings it to the current `main`.
2. **After M12, on the Mac:** one developer work package per module from the reviewed records and fixtures (section
   M12, item 3); the result tables of M12 go to [design/history.md](design/history.md) when it closes.
