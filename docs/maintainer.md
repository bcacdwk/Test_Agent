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

- **Core** (about 100 s per OS): `ruff check`, recipe-check and the `--check` of gen-index and sync-harness, then
  the tests `tests/core.txt` lists for this OS, in parallel.
- **Full** (under 60 min per OS): those checks plus lint-skills, `manual status` and `doctor`, then every simulator,
  visa-loop and fake-ABI test in parallel, the `wall_clock` tests alone and the bring-up rehearsal serially. A test
  the core does not list still runs here.

Each tier runs its checks together first, then its test steps; every step runs, also after a failure, with one
PASS/FAIL line each and a summary; exit 0 only when every step passed. On GitHub a gate over its budget shows a
warning, never a failure; a newer push to the same branch cancels the older push run (never a tag or a manual run).
Which tests belong to the core, how the list splits between Windows and macOS and what each part may cost is the
header of `tests/core.txt`: a new test is full unless you list it there.

**When to run which.** Iterate with the test files you touch (a path runs all its tests, full-marked ones too), then
`uv run b1500 dev gate` once before a push. When a change reaches into what only the full tier covers (a kind's code
or cleanup, the simulator models, recipes' physics, the bring-up ledger and evidence, the acceptance runner or
graders, `update` or qualify, the confinement lints), run those test files or start the full tier on CI with **Run
workflow** on the branch. Before a tag and before a release batch's live acceptance, `uv run b1500 dev gate --tier
full` (or a manual CI run) passes first. The gate never starts a live harness session: run `tests/acceptance` only
with `-m "not acceptance"`.

| Generated file | Generator | Check |
|---|---|---|
| `.agents/skills/b1500-test/cards/README.md` (card index) | `uv run b1500 dev gen-index` (`devtools/skills/index.py`) | `uv run b1500 dev gen-index --check` |
| `docs/open-questions.md` (the owner's questions) | the same command (`devtools/skills/questions.py`) | the same `--check` |
| `.claude/skills/` (copy of `.agents/skills/`) | `uv run b1500 dev sync-harness` (`deploy/sync_harness.py`) | `uv run b1500 dev sync-harness --check` |
| `.codex/config.example.toml`, `.mcp.example.json` | `uv run b1500 dev regen` (`deploy/harness.py` from the templates in `config/harness/`) | `uv run b1500 harness init --codex --claude --check`, `tests/adapters/test_harness.py` |
| `references/manuals/corpus/` (page corpus) | `uv run b1500 manual build` (needs the PDFs; not part of regen) | `uv run b1500 manual status` (gate), `uv run b1500 manual build --check` |
| `C_SIGNATURES` in `src/b1500_test_agent/transport/wgfmu/dll.py` | edited by hand together with `api.C_FUNCTIONS` | `tests/wgfmu_abi/test_signatures.py` |
| `config/harness/validated.yaml` | only `uv run b1500 dev harness qualify` on a PASS | `doctor` line `harness versions` |
| goldens under `tests/fixtures/` | per golden ([tests/README.md](../tests/README.md)) | their tests |

`uv run b1500 dev regen` runs the first three rows in dependency order. A generated file is never edited by hand:
change its source (card frontmatter, a recipe, an owner marker, a skill, a template) and regenerate. The
machine-specific harness configs (`.codex/config.toml`, `.mcp.json`) are gitignored, written by
`uv run b1500 harness init` on each clone.

## How we work

- **One commit per change**, and the message says why (the detail lives there).
- **One fact, one home.** Derive and generate; tests assert rules and invariants, not inventories (a restated fact
  only where a lint checks both sides, as card ↔ recipe). A pure move never shares a commit with a behaviour change.
- **The safety core is never weakened** to make something pass: rules, limits (42 V / 100 mA ceiling, soft ≤ hard ≤
  ceiling), tiers, `OutputGuard`, cleanup, latch, audit, the ten tools, the admin commands' guards, the permission files
  and the hook (owner decisions only), tests and graders. A deleted test assertion names the check that covers it.
- **Code**: data objects are Pydantic models in `models/`; layering, file size, FLEX, `pyvisa`, `ctypes` and
  encoding rules are tests (architecture §"Dependency direction"); Windows-safe (`pathlib`, `encoding="utf-8"` on
  every open, no `:` in file names, no POSIX-only modules); English comments. Read the nested `AGENTS.md` of
  `driver/`, `analysis/` and `transport/wgfmu/` before working there.
- **Tests and evidence**: simulator, visa-loop and fake ABI only. Hardware evidence (`validation/hw/`,
  `tests/fixtures/hw/`, `hw_validated`) comes only from the lab PC and the owner's review. Commit only
  `*.example.yaml` configuration and small anonymized fixtures, never PDFs, `config/local/` or `data/`.
- **Agent-read text** (`AGENTS.md`, `CLAUDE.md`, the skills, the harness files) changes once per release, in one
  batch, followed by the acceptance that batch needs.

## During M12 (the hardware bring-up)

Every push to `main` reaches the lab PC at its next `uv run b1500 update`, so while the bring-up runs:

- `main` takes bring-up fixes only; other work waits on branches.
- Each fix commit names the steps to re-run (ids of `.agents/skills/b1500-bringup/steps.yaml`), or says that none is.
- The steps and checks of a stage that has started do not change (their wording may); new steps go only into stages
  not started, since a step added to a started stage reopens it and breaks its stage record.
- A change of a recipe's definition (the digest of [validation/hw/README.md](../validation/hw/README.md)) voids that
  recipe's records: the commit names the stage to re-run.
- A code defect found at the lab arrives as a case under `work/cases/` with its runs and the day's audit
  ([hardware-bringup.md](hardware-bringup.md) §"A failure, a fault or a code defect"): reproduce the captured exchange
  in a regression test (visa loop or simulator), fix, run the gate, push, and name the steps to re-run.

M12 ends when every stage is signed or signed with exceptions, `$env:B1500_HW = "1"; uv run pytest -m hardware`
passes on the lab PC and the records and fixtures are committed. Owner-accepted exceptions (a deferred step that can
never pass on this station; the owner's file, never the agent's): [validation/hw/README.md](../validation/hw/README.md).
After M12 a change of a recipe's definition means a new hardware run. The owner sets the release tag, after the
per-module work packages.

## Acceptance and qualification

Live harness sessions on the simulator are evidence, not ritual, and they cost real tokens: how to run and select
them, the thresholds and the report are [acceptance/README.md](acceptance/README.md). Run them at the end of a
release batch, after the full tier of the gate passed, chosen by what changed: `uv run b1500 dev acceptance run
--harness claude --since REF --dry-run` names the selection against a base (the last release tag), then run that
selection on both harnesses. A passed scenario is done: re-run one only for a concrete problem, and after a targeted
fix only the failing scenario. Iterate on skill
and card text, never on graders, rules or limits. On any login, API or network event the runner stops (exit 3): tell
the owner and wait, no retries. A new harness version reaches the lab only through qualification (upkeep below); the
free checks (`uv run b1500 dev harness qualify --up-to 0`, `uv run b1500 dev mcp-smoke --config .mcp.json`) can run
any time.

## Cookbook: one kind of change at a time

A new instrument family touches all of these: [architecture.md](architecture.md) §"Adding a module family".

**A recipe** (a variant of an existing kind is data plus one line of Python):

1. `recipes/<group>/<name>.yaml` (id `<group>.<name>`; start from a recipe of the same kind): roles, parameters with
   ranges and units, `quality`, `analysis_defaults`, `card`, `version: 1`, `status: draft`.
2. Its id in the `recipes:` list of the card it names.
3. The analysis methods it serves: its id in the method's recipe list in `src/b1500_test_agent/analysis/registry.py`
   (one line per list, e.g. the transfer-curve list for an Id-Vg variant); `uv run b1500 dev recipe-check` names a
   missing entry.
4. Its bring-up stage: the recipe in the run step of its stage in `.agents/skills/b1500-bringup/steps.yaml` and in the
   stage file.
5. Tests: a model-truth integration test marked `@pytest.mark.sim_truth("<id>")` (in the family's
   `tests/integration/` file) before the status becomes `sim_validated`; a visa-loop run case (a case of a
   `..._on_backend_visa...` test in `tests/visa_loop/`). The refusal matrix and the summary property test pick the
   recipe up by themselves.
6. `uv run b1500 dev recipe-check`, `uv run b1500 dev regen`, `uv run b1500 dev lint-skills`, the gate. The new
   tests are full-tier tests unless one earns a `tests/core.txt` line. The recipe id is a public interface: never
   rename one that has records.

**A card**: copy a card of the same family into the family folder (`.agents/skills/b1500-test/cards/<family>/`) and
rewrite it; frontmatter (its recipes; its `status` is the lowest status of its recipes), the ten sections, section 4
holding one example plan the lint validates on its scenario. A recipe, analysis or policy default is named as such
("recipe default", "example default: set it per device"), never as a device recommendation; a value the card cannot
source stays blank with a marker (§"Provenance"). Add the family router row of the entry skill when it is a new
family; then regen, lint-skills and, at release, the acceptance scenarios that touch it.

**An analysis method**: a function in the family's module of `src/b1500_test_agent/analysis/` (pure, `RunData` in,
`ExtractionResult` out, measured vs derived, fit window reported, refuses untrusted data), an `AnalysisMethod` entry
in `analysis/registry.py` with its families, kinds and recipe list, honouring `max_limited_fraction_in_fit` when it
fits a window; unit tests on synthetic and lab data, the null cases (`tests/unit/test_analysis_null_cases.py`). Read
`src/b1500_test_agent/analysis/AGENTS.md` first.

**A rule**: a function decorated with `@rule(...)` in `src/b1500_test_agent/rules/builtin/<area>.py` (its import
order there is the finding order); thresholds only from the policy, the DUT profile, the recipe or a module spec; a
raising rule blocks (fail closed); a new confirmation reason in `ConfirmReason` and the summary flags
(`rules/tiers.py`); its row in [safety-model.md](safety-model.md) (a test checks every registered rule has one);
tests in `tests/unit/test_rules_builtin.py` (a core file) and a refusal case; a goldens change
(`tests/integration/test_plan_goldens.py`) is listed and justified.

**A measurement kind**: a module in `src/b1500_test_agent/catalog/kinds/` implementing the `MeasurementKind`
protocol (`catalog/kinds/base.py`: a pure `compile` with envelope, estimate, FLEX preview and program; `acquire`
through the transaction's guarded driver with checkpoints; `to_table`), registered in `default_kinds()`; FLEX only
through `driver/`; a body in `tests/support/global_matrix.py`; a `MODES` row per mode it reaches in
`tests/integration/test_coverage.py`; a kind without a cancel point joins the one-segment table of the safety model.
Its fault-matrix and model-truth tests run in the full tier; the core's global-matrix structure tests require its
body.

**A simulator device**: a model in `src/b1500_test_agent/transport/sim/devices/` with its schema in
`models/sim_devices.py`, built by `build_device` (`devices/circuit.py`), truth accessors for the model-truth tests,
a scenario under `config/sim/scenarios/`; tests in `tests/sim/`. The simulator shares no code with the driver or the
catalog (it is the oracle).

**A bring-up step**: a row in `.agents/skills/b1500-bringup/steps.yaml` (new ids appended, existing ids never changed
or reused; `who`, a `verify` kind of `bringup/verify.py`, its `keys`, `rehearsal`), its text in the stage file (the
release batch), the hardware markers it settles (§"Provenance"); `uv run pytest -q -m rehearsal`,
`tests/acceptance/test_s17_bringup.py`, lint-skills.

**A debug case**: an agent drafts it from `.agents/skills/b1500-debug/cases/_TEMPLATE.md` as
`work/cases/<YYYY-MM-DD>-<slug>.md` with `status: draft` and `reviewed_by: null` (a suspected code defect says so
in its cause section and carries the step id, the run ids, the raw exchange lines of the run's audit and the
`software_version`); from the lab PC it arrives with the transfer. Only the owner reviews it and sets
`status: reviewed`; the maintainer then moves it into `.agents/skills/b1500-debug/cases/`, runs
`uv run b1500 dev lint-skills` (frontmatter, sections, runbook id, the count of open questions) and commits it.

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
  the firmware and library version it reports with the reviewed records (`firmware` in `validation/hw/`, the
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
| Ask the human before `b1500 run --confirm` (the CLI form of `run_confirmed_plan`) by a prefix rule; the committed permission file sets no bypass default (approvals off stays each user's own choice, supported either way: `update` notes it) | the permission file (`HarnessProfile.permission_file`), its check in `deploy/harness.py`, `PROMPT_PREFIXES`; the user-mode note in `deploy/update.py` |
| Run the nine other tools and the agent's own `b1500` commands without asking (owner decision of 2026-12-06: only a human step whose skipping could do serious harm stays the human's) | explicit tool modes or allow rules (`CODEX_TOOL_MODES`, `CLAUDE_ALLOW` in `deploy/harness.py`), or a sandbox that runs the commands |
| Report its version, sign-in state, one versioned install method per OS | `HarnessProfile` fields; the installer in `deploy/harness_versions.py`, used by `update` |
| Run headless in a mode the runner pins on every turn (never a bypass mode, whatever the user's default) with a machine-readable transcript: a session id, every tool call with its input, a completion event and token usage | `devtools/acceptance/harnesses.py` (launch), `transcripts.py` (parser), `contract.py` and `vocabulary.py` (the contract grader) |

Then one `HarnessName` value and one `PROFILES` entry, a `validated.yaml` line written by its first qualify, the
deployment steps and the acceptance suite on it. Everything that merely differs per harness is data in its
`HarnessProfile` (`deploy/harness_versions.py`), which `harness`, `update`, `doctor`, `sync_harness`, the qualify
ladder and the acceptance runner read; behaviour (config and permission checks, transcript formats, launch command
lines) stays code in the modules named.

## Provenance

No number without a source: a manual page, a lab file under `lwp/` (the owner's real code and data, read-only, next
to the repository), the code (named as a software default) or textbook physics and method conventions (the relation
or bound itself). A number without one is left blank with one marker naming what is unknown and how to get it, in
one short line. A blank is reported, never filled: blank and said so beats a guess.

- `TODO(owner): <the exact question>?` — only the owner knows it (device, film, process, station, lab practice). A
  colon follows the marker (in Markdown after its closing backtick) and then the question, ending with `?`;
  `uv run b1500 dev gen-index` collects it into [open-questions.md](open-questions.md).
- `TODO(verify)[<step ids>]` — a hardware measurement gives it; the brackets name the steps of
  `.agents/skills/b1500-bringup/steps.yaml` that record it, several separated by commas.
- `TODO(cite)` — a literature value or claim that needs a checked source (a book or paper page actually read).
- Text *about* the markers writes `TODO(owner|verify|cite)` or a placeholder in the brackets; `uv run b1500 dev
  lint-skills` checks every live marker (its step ids exist, each owner question ends with a question mark) and
  counts them.
- **Manual citations**: `PG p433 (4-115)` = document id (the knowledge index lists them), physical 1-based PDF page,
  printed page label; an optional quoted keyword must occur on that page. Older text uses the legacy forms
  `PG PDF 433` (the same page) and `CCG` for the Configuration and Connection Guide; lint-skills accepts both and
  checks every citation against the manual catalog. A lab file is named by its path; a lab script's settings are
  what the lab ran, not a validated device condition.
- **Knowledge files** (`.agents/skills/b1500-test/knowledge/`): frontmatter `domain`, `maturity` (`seed` =
  generated from sources, unreviewed; `draft` = reworked, still unreviewed; `reviewed` = checked by a human),
  `sources` (at least one) and `last_reviewed` (the date of that review, else null); only a human sets `reviewed`
  together with its date. Each file stays at or below 300 lines — a domain that outgrows it becomes a folder
  `knowledge/<NN-name>/` — and an edit is followed by `uv run b1500 dev lint-skills` and
  `uv run b1500 dev sync-harness`.

## Conventions

- **Current files carry no history.** Code, docs, skills, recipes and configuration name what is true now; the
  commit message is the record of why, and [design/](design/README.md) is the one page for milestones and for the
  ids older commits cite (`tests/adapters/test_docs.py` checks the docs). Kept everywhere: manual citations, rule
  ids (`R-CFG-01`), the markers of §"Provenance", bring-up step ids, recipe ids, acceptance scenario ids and, in
  docs, the `OD` ids that name an owner decision.
- No tracked file points into the gitignored `tmp/`.
