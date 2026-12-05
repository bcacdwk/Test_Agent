# Design: milestones, decisions and ids

Why the code is the way it is: the milestones it was built in, the plan ids that code, tests, skills and docs still
cite, and how to resolve the provenance tags older comments carry. What exists today is in
[../architecture.md](../architecture.md) and [../safety-model.md](../safety-model.md), how to work on it in
[../maintainer.md](../maintainer.md), status and what comes next in [../roadmap.md](../roadmap.md).

The plans themselves are frozen rationale, kept in git rather than in the working tree:

| History | Where |
|---|---|
| v2 and v3 plans, the v3 review triage, the work-package logs, the milestone result tables, the full id register | tag `archive/v3.1-history`, e.g. `git show archive/v3.1-history:docs/design/plan-v3.md` (also `blueprint.md` = v2, `plan-v2.1.md`, `review-v3.md`, `progress.md`, `progress-v3.md`, `history.md`, `register.md`) |
| v1 plan (M0–M4) | tag `plan-v1`: `git show plan-v1:docs/design/blueprint.md` |
| v0.2 design, the retired 379-tool fake MCP | tag `archive/v0.2-fake-mcp` |
| Why one work package did what it did | its own commit; the subject starts with the work-package id (`WP30.14`) |

Paths under `tmp/` that the plans and logs name were maintainer scratch: gitignored, never in the repository. What
they settled is in the plans, the logs and the commits; no tracked file outside this folder points into them
(`tests/adapters/test_design_register.py`).

## Milestones

| Milestone | Goal | Result |
|---|---|---|
| M0 Re-baseline | Plan promoted, legacy archived and pruned, tooling, docs | done (2026-11-17) |
| M1 Runnable skeleton | One vertical path on the simulator: status → validate → staircase Id-Vg → archive → Vth | done (2026-11-18) |
| M2 Skill system | Six SMU test cards with recipes that run on the simulator; knowledge files; debug skill | done (2026-11-18) |
| M3 Harness acceptance | Ten scenarios on Codex and Claude Code against the simulator | done (2026-11-18) |
| M4 Hardware bring-up | Checklists for the Windows lab PC and staged hardware validation | done as documents (2026-11-18); v2 turned them into the bring-up stage files, executed in M12 |
| M5 Foundations | v2 plan, package split, models and config v2, guard and rules v2, per-transaction VISA plus visa-loop, async runs, archive v2, manual corpus, device models v2, skills v2 | done (2026-11-18) |
| M6 Lab-ready core | Read-only probe, station proposal and config adoption, visa completeness, bring-up skill, hardware suite, Windows readiness, acceptance v2 | done (2026-11-19) |
| M7 SMU complete | Spot, Kelvin and ASU, sweeps v2, pulsed, sampling and TDDB, search and BDV, stress-measure, compact models | done (2026-11-24) |
| M8 MFCMU, SCUU, GNDU | CMU driver and simulator, corrections, C-V core and variants, QSCV, Dit, GNDU budget | done (2026-11-25) |
| M9 HV-SPGU and 16440A | SPGU driver and simulator, selector routes, pulse kind, program/read, kinetics, endurance, retention | done (2026-11-25) |
| M10 WGFMU | Library protocol and simulator, DLL binding, driver and phase, waveform kind, noise, FeCap PUND, fast BTI | done (2026-11-26) |
| M11 Integration and closure | Async and debug completeness, coverage ledger closure, full safety and visa-loop, docs, final acceptance S1–S18 | done (2026-11-26; S1–S18 PASS on both harnesses, [reports](../acceptance/)); tag `v2` |
| v2.1 Update, debug cases, step-by-step bring-up | Operator `update` and maintainer `qualify`, infra stop, debug cases with simulator reproductions, the bring-up step sequence and ledger, knowledge provenance, RSU input limit | done (2026-11-27; Codex 6/6, Claude Code 5/6 with S17 an owner-accepted headless limitation); tag `v2.1` |
| v3 Correctness before M12, layout, docs | Fail-closed and lifecycle fixes before the hardware session, a package layout that tells the truth, one gate command, docs by audience | done (2026-12-03; version 3.0.0; Claude Code 7/7, Codex 8/8, [reports](../acceptance/)); tag `v3` |
| 3.0.1 Both approval modes | A fully open or a partially open harness both work, neither is a `Not ready`, a FAIL or a launch error (OD30-10) | done (2026-12-03) |
| 3.1.0 Test tiers | A core tier on every push and the full suite on a release tag, Windows first (OD30-11) | done (2026-12-03) |
| 3.2.0 Maintainability pass | Unused code, old-format compatibility, duplicated helpers, history and process files removed; comments and docs condensed; behaviour unchanged apart from the agreed removals | done (2026-12-04; from `34b6584`, tag `archive/v3.1-history`, which holds the deleted planning and progress files; about 42,000 lines net removed) |
| M12 Hardware session | Owner at the lab PC: staged bring-up S0–L10, validation records, then per-module developer work packages | open: the owner's session ([../roadmap.md](../roadmap.md)) |

Nothing has run against a real instrument yet; every result above is from the simulator, the visa loop or a fake
ABI. v1 was built on branch `rearch/v1` and v2 on `rearch/v2`, both merged into `main`; v2.1 and v3 ran on `main`.

### v3 phases

| Phase | Work packages | Content |
|---|---|---|
| 1 Correctness and M12 readiness | WP30.1–30.10 | plans and ids in the repository; atomic file writes; fail-closed transaction exit and fault latch; one in-flight marker per resource; runs under interrupts; shutdown paths; consent-summary flags and the guard's code ceiling; recipe, ledger and evidence digests independent of the schema; promotion-ready status |
| 1b Review fixes before M12 | WP30.21–30.32 | emergency stop without a valid configuration; the DUT envelope over every bound terminal; mainframe state between runs; consent summary and run admission; human-only commands, recipe status and hook integrity in the core; unfinalized runs; archive files and readers; WGFMU status and fallbacks; SMU readback on hardware; configuration robustness; analysis gates; bring-up ledger and evidence. Its end is the minimum code for M12 |
| 2 Maintainability | WP30.11–30.17 | acceptance selection; plan-closure machinery retired; invariants instead of inventory pins; packages `bringup/` and `deploy/`; code hygiene; one gate and one regeneration; shared test support |
| 3 Docs | WP30.18–30.19c | the roadmap with the history moved out, the README by audience; the architecture as built, maintainer and operator guides; acceptance evidence attributed by provenance, not by the clock |
| 4 Closure | WP30.20a, WP30.20b | one batched edit of the agent-read text, version 3.0.0; then the final acceptance on both harnesses and the tags `v2`, `v2.1`, `v3` |

## Ids the repository still cites

Namespaces: owner decisions `D1`–`D3` (v1, 2026-11-17), `OD-n` (v2, 2026-11-18), `OD21-n` (v2.1, 2026-11-26) and
`OD30-n` (v3, 2026-11-27); plan decisions `D-n` (v2.1) and `D30-n` (v3); knowledge decisions `KD-n` (v2.1);
assumptions to verify on the instrument `ATV-n` (1–12 from v1, 13–32 from v2, 33–40 from v2.1). Only the ids still
cited outside this folder have a row; the complete register is in `archive/v3.1-history`. The v3.3 commit
subjects (2026-12-05) name that round's working decisions `D-1`–`D-13` and its items `P-n`: maintainer scratch, not
the v2.1 `D-n` (their `D-7` is not the row below), with no rows; each commit message says what it settled, and no
current file cites them.

Same-looking ids that are not plan ids: the deployment steps `D1`–`D12` and the bring-up steps (`S0.P7`, `L6.A2`)
of `steps.yaml` — in v1-era text "owner decision D1–D3" means the v1 decisions, everywhere else `D<n>` is a
deployment step; rule ids (`R-IL-01`); acceptance scenarios `S1`–`S18`; qualify tiers `T0`–`T3`; milestones
`M0`–`M12`; the review triage's items `T01`–`T105` and its hardware checks `H1`–`H17`.

### Decisions

| Id | Decision | Outcome |
|---|---|---|
| D3 | Harness tool confirmation only (`run_confirmed_plan`); bypass-mode self-approval, own-code paths and config edits are accepted residual risks | owner, 2026-11-17 |
| OD-1 | Commit the manual page text to the repository, the PDFs never | yes (owner, 2026-11-18); corpus under `references/manuals/corpus/` |
| OD-2 | Lab facts are not blockers: 16440A wiring, SCUU/ASU presence, slots 8–10, B1511A or B, WGFMU library version, the bring-up DUT set | owner, 2026-11-18; the example station holds the lab-code evidence as `certainty: unverified` until `bringup propose-station` and the human's adoption |
| OD-3 | Limits sign-off: pulse and CMU soft limits, correction age, async confirm and block thresholds, destructive recipes on visa with `destructive` confirmation | accepted as listed (owner, 2026-11-18) |
| OD-4 | The executor may push the work branch (never `main`, never tags) for Windows CI evidence | yes (owner, 2026-11-18) |
| OD-5 | Harness permission change set: deny `config init` and `config adopt`; allow the read-only `manual` and the `bringup status`, `propose-station`, `capture`, `record` commands | yes (owner, 2026-11-18); applied once by the orchestrator |
| OD-6 | Running an external SPICE simulator (HSPICE licence or ngspice install) | not in v2 (owner, 2026-11-18): `export_spice_netlist` writes the files, `model_compare` evaluates in Python |
| OD-7 | Transfer of validation records and fixtures from the lab PC | branch `lab/bringup-<date>` pushed, else a OneDrive copy ([../deployment-windows.md](../deployment-windows.md), step "Transfer") |
| OD21-3 | On the lab PC only `dev harness qualify --windows` (T0, T1 and S16), at deployment and once per bump | yes (owner, 2026-11-26) |
| OD21-4 | Strict stop at the first login, API or network event, reconnect notices included | yes (owner, 2026-11-26); the Codex model-refresh notice is a note |
| OD21-5 | No `.claude/settings.json` change for built-in tools; `Monitor` and the other unguarded built-ins are an owner-accepted residual | owner, 2026-11-26 |
| OD21-6 | Verbs `bringup next`, `done` and `check` plus three Claude Code allow lines, applied once by the orchestrator | yes (owner, 2026-11-26) |
| OD21-10 | Not blocking: the debug cases' owner questions, the B1530A Fast-IV short-circuit current, the MFCMU DC current limit | open — the case questions are in [../open-questions.md](../open-questions.md); stage L6 cites the MFCMU limit |
| OD21-11 | When to push `main`, since every push is a release (`update` pulls `origin/main`) | owner, 2026-11-26; v3 kept it: after every work package while no lab clone exists, then at phase ends |
| D-7 | The guard hook blocks agent writes that set `status: reviewed` in a debug case: a tightening, no settings change | plan, 2026-11-26 |
| KD-1 | Blank markers `TODO(owner)`, `TODO(verify)[<step ids>]` and `TODO(cite)` | done; their grammar is [../maintainer.md](../maintainer.md) §"Provenance" |
| KD-2 | One owner question list, [../open-questions.md](../open-questions.md), generated from every `TODO(owner)` marker | done; written by `uv run b1500 dev gen-index` |
| OD30-7 | Harness permission-file tightenings: the hook runs isolated, edits of the hooks, of `validation/hw/` and of the hardware fixtures are denied, a narrower `manual` rule, the Codex spellings, the PowerShell mirror | yes (owner, 2026-12-02); applied by the orchestrator |
| OD30-9 | The record transfer of OD-7 as a round trip: the lab copies the records, the maintainer commits them, `update` names identical copies (dropped in v3.2) | owner, 2026-12-02 |
| OD30-10 | Both approval modes are supported: the tooling works whether the human runs a harness fully open (no approvals) or partially open, and neither may be a `Not ready`, a FAIL or a launch error | owner, 2026-12-03; released as 3.0.1. The committed project files stay partially open; the residual stays accepted under D3 |
| OD30-11 | Test tiers: every push and pull request runs a core tier of about 100 s or less per OS job; the full suite (under an hour per OS job) runs on a release tag or a manual run; core = the most revealing tests that fit the budget, nothing in it because it must be | owner, 2026-12-03; released as 3.1.0 (`tests/core.txt`, `uv run b1500 dev gate --tier core` or `--tier full`). Windows, the lab OS, runs first and runs what only it can show |
| D30-26 | `safe_shutdown` and the recovery run from a fresh process on the settings alone; one invalid pin map or DUT profile disables only that name | triage, 2026-12-02 |
| D30-32 | `analyze_run` refuses a table shorter than its manifest's `table_rows`; no run-repair command; simulator and hardware share `data/` with `backend` in `list_runs` | triage, 2026-12-02 |

### Assumptions to verify on the instrument

Each `ATV-n` is an assumption the simulator, the visa loop or a fake cannot settle. The code holds the fallback
already; the bring-up stage or deployment step named in the outcome records the real answer (its stage file carries
the `TODO(verify)[<step ids>]` marker).

| Id | Assumption | Outcome so far |
|---|---|---|
| ATV-1 | `LOP?` reports the per-channel output state, usable for cleanup verification | per the manual, simulated and spy-tested; positive control built; L1 |
| ATV-2 | GPIB address 17; write `\n`, read `\n` or EOI | settings fields; the lab's own code uses address 17; L0 |
| ATV-3 | EasyEXPERT must be stopped or released for external FLEX control | confirmed by the manuals; S0, L3, L4 |
| ATV-4 | Codex MCP servers run outside the Windows sandbox and can open VISA | L0, L1, L10 |
| ATV-5 | Claude `-p` treats `ask`-rule tools as denied unless allowed; stream-json schema for MCP; `codex exec` loads the trusted project's `.codex/` layers | fallback: the runner answers the prompt; held on codex-cli 0.170.0 and Claude Code 2.1.328 |
| ATV-6 | Codex per-tool approval mode `prompt` asks for `run_confirmed_plan`, the `approve` tools do not | the exec part holds; the interactive prompt is not checkable headless, so the fallback is in force (S4 is graded from the call arguments) |
| ATV-7 | Claude `ask` on `run_confirmed_plan` prompts in the default, `acceptEdits` and `auto` modes; `allow` on the other nine tools does not | headless evidence passes; D11, L4, L10 |
| ATV-8 | Claude `PreToolUse` hooks also run in `bypassPermissions` mode | one data point (Claude Code 2.1.333, macOS); accepted residual under D3, the deny rules hold; D11, L10 |
| ATV-10 | STB bit 3 tracks the interlock state continuously | the manual describes a latched event; fallback applied: R-IL-01 = STB bit 3 plus `ERRX?` 202 and 203; L0 |
| ATV-11 | Both harnesses' confirmation prompts show the MCP tool arguments to the human | fallback in force: the agent prints the summary verbatim and stops (S4); D11, L4, L10 |
| ATV-13 | Per-transaction VISA open and close over GPIB is fast (under 100 ms) and stable | visa loop: median 0.93 ms per transaction; L0, L1, L8 |
| ATV-14 | Releasing the pyvisa exclusive lock lets the WGFMU library's own session work, and the relock is clean | visa-loop pass; L8 |
| ATV-15 | The lab PC has WGFMU library A.03.00 or later whose x64 DLL loads via `ctypes.WinDLL`, with the signatures of the API extract | fake ABI passes; D3, D12, L0 |
| ATV-16 | Opening a WGFMU session, reading the channel ids and closing it change no output (probe-safe) | simulator and visa loop pass; L0, L8 |
| ATV-17 | The library's initialize resets the WGFMU only, so an SMU bias survives it; the kinds set a bias after the phase's initialize (WG Ex. 10), so it bears only on the phase exit (a bias on until the cleanup's DZ/CL) | simulator pass; L8 (`smu_bias_held`: the bias held through the executions) |
| ATV-18 | `*RST` and power-on leave ERSSP all open and need `ERMOD 1` before `ERSSP` | designed around: `ERMOD 1` before every route and an `ERSSP?` verify; L7 |
| ATV-19 | `SPST?` reads 1 while running and 0 after the count or duration | simulated per the manual; fallback built (`SPP`, cleanup verify); L7 |
| ATV-20 | SER auto-levelling delivers the set voltage into the declared load (about twice that into an open load at 50 Ω) | R-SPGU-01 and the guard keep the worst case; L7 |
| ATV-21 | CMU corrections persist until `*RST` or power-off, and `CORRST?` reflects them | manual semantics simulated; a live check before every capacitance run; L6, L9 |
| ATV-22 | CMU `FMT 1` blocks and `TSC` timestamps parse with the v2 parser (the lab used FMT 21) | parser and simulator cross-checked; flagged `time_source` fallback; L5, L6, L9 |
| ATV-23 | Idle WGFMU, SPGU and CMU slots read `00` in `LOP?` | positive control visa-loop tested; L1 |
| ATV-25 | Codex `workspace-write` runs the `manual` and `bringup` commands without prompts, Claude Code with the OD-5 allow rules | passed on the Mac; the lab PC's sandbox at L10 |
| ATV-27 | An SCUU `SSP` to the CMU resets the SMU | confirmed by the manual text and simulated; checked on hardware only if an SCUU is present; L6 |
| ATV-28 | The human can record the 16440A input and output wiring at L7 | fallback built: null selector inputs stay blocked on visa (R-PIN-01); L0, L4, L6, L7 |
| ATV-30 | MM 10 data can be read in blocks while the instrument samples | fallback by design: progress per MM 10 block; L5 |
| ATV-31 | Line frequency 50 Hz | policy `line_hz`; stage L0 compares it with the S0 reading |
| ATV-32 | The RSU SMU mode passes the SMU path, for combined SMU and WGFMU recipes | simulator pass; fallback: separate SMU wiring; L8, L9 |
| ATV-33 | The runner launches `claude.exe` and the npm `codex.cmd` shim from Python on native Windows, prompts on stdin, and `taskkill /T` ends the tree | injection tests pass; D10 |
| ATV-36 | Infra-error shapes can be pinned without spending (logged-out runs, retry and rate-limit shapes) | holds; pinned in `tests/fixtures/transcripts/infra/` |
| ATV-37 | The `igzo_transient` scenario drifts across back-to-back `mosfet.idvg` runs | failed; fallback scenario `igzo_drift_repeat` applied |
| ATV-38 | Codex passes the harness process environment to its shell commands on Windows as on macOS | the qualify T1 smoke probe's shell step checks it; D10 |
| ATV-39 | `claude install <version>` and the npm install of a pinned Codex install exactly that version, a lower one included | fakes pass; D4, D10 |
| ATV-40 | Codex sets a recognisable variable in its shells on Windows, as `CODEX_SANDBOX` does on macOS | the interactive-terminal requirement is the independent second condition; D10 |

## Provenance tags in older comments

Comments, docstrings and older documents carry tags from the plans; they were never swept. New code and current
docs carry none ([../maintainer.md](../maintainer.md) §"Conventions").

| Tag | Where it points |
|---|---|
| `WPn.m` (`WP7.3`, `WP30.14`) | that work package's own commit, whose subject starts with the tag, and its row in the logs of `archive/v3.1-history` (`progress.md` for v1 to v2.1, `progress-v3.md` for v3) |
| `blueprint v2 §x` | the v2 plan: `git show archive/v3.1-history:docs/design/blueprint.md` |
| `blueprint §x` without a version | the v1 plan (`git show plan-v1:docs/design/blueprint.md`) in v1-era files; in v2-era files it is ambiguous, so check both |
| `v2.1 plan §x`, `plan-v3 §x` | `git show archive/v3.1-history:docs/design/plan-v2.1.md` or `plan-v3.md` |
| `review-v3 T<n>` | the v3 review triage: `git show archive/v3.1-history:docs/design/review-v3.md` |
| an id of the tables above | its row here |
