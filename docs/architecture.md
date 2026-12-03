# Architecture

The B1500A is treated as a safety-gated measurement kernel, not as a command endpoint. A typed Python core owns
every decision (what may run, with which limits, how it is cleaned up and recorded); the MCP server and the CLI are
thin adapters over one service facade; agents reach the instrument only through them. This page describes the code
as it is built: per package what it owns, its key files, where it is extended and which tests hold it. It is
authoritative together with [safety-model.md](safety-model.md); the plans in [design/](design/README.md) are frozen
rationale. How to work on it: [maintainer.md](maintainer.md).

## Layers (owner deck L1–L8)

| Layer | Responsibility | Code / files |
|---|---|---|
| L1 Physical safety | Interlock, shield box, wiring, compliance, the 42 V / 100 mA code ceiling | station profile, `R-IL-01`, stage S0 |
| L2 GPIB / VISA, WGFMU library | Transport per transaction, every call audited; the simulator | `transport/` |
| L3 Driver | FLEX builders, guarded driver, `OutputGuard`, parsers, module specs | `driver/` |
| L4 Measurement transaction | Lock, transaction, cleanup, fault latch; recipes, kinds, executor; archive | `session/`, `catalog/`, `recipes/`, `archive/` |
| L5 Analysis | Quality, extraction, plots | `analysis/` |
| L6 MCP / CLI | Ten MCP tools and the `b1500` CLI over `B1500Service` | `service/`, `adapters/`, `bringup/` |
| L7 Skills + rules | Rules and tiers; human-owned limits; the three skills | `rules/`, `config/`, `.agents/skills/` |
| L8 Agent | Codex CLI and Claude Code | `AGENTS.md`, `CLAUDE.md`, harness files |

## Dependency direction

```text
adapters → {deploy, bringup, devtools} → service → {catalog, rules, archive, analysis, manuals} → session → driver
→ transport
models: shared leaf, imported by every layer, imports none of them
fsio: file primitives for every layer above models (atomic writes, locked appends, digests); imports only models
and errors
config_yaml: the YAML 1.2 core scalars of config.load_yaml; imports no package module; config_lint: the plausibility
warnings of config check; imports only models
manuals: imports only models, paths and fsio; bringup: imports only service, models and fsio; inside it the chain
station → records → steps → verify → ledger, each module importing only the ones after it (ledger: only models and
fsio)
deploy (the operator path: update, doctor, harness init and the checks they call) and devtools (maintainer tools)
rank with adapters and bringup; deploy never imports devtools or adapters, devtools may import deploy
```

Enforced by tests: the import-layering test over the package (`tests/unit/test_import_layering.py`, the source of
the line above); `analysis` never imports `session`, `driver` or `transport`; only `adapters/mcp_server.py` imports
`fastmcp` (`deploy/` and `devtools/` are exempt: the token counter loads FastMCP apps); only `transport/visa.py`
imports `pyvisa` and only `transport/wgfmu/dll.py` imports `ctypes` and loads `wgfmu.dll`; `WGFMU_` symbols appear
only in `transport/wgfmu/` and the simulator's `transport/sim/wgfmu.py`; only `driver/flex/` holds FLEX mnemonics in
string literals (the simulator, the instrument side, is exempt); only kind `system` calls the `*RST` builder; no
source file exceeds 1,000 lines (`tests/unit/test_layout.py`: split, never exempt); `driver/ops/` is imported only
by the `B1500Driver` facade and the simulator units only by their dispatcher; every text-mode open, read, write and
subprocess names its encoding and Windows-only modules are imported lazily (`tests/unit/test_lint_encoding.py`,
`tests/adapters/test_windows_readiness.py`); importing the CLI or the MCP server loads neither matplotlib nor
`devtools/` (`tests/unit/test_lean_imports.py`); every package, and every module of `catalog/`, imports alone in a
fresh interpreter (`tests/unit/test_fresh_imports.py`); every definition in `src/` is used
(`tests/unit/test_dead_code.py`). Hardware access, library calls or FLEX text added to a recipe, a tool or an
analysis function therefore fail a test.

## Packages (`src/b1500_test_agent/`)

Top of the dependency line first. "Extend" is where a change goes; the steps per kind of change:
[maintainer.md](maintainer.md).

| Package | Owns | Key files | Extend | Tests |
|---|---|---|---|---|
| `adapters/` | The two entry points: the MCP server (exactly ten tools, the shutdown hook on stdin EOF, SIGTERM and exit) and the `b1500` CLI (operator commands; the CLI-only `manual`, `config`, `bringup` groups; the `dev` group imported only when a `dev` command is looked up) | `adapters/mcp_server.py`, `adapters/cli/core.py`, `cli/dev.py`, `cli/manual.py`, `cli/config.py`, `cli/bringup.py`, `adapters/streams.py` | a CLI command calls the service or `deploy`/`devtools`; a new MCP tool is an owner decision (ten tools, `uv run b1500 dev tool-budget`) | `tests/adapters/test_mcp_server.py`, `test_mcp_shutdown_hook.py`, `test_parity.py`, `test_human_only_terminal.py` |
| `deploy/` | The operator path, never importing `devtools` or `adapters`: `update`, `doctor`, `harness init`, the harness versions and the checks they share | `deploy/update.py`, `doctor.py`, `harness.py` (render and check harness configs and permission files), `harness_versions.py` (`HarnessName`, the `HarnessProfile` table `PROFILES`, `validated.yaml`), `mcp_smoke.py`, `budget.py`, `sync_harness.py`, `trust.py` | a doctor check is a function returning a `DoctorCheck`, listed in `run_doctor`; a per-harness fact that is data is a `HarnessProfile` field | `tests/adapters/test_update.py`, `test_harness.py`, `test_harness_profile.py`, `test_hook_integrity.py`, `test_windows_readiness.py` |
| `devtools/` | Maintainer tools only: the gate and the generators, recipe-check, lint-skills, coverage, the acceptance runner, harness qualification, debug cases, the simulator console | `devtools/gate.py` (`steps(tier)`: `CORE_CHECKS`, `CHECKS`, `FULL_TESTS`; `regen`), `tests/core.txt` (the core tier's tests: the every-OS part Windows runs, then the macOS-only part), `coverage.py` (`MODULES`, `MODULE_RULES`, `MODES`), `recipe_check.py`, `harness_qualify.py`, `cases.py`, `sim_console.py`, `skills/` (`lint.py` and one module per check, `index.py`, `questions.py`), `acceptance/` (`runner.py`, `graders.py`, `selection.py`, `transcripts.py`, `contract.py`, `infra.py`) | a gate step is a `gate.steps()` entry (a check in `CHECKS`, also in `CORE_CHECKS` when the push-time tier needs it); a core test is a `tests/core.txt` line; a generated file joins `gate.regen` and its `--check` the checks; a lint rule is a check in `devtools/skills/` with a case under `tests/fixtures/skills/` | `tests/adapters/test_gate.py`, `test_ci_workflow.py`, `test_cli_recipe_check.py`, `tests/integration/test_coverage.py`, `tests/skills/`, `tests/acceptance/` (offline) |
| `bringup/` | Hardware bring-up helpers: the station proposal, records and fixtures from hardware runs, the step sequence and its hash-chained ledger (written only by the CLI under a `filelock` lock) | `bringup/station.py` (`propose_station`, `bringup_status`), `records.py` (`capture`, `record`), `steps.py` (`next`, `done`, `check`), `verify.py` (one verifier per verify kind), `ledger.py`; data: `.agents/skills/b1500-bringup/steps.yaml` | a step is a `steps.yaml` row using an existing verify kind; a new verify kind is a verifier in `verify.py` | `tests/integration/test_bringup_steps.py`, `test_bringup_evidence.py`, `-m rehearsal`, `tests/acceptance/test_s17_bringup.py` |
| `service/` | `B1500Service`: one method per MCP tool; reloads changed configuration, audits every call, never raises to the adapters; the human-only `B1500Admin` | `service/core.py` (plumbing, `list_recipes`, `validate_plan`), `status.py`, `runs.py` (`list_runs`, `get_run`, `analyze_run`, `annotate_run`), `shutdown.py` (`safe_shutdown`), `probe.py` (read-only probe), `evidence.py` (the bring-up helpers' window on archive and parsers), `common.py` | a tool's behaviour changes here; results are models in `models/results.py` within the response budget | `tests/integration/test_service_vertical.py`, `test_shutdown_paths.py`, `test_station_status_interrupted.py`, `tests/adapters/test_response_budget.py` |
| `catalog/` | Recipes to plans to runs: the recipe registry, the planner (envelope, estimate, FLEX preview, stored plan), the executor (admission, transaction, sync and async runs, finishing) and the 14 measurement kinds | `catalog/schema.py`, `registry.py` (`RecipeRegistry`), `planner.py`, `executor.py`, `admission.py` (stored plan, staleness, fresh rules, consent binding), `finishing.py` (`run.json`, table, quality, analyses, manifest), `running.py` (the running run, `stop_runs`, orphan finalization), `blocks.py` (guarded blocks of the composite kinds), `kinds/` (`default_kinds()`), `waveforms.py`, `fast_bti.py`, `ferro_waveforms.py`, `files.py`, `corrections.py` | a recipe is a YAML file under `recipes/`; a kind is a module in `catalog/kinds/` registered in `default_kinds()` | `tests/unit/test_catalog_registry.py`, `tests/integration/test_recipes_mosfet.py` (and the other `sim_truth` files), `test_executor_recipes.py`, `test_plan_goldens.py`, `tests/visa_loop/test_recipes.py` |
| `rules/` | The rule registry and engine, the built-in rules, tiers, the code ceiling and the plan summary the human approves | `rules/engine.py` (`RulesEngine`, `rule`), `tiers.py` (`plan_summary`), `builtin/` (`core`, `limits`, `run`, `pulse`, `route`, `cmu`, imported in this order = finding order) | a rule is a decorated function in `rules/builtin/`; its row in [safety-model.md](safety-model.md) and in `MODULE_RULES` | `tests/unit/test_rules_builtin.py`, `test_rules_engine.py`, `test_tiers.py`, `test_summary_information.py`, `tests/safety/test_refusals_open_no_bus.py` |
| `archive/` | Run folders: manifest (with the table's row count), `audit.jsonl`, `index.jsonl`, notes, the sha256 of every file; the MFCMU correction store | `archive/store.py`, `runfiles.py` (`run.json`, `progress.json`, `partial.csv`, raw WGFMU blocks), `audit.py`, `corrections.py` | a run file gets its writer in `runfiles.py` (atomic, through `fsio`) | `tests/unit/test_archive_store.py`, `tests/integration/test_archive_robustness.py`, `test_archive_concurrency.py`, `test_stored_run_compat.py` |
| `analysis/` | `load_run`, quality classification, extraction methods, two-run methods, plots (matplotlib imported by the first figure) | `analysis/registry.py` (`ANALYSIS_METHODS`, the recipe lists per method), `dataset.py`, `quality.py`, `common.py` (shared fit rules, among them `max_limited_fraction_in_fit`), one module per method family, `plots.py`; nested `AGENTS.md` | a method is a function plus an `AnalysisMethod` entry; a new recipe served by existing methods is its id in the method's recipe list | `tests/unit/test_analysis_registry.py`, `test_analysis_null_cases.py`, `test_analysis_limited_fraction.py`, `tests/integration/test_data_goldens.py` |
| `manuals/` | The manual corpus: catalog, build, search, page, toc, status; the extract fallback | `manuals/catalog.py`, `build.py`, `search.py`; data `references/manuals/` ([manuals.md](manuals.md)) | a new edition: catalog entry, rebuild ([maintainer.md](maintainer.md) upkeep) | `tests/unit/test_manuals_search.py`, `test_manuals_build.py`, `tests/adapters/test_cli_manual.py`, `tests/skills/test_citations.py` |
| `session/` | The safety core of a run: lock, transaction, cleanup, fault latch, in-flight marker, abort file, run control | `session/session.py` (bus per transaction and snapshot), `transaction.py` (lifecycle), `cleanup.py` (`run_cleanup`: abort, SPGU stop, WGFMU safe state, zero, routes to rest, disconnect, verify), `inflight.py` (one marker per resource, the finalize record), `fault.py` (`FaultLatch`), `lock.py`, `abort.py`, `runner.py` (`RunControl`, `Runner`), `routes.py`, `raw_capture.py`, `wgfmu_phase.py`, `wgfmu_live.py` | a family's stop, zero and verification step in `cleanup.py`; never pluggable | `tests/safety/` (`test_global_matrix.py`, `test_fault_latch.py`, `test_async_matrix.py`, `test_fail_closed_exit.py`), `tests/unit/test_session.py` |
| `driver/` | FLEX builders (the only FLEX text), the guarded `B1500Driver`, `WgfmuDriver`, `OutputGuard`, parsers, discovery, error decoding, module specs | `driver/flex/` (per family), `ops/` (per-family mixins of `B1500Driver` in `b1500.py`), `guard.py`, `parser.py`, `cmu_data.py`, `sampling.py`, `search.py`, `qscv.py`, `discovery.py`, `errors.py`, `modules.py`, `wgfmu.py`; nested `AGENTS.md` | a FLEX command is a builder in `driver/flex/<family>.py` citing its PG page plus an `ops/` method that passes the guard | `tests/unit/test_driver_flex.py`, `test_driver_guard.py`, `test_parser.py`, `test_lint_flex_literals.py`, `tests/fixtures/flex/` |
| `transport/` | Byte transport per transaction (open, exclusive lock, close), audit of every I/O, the bus factory (never visa implicitly), the read-only link of the probe; the WGFMU library protocol and its only `ctypes` binding | `transport/base.py`, `audit.py`, `visa.py`, `factory.py` (`make_bus`), `readonly.py`, `wgfmu/api.py`, `wgfmu/audit.py`, `wgfmu/dll.py`; nested `AGENTS.md` in `wgfmu/` | a vendor library: a protocol, an audited wrapper, its binding (module family step 6) | `tests/visa_loop/test_transport.py`, `tests/wgfmu_abi/`, `tests/unit/test_lint_pyvisa.py`, `test_lint_ctypes.py` |
| `transport/sim/` | The simulator of the whole station: a FLEX state machine over per-family units, device models, the WGFMU library on the same instrument, faults, one mainframe per resource across scenarios | `transport/sim/instrument.py` (dispatcher), `units/`, `devices/` (`circuit.py`: `build_device`), `wgfmu.py` (+ `wgfmu_engine.py`, `wgfmu_checks.py`, `wgfmu_extras.py`, `wgfmu_bulk.py`), `state.py`, `faults.py`, `flex.py`, `format.py` | a device model in `transport/sim/devices/`; a fault in `models.sim.FAULT_KINDS` and `faults.py`; a scenario in `config/sim/scenarios/` | `tests/sim/`, `tests/unit/test_sim_truth_coverage.py`, `tests/sim/test_terminal_oracle.py` |
| `models/` | Pydantic models of every data object | `models/common.py`, `station.py`, `routing.py`, `pads.py`, `policy.py`, `recipe.py`, `plan.py`, `run.py`, `sources.py`, `results.py`, `validation.py`, `sim.py`, `sim_devices.py` | a data object is a model here (leaf: imports no package module) | `tests/unit/test_models_plan_run.py`, `test_models_station_policy.py`, `test_station_validation.py` |
| root modules | Configuration loading and resolution, YAML reading, configuration warnings, file primitives, paths, errors | `config.py` (`ConfigLoader`, `ConfigBundle`), `config_yaml.py`, `config_lint.py`, `fsio.py`, `paths.py`, `errors.py` | a configuration file is a model plus a loader entry; a warning goes to `config_lint.py` | `tests/unit/test_config.py`, `test_config_robustness.py`, `test_fsio.py`, `test_paths.py` |

Outside the package: `recipes/` ([recipes/README.md](../recipes/README.md)), `config/`
([config/README.md](../config/README.md)), `.agents/skills/` (canonical skills, copied to `.claude/skills/`),
`references/manuals/` (manual catalog, committed page corpus, structured extracts; read-only), `references/driver-map/`
(frozen legacy taxonomy mapped onto the driver), `validation/hw/` (reviewed hardware records, the only evidence for
`hw_validated`), `scripts/` (WGFMU signature table generator, the Claude Code guard hook) and `tests/`
([tests/README.md](../tests/README.md)).

## Adding a module family

A family's work touches its own files plus a few append-only registries; the tests named fail until a step is
done, and `uv run b1500 dev coverage --check` lists what the module still misses. A new family is a scope decision
first (a plan in [design/](design/README.md)).

1. **Station model.** The module type in `models/station.py` (`ModuleType`, `MODULE_TYPE_BY_MODEL` for its `UNT?`
   model numbers, `MODULE_FAMILY` when it measures), a switch accessory in `models/routing.py` (`SwitchKind`,
   `SWITCH_STATES`, `SWITCH_INPUTS`, the station validation of its inputs), a recipe family in `models/recipe.py`
   (`RecipeFamily`; new role functions in `RoleFunction`), its points limit in `models/policy.py` (`PointLimits`)
   and soft bands in `config/policy.example.yaml`, never above the code ceiling.
2. **Module spec.** A row in `driver/modules.py` (each value citing its manual page) that R-LIM-01 and the guard
   read; discovery in `driver/discovery.py` (`UNT?`, `LOP?` codes); error codes in `driver/errors.py`.
3. **FLEX builders.** `driver/flex/<family>.py`: pure builders, each docstring citing `PG p<pdf> (<printed>)`
   (citation lint); re-exported in `driver/flex/__init__.py`; the module in `FAMILY_MODULES` of
   `tests/unit/test_driver_flex.py`; golden strings under `tests/fixtures/flex/<family>/`.
4. **Driver mixin.** `driver/ops/<family>.py`: a `DriverBase` mixin whose source-like methods pass the `OutputGuard`
   first (a new kind of output gets its own check in `driver/guard.py`, as `check_pulse`, `check_ac`, `check_route`
   and `check_waveform` did), added to the bases of `B1500Driver` in `driver/b1500.py`; the read-only queries the
   probe and the cleanup need.
5. **Simulator.** `transport/sim/units/<family>.py`: `@handles("<MNEMONIC>")` handlers (and `@learns(<type>)` for its
   `*LRN?` groups) and a settings reset; added to the bases of `SimInstrument`, its reset called from
   `_reset_settings`, its mnemonics in `flex.SUPPORTED` (`tests/sim/test_units.py`), its unsafe states in
   `SimInstrument.unsafe_reasons` (the simulator's cleanup verification). Device physics in
   `transport/sim/devices/<model>.py` and `build_device`; faults in `models.sim.FAULT_KINDS` and
   `transport/sim/faults.py`; a scenario `config/sim/scenarios/<device>_<feature>.yaml`.
6. **A module reached through a vendor library** (as the WGFMU): a protocol in `transport/<family>/api.py`, an
   audited wrapper, the simulator's implementation on the same instrument, the binding (the only `ctypes` module),
   a field of `Bus` set by `make_bus`, a transaction phase that owns the library session (`session/wgfmu_phase.py`),
   a `doctor` check of the installed library and fake-ABI tests (`tests/wgfmu_abi/`).
7. **Transaction, recovery and probe.** The family's stop, zero and verification in the cleanup
   (`session/cleanup.py`, `run_cleanup`: abort, SPGU stop, WGFMU safe state, zero, switches to rest, disconnect,
   verify), also run by `safe_shutdown` and the in-flight recovery on every mainframe that has the module; the
   `LiveState` fields its rules read (`models/station.py`); its read-only checks in the probe (`service/probe.py`)
   and, for state the human records, in `deploy/doctor.py`.
8. **Rules.** `rules/builtin/<family>.py`, imported in `rules/builtin/__init__.py` at its place in the table (import
   order = registration order = finding order), thresholds only from the policy, the DUT profile or the module spec;
   its row in [safety-model.md](safety-model.md) and in `MODULE_RULES` of `devtools/coverage.py`; new confirmation
   reasons in `ConfirmReason` (`models/common.py`) and the plan summary (`rules/tiers.py`).
9. **Kind and recipes.** A kind in `catalog/kinds/<family>_<shape>.py` registered in `default_kinds()`
   (`catalog/kinds/__init__.py`) with its compiled envelope, routes per phase, source plan, estimate and checkpoints
   (long kinds: `tx.checkpoint` per segment, `tx.check_abort` at least once a second); recipes in
   `recipes/<prefix>/<name>.yaml`; analyses in `ANALYSIS_METHODS` (`analysis/registry.py`) with their family tags. A
   recipe is `sim_validated` only with an integration test against model truth marked
   `@pytest.mark.sim_truth("<recipe id>")` (`tests/unit/test_sim_truth_coverage.py`); `hw_validated` counts only with
   its reviewed record in `validation/hw/` whose digest matches the recipe file (`recipe-check`, and R-REC-01 at run
   time: `RecipeRegistry.hw_record`).
10. **Skills.** A card folder `.agents/skills/b1500-test/cards/<family>/` (frontmatter, the ten sections, an example
    plan per card that lint validates), a family row in the entry skill's router, a knowledge file, runbooks in
    `b1500-debug`, the family's bring-up stage file and its steps in `steps.yaml` (a new stage also needs
    `models/validation.py` `STAGES` and an `hw_l<n>` marker); then `uv run b1500 dev regen` and
    `uv run b1500 dev lint-skills`.
11. **Coverage and examples.** The module row in `MODULES`, its rules in `MODULE_RULES` and its modes in `MODES`
    (`devtools/coverage.py`); the module in `config/station.example.yaml` (unproven wiring `null`, `certainty:
    unverified`), example pin maps and DUT profiles with the `pulse`/`ac` envelopes its terminals need.
12. **Safety and visa-loop rows.** A body per family path of each new kind in `tests/support/global_matrix.py`
    (`BODIES`; the matrix test fails while a registered kind has none), a visa-loop run case per new recipe
    (`tests/support/visa_cases.py` collects them), a pytest marker `<family>` in `pyproject.toml` on the family's test
    files, and `tags: [<family>]` on the acceptance scenarios that exercise it.

## A measurement, end to end

1. **Plan.** `validate_plan` resolves the recipe and parameters, binds roles to channels through the pin map,
   compiles the envelope, estimate and exact FLEX preview, evaluates the plan-phase rules and stores a frozen
   `PlanRecord` whose id is derived from its hash. It returns the tier and the one-line summary. No source command is
   sent.
2. **Run.** `run_plan` / `run_confirmed_plan` reload the plan, re-check tier and summary without I/O, write the run's
   start record `run.json` (plan, tier, summary and consent as approved, configuration file hashes), then open a
   transaction: fault-latch check, lock, in-flight marker, live-state rules (identity and
   inventory into `run.json`), guarded acquisition. A plan longer than `run_limits.max_sync_run_s` runs
   asynchronously: the call returns `running` once the transaction holds the instrument, a worker thread runs the
   kind, which reports progress (`progress.json`, `partial.csv`) at its checkpoints, and `safe_shutdown` from any
   process stops it at the next checkpoint (abort file).
3. **Cleanup.** Whatever happens (exceptions, interrupts, a cancel) the transaction aborts if needed, stops an active
   SPGU output, brings the WGFMU to its safe state, zeroes, returns every declared switch to rest, disconnects,
   drains errors and verifies outputs off and switches at rest (`LOP?` with its positive control on hardware); if
   that cannot be verified the fault latch is set and every sourcing path refuses until a human clears it after a
   verified `safe_shutdown`.
4. **Archive and analyze.** Raw blocks are stored even on failure; table, quality report and default analyses go to
   the run folder, which only the server writes, and the manifest is built from `run.json`. A finalize record in
   `data/state/` keeps a run whose process ends before its archive until the next run, `safe_shutdown` or
   `list_runs` archives it `aborted`. Run files are published whole or not at all; `analyze_run` refuses a table
   shorter than the manifest's row count and names the outcome of a run that did not complete.

## Files and configuration

Everything lives in the clone: `.venv/` (uv), `data/runs/` and `data/state/` (server-written archive, plans, locks,
fault latch, in-flight markers, simulator state, correction records, step ledger), `config/local/` (live
configuration, edited by a human only) and `work/` (agent scratch, ad-hoc waveform CSVs in `work/waveforms/`, bring-up
proposals and drafts in `work/bringup/`); all four are gitignored. Configuration resolves `B1500_CONFIG_DIR` (tests
and the acceptance runner) → `config/local/<file>` → `config/<file>.example.yaml`; the visa backend never reads
examples. `b1500 config check` validates the whole bundle; each file with its model, how a file that does not load
is handled and the warnings: [config/README.md](../config/README.md).

- **Switches** (`models/routing.py`): selectors, SCUU, ASU and RSUs with `present`, `certainty`, `ports` (inputs per
  resource, `null` = unknown) and a `rest` state, validated against the modules that can feed each input
  ([config/README.md](../config/README.md)).
- **Binding**: a role reaches a switch output through the route `(switch, output, state = its resource)`; the planner
  binds it to the channel recorded on that input (none while `null`); only kinds that set the route can use it.
- **Corrections**: `station.yaml#corrections.<MFCMU alias>.load` holds the static load-standard reference; correction
  records are server state under `data/state/corrections/<alias>.json` (`archive/corrections.py`).
- **`file` parameters**: a CSV in `recipes/waveforms/` (committed) or `work/waveforms/` (ad-hoc, always
  `adhoc_recipe`), at most 1 MiB; its sha256 joins the plan and every run re-checks it.

## Agent integration

`AGENTS.md` is the canonical agent instruction file (Codex reads it; Claude Code reads `CLAUDE.md`, which imports
it); nested `AGENTS.md`/`CLAUDE.md` pairs in `driver/`, `analysis/` and `transport/wgfmu/` hold layer rules. The three
skills (`b1500-test` with cards and knowledge, `b1500-debug` with runbooks and debug cases, `b1500-bringup` with the
stage files and `steps.yaml`) are canonical in `.agents/skills/` and copied to `.claude/skills/` by
`uv run b1500 dev sync-harness`; the always-loaded text stays within 2,500 tokens. The machine-specific harness
configs (`.codex/config.toml`, `.mcp.json`) are generated by `b1500 harness init` from `config/harness/`; both start
`uv run --frozen --project <clone> b1500-mcp`. `run_confirmed_plan` always asks the human (Codex `prompt`, Claude
Code `ask`), `run_plan` and `safe_shutdown` never do. The permission files, the guard hook (run as
`python -I -B -S`, compared with the committed one by `harness init --check`, `doctor` and `update`) and the
human-only commands' own terminal check are described in [safety-model.md](safety-model.md) and
[deployment-windows.md](deployment-windows.md) §"Harness permissions".
