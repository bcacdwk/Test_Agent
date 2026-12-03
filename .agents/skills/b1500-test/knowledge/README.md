# Knowledge index (skill b1500-test)

Background knowledge behind the test cards, one file per domain of the owner's deck (slides 4 and 10-17; the deck
gave the structure, not the numbers). Load only the sections a card links or a question needs; never read every
file. Knowledge explains; it never overrides the skill's rules, a card, a recipe, the policy or a DUT profile, and it
never authorises an instrument action. A value marked `TODO(owner)`, `TODO(verify)` or `TODO(cite)` is a blank:
say it is unknown and how to get it ([Conventions](#conventions)).

## Domains

| Domain | Scope | When to load |
|---|---|---|
| [01 device physics](01-device-physics.md) | resistor (contact vs bulk), capacitor models, PN and Schottky diodes, MOSFET Vth/gm/SS/Ion-Ioff/Id-Vd, MOS-C | interpreting a curve's physics; choosing bias regions; explaining a derived value |
| [02 B1500A instrument](02-b1500-instrument.md) | modules and limits, GNDU and its 4.2 A return budget, channel numbering, `UNT?`, measurement modes, status letters, the DUT envelope (R-DUT-01), integration time, errors, interlock, self-test/cal, FLEX glossary | choosing modules or presets; reading status counts, errors, a plan's FLEX preview or an audit log |
| [02b SMU modes, conditioning and long runs](02b-smu-modes.md) | sampling MM 10, pulsed MM 3/4/5/27/28, search MM 9/14/15, quasi-static C-V MM 13, zero-check floor, SMU conditioning (FL, SSR, AZ, AV, RM), long runs (async, CM 0, recovery) | planning or reading a sampling, pulsed, search, QSCV or long SMU run; a conditioning question |
| [03 probe station and wiring](03-probe-station-wiring.md) | signal path, triax, guard, Kelvin and four-wire R, ASU/SCUU/selector, shielding and grounding, probe contact, contact checks | low-current or low-resistance work; a fresh landing; suspect wiring or noise |
| [04 ferroelectric and oxide](04-ferroelectric-oxide.md) | Ec/Pr/Ps, FeFET operation, memory window by dual sweep, read disturb, pulse write/read, endurance, NLS switching kinetics, retention, FeCap P-V and PUND, IGZO TFTs | FeFET or FeCap requests; oxide TFT measurements |
| [05 reliability and defects](05-reliability-defects.md) | gate leakage safe envelope, BTI/HCI/TDDB, breakdown voltage ramps, Dit, SILC and trapping, IGZO instability, wake-up/imprint/fatigue | gate leakage; drift or hysteresis; any stress or breakdown request |
| [06 analysis and extraction](06-analysis-extraction.md) | run table and trust, quality gate, gm, Vth (3 methods), SS, Ion/Ioff, Ron/gds, R, diode fit, leakage, MW, plots, reporting rules | before `analyze_run`; writing the report; ad-hoc analysis |
| [06b time series, pulsed and search runs](06b-analysis-time-pulse.md) | sampling summary and relaxation fit, time to breakdown and Weibull, pulsed vs DC (two-run), pulse plateau, Vth by search, breakdown voltage, program/read memory window, switching kinetics (NLS), endurance, retention | analysing a sampling, TDDB, pulsed, search, program/read, kinetics, endurance or retention run |
| [07 compact models](07-compact-models.md) | level-1 and EKV model fits, model vs run comparison, SPICE `.model`/subcircuit and netlist export (ngspice, HSPICE), BSIM4/Verilog-A later | a model card, SPICE, netlist or simulation-comparison request; reading a model fit |
| [08 capacitance and C-V](08-capacitance-cv.md) | MFCMU pairs Cp-G/Cs-Rs/Z-theta, corrections, MOS-C HF C-V, Cox/EOT, 1/C^2 doping, flatband, Vth, hysteresis, split C-V, SCUU same landing, AC level, pulsed, C-f, C-t, QSCV, Dit over the gap (high-low, conductance), FeCap butterfly | any capacitance, C-V, QSCV or Dit request; before `analyze_run` on a C-V run |
| debug | skill `b1500-debug`: triage order, runbooks, cases | noisy, impossible, compliance-limited or drifting data; faults; VISA errors |
| [09 pulses, HV-SPGU and selector](09-pulse-spgu-selector.md) | HV-SPGU output and SER (open-load doubling, high_z residual), PG and ALWG trains, count/duration bounds, running a train, readings during a train, R-PULSE/R-SPGU rules, program/read (pulse_read) and its schedules (cycles, endurance bursts, grid, retention), simulator, module coverage and bring-up L7 | any SPGU pulse or waveform plan; program/erase then read; a gate pulse that did nothing or too much |
| [10 WGFMU fast I-V and noise](10-wgfmu-fast-iv-noise.md) | WGFMU/RSU facts (ranges, bandwidth, floor, sampling, memory), fast I-V timing, constant-bias sampling (`dc_sample`, lab LFN layout), RTN and 1/f physics, choosing range/interval/record, `rtn_levels`, `psd_welch`, `plot_psd`, `it_statistics`, simulator | any WGFMU fast I-V, RTN, 1/f or PSD request; reading a noise analysis; WGFMU coverage and bring-up L8 |
| [11 switching and routing](11-switching-routing.md) | switches in the station profile, routes per phase, 16440A selector (ERSSP, PGU open, Force only), SCUU/ASU paths, RSU (paths, V Monitor, 3001), guard and R-ROUTE rules, cleanup to rest, selector check and wiring record (L7), simulator | any plan through a switch target; selector wiring (L7); a run blocked or failed on a route |

## Manual documents

Ids for `uv run b1500 manual search|page|toc` and for citations (`references/manuals/catalog.yaml`; the committed
page corpus answers without the PDFs). Knowledge files first; the manuals are the ground truth for commands,
ranges and error codes. Prefer PG, WG, SEL and CC; WG5 only where an extract cites it.

| id | document | edition | pages | language | use for |
|---|---|---|---|---|---|
| PG | B1500 Series Programming Guide | Ed. 15, 2022 | 617 | en | FLEX commands (one outline entry each), modes, data formats, errors |
| EX | EasyEXPERT Software User's Guide | Ed. 5, 2020 | 700 | en | EasyEXPERT tests and settings (golden comparisons) |
| UG | B1500A User's Guide | Ed. 17, 2021 | 160 | en | safety, installation, module specifications, calibration |
| WG | B1530A WGFMU User's Guide | Ed. 8, 2021 | 160 | en | WGFMU instrument library (one entry per function), RSU |
| WG5 | B1530A WGFMU User's Guide (old) | Ed. 5, 2012 | 164 | en | pages cited by the structured WGFMU extracts; prefer WG |
| CC | B1500A Configuration and Connection Guide | Ed. 10, 2020 | 122 | en | cabling, Kelvin, guard, ASU/SCUU, prober connections |
| AC | B1500A Configuration Guide (accessories) | 2024 | 24 | en | accessories and ordering |
| SEL | 16440A SMU/Pulse Generator Selector User's Guide | Ed. 6, 2014 | 32 | en | selector ports, states, wiring |
| DS | B1500A technical overview (data sheet) | 2019 | 17 | zh | specifications summary |
| AN-REL | CMOS reliability test solutions | 2019 | 10 | zh | BTI, HCI, TDDB methods |
| AN-CHAR | CMOS device characterization | 2014 | 7 | zh | standard I-V/C-V characterization |
| AN-TUT | B1500A self-study training tutorial | Ed. 9, 2021 | 186 | zh | operation basics, corrections (mostly images) |
| AN-NVM | Advanced NVM Application Tests User's Guide | Ed. 1, 2019 | 90 | en | NVM (flash) pulse tests, endurance, retention |
| AN-RTN | Random telegraph noise with the WGFMU | 2019 | 10 | zh | RTN measurement and analysis |
| AN-CV | IV and CV with MFCMU and SCUU | 2019 | 8 | zh | SCUU same-landing IV/CV, CMU corrections |
| AN-FIV | 1 us flash-cell IV with the WGFMU | 2014 | 8 | zh | fast IV with short pulses |

## Conventions

- Frontmatter: `domain`, `maturity` (`seed` = generated from sources, unreviewed; `draft` = reworked, still
  unreviewed; `reviewed` = checked by a human), `sources` (at least one), `last_reviewed` (date of the human
  review, else null). Only a human sets `reviewed` and `last_reviewed`; all files start as `seed`.
- Provenance (owner, 2026-11-26: not writing beats writing something at random). Every number has a source: a
  manual page, a lab file under `lwp/` (the owner's real code and data, read-only, next to the repository), the code
  (named as a software default) or textbook physics and method conventions (the relation or bound itself). A number
  without one is left blank with one marker that names what is unknown and how to get it, in one short line:
  - `TODO(owner)`: only the owner knows it (device, film, process, station, lab practice). A colon and the exact
    question follow the marker, ending with `?`; `uv run b1500 dev gen-index` collects it into the owner's
    question list `docs/open-questions.md`.
  - `TODO(verify)[<step ids>]`: a hardware measurement gives it; the brackets name the bring-up steps of
    `.agents/skills/b1500-bringup/steps.yaml` that record it (`TODO(verify)[L2.A8]`; several separated by commas).
  - `TODO(cite)`: a literature value or claim that needs a checked source (a book or paper page actually read).
  - Text about the markers uses `TODO(owner|verify|cite)` or a placeholder; `uv run b1500 dev lint-skills` checks
    every marker (step ids exist, each owner question ends with `?`).
- A blank is reported, never filled. A value marked `TODO(owner)`, `TODO(verify)` or `TODO(cite)`, or called
  unknown, is not a value: say that it is unknown for the human's device, then ask the human or name the bring-up
  step. Never fill it from general knowledge, the simulator or an example file, and never use it as a typical value,
  an expectation or a pass/fail criterion. Re-measure on your own only inside ranges that have a source or that the
  human gave. Device levels (FeFET program, read and sweep levels, FeCap amplitudes, stress levels, IGZO time
  scales) come from the request, else from the DUT profile (`nominal` in its file: the human's values, or in a
  committed example the labelled simulator values), else ask the human.
- Simulator values appear only labelled "simulator example (scenario `<name>`), not a real-device value"; they
  are never expectations for a real device. Recipe, analysis and policy defaults are named as such ("recipe
  default", "example default: set it per device"), never as device recommendations. A bring-up tolerance that a step
  needs is a "provisional criterion" with its basis (or "basis: none"), and the owner confirms it before signing.
- Deck citations: "deck slide N" is slide N of the owner's 2026-11-04 deck (title = slide 1; domains 1-8 = slides
  10-17). The deck text file `PPT_slides_content.md` labels those slides as pages 11-18 (it adds a domain overview
  page) and carries a few values not shown on the slides ("deck text"). The deck illustrates the plan; it is not a
  source for numbers or lab facts (owner, 2026-11-26).
- Manual citations: `PG p433 (4-115)` = document id (table above), physical 1-based PDF page, printed page label;
  an optional quoted keyword must occur on the page. Older text writes "PG PDF 433" (same page) and "CCG" for CC.
  `b1500 dev lint-skills` checks every citation against the catalog. Manual definitions win over the deck. Lab
  files are named by path (`lwp/1530/ch1_wave_pt.csv`); a lab script's settings are what the lab ran, not a
  validated device condition.
- Links stay inside the skill folder (lint rule); repository files are named as code spans.
- Maintenance (human-reviewed changes): each file stays at or below 300 lines, a domain that outgrows it becomes a
  folder `knowledge/NN-name/`; after an edit run `uv run b1500 dev lint-skills` and `uv run b1500 dev sync-harness`.
