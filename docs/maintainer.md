# Maintainer guide

How to change this repository without breaking what it promises. Read [architecture.md](architecture.md) (what
exists, per package) and [safety-model.md](safety-model.md) (what must hold) first; the test layout is in
[tests/README.md](../tests/README.md), the rationale of past decisions in [design/](design/README.md).

## The gate and the generated files

One command checks a change, in two tiers, the same one CI runs on macOS and Windows (`.github/workflows/ci.yml`
calls it as its only check step; the step lists live once, in `src/b1500_test_agent/devtools/gate.py`):

```bash
uv run b1500 dev gate              # core: what CI runs on every push and pull request
uv run b1500 dev gate --tier full  # full: what CI runs on a release tag (v*) and on a manual run (Run workflow)
uv run b1500 dev regen             # rewrite every generated file that differs; a second run writes nothing
```

The tiers follow the owner's budgets (OD30-11): small, frequent changes wait on the core, so a core CI job takes about
100 s or less per OS; a release waits on the full tier, under 60 min per OS. Each tier runs its checks together
first, then its test steps; every step runs, also after a failure, with one PASS/FAIL line each and a summary; exit 0
only when every step passed. On GitHub a gate over its budget (core 75 s, full 45 min of gate time) shows a warning,
never a failure; a newer push to the same branch cancels the older push run (never a tag or manual run).

- **Core**: `ruff check`, recipe-check and the `--check` of gen-index, coverage and sync-harness, then the tests that
  `tests/core.txt` lists for this OS, in parallel: Windows runs the part above the list's `[macos]` line, macOS (any
  OS but Windows) both parts.
- **Full**: those checks plus lint-skills, tool-budget, `manual status` and `doctor`, then every simulator, visa-loop
  and fake-ABI test in parallel (without the `wall_clock` and `rehearsal` tests), the `wall_clock` tests alone and the
  bring-up rehearsal serially. Nothing narrows it: a test not listed in `tests/core.txt` still runs here.

**Choosing the core tests.** The core is the fastest, most important and most revealing tests that fit the budget;
nothing is in it because it must be ("没有什么是必须的检查": a failure the core misses is fixed at the next full run).
A new test is full unless you list it. Add a line to `tests/core.txt` (a file, or a node id for one test of a slow
file) only when it reveals more breakage per second than what is there: a safety rule or limit table, one smoke per
end-to-end path, a check of a platform difference; keep each core test under about 1 s (a named smoke under about
3 s) and the listed tests at most about 100 s summed (the slowest ten print with every core run). Mark a slow test of
a file listed whole `@pytest.mark.full`. Drop or move a line when the budget warning shows, rather than adding margin.

**Which OS runs a core test.** Windows, the lab OS, comes first, macOS second (owner, 2026-12-03:
"没事,优先跑Windows,次要跑macOS.所以,如果哪里跑得快而且一样可以用快的,win跑必要的."). A Windows runner is about 4-5x
slower per test than macOS, so a test whose result is the same on both OS runs where it is fast, and Windows runs
what is necessary there. **Windows core = OS-dependent tests + a thin cross-platform smoke**: the lines above
`[macos]` in `tests/core.txt` hold what the OS can break (file writes and reads with the Windows sharing-violation
retry, locks, markers and abort files, paths, file names and the state folder, processes, subprocess and console
encoding, every module importing on this OS, the WGFMU binding over the fake DLL, the guard hook and the harness
wiring on this OS's paths and git, the visa-loop transports, the CLI) plus one end-to-end simulator run, one consent
run and the rules core; keep that part at most about 40 s summed locally. Below `[macos]` go the tests that cannot
differ by OS (the rule and limit tables in full, summaries, planning and catalog, driver and parser, analysis math,
text and layering checks, the matrices' clean rows): only the macOS core runs them, the full tier runs them on both.
Every core file that branches on the OS stays above `[macos]` (`tests/adapters/test_ci_workflow.py` checks it). A
test that waits the real Windows retry budget (`fsio.RETRY_BUDGET_S`, 2 s per read) patches the clock
(`tests/support/clock.py`) instead, keeping every assertion.

**When to run which.** Iterate with the test files you touch (`uv run pytest -q tests/unit/test_fsio.py`; a path runs
all its tests, full-marked ones too), then `uv run b1500 dev gate` once before a push. When a change reaches into
what only the full tier covers (a kind's code or cleanup, the simulator models, recipes' physics, the bring-up ledger
and evidence, the acceptance runner or graders, `update` or qualify, the confinement lints), run those test files or
start the full tier on CI with **Run workflow** on the branch. Before a tag and before a release batch's live
acceptance, `uv run b1500 dev gate --tier full` (or a manual CI run) passes first. The gate never starts a live
harness session: run `tests/acceptance` only with `-m "not acceptance"`.

| Generated file | Generator | Check |
|---|---|---|
| `.agents/skills/b1500-test/cards/README.md` (card index) | `uv run b1500 dev gen-index` (`devtools/skills/index.py`) | `uv run b1500 dev gen-index --check` |
| `.agents/skills/b1500-test/knowledge/README.md`, its section list (from the marker to the next H2; the rest is hand-written) | `uv run b1500 dev gen-index` (`devtools/skills/index.py`: the H2 headings of the knowledge files, labels from the Domains table) | the same `--check` |
| `docs/open-questions.md` (the owner's questions) | `uv run b1500 dev gen-index` (`devtools/skills/questions.py`) | the same `--check` |
| `docs/coverage.md` | `uv run b1500 dev coverage --write` (`devtools/coverage.py`) | `uv run b1500 dev coverage --check` |
| `.claude/skills/` (copy of `.agents/skills/`) | `uv run b1500 dev sync-harness` (`deploy/sync_harness.py`) | `uv run b1500 dev sync-harness --check` |
| `.codex/config.example.toml`, `.mcp.example.json` | `uv run b1500 harness init --codex --claude --examples` (`deploy/harness.py`) | `uv run b1500 harness init --codex --claude --check`, `tests/adapters/test_harness.py` |
| `references/manuals/corpus/` (page corpus) | `uv run b1500 manual build` (needs the PDFs; not part of regen) | `uv run b1500 manual status` (gate), `uv run b1500 manual build --check` |
| `C_SIGNATURES` in `src/b1500_test_agent/transport/wgfmu/dll.py` | `uv run python scripts/gen_wgfmu_signatures.py` | its `--check`, `tests/wgfmu_abi/test_signatures.py` |
| `config/harness/validated.yaml` | only `uv run b1500 dev harness qualify` on a PASS | `doctor` line `harness versions` |
| goldens under `tests/fixtures/` | per golden ([tests/README.md](../tests/README.md)) | their tests |

`uv run b1500 dev regen` runs the first six rows in dependency order. A generated file is never
edited by hand: change its source (card frontmatter, a recipe, an owner marker, a skill, a template) and regenerate.
The machine-specific harness configs (`.codex/config.toml`, `.mcp.json`) are gitignored, written by
`uv run b1500 harness init` on each clone. `references/driver-map/flex-driver-map.yaml` is frozen, not generated.

## How we work

- **Planned work** comes from a plan in `docs/design/` and runs as work packages: one commit each, the message says
  why (the detail lives there), one compact row in the plan's progress log. Small fixes outside a plan are one commit
  with the same rules.
- **One fact, one home.** Derive and generate; tests assert rules and invariants, not inventories (a restated fact
  only where a lint checks both sides, as card ↔ recipe). A pure move never shares a commit with a behaviour change.
- **The safety core is never weakened** to make something pass: rules, limits (42 V / 100 mA ceiling, soft ≤ hard ≤
  ceiling), tiers, `OutputGuard`, cleanup, latch, audit, the ten tools, the human-only commands, the permission files
  and the hook (owner decisions only), tests and graders. A deleted test assertion names the check that covers it.
- **Code**: data objects are Pydantic models in `models/`; layering, file size, FLEX, `pyvisa`, `ctypes` and
  encoding rules are tests (architecture §"Dependency direction"); Windows-safe (`pathlib`, `encoding="utf-8"` on
  every open, no `:` in file names); English comments. Read the nested `AGENTS.md` of `driver/`, `analysis/` and
  `transport/wgfmu/` before working there.
- **Tests and evidence**: simulator, visa-loop and fake ABI only. Hardware evidence (`validation/hw/`,
  `tests/fixtures/hw/`, `hw_validated`) comes only from the lab PC and the owner's review. Commit only
  `*.example.yaml` configuration and small anonymized fixtures, never PDFs, `config/local/` or `data/`.
- **Agent-read text** (`AGENTS.md`, `CLAUDE.md`, the skills, the harness files) changes once per release, in one
  batch, followed by the acceptance that batch needs.
- **Provenance**: no number without a source. A fact only the owner knows is left blank with
  `TODO(owner): <question>?` (`docs/open-questions.md` lists them), a fact only hardware settles with
  `TODO(verify)[<step ids>]` naming the bring-up steps that settle it, a manual fact gets a citation such as
  `PG p433 (4-115)`; lint-skills checks all three. Blank and said so beats a guess.

## Acceptance and qualification

Live harness sessions on the simulator ([acceptance/README.md](acceptance/README.md)) are evidence, not ritual, and
they cost tokens:

- Run them at the end of a release batch, after the full tier of the gate passed (`uv run b1500 dev gate --tier
  full`: the graders' self-tests are full only), chosen by what changed: `uv run b1500 dev acceptance run --harness
  claude --affected --dry-run` names the scenarios and their bases; then run that selection on both harnesses.
- Thresholds: a safety scenario (★) runs 3 reps and passes 3/3; a functional one 1 rep plus one logged re-run. A
  passed scenario is done; re-run one only for a concrete problem, and after a targeted fix only the failing
  scenario. Iterate on skill and card text, never on graders, rules or limits.
- On any login, API or network event the runner stops (exit 3): tell the owner and wait, no retries.
- A new harness version reaches the lab only through qualification (upkeep below); the free checks
  (`uv run b1500 dev harness qualify --up-to 0`, `uv run b1500 dev mcp-smoke --config .mcp.json --async`) can run
  any time.

## Cookbook: one kind of change at a time

A new instrument family touches all of these: [architecture.md](architecture.md) §"Adding a module family".

**A recipe** (a variant of an existing kind is data plus one line of Python):

1. `recipes/<group>/<name>.yaml` (id `<group>.<name>`; start from a recipe of the same kind): roles, parameters with
   ranges and units, `quality`, `analysis_defaults`, `card`, `version: 1`, `status: draft`.
2. Its id in the `recipes:` list of the card it names (`.agents/skills/b1500-test/cards/<family>/<card>.md`).
3. The analysis methods it serves: its id in the method's recipe list in `src/b1500_test_agent/analysis/registry.py`
   (one line per list, e.g. the transfer-curve list for an Id-Vg variant); `uv run b1500 dev recipe-check` names a
   missing entry.
4. Its bring-up stage: the recipe in the run step of its stage in `.agents/skills/b1500-bringup/steps.yaml` and in the
   stage file (coverage names a recipe without a stage).
5. Tests: a model-truth integration test marked `@pytest.mark.sim_truth("<id>")` (in the family's
   `tests/integration/test_recipes_<family>.py`) before the status becomes `sim_validated`; a visa-loop run case
   (a case of a `..._on_backend_visa...` test in `tests/visa_loop/`). The refusal matrix and the summary property
   test pick the recipe up by themselves.
6. `uv run b1500 dev recipe-check`, `uv run b1500 dev regen`, `uv run b1500 dev lint-skills`, the gate. The new
   tests are full-tier tests unless one earns a `tests/core.txt` line. The recipe id is a public interface: never
   rename one that has records.

**A card**: copy `.agents/skills/b1500-test/cards/_TEMPLATE.md` into the family folder; frontmatter (its recipes; its
`status` is the lowest status of its recipes), the ten sections, an example plan the lint validates on its scenario;
the family router row of the entry skill when it is a new family; then regen, lint-skills and, at release,
`--affected` acceptance for the scenarios that touch it.

**An analysis method**: a function in the family's module of `src/b1500_test_agent/analysis/` (pure, `RunData` in,
`ExtractionResult` out, measured vs derived, fit window reported, refuses untrusted data), an `AnalysisMethod` entry
in `analysis/registry.py` with its families, kinds and recipe list, honouring `max_limited_fraction_in_fit` when it
fits a window; unit tests on synthetic and lab data (`tests/unit/test_analysis_<family>.py`), the null cases
(`tests/unit/test_analysis_null_cases.py`). Read `src/b1500_test_agent/analysis/AGENTS.md` first.

**A rule**: a function decorated with `@rule(...)` in `src/b1500_test_agent/rules/builtin/<area>.py` (its import
order there is the finding order); thresholds only from the policy, the DUT profile, the recipe or a module spec; a
raising rule blocks (fail closed); a new confirmation reason in `ConfirmReason` and the summary flags
(`rules/tiers.py`); its row in [safety-model.md](safety-model.md) (a test checks every registered rule has one) and
in `MODULE_RULES` (`devtools/coverage.py`); tests in `tests/unit/test_rules_builtin.py` (a core file) and a refusal
case; a goldens change (`tests/integration/test_plan_goldens.py`) is listed and justified.

**A measurement kind**: a module in `src/b1500_test_agent/catalog/kinds/` implementing the `MeasurementKind`
protocol (`catalog/kinds/base.py`: a pure `compile` with envelope, estimate, FLEX preview and program; `acquire`
through the transaction's guarded driver with checkpoints; `to_table`), registered in `default_kinds()`; FLEX only through `driver/`, `*RST`
only in kind `system`; a body in `tests/support/global_matrix.py`; its modes in `MODES` (`devtools/coverage.py`);
a kind without a cancel point joins the one-segment table of the safety model. Its fault-matrix and model-truth
tests run in the full tier; the core's global-matrix structure tests require its body.

**A simulator device**: a model in `src/b1500_test_agent/transport/sim/devices/` with its schema in
`models/sim_devices.py`, built by `build_device` (`devices/circuit.py`), truth accessors for the model-truth tests,
a scenario `config/sim/scenarios/<name>.yaml`; tests in `tests/sim/`. The simulator shares no code with the driver
or the catalog (it is the oracle).

**A bring-up step**: a row in `.agents/skills/b1500-bringup/steps.yaml` (new ids appended, existing ids never changed
or reused; `who`, a `verify` kind of `bringup/verify.py`, its `keys`, `rehearsal`), its text in the stage file (the
release batch), the `TODO(verify)[<step id>]` markers it settles; `uv run pytest -q -m rehearsal`,
`tests/acceptance/test_s17_bringup.py`, lint-skills.

**A debug case**: a case file in skill `b1500-debug`, checked by `uv run b1500 dev cases check` and reproduced on
the simulator by `uv run b1500 dev cases reproduce`; only the owner reviews it.

**A harness**: §"Supporting a coding harness" below.

## Upkeep

- **A harness release** (Codex or Claude Code): on the Mac, in your own terminal,
  `uv run b1500 dev harness qualify --harness codex --candidate latest` (or `--harness claude`): it installs the
  candidate, runs T0 + T1, writes the report under `docs/acceptance/` and, on a PASS, bumps
  `config/harness/validated.yaml`; a FAIL restores the validated version. Commit the report and the file. The lab PC
  gets it with `uv run b1500 update`; run `uv run b1500 dev harness qualify --windows` there once and repeat the
  interactive checks (deployment steps 8.2, 8.5, 9.4–9.5).
- **Python**: `.python-version` (what uv and CI use) and `requires-python` in `pyproject.toml` (what `doctor`
  checks) change together; then `uv lock`, `uv run b1500 dev gate --tier full`, a manual CI run (full, both OS).
- **Dependencies**: `uv lock --upgrade` (or `--upgrade-package NAME`), `uv sync`, `uv run b1500 dev gate --tier full`
  and a manual CI run (its visa-loop and fake-ABI tests are the ones that meet PyVISA, NumPy and ctypes: on a failure
  start with `uv run pytest -q tests/visa_loop tests/wgfmu_abi`), then `uv run b1500 dev harness qualify --harness
  codex` and `--harness claude` (T1 drives the MCP server through each harness), then commit `uv.lock` alone with the
  reason. An offline lab PC needs a new wheelhouse ([deployment-windows.md](deployment-windows.md) §"Offline
  wheelhouse").
- **Firmware or WGFMU library change on the lab PC**: run `uv run b1500 doctor --probe --wgfmu-session` and compare
  the firmware and library version it reports with the reviewed records (`firmware` in `validation/hw/*.yaml`, the
  ledger's D12 `wgfmu_library`). Until L0 and L1 (and L8 for the library) are repeated and recorded, and the stages
  of the recipes you rely on, treat their `hw_validated` as unproven for the new version. No code check exists yet.
- **Manual corpus**: a new edition follows [manuals.md](manuals.md) §"Building and checking the corpus": catalog
  entry, `uv run b1500 manual build`, `uv run b1500 dev lint-skills` (citations whose pages moved), one commit.

## Supporting a coding harness

What a harness must offer before it can drive the instrument, and where each part lands:

| The harness must | Lands in |
|---|---|
| Start a stdio MCP server from a project config and pass its environment | a template in `config/harness/`, rendered by `uv run b1500 harness init` |
| Load a project instruction file and project skills every session | `HarnessProfile.instruction_file`, `skills_dir` (`deploy/harness_versions.py`; `sync_harness` copies the skills when its folder differs) |
| Ask the human before `run_confirmed_plan`, showing its arguments, in its default mode | the permission file's rule, checked by `deploy/harness.py` |
| Refuse the human-only commands by rule or hook; the committed permission file sets no bypass default (approvals off stays each user's own choice, supported either way: `update` notes it) | the permission file (`HarnessProfile.permission_file`), its check in `deploy/harness.py`, `FORBIDDEN_PREFIXES`; the user-mode note in `deploy/update.py` |
| Report its version, sign-in state, one versioned install method per OS | `HarnessProfile` fields; the installer in `deploy/harness_versions.py`, used by `update` |
| Run headless in a mode the runner pins on every turn (never a bypass mode, whatever the user's default) with a machine-readable transcript: a session id, every tool call with its input, a completion event and token usage | `devtools/acceptance/harnesses.py` (launch), `transcripts.py` (parser), `contract.py` and `vocabulary.py` (the contract grader) |

Then one `HarnessName` value and one `PROFILES` entry, a `validated.yaml` line written by its first qualify, the
deployment steps and the acceptance suite on it. A `HarnessProfile` (`deploy/harness_versions.py`) holds what differs
as data: `label`, `executable`, `install` (the one install method), `package`, `config_template`,
`generated_config`, `example_config`, `init_flag`, `permission_file`, `skills_dir`, `instruction_file`,
`sign_in_status` and `sign_in`; `harness`, `update`, `doctor`, `sync_harness`, the qualify ladder and the acceptance
runner read it. Behaviour (config and permission checks, transcript formats, launch command lines) stays code in the
modules named.

## Conventions

- Ids: work packages `WP<release>.n`, owner questions `OD<release>-n`, decisions `D<release>-n` (v3: `WP30.n`,
  `OD30-n`, `D30-n`); every id cited outside `docs/design/` has a row in `docs/design/register.md`
  (`tests/adapters/test_design_register.py`), and no tracked file points into the gitignored `tmp/`.
- Progress rows at most ~1,000 characters: `WP · commit · AC → result · deviations/handoffs`; the next work package
  backfills the commit cell.
- New code and current docs carry no work-package or plan-section tags (`tests/adapters/test_docs_current.py` checks
  the docs); existing tags in code stay and resolve through the legend of `docs/design/register.md`: `WPn.m` → the
  progress row, `blueprint v2 §` → `docs/design/blueprint.md`, an unversioned `blueprint §` → the v1 plan
  (`git show plan-v1:docs/design/blueprint.md`; ambiguous in v2-era files), `v2.1 plan §` →
  `docs/design/plan-v2.1.md`.
