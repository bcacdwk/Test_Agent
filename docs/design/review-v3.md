> **v3 review triage**, committed by WP30.21 on 2026-12-02 (verbatim but for the inputs line). It triages a
> twelve-reviewer bug hunt of `main` at `6f0c6da` (review reports R1–R12; a finding id `R5-2` is finding 2 of review
> report R5), re-checked at `36d794d`. It defines phase 1b (WP30.21–30.32, §2), the canonical items T01–T105 (§1;
> local to this file), the hardware checks H1–H17 (§4) and the owner questions OD30-5…9 and decisions D30-23…38
> (§6, §7), which [plan-v3.md](plan-v3.md) §8 and §9 carry with the owner's answers of 2026-12-02. The review reports,
> their repro scripts and the briefs were maintainer scratch and are not in the repository; each confirmed repro
> becomes a committed regression test in the work package that fixes it. Ids: [register.md](register.md).

# v3 review triage: 12 reports → verified, deduplicated, planned

Triage agent, 2026-12-02, `main` @ `36d794d` (WP30.10). Inputs: review reports R1…R12 (reviewed at `6f0c6da`), the
review brief, `docs/design/{plan-v3,progress-v3,register}.md`, `docs/safety-model.md`, the executor addendum.
Verification ran in a throw-away clone of the committed HEAD (simulator and visa loop, temp data/config dirs, TMPDIR in
the scratchpad; deleted afterwards); the main checkout's working tree (WP30.11 in progress) was not read for code.
Since `6f0c6da` only `src/b1500_test_agent/devtools/skills/cards.py` changed under `src/` (WP30.10), so no review
finding was fixed by phase 1; several extend phase-1 items (A:R-3, K-8, R-5, S-4, the 30.9b handoff) as noted.

Status legend (column HEAD): **re-run** = the reviewer's repro (or my own script) re-run on HEAD and the defect shown;
**code** = the exact code path read on HEAD; **src=** = low/note item not re-checked, its cited code is unchanged since
`6f0c6da`; **susp.** = suspected, not provable offline; **hw** = settled only on hardware.
Class legend: **A** fix before M12 (new WP) · **A\*** not M12-critical alone, rides in the new WP that rewrites the
same code · **B** fold into an existing WP 30.12–30.20 · **C** bring-up/docs/stage text · **D** needs hardware (§4) ·
**E** later or rejected (§5). Owner questions are **OD30-5…9** (§6), decisions taken here **D30-23…38** (§7), new
work packages **WP30.21…32** (§2); canonical items **T01…T105** (this file only).

## 0. Summary

- **126 findings → 105 canonical items.** Severity: high 6 · medium 38 · low 44 · note 17. Class (primary): A 43 ·
  A\* 40 · B 4 · C 6 · D 4 · E 8; §4 lists 17 hardware checks (the D items and the hardware half of A/C items).
- **HEAD status of the 44 high/medium items:** 20 re-run and confirmed, 17 confirmed by code, 1 by mutation results
  on unchanged code (T44), 6 suspected (T14, T28, T29, T40, T41, T43); 0 fixed by phase 1, 0 not reproduced;
  hardware decides the magnitude in T06, T10, T24, T27.
- **Worst confirmed on HEAD:** a fresh process cannot `safe_shutdown` (outputs stay on) when any config file is
  invalid (T01); a 1 mA return through a 10 µA GNDU terminal, a co-wired pad and an SMU aliased through an RSU input
  all reach the DUT with tier `ok` (T02); `TSC 1` left by a sampling run fails the next staircase **after** the DUT
  was swept — at M12 L5.A3 → L5.A4 (T03); a noise floor reads as breakdown 50/50 and an open device gives an `ok`
  Vth (T04, T05); another plan runs on the same consent text (T07); a status-only recipe edit removes `first_hw_run`
  on visa (T21); a kill in step 6 loses the run for good (T17).
- **New phase 1b (12 WPs, after 30.11, before 30.12; ≈ 15 agent-days: 7 M + 5 L):**
  30.21 emergency stop and state location without a valid config (L) · 30.22 DUT envelope over every terminal (L) ·
  30.23 mainframe state between runs (L) · 30.24 consent summary and run admission (M) · 30.25 human-only commands,
  recipe status, hook integrity in the core (M) · 30.26 unfinalized runs and the run start record (M) · 30.27 archive
  files and readers (M) · 30.28 WGFMU status, events, fallbacks (M) · 30.29 SMU readback on hardware (M) · 30.30
  configuration robustness (M) · 30.31 analysis gates (L) · 30.32 bring-up ledger and evidence (L).
- **Existing WPs absorb** 4 B items (30.13, 30.15, 30.16) and the C texts (30.19 docs, 30.20 agent text; D30-35
  amends D30-18 for `steps.yaml`/stage files). **Owner questions: 5** (consent binding, envelope semantics,
  permission files, M12 timing, OD-7 round trip).

## 1. Canonical items

| Id | Title | Sources | Sev | HEAD | Class | Target |
|---|---|---|---|---|---|---|
| T01 | Fresh process: one invalid config file → `safe_shutdown` no-op, recovery never runs, `station_status` says `inflight_marker: false`; a test pins the refusal | R5-2, R6-1, R11-1a | high | re-run (r3: marker kept, 0 commands) | A | 30.21 |
| T02 | R-DUT-01 misses terminals: GNDU/`cmu_low` never required or checked, two pads on one channel, an SMU bound directly while cabled to an RSU From-SMU input the plan routes through; no terminal oracle | R1-1, R6-2, R3-2, R11-5 | high | re-run (p8/p9/p1b `ok`; shared pin `ok`; alias `DV 4,0,-2` completed) | A | 30.22 |
| T03 | `TSC 1` left by sampling/C-t breaks every later staircase/spot/pulsed/search run after the sweep; sim keeps FLEX setup in process memory, tests use a fresh mainframe | R2-1, R7-2, R11-2 | high | re-run (visa loop and sim: "expected 303 elements … got 505") | A | 30.23 |
| T04 | `time_to_breakdown` calls a noise floor a breakdown (median-of-5 jump test) | R4-1, R11-7 | high | re-run (50/50 floors) | A | 30.31 |
| T05 | Noise gate fails open: σ = 0 → SNR `None` → curve accepted; settling transient passes; open device gives `ok` Vth/gm | R4-2, R11-1b, R11-7 | high | re-run (zero: Vth 0.957 V ok; transient: −0.61 V ok) | A | 30.31 |
| T06 | WGFMU saturation flagged only at exactly full scale; sim clips the average | R3-1 | high | code (1 − 1e−9 ×3 kinds); hw reading unknown | A + D | 30.28, §4 |
| T07 | Consent = echo of a lossy summary: plan B (1001 pts, 30 s hold) runs on plan A's text; replay; text outlives TTL | R5-1, R11-8 | med | re-run (r1b, r11) | A (OD30-5) | 30.24 |
| T08 | Summary hides SMU pulse polarity and other levels (`pulse 0->-0.9 V` for levels −0.9, +0.5) | R1-2, R11-8 | med | re-run | A (OD30-5) | 30.24 |
| T09 | No terminal-to-terminal limit (Vgd 6 V on a 3 V/3 V profile, tier `ok`) | R1-3 | med | re-run (p5) | A or C (OD30-6) | 30.22 / 30.19 |
| T10 | Opposite-polarity compliance is \|Icomp\| + 2.5–12 % of range (EX p354 (4-60)); rules and sim assume \|I\| ≤ \|Icomp\| | R7-1 | med | code + manual; magnitude hw | A (OD30-6) + D | 30.22, §4 |
| T11 | `station_status` `ok` + "list_recipes" with own stale marker and outputs on; R-FAULT-01 block's next step "offer an alternative" | R5-3, R5-7, R11-9 | med | re-run (r3b) + code | A | 30.21 |
| T12 | Wall clock stepped back → every stop request ignored (`requested_at >= since`) | R8-2 | med | re-run (completed 5/5) | A | 30.21 |
| T13 | `B1500_DATA_DIR`/`B1500_HOME` accepted on visa: latch, markers, lock, abort split by data root | R6-3 | med | code (`paths.py:104-121`) | A | 30.21 |
| T14 | Marker/lock keyed by the literal VISA resource string (`GPIB0::17` ≠ `GPIB0::17::INSTR`) | R6-4 | med | susp. (slugs differ by code) | A + D | 30.21, §4 |
| T15 | Persistent SMU settings (SSR, HSS, RM, WAT, PAD, AZ, TM) never normalised or recorded | R2-2 | med | code (no caller of the setters; no `*LRN? 53-57`) | A | 30.23 |
| T16 | Orphan finalize takes consent/tier from the plan file as re-validated now; drops dut_instance, identity, inventory, config files, geometry | R5-4, R12-5 | med | re-run (r6: tier `blocked`, summary ≠ approved) + code | A | 30.26 |
| T17 | Hard kill in step 6 (or failed orphan finalize, missing plan, failed index append) → run unfinalized forever; `get_run` promises a recovery | R8-1, R12-2 | med | re-run (markers [], list_runs 0, progress `running`) | A | 30.26 |
| T18 | Failed table write → truncated `data.csv` hashed; `analyze_run` extracts `ok` from it | R12-1 | med | code (`dataset.py:364-368`, `runs.py:374-387`) | A | 30.27 |
| T19 | One undecodable byte in `index.jsonl` fails every later run and `list_runs` | R12-3 | med | re-run (UnicodeDecodeError) | A | 30.27 |
| T20 | `fault clear`, `config init/adopt` protected only by text matching; no TTY/agent-marker check in the CLI | R9-1 | med | code (`cli/core.py:660`, `cli/config.py:100,114`) | A | 30.25 |
| T21 | Recipe `status:` trusted at run time: edit to `hw_validated` → tier `ok` on visa, no record | R9-2 | med | re-run (visa loop, `run_plan` completed) | A | 30.25 |
| T22 | Guard hook runs without `-I`: a file beside it shadows the stdlib; hook integrity unchecked | R9-3 | med | code (settings args) | A + OD30-7 | 30.25 |
| T23 | Reviewed records/fixtures forgeable: no deny or hook for `validation/hw/**` | R10-7 | med | code (settings, `verify_review`) | A + OD30-7 | 30.25 |
| T24 | WGFMU `DONE` treated as data-ready; read fails on an incomplete count; sim never returns DONE/ABORTED | R3-3, R11-4 | med | code (`driver/wgfmu.py:407,426`) | A + D | 30.28 |
| T25 | `flex_during_phase: close` honoured by the phase only; `read_live`/step 3 always unlock; fallbacks outside the matrices | R3-4, R11-6 | med | code (`wgfmu_phase.py:219,282`) | A | 30.28 |
| T26 | R-WG-02 misses averaging change < 100 ns and overlapping measure events; failure after the waveform ran | R3-5, R11-4 | med | re-run (3051; `internal` 10 vs 20 values) | A | 30.28 |
| T27 | Estimate/read timeout count integration only; slow auto-ranged sweep → `transport_error` after sweeping, no data | R7-3 | med | re-run (timeout 12.6 s, folder audit+manifest) | A + D | 30.29, §4 |
| T28 | MFCMU `LOP?` positive control and `zero_cmu` assume code 40 at 0 V bias | R2-3 | med | susp.; hw | A (zero always) + D | 30.29, §4 |
| T29 | Post-abort source element status letter undocumented; decoder hard-fails; 1.99999e101 stored | R2-4 | med | susp.; hw | A + D | 30.29, §4 |
| T30 | Two-run C-V methods mix backends/devices; SIMULATED flag lost | R4-4 | med | re-run (visa + sim ref → `ok`, area from ref) | A | 30.31 |
| T31 | SS default (min of 5-point windows) biased low; sub-thermionic SS reported `ok` | R4-3, R11-7 | med | re-run (33/40 < 59.5 mV/dec) | A | 30.31 |
| T32 | `quality_report` calls every compliance-aborted run untrusted; classifiers accept it | R4-6 | med | re-run (short: untrusted vs `resistance` ok) | A | 30.31 |
| T33 | Linear-extrapolation Vth of stress reads: dead end for `reliability.hci` (option loop) | R4-5 | med | re-run | A\* | 30.31 |
| T34 | OD-7 record transfer breaks the next session (branch: reverify gaps; copy: `pull` aborts on identical untracked files) | R10-1 | med | code (`update.py:276`) | A + C (OD30-9) | 30.32, 30.19 |
| T35 | L0.A2 records FAIL on the first real probe when the instrument differs from the copied example | R10-2 | med | code (`verify_probe`; A2 before A4/P2) | A | 30.32 |
| T36 | `steps.yaml` order contradicts landings (L2 100 kΩ run, L4 bulk move, L7 gate move) | R10-3 | med | code (`steps.yaml:126-129,160-161,203-206`) | C | 30.20 (D30-35) |
| T37 | Run steps bind recipe id + outcome only: one run passes L1.A4/A5/A6; drills pass without a drill | R10-4 | med | code | A + C | 30.32, 30.20 |
| T38 | A 12 h break silently skips E1–E5 | R10-5 | med | code (`bringup_ledger.py:276-288`) | A | 30.32 |
| T39 | E4 backup omits the ledger and `work\bringup\`; `done` ignores stages signed by records | R10-6 | med | code + E4 text | A + C | 30.32, 30.19 |
| T40 | Windows: harness session end = hard kill; docs promise SIGTERM cancel | R8-3 | med | susp.; hw (L10) | C + D | 30.19, 30.20, §4 |
| T41 | Lab PC sleep/hibernate/Update restart during long runs not covered | R8-4 | med | susp. | C + B + D | 30.19, 30.16, §4 |
| T42 | EasyEXPERT cannot hold the lab PC's VISA lock: `busy` diagnosis texts send the human after the wrong cause | R7-5 | med | code texts vs PG p23, EX p417 | C (+ code texts) + D | 30.21, 30.19, 30.20 |
| T43 | PowerShell tool outside every `Bash(...)` rule on Windows | R9-4 | med | susp.; hw (L10) | D + OD30-7 | §4 |
| T44 | Admission checks untested (latch re-check under the lock T3, backend E6, TTL E5); R-IL-01 run start; defence branches | R11-3, R11-12, R11-10 | med | mutants at `6f0c6da`; src and those tests unchanged | A\* | 30.21, 30.24, 30.22 |
| T45 | `label` unchecked: U+2028 hides the run from `list_runs`/`latest()`; newline/bidi spoofing | R12-4, R9-9 | low | re-run (list_runs 0; label verbatim) | A\* | 30.27 |
| T46 | One unreadable run file fails the whole `get_run`; only manifest/progress atomic | R12-6 | low | src= | A\* | 30.27 |
| T47 | Ioff floor test over 9 points: 29/200 noise floors `exact`; settling transient taken as Ioff | R4-7 | low | re-run | A\* | 30.31 |
| T48 | `resistance` with < 7 points cannot see an open probe, blames the wiring | R4-8 | low | re-run | A\* | 30.31 |
| T49 | MFCMU envelope \|V\| = DC only; \|DC\| + √2·Vac compared with nothing | R1-4 | low | re-run (p2) | A\* | 30.22 |
| T50 | R-DUT-01 applies the DC limit to pulse peaks (pulse envelope never widens; fails closed) | R1-5 | low | re-run (p6) | E | 30.19 doc |
| T51 | Envelope excess: DC/pulse confirm, SPGU/AC block | R1-6 | low | src= | E | 30.19 doc |
| T52 | Correction age measured from `plan.created_at` (effective 8 + 24 h) | R1-8, R5-8 | low | code | A\* | 30.24 |
| T53 | Kelvin check covers the 16440A only; RSU From SMU is Force-only (WG p20 (1-8)) | R1-9 | low | src= | A\* | 30.22 |
| T54 | R-ASU-01 accepts pulse-only ranges; port match without `norm_channel` | R1-10 | low | src= | A\* | 30.22 |
| T55 | `AB` on a pending `XE` leaves partial data; cleanup attempt 1 misparses | R2-5 | low | susp. | A\* + D | 30.23 |
| T56 | `WT` not grid-checked; PTDCV automatic period not shown | R2-7 | low | src= | E | — |
| T57 | SMU plans on an RSU landing never read/settle the RSU | R3-6 | low | susp. | E | — |
| T58 | `table` builder: non-zero first level hot-connects through the RSU relay | R3-7 | low | src= | A\* | 30.28 |
| T59 | `wgfmu_waveform` switches its SMU bias before `initialize` (extends ATV-17) | R3-8 | low | src= | A\* | 30.28 |
| T60 | Station accepts impossible inventories: duplicate RSU, one SMU on several RSU inputs, channel 302 on a one-slot module, two-slot modules | R3-9, R6-9, R7-6 | low | src= (reviewer scripts) | A\* | 30.30 |
| T61 | YAML 1.1 quirks: `010` → 8, `1:30` → 90, `yes` → 1.0 (a zero-padded channel lands elsewhere) | R6-6 | low | src= | A | 30.30 |
| T62 | `config adopt` writes first, checks after | R6-8 | low | code | A\* | 30.30 |
| T63 | No plausibility bounds on DUT envelopes and policy bands | R6-5 | low | src= | A\* | 30.30 |
| T64 | `.yml`/`.YAML`/stray config files silently ignored | R6-7 | low | src= | A\* | 30.30 |
| T65 | `config.py` and sim state write `<name>.tmp-<pid>` without `fsio` (extends A:R-5) | R6-11 | low | src= | A\* | 30.30 |
| T66 | A YAML syntax error is reported as "Not valid UTF-8 YAML" | R5-11 | low | src= | A\* | 30.30 |
| T67 | `safe_shutdown({})` fails at the MCP schema (no envelope, no audit) | R5-6, R11-9 | low | re-run | A\* | 30.21 |
| T68 | `safe_shutdown` calls a run that ended on its own "cancelled" | R8-8 | low | code (`shutdown.py:144`) | A\* | 30.21 |
| T69 | `list_runs(status=…)` accepts any string | R5-10 | low | src= | A\* | 30.27 |
| T70 | Response budget: 4 recipes' `list_recipes(recipe_id)` > 2,000 tokens; `validate_plan` never trimmed | R5-5 | low | re-run (2,399/2,190/2,164/2,060; 3,548) | B | 30.13 |
| T71 | Sampling < 2 ms forces a fixed compliance range + HS ADC; summary and sim silent | R7-4 | low | src= | A\* | 30.29 |
| T72 | Two-slot SMUs: `LOP?` status in the higher slot | R7-6 | low | src=; hw (slots 8–10) | D | §4 |
| T73 | Correction store written outside the instrument lock | R8-5 | low | re-run (`[False]`) | A\* | 30.26 |
| T74 | Sampling host-time fallback offsets from the wall clock | R8-6 | low | src= | A\* | 30.29 |
| T75 | Daily audit file appended by several processes without a lock | R8-7 | low | susp. (Windows) | A\* | 30.27 |
| T76 | CLI sync run on the main thread: Ctrl-C not delivered during a blocking read | R8-9 | low | susp. | E | — |
| T77 | `b1500 update` has no instrument-idle guard | R9-7, R8-11 | low | code | A | 30.25 |
| T78 | `manual build` under the `manual *` allow rule; `status` ignores per-doc source sha | R9-5 | low | code | A\* + OD30-7 | 30.25 |
| T79 | Probe evidence not tied to its origin; actor `human` from absent env markers | R9-6 | low | code | A | 30.32 |
| T80 | Codex may rewrite `.codex/config.toml` approval mode | R9-8 | low | susp. | D | §4 |
| T81 | Reconfirm steps advisory: later steps recorded with a reconfirm pending | R10-8 | low | code (`order_problem`) | A | 30.32 |
| T82 | `bringup record` compares recipe file bytes, not the definition digest (extends C:V3) | R10-9 | low | code (`bringup.py:818`) | A | 30.32 |
| T83 | Torn last ledger line freezes the bring-up; no fsync, no repair | R10-10 | low | code | A | 30.32 |
| T84 | Normal review actions become permanent E3 gaps | R10-11 | low | src= | A\* | 30.32 |
| T85 | Windows/command nits (E2 `-m`, UTC stamp, git identity, D steps before D7, quoted human-only words) | R10-12 | low | src= | C | 30.19, 30.20 |
| T86 | `partial.csv` append failures swallowed; silent gaps | R12-7 | low | src= | A\* | 30.26 |
| T87 | `list_runs` entries carry no backend | R12-8 | low | src= | A\* | 30.27 |
| T88 | `list_runs` ~14-entry window; no `until`/offset/label filters | R12-9 | low | src= | E | — |
| T89 | `FMT 5` accepted but unreadable over VISA (latent) | R2-6 | note | src= | B | 30.15 |
| T90 | Duty/on-time count width only; negative-going pulses hold the larger level | R1-11 | note | src= | A\* | 30.22 |
| T91 | Every C-V on shipped MOS profiles asks `dut_envelope`; message says "\|Icomp\|" | R1-7 | note | re-run (p1b) | A\* (label) | 30.22 |
| T92 | DUT profile of another device type only warns (consent depends on the profile picked) | R5-9 | note | code (`limits.py:192`) | A\* | 30.22 |
| T93 | Pattern repeats restart in the initial range (latent) | R3-10 | note | src= | A\* | 30.28 |
| T94 | `max_points.wgfmu` checked per catalog, not per run | R3-11 | note | src= | A\* | 30.28 |
| T95 | Quality verdict ignores SNR ("quality ok" on pure noise) | R4-9 | note | src= | A\* | 30.31 |
| T96 | Analysis consistency (status `error` on one failed result, v1 rounding, CP area option) | R4-10 | note | src= | B | 30.15 |
| T97 | Settings and sim scenario outside the plan hash; loosening knobs unwarned | R6-10, R4 §4 | note | src= | A\* (WARN) / E (hash) | 30.30 |
| T98 | Native DLL output could corrupt the MCP stdio stream | R8-10 | note | susp. | D | §4 |
| T99 | One `abort.json` per state folder for every resource (S-4 class) | R8-12 | note | src= | A\* | 30.21 |
| T100 | Records carry the raw `*IDN?` serial; a reference file holds a home path | R9-10 | note | src= | A\* (serial) / E (path) | 30.32 |
| T101 | ATV-8 data point: the hook ran with bypass active (Claude Code 2.1.333, macOS) | R9-11 | note | observed | C | 30.20 register, §4 |
| T102 | Empty parameter sets would skip silently | R11-11 | note | src= | B | 30.13 |
| T103 | Every run start re-reads the whole index | R12-10 | note | src= | E | — |
| T104 | No committed stored-run fixture guards backward compatibility | R12-11 | note | src= | A\* | 30.27 |
| T105 | Reproducibility outside the server (export bundle, rebuild from raw, analysis `software_version`) | R12-12 | note | src= | E | — |

## 2. New work packages (phase 1b)

Placement: after WP30.11 (in progress), before 30.12; strictly sequential (D30-1); a **phase-1b checkpoint** (gate +
CI green on both OS) replaces the phase-1 checkpoint as "the minimum the lab PC runs at M12". Every row: one commit,
progress row, gate as in the addendum, each confirmed repro a committed regression test **that fails on `36d794d`**,
the two bug-pinning tests turned around (D30-24), no rule/limit/tier/guard weakened.

```text
30.11 ─► 30.21 stop/state ─► 30.22 envelope ─► 30.23 mainframe ─► 30.24 consent ─► 30.25 human-only/status
      ─► 30.26 unfinalized ─► 30.27 archive ─► 30.28 WGFMU ─► 30.29 SMU readback ─► 30.30 config
      ─► 30.31 analysis ─► 30.32 bring-up ══ phase-1b checkpoint ══ ─► 30.12 … 30.20
```

Why this order: emergency stop first (T01 leaves outputs on); then the two device-risk WPs (T02, T03); consent and the
trust boundary next; data loss; then hardware-path fixes; analysis and bring-up last but before 30.14 moves
`bringup*.py`. 30.22/30.24 wait for OD30-6/OD30-5; if unanswered, 30.25 onwards go first.

| WP | Deps | Scope and files | AC (literal) | Tests · docs | Acceptance | Size |
|---|---|---|---|---|---|---|
| **30.21 Emergency stop and state location without a valid configuration** | 30.11 | `config.py` (a shutdown bundle: settings + station when it parses, else settings; names the broken files), `service/{shutdown,core,status}.py` (fresh-process `safe_shutdown` and in-flight recovery on that bundle: global `AB`/`SPP`/`DZ`/`CL` + the families the station lists; `station_status` on an invalid config still reports latch, markers, lock holder and "outputs may be on: safe_shutdown"; own stale marker or `outputs_on` without an active run → not `ok`, new `error_code` `interrupted_run`, next step `safe_shutdown` + runbook; an R-FAULT-01 block's next steps = `safe_shutdown`, then `b1500-debug`; message by outcome, `cancelled_run` only for `cancelled`), `session/abort.py` (no wall clock: the request present at run start is ignored by identity, every later one honoured; `abort-<resource slug>.json`), `adapters/mcp_server.py` (`reason: str = ""`), `paths.py` + R-CFG-01 (`B1500_DATA_DIR`/`B1500_HOME` refused on visa; doctor WARN when visa `paths.data_root` ≠ default), `session/lock.py` (`resource_slug` of the canonical GPIB form), locked-bus texts in `transport/visa.py`, `catalog/executor.py`, `service/probe.py` (another VISA client on this PC; EasyEXPERT on the B1500A is not detected), `tests/visa_loop/helpers.py` (data dir inside the temp repo root) | `uv run pytest -q tests/safety/test_shutdown_invalid_config.py tests/integration/test_station_status_interrupted.py tests/unit/test_abort_identity.py tests/unit/test_state_location.py`: r3 (killed async run + broken `pinmaps/draft.yaml`, fresh process → `safe_shutdown` verifies, marker gone; `station_status` reports the marker); r3b (valid config → status not `ok`, next step `safe_shutdown`); R-FAULT-01 block → `next_steps[0]` names `safe_shutdown`; clock 10 min behind → same-server `safe_shutdown` ends the run `cancelled`; a completed run is not called cancelled; visa + `B1500_DATA_DIR` → blocked; `GPIB0::17` and `GPIB0::17::INSTR` share one slug; MCP `safe_shutdown({})` returns an envelope and is audited; T3: latch set between plan phase and lock → refused, zero source commands; `tests/integration/test_service_vertical.py` refusal test turned into the r3 recovery; all fail on 36d794d; `uv run pytest -q tests/safety tests/integration/test_shutdown_paths.py`; `uv run b1500 dev mcp-smoke --config .mcp.json --async`; gate | new tests · `safety-model.md` shutdown/latch lines (behaviour) | none (S15 ★ in 30.20 drives both shutdown paths) | L |
| **30.22 DUT envelope over every bound terminal** | 30.21, OD30-6 | `rules/builtin/limits.py` R-DUT-01 walks `plan.binding.roles`: every bound terminal (GNDU, `cmu_low`) described or block; GNDU terminal `max_abs_i` vs the summed returning compliances, MFCMU Low vs the MFCMU entry; co-wired pads (after `norm_channel` and switch inputs; GNDU excepted) → smallest envelope over the pads (also R-PULSE-02, R-CMU-01; `config check` warns); per OD30-6 the opposite-polarity term (\|Icomp\| + 12 % of the lowest covering range, EX p354 (4-60)) and optional `DutProfile.pairs` (\|Va − Vb\| worst case, confirm `dut_envelope`); device type outside `recipe.device_types` → confirm `dut_type`; `catalog/kinds/cmu_measure.py` MFCMU `max_abs_v = dc_max + √2·ac_max`; `rules/builtin/cmu.py` comment + "nominal AC current" label; `rules/builtin/route.py` (direct binding to channel N recorded on `RSU<x>.inputs.smu` while the plan routes via `RSU<x>` → block; Kelvin roles via `rsu` → block; R-ASU-01 refuses `pulse_only` DC ranges, compares `norm_channel`); `models/sources.py` + R-PULSE-02/03 (`|base| ≥ |peak|` → `soft_pulse`); `transport/sim/devices/circuit.py` peak \|V\| per wired terminal (and pair) for the oracle; example DUT profiles only as OD30-6 says | `uv run pytest -q tests/safety/test_dut_envelope_coverage.py tests/sim/test_terminal_oracle.py tests/unit/test_rules_route_alias.py`: p8 (source on GNDU at 10 µA, drain Icomp 1 mA → `dut_envelope`), p9/p1b (undescribed source/bulk → block), shared-gate-bulk `vg_stop=2.9` → `dut_envelope` (bulk 1 V), alias (`wgfmu.pulsed_iv`, `bulk: 4` on RSU201's input) → blocked, zero source commands, p2 (250 mVrms on −3..3 V at 3 V) → `dut_envelope`, `fefet-generic` for `mosfet.idvg` → `dut_type`, R1-9/R1-10 cases, p5 pairs case if OD30-6 (iii) = a; oracle matrix over example and adversarial pin maps (shared channel, GNDU pads, RSU inputs): tier `ok` ⇒ every simulated terminal within its envelope; one table case per never-run defence branch (R11-10); all fail on 36d794d; `uv run pytest -q tests/integration/test_plan_goldens.py` (every changed tier/reason listed and justified in the row); `uv run pytest -q tests/safety`; gate | new tests · `safety-model.md` R-DUT-01 row + residual "voltage compliance has no opposite-polarity limit" | none if shipped example tiers hold (test); else the changed scenario's S-run joins 30.20 | L |
| **30.23 Mainframe state between runs** | 30.22 | every reading kind sets the time-stamp mode it parses (`TSC 0`, or `TSC 1` where it reads stamps): `smu_staircase`, `smu_spot`, `smu_pulsed`, `smu_search`, `spgu_train` reads, … (or once in `catalog/blocks.py`); persistent SMU settings set explicitly for the plan's channels at setup (series resistor off, range mode, ADC zero, filter, `HSS`, `WAT`, `PAD`, `TM` to the PG p180 (2-92) Table 2-13 initial values; builders in `driver/flex/` with PG citations; never `*RST`); pre-execute snapshot reads `*LRN? 53/54/56/57` and the manifest records them; `transport/sim/state.py` persists FMT/TSC/ADC/AIT/AZ/filter/SSR/RM/WAT/PAD/TM/HSS per resource (not per scenario); sim fault `dirty_mainframe` (lab MATLAB leftovers `FMT 21`, `TSC 1`); `session/cleanup.py` after `AB` on a pending measurement: read the partial block (short timeout, archived in `raw/`) or device-clear before the first query | `uv run pytest -q tests/visa_loop/test_mainframe_state.py tests/sim/test_sim_mainframe_persistence.py`: R2-1 (`mosfet.id_t_sampling` then `mosfet.idvg` on one visa-loop bus → both `completed`, data equal to a fresh bus), `carry.py` (one sim service) same, every (setter kind × reader kind) pair on one bus, `dirty_mainframe` → every reading kind completes with fresh-bus data, manifest holds the `*LRN?` readback, read timeout then cleanup → attempt 1 logs no misparsed error; all fail on 36d794d; `uv run pytest -q tests/visa_loop tests/integration/test_plan_goldens.py tests/integration/test_data_goldens.py` (FLEX previews change by the normalisation lines only, listed); gate | new tests · `driver/AGENTS.md` one line | none (graders read no FLEX) | L |
| **30.24 Consent summary and run admission** | 30.23, OD30-5 | `rules/tiers.py` (SMU pulse channels show the level span, e.g. `pulse 0->-2.5..2 V`; per OD30-5 sync plans show `~5 s 101 pts`), `catalog/executor.py` (binding per OD30-5), `rules/builtin/cmu.py` (R-CORR-01 at pre-execute blocks when the newest usable record is older than `max_age_h` at the real time); tests for E5 (stored plan with a far `expires_at` → `plan_expired`), E6 (plan on sim, run on visa → refused), R-IL-01 end to end (lowered `required_above_v`, sim interlock open → `blocked_by_rules`, zero source commands) | `uv run pytest -q tests/unit/test_summary_information.py tests/integration/test_consent_binding.py tests/integration/test_admission_checks.py`: r1b (plans A and B → different summaries; B with A's text → `summary_mismatch`), basic.pulsed_spot levels −0.9/+0.5 → span shown; property test: perturbing each envelope-relevant field of every recipe example (level sign, second level, points/step/hold of sync plans, duration) changes the summary or the field is on an explicit not-shown list; a 31 h old correction at run time → blocked; E5/E6/R-IL-01; all fail on 36d794d; `uv run pytest -q tests/integration/test_plan_goldens.py` (changed summaries listed); gate | new tests · `safety-model.md` tiers paragraph | if summaries change for shipped recipes: the scenarios whose graders read summary text run once in 30.20 (cost per the 2026-11-26 reports) | M |
| **30.25 Human-only commands, recipe status and hook integrity in the core** | 30.24 | `adapters/cli/{core,config}.py`: `fault clear`, `config init`, `config adopt` refuse without an interactive terminal or with an agent marker (one helper shared with `update._guard`; test seam as `run --confirm`); `catalog/registry.py`/R-REC-01: `hw_validated` honoured only with a reviewed `validation/hw/<id>.yaml`, `result: pass`, `recipe_sha256` = current definition digest, else `sim_validated` + warn naming the record; `devtools/update.py` refuses while a lock is held, a marker exists or the latch is set (file reads); `scripts/hooks/b1500_guard.py` (tightened only) blocks Write/Edit of `validation/hw/*.yaml` with a reviewer, `tests/fixtures/hw/**`, `scripts/hooks/**`; `devtools/harness.py` `harness init --check` compares the hook with `git show HEAD:scripts/hooks/b1500_guard.py` and flags other files in `scripts/hooks/`; `doctor` WARN on untracked/modified files outside `work/`, `data/`, `config/local/` on visa; `manuals/search.py` `status` compares each document's stored source sha256, `manual build` refuses an edition mismatch unless `--accept-edition`; `.claude/settings.json`/`.codex/**` only per OD30-7 | `uv run pytest -q tests/adapters/test_human_only_terminal.py tests/safety/test_recipe_status_record.py tests/adapters/test_update_idle.py tests/adapters/test_guard_hook.py tests/adapters/test_hook_integrity.py`: each human-only command refused with a marker or without a TTY, runs with the seam; `promote_status.py` on the visa loop (status edited, no record → `needs_confirmation ['first_hw_run']` + warn; synthetic reviewed matching record → `ok`); update refuses with a held lock/marker/latch; hook blocks the three edit classes; `harness init --check` fails on a planted `scripts/hooks/json.py` and a changed hook; all fail on 36d794d; `uv run pytest -q tests/unit/test_recipe_check_promotion.py tests/safety/test_refusals_open_no_bus.py`; `uv run b1500 dev harness qualify --up-to 0` (free); gate | new tests · `safety-model.md` "hold even in bypass modes" → literal spellings + terminal check; residual for Codex writes | none | M |
| **30.26 Unfinalized runs and the run start record** | 30.25 | `catalog/{executor,running}.py`, `session/{inflight,runner}.py`, `archive/store.py`: `run.json` written atomically at transaction start (plan id, approved summary, tier, `confirmed_via`, dut_instance, label, client, identity, inventory, config file hashes); the marker is rewritten `finalizing` (run id, cleanup report) at exit and removed only after manifest + index line exist; a `finalizing` marker never blocks (cleanup verified) and is swept by the next transaction, `safe_shutdown` and `list_runs` (also after `orphan_finalize_failed`, a missing plan file, a failed index append → `ensure_indexed`); `_finalize_orphan` builds the manifest from `run.json`; `get_run` text truthful; `record_run` of the correction store inside the transaction; `_flush_rows` keeps rows on failure, retries, reports `write_failures` in flags | `uv run pytest -q tests/integration/test_unfinalized_runs.py tests/integration/test_orphan_record.py`: child `os._exit(9)` in `write_table` (sync and async) → next `safe_shutdown` finalizes `aborted`, `list_runs` lists it, rows kept from raw/partial; r6 (re-validated as blocked after the kill) → manifest tier `needs_confirmation`, approved summary, dut_instance and identity present; the four dead ends of R12-2 swept; correction store written under the lock (probe `[True]`); injected append failure → no gap in `partial.csv`; all fail on 36d794d; `uv run pytest -q tests/integration/test_run_lifecycle_interrupts.py tests/safety/test_async_recovery.py tests/safety/test_inflight_per_resource.py`; gate | new tests · runbook text in 30.20 | none (S15 in 30.20) | M |
| **30.27 Archive files and readers** | 30.26 | `analysis/dataset.py` (`data.csv`, `preview.csv`, `data.npz` via `fsio` temp + replace), `archive/{runfiles,store}.py` (JSON run files via `fsio.atomic_write_json`; manifest `table_rows`; JSONL readers decode per line, skip undecodable lines, split at `\n` only: `store.py`, `dataset.py`, `archive/audit.py`, `service/runs.py`), `models/plan.py` (`label` printable like `dut_instance`; `safe_shutdown` reason too), `transport/audit.py` (daily sink via `fsio.append_line`), `service/runs.py` (`load_run` checks `table_rows`; `analyze_run` refuses a short table and names a non-`completed*` outcome in message and flags; `get_run` degrades per section; `list_runs(status)` validated; `RunIndexEntry.backend`/`simulated`), `tests/fixtures/runs/v3/` one anonymised sim run + load/analyse/annotate test | `uv run pytest -q tests/integration/test_archive_robustness.py tests/integration/test_stored_run_compat.py`: `OSError 28` at 60 % of `data.csv` → no truncated table published, `analyze_run` refuses; torn multi-byte index line → next `run_plan` completes, `list_runs` works; U+2028/newline/U+202E label refused, an old index line with U+2028 still lists; torn `quality.json` → `get_run` summary + error line; typo status refused naming the literals; entries carry `backend`; all fail on 36d794d; `uv run pytest -q tests/integration/test_archive_concurrency.py tests/integration/test_data_goldens.py` (goldens unchanged); gate | new tests | none | M |
| **30.28 WGFMU status, events and fallbacks** | 30.27 | `driver/wgfmu.py` (`DONE` → keep polling until `COMPLETED` or the counted values are complete, bounded); sim and fake ABI emit `DONE` for some polls and an `ABORTED` fault; `session/wgfmu_phase.py` `read_live` and cleanup step 3 follow `flex_during_phase` (close → reopen + lock); visa-loop mode where an open unlocked link refuses the library session; WGFMU safety/recovery/shutdown matrices over both `flex_during_phase` and both `visa.session` values; `rules/builtin/pulse.py` `_wg_events` (no overlapping measure events in a pattern incl. range events' 10 ns window; averaging changes ≥ 100 ns apart, WG p126 (4-56); range events refused when count > 1); `wgfmu.points` per run = per execution × executions; `catalog/waveforms.py` `table` gets a 0 V lead/tail when its first/last level is non-zero; `wgfmu_waveform` SMU bias after `initialize`; sim clips per 5 ns sample before averaging and flags a window holding a clipped sample; threshold unchanged with `TODO(verify)[L8.A12]`; parity cases generated from the sim's error-code table | `uv run pytest -q tests/unit/test_wgfmu_done_status.py tests/safety/test_wgfmu_flex_close.py tests/sim/test_wgfmu_rule_parity.py tests/unit/test_wg_events.py`: DONE then COMPLETED with a late count → run completes; `close` with a refusing link → `read_live` and `safe_shutdown` verify; repros B (averaging 50 ns apart) and C (overlap) blocked at validation; every sim code has a parity case or a named exemption; table starting at 1 V gets a lead from 0 V; partly clipped window flagged `V`; all fail on 36d794d; `uv run pytest -q -m wgfmu tests/wgfmu_abi`; gate | new tests · nested `transport/wgfmu/AGENTS.md` if a rule changes | none | M |
| **30.29 SMU readback on hardware: timeouts, aborts, MFCMU zero** | 30.28 | `catalog/kinds/smu_{staircase,search}.py`, `smu_qscv.py` (read timeout adds a per-point ranging allowance for auto/limited-auto channels, constant with `TODO(verify)[L2.A3, L4.A4]`; HS ADC auto treated as unknown; on `TransportTimeout` the partial block is read and archived), `driver/parser.py` + kinds (with `FMT 1,1` after an automatic abort the source slot accepts the dummy value with status `V`/`W`/`E`, source columns get NaN, `TODO(verify)[L3.A6]`), `session/cleanup.py`/`driver/ops/cmu.py` (`DCV 0`/`ACV 0` to every MFCMU the transaction drove, whatever `LOP?` says), `smu_sampling.py` (monotonic offsets), interval < 2 ms → warn finding naming the forced fixed range + HS ADC (PG p474-475 (4-156)), sim quantises at that range | `uv run pytest -q tests/visa_loop/test_slow_sweep.py tests/unit/test_post_abort_source.py tests/unit/test_cmu_zero_always.py tests/unit/test_sampling_monotonic.py`: `slow.py` (sim ×70, 1001 pts short) → completes or fails with the partial block in `raw/`; FMT 1,1 abort fixture with a `V` source element → `completed_with_flags`, `data.csv` written, NaN source; driven MFCMU reading `00` → `DCV 0`, `ACV 0` sent; clock step in host-time fallback leaves `t_s`; 0.5 ms sampling → warn; all fail on 36d794d; `uv run pytest -q tests/visa_loop tests/integration/test_data_goldens.py`; gate | new tests | none | M |
| **30.30 Configuration robustness** | 30.29 | `config.py`: an invalid pin map or DUT profile disables that name with a warning (R-PIN-01/R-DUT-01 block plans using it); `config adopt` checks the candidate bundle in memory, writes nothing when invalid; YAML 1.2-core int/bool resolvers (no `0NN`, no sexagesimal, `yes/no/on/off` strings); separate non-UTF-8 vs syntax messages (line, column); `config check` warnings for stray `*.yml`/`*.YAML`/unscanned files, envelopes above the hard limit or module spec, pulse width > 1 s, AC above the policy hard band; WARN for `visa.exclusive_lock: false` and `claude_require_user_interaction: false` on visa; `fsio.atomic_write_text` for `config._write_text` and sim state; `models/station.py`: duplicate RSU index, one SMU on several From-SMU inputs, `rest: open` with a recorded SMU input refused; one-channel modules: channel ∈ {slot, slot·100+1}; `ModuleSlot.width` (2 for HP/HC/HVSMU; overlaps and slot 10 refused) | `uv run pytest -q tests/unit/test_config_robustness.py tests/unit/test_station_validation.py`: `mosfet-4t - Copy.yaml`, a UTF-16 file, an unrenamed `x.example.yaml` → config valid with a warning, other plans validate; `gate: 010` not read as 8; `ttl_h: 1:30` refused; adopt of a pin map naming an undeclared switch refused, no file written; `r3_dup` refused; channel 302 refused; HPSMU at slot 10 refused; all fail on 36d794d; `uv run pytest -q tests/unit/test_config.py tests/adapters/test_cli_bootstrap.py`; `uv run b1500 config check` on the examples unchanged; gate | new tests · `config/README.md` (30.19) | none | M |
| **30.31 Analysis gates** | 30.30 | `analysis/quality.py` (σ = 0 or < 5 distinct levels on a non-constant curve → "not estimable" → refuse; verdict `limited` when the primary column is below `MIN_SNR`; dummy rows after a `WM` abort counted `aborted`, verdict `limited` "compliance stop"), `analysis/common.py` (transfer methods need ≥ 2 decades of \|Id\| above the floor, knowledge 01; warn on a monotone decay from the first point; `floor_limit` over the whole off branch), `analysis/reliability.py` (jump = robust MAD multiple + persistence; noise-dominated records allow only compliance/threshold criteria, with a warning; constants `TODO(verify)[L9.A7]`), `analysis/mosfet.py` (SS window spans ≥ 1 decade; warn below ln10·kT/q, 300 K default; decade span reported), `analysis/registry.py` `_reference` (different backends refused; different DUT profile, pin map or geometry warned/refused; `simulated` when either run is), `analysis/{stress,nvm}.py` read shifts with `subtract_half_vd=False`, `analysis/resistor.py` n < 7: slope vs its standard error; `tests/unit/test_analysis_quality.py:79` turned around | `uv run pytest -q tests/unit/test_analysis_null_cases.py tests/unit/test_analysis_two_run.py`: `tbd.py` (50 floor records → 0 breakdowns), `zero.py`/`synth_transfer.py` (open device → no `ok` Vth/gm), `ss_mc.py` (2 mV/2 % → median within ±10 % of 70 mV/dec, none < 59.5 without a warning), `mixed.py` → refused, `short.py` (abort at point 1 → verdict `limited`, `resistance` ok), `hci.py` (linear extrapolation → ok), `floor_dbg.py` (no `exact` Ioff on a floor), 5-point open probe → `lower` open; all fail on 36d794d; `uv run pytest -q tests/integration/test_data_goldens.py tests/integration/test_recipes_*.py -k analysis`; R4's six lab CSVs keep Vth 0.349/0.382 V (row); gate | new tests · knowledge text already says it | none (sim Vth unchanged by goldens) | L |
| **30.32 Bring-up ledger and evidence** | 30.31; before 30.14 | `devtools/update.py` (names untracked files an incoming commit adds and whether their bytes are identical); `bringup_verify.py` (before the station is adopted, an `inventory` FAIL is "expected, see L0.A4/A5"; step specs gain optional `params`, `pin_map`, `outcomes_required`; a run id serving another step refused unless `reuse`; runs must start after the preceding P-step; `reverify` accepts a human disposition entry; records compare the definition digest stored at run time); `bringup_ledger.py` (E steps owed after a break listed by `next`/`status`, a `check` gap until done or waived by a human word; steps after a pending reconfirm refused; `order_problem` counts stages signed by reviewed records; `fsync` on append; human-only `bringup check --repair-tail` (terminal, no marker) drops only an unparseable final line after showing it); `service/evidence.py` (probe records registered by sha256 in CLI-written state; verifiers accept only registered records); `adapters/cli/bringup.py` (actor `human` only from a terminal without markers); `bringup.py` (records keep a sha256 of the serial, model and firmware in clear); `steps.yaml` data keys for these checks + new step ids of §4 (D30-35) | `uv run pytest -q tests/integration/test_bringup_evidence.py tests/adapters/test_update_untracked.py tests/integration/test_bringup_ledger_repair.py`: scratch OD-7 round trip (identical untracked record → named, "identical"); copied example vs lab-like inventory on the visa loop → L0.A2 passes as expected, L0.A5 fails until adoption; one `zero_check` run cannot pass L1.A4, A5 and A6, L1.A6 needs `aborted`/`cancelled`; break without E steps → listed, `check` gap; `done L1.A4` with L1.P1 pending → refused; lost ledger + reviewed records → stage signed; status-only recipe edit → older runs still draft; torn tail: refused without a terminal, with the seam only the last line dropped, chain intact; `env -u CLAUDECODE` without a terminal → not `human`; all fail on 36d794d; `uv run pytest -q -m "rehearsal and not hardware and not acceptance"`; `uv run pytest -q tests/acceptance/test_s17_bringup.py`; gate | new tests · `validation/hw/README.md` serial line | none (S17 offline + rehearsal) | L |

## 3. Additions to existing WPs 30.12–30.20

- **30.13** T70: budget invariant over every recipe id and over `validate_plan` (trim `RecipeDetail` doc/recommended
  first, findings beyond N as a count); T102: `empty_parameter_set_mark = "fail_at_collect"` in `pyproject.toml`.
- **30.14** no new scope; it moves the bring-up code 30.32 fixed and the update guard 30.25 added (pure move).
- **30.15** T89: drop `5` from `FORMATS` (dead option); T96: v1 Vth values through `sig`, charge-pumping area from
  `dut_geometry`, `analyze_run` status `ok` with per-result outcomes when a primary quantity is ok.
- **30.16** T41: read-only `doctor` WARN on Windows when AC standby/hibernate or USB selective suspend is on
  (`powercfg /query`), in `deploy/doctor.py`.
- **30.19** docs (not agent-read): T40 Windows session end = hard kill until L10 (`deployment-windows.md`,
  `safety-model.md`); T41 deployment step "lab PC power"; T42 locked-bus residual text; T39 step 11 backup adds
  `data\state\bringup\`, `data\state\audit\`, `work\bringup\`; T34 round trip per OD30-9; T85 (a–d) wording (combined
  `-m`, `Get-Date -AsUTC -Format yyyyMMddTHHmmssZ`, git identity, D1–D6 recorded after D7); T50/T51 envelope behaviour;
  T09 residual if OD30-6 (iii) = b.
- **30.20** agent-read text (one batch, D30-35): `steps.yaml` reorder/split for T36 (L2 100 kΩ `contact_resistor`
  before L2.P3; L4.A5 family/sync before L4.P5, body effect after; L7 "land direct" / "move back" around L7.A6/A7; ids
  kept, new ids appended); stage texts for T35, T37 (kill = `taskkill /F /T /PID <server pid>`), T38/T39 (E steps,
  E4), T42 (`l0-probe-config.md:67`), T85 (e); runbook `async-run-interrupted` cause 1 and check 4 (T17, T40); the §4
  stage TODO(verify) lines; register ATV-8 row gets T101's data point.

## 4. Hardware to settle (D, and the hardware half of A/C items)

| # | Item | Code marker | Bring-up step (existing or new) | Settles |
|---|---|---|---|---|
| H1 | T06 WGFMU over-range reading | `TODO(verify)[L8.A12]` at `OVERRANGE_FRACTION` (3 kinds) | **new L8.A12**: `wgfmu.dc_spot` into 100 kΩ driven over range on the 1 µA and 10 µA ranges, key `wgfmu_overrange` | the saturation threshold (replaces 1 − 1e−9) |
| H2 | T24 WGFMU `DONE` seen | `TODO(verify)[L8.A10]` at `driver/wgfmu.py` poll | L8.A10 new key `done_status` (status sequence from the audit) | how often DONE precedes COMPLETED |
| H3 | T28 MFCMU `LOP?` at 0 V DC | `TODO(verify)[L6.A2]` at `cmu_measure.py:499`, `cmu_correction.py:314` | L6.A2 new key `mfcmu_lop_0v` (raw `LOP?` after `CN`) | keep or change the MFCMU positive control |
| H4 | T29 post-abort source element | `TODO(verify)[L3.A6]` at the staircase decoder | L3.A6 capture new key `abort_source_status` (diode forward into compliance, `FMT 1,1`, `WM 2`) | the status letter of the dummy source |
| H5 | T10 opposite-polarity compliance | `TODO(verify)[L2.A12]` at R-DUT-01's term | **new L2.A12**: SMU at +V through 100 kΩ into an SMU at 0 V with Icomp below the drive; key `opposite_compliance` | the real margin per unit |
| H6 | T27 sweep time vs estimate | `TODO(verify)[L2.A3, L4.A4]` at the ranging allowance | keys `sweep_time_ratio` on L2.A3 and L4.A4 (`RawBlock.duration_s` / estimate; short/medium, 101/1001 pts, auto vs fixed) | the timeout allowance |
| H7 | T15 lab leftovers | — | L0.A7 capture adds `*LRN? 53/54/56/57` (queries), key `persistent_settings` | what EasyEXPERT/MATLAB leave |
| H8 | T42 EasyEXPERT running | `TODO(verify)[L0.A8]` at the busy texts | **new L0.P5 + L0.A8**: human starts EasyEXPERT, agent runs `doctor --probe` (queries only), human exits it; key `easyexpert_running` | what a FLEX client sees |
| H9 | T72 two-slot `LOP?` | `TODO(verify)[L1.A4]` at `discovery.parse_lop` | L0.A2 `inventory` (exists); L1.A4 new key `lop_two_slot` when a two-slot module is installed | slots 8–10, mapping |
| H10 | T14 resource string | — | S0.P6 `gpib_settings` records the resource and any alias as NI-MAX/Keysight shows it; L0.P1 compares | whether it can change |
| H11 | T40 session end on Windows | existing L10 item 12 | L10.A2 `session_end_async` (exists) | SIGTERM vs hard kill per harness |
| H12 | T41 sleep/power | — | L9.P1 new key `power_plan` (`powercfg /query` recorded) | unattended-run readiness |
| H13 | T43, T80, T101, R9 Q5 | — | L10.P3 new keys `shell_tool`, `codex_writes_codex`, `allow_redirect`; `hooks_listed` (exists, ATV-8) | PowerShell rules (OD30-7 e), `.codex` self-edit, allow-rule redirection |
| H14 | T98 DLL output | — | L8.A10 new key `stdio_clean` (MCP server ran a WGFMU run without a transport error) | whether fd 1 needs guarding |
| H15 | T55 `AB` partial data | — | L1.A6 new key `cleanup_attempt1_clean` | attempt-1 misparse on hardware |
| H16 | T59 bias across `initialize` | existing ATV-17 | L8.A7 (exists) | unchanged |
| H17 | T21/T23 first promotion | — | E5/L10.P6 (exist) | records reviewed by the human only |

## 5. Rejected or later (E)

| Id | Why |
|---|---|
| T50 | Fails closed; no shipped profile has pulse > DC. Document the behaviour (30.19); widen only when a lab profile needs it. |
| T51 | Blocks are the stricter side; aligning tiers is policy churn without a defect. Documented in 30.19 (D30-29). |
| T56 | What runs is right (PG automatic PTDCV period); only the preview's rounding differs. Revisit with a timing WP. |
| T57 | Needs a foreign program to leave a WGFMU connected; the residual "foreign sessions" already covers it; L8 drills it. |
| T76 | Agents use MCP (30.7 cancels a sync run in-process); the CLI's `run --confirm` is human-only. Revisit after the L1.A6 drill. |
| T88 | New filters change a tool schema and budget; M12 volume is small; the CLI reads the index directly. After M12. |
| T103 | 53 ms at 3,001 runs; matters at ~100 k runs. Cache when measured on the lab PC. |
| T105 | Export bundle and rebuild-from-raw are new human tools; raw blocks stay in every run (30.26/30.29 keep them). After M12. |
| T97 (hash part) | Plan-id semantics change for a human-edit risk (K-9 precedent); 30.30 adds the WARNs instead. |
| T100 (path part) | `references/manuals/**` is read-only (§7); the owner may regenerate the index. |
| T91 (limit part) | A separate AC current limit is a model change; keep the confirm (fail closed), fix the label (30.22). |
| R5-1 nonce variant | A nonce parameter changes a tool schema and agent text; OD30-5 options keep the tools unchanged. |

## 6. Owner questions

**OD30-5 — Consent binding and the summary text (T07, T08; R5 Q1, Q2).** Today the consent is the echo of a summary
that omits sync points/step/hold/duration and the pulse polarity, so another plan can run on the same text (re-run).
- (a) Pulse span only (T08); golden summaries change for mixed-sign pulses; T07 documented as a residual.
- (b) (a) + the summary states what makes plans differ: sync plans show `~5 s 101 pts` in the head (as async shows
  `async ~9 min`); a property test keeps it so. Every sync golden summary changes once.
- (c) (b) + one run per confirmation: a confirmed summary is consumed by its run; the next die re-validates.
- **Recommendation (b):** it closes the proved hole (plan B on plan A's text) while the harness still prompts on every
  `run_confirmed_plan` call, so replay stays human-gated (D3) and a die batch keeps one validate per plan. Plan change:
  §7 "summary text the human approves" is amended once; (b)/(c) add the summary-reading scenarios to 30.20's
  acceptance; (c) also changes the skill's batch flow (agent text, 30.20).

**OD30-6 — What a DUT envelope promises (T02, T09, T10; R1 Q1, Q4, R7 Q3).** (i) GNDU return: the summed compliances
returning through a GNDU terminal vs its `max_abs_i`; (ii) opposite polarity: \|Icomp\| + 12 % of range; (iii) terminal
pairs (`DutProfile.pairs`, optional). Note: (i) alone turns the default `mosfet.idvg` on `nmos-generic` (drain 1 mA +
gate 1 µA through a 1 mA source) from `ok` to `needs_confirmation`, i.e. S1.
- (a) All three as `dut_envelope` confirms; the example profiles' source/bulk `max_abs_i` raised to cover the default
  compliances (reviewed example edit) so S1 and the goldens keep their tiers; lab profiles are set by the human at L0.P3.
- (b) (i) and (ii) as warnings only (no tier change); (iii) residual.
- (c) None; all three written as residuals in `safety-model.md`.
- **Recommendation (a):** the envelope is the human's device rating; a 6 V Vgd on a 3 V/3 V profile and a 1 mA return
  through a 10 µA pad pass today with tier `ok`. Plan change: (a) WP30.22 as written (L); (b) 30.22 drops to M and the
  confirms become warns; (c) 30.22 keeps only the always-required terminal check, co-wired pads and the RSU alias.

**OD30-7 — Harness permission files (owner only; T22, T23, T43, T78, T83, T20).**
(1) hook args `-I -B` (`python -I` ignores the script folder); (2) deny `Edit(scripts/hooks/**)`,
`Edit(validation/hw/**)`, `Edit(tests/fixtures/hw/**)`; (3) narrow `Bash(uv run b1500 manual *)` to `search`, `page`,
`toc`, `status`; (4) deny `bringup check --repair-tail`; (5) after L10, mirror the Bash allow/deny as `PowerShell(...)`
if Claude Code uses that tool on the lab PC; (6) `.codex/rules/b1500.rules` forbid the `--frozen`, `env …`, `.exe`
and `--project` spellings of the human-only commands.
- (a) Approve (1)–(4) and (6) now, (5) after L10. (b) Approve (1) only. (c) None: the core checks of 30.25 only.
- **Recommendation (a):** each closes a confirmed gap at the first line; the core checks (30.25) stay the hard part.
  Plan change: (a) adds them to 30.25 with `devtools/harness.py` sets, `harness init --check` tests and a free
  `harness qualify --up-to 0`; (b)/(c) leave T22 and T23 to the integrity check and the hook.

**OD30-8 — M12 date and the order (OD30-2 follow-up).** Phase 1b adds ≈ 15 agent-days before 30.12.
- (a) M12 after phase 1b; the order of §2. (b) M12 sooner: a minimum set first (30.21, 30.22, 30.23, 30.25, 30.26,
  30.32) plus an early agent-text batch of `steps.yaml`/stages (S17 offline + rehearsal), the rest after 30.20.
  (c) Phase 2 first (30.12–30.20), then phase 1b.
- **Recommendation (a)** if M12 is ≥ ~4 weeks away; else (b). (c) delays every device-risk fix behind moves.

**OD30-9 — OD-7 record transfer round trip (T34; R10 Q1).**
- (a) The lab commits on `lab/bringup-<date>` and pushes; you merge into `main` the same day; the lab returns to `main`
  and runs `update`. (b) The lab copies only (no push credentials); you commit; the lab deletes its copies before
  `update`, which names them and says whether they are identical. (c) Records stay on the lab PC until M12 ends.
- **Recommendation (b):** no credentials on the lab PC and "files under git are never edited there" hold; 30.32's
  update check makes the deletion safe. Plan change: 30.19 deployment text and the 30.32 messages follow the answer.

## 7. Decided here (veto if you disagree)

- **D30-23** Phase 1b = WP30.21–30.32 after 30.11 and before 30.12; its checkpoint is the new M12 minimum.
- **D30-24** Tests that pin a bug are turned around, never deleted: `test_safe_shutdown_without_any_valid_config_refuses`
  → the fresh-process recovery test (30.21); `signal_to_noise(values, 0.0) is None` → σ = 0 is "not estimable" (30.31).
- **D30-25** Persistent instrument settings are set explicitly at setup and recorded (`*LRN?`); no refusal mode, no
  `*RST` outside kind `system` (R2 Q1). The simulator keeps one mainframe per resource across scenarios (R11 Q2).
- **D30-26** `safe_shutdown` and the recovery run from a fresh process on settings (+ station when it parses); one
  invalid pin map or DUT profile disables only that name (R5 Q3, R6 Q1).
- **D30-27** Co-wired pads → smallest envelope of the pads (R6 Q2); an SMU bound directly while cabled to an RSU input
  of the plan's route → block (R3 Q1); device type outside the recipe's list → confirm `dut_type` (R5 Q4).
- **D30-28** MFCMU envelope books \|DC\| + √2·Vac; C-V keeps its `dut_envelope` confirm with "nominal AC current" (R1 Q3).
- **D30-29** The envelope tier mix (DC/pulse confirm, SPGU/AC block) stays and is documented (R1 Q2).
- **D30-30** On visa `B1500_DATA_DIR`/`B1500_HOME` are refused; `paths.data_root` stays a setting with a doctor WARN
  when not default (R6 Q3); abort files per resource like the markers (R8 Q3).
- **D30-31** Analysis defaults: σ = 0 not estimable; SS window ≥ 1 decade with a sub-thermionic warning; breakdown jump
  robust + persistent with `TODO(verify)` constants; works for fixed and auto ranging alike (R4 Q1–Q3).
- **D30-32** `analyze_run` refuses a table shorter than its manifest's `table_rows`, else names a non-completed outcome
  (R12 Q1); no `runs repair` command, the sweep lives in recovery/`safe_shutdown`/`list_runs` (R12 Q2); sim and
  hardware keep sharing `data/` with `backend` in `list_runs` (R12 Q3).
- **D30-33** Custom-waveform tables get a 0 V lead/tail (R3 Q3); the WGFMU saturation threshold changes only from the
  L8.A12 record (R3 Q2, provenance).
- **D30-34** Human-only commands need a terminal without agent markers in the CLI (seam as `run --confirm`; rehearsal
  and services call the service API, unaffected) (R9 Q1); `hw_validated` counts only with a reviewed, digest-matching
  record (R9 Q2); records keep a sha256 of the serial (R9 Q4).
- **D30-35** D30-18 amended: `steps.yaml` data (new ids, keys; existing ids unchanged) lands in the WP that needs it
  (30.32), its prose and the stage texts in 30.20's batch; entry `SKILL.md`, cards and `CLAUDE.md` stay unchanged.
- **D30-36** Bring-up: E steps owed after a break are a visible gap, waivable by a human word (R10 Q2); L0 accepts an
  `inventory` FAIL before adoption (R10 Q3); the Windows kill drill is `taskkill /F /T /PID <server pid>` (R10 Q4).
- **D30-37** Until L10 settles it, docs treat a closed harness session on Windows as a hard kill (R8 Q2).
- **D30-38** The §4 hardware checks are added (minutes each) (R2 Q2, R3 Q2, R7 Q2); information questions (EasyEXPERT,
  GPIB adapter, VISA stacks, slots 8–10, resource alias, power policy, runs per year; R7 Q1/Q4, R6 Q4, R10 Q3, R8 Q1,
  R12 Q4, R9 Q3/Q5) are recorded at the named steps instead of asked now.
