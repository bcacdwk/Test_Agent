# Tests

Simulator, visa-loop and fake-ABI tests; only `hardware/` reads a B1500A, on the lab PC. A change is checked with
`uv run b1500 dev gate` (the core tier, `core.txt`) and, before a tag, `--tier full` (every test). Design:
[architecture](../docs/architecture.md), [safety model](../docs/safety-model.md); how to change things:
[maintainer guide](../docs/maintainer.md); live harness sessions: [acceptance](../docs/acceptance/README.md).

| Folder | What it tests |
|---|---|
| `unit/` | one module at a time (models, rules, FLEX builders and parser, kinds, analysis) and the code lints |
| `sim/`, `integration/` | the simulator against the manuals; planner, executor, service, CLI on a hermetic world |
| `safety/` | fault matrices and the global invariant, refusals, recovery, locks, the fault latch |
| `visa_loop/`, `wgfmu_abi/` | the real `VisaTransport` over a fake VISA layer; the real `WgfmuDll` over a fake library |
| `adapters/`, `skills/` | MCP server, CLI, docs, deployment and harness tooling; skills, cards, stage files |
| `acceptance/` | offline self-tests of the acceptance runner and graders (`-m "not acceptance"`) |
| `hardware/` | the lab PC suite (marker `hardware`) and, in CI, its contract on the visa-loop |
| `fixtures/`, `support/` | committed data with its generators; shared helpers (no tests) |

**Shared code.** A `test_*.py` module holds tests only. What several test files need lives in `support/`, one module per
concern (`world`, `visa_world`, `plans`, `scenarios`, `safety_harness`, `global_matrix`, `rehearsal`, ...), or, when
only its own folder uses it, in a non-test module there (`unit/driver_helpers.py`, `hardware/support.py`). Folders
import each other only through `tests.support` and `tests.fixtures` (`unit/test_test_imports.py`; the one reader of test
modules, `support/visa_cases.py`, collects the visa-loop run cases by name). Fixtures sit in a folder's `conftest.py`;
`tests/conftest.py` has `_clean_env` (no `B1500_HOME`, `B1500_CONFIG_DIR`, `B1500_DATA_DIR` or `B1500_SESSION_TAG` from
your shell reaches a test, `unit/test_clean_env.py`; hardware tests keep theirs).

| Marker | Meaning |
|---|---|
| `hardware`, `hw_s0` ... `hw_l10` | lab PC only (`B1500_HW=1`, backend visa, owner present), one stage each: `uv run pytest -m "hardware and hw_l0" -rs` |
| `acceptance` | live Codex / Claude Code sessions, started only by `uv run b1500 dev acceptance run` (they cost tokens) |
| `wall_clock`, `rehearsal` | a wall-clock bound (runs alone); the bring-up rehearsal (runs serially) |
| `full` | a slow test in a file that `core.txt` lists: only the full tier runs it |
| `sim_truth("<recipe id>")` | compares a recipe's results with the model truth; every `sim_validated` recipe needs one |
| `smu`, `cmu`, `spgu`, `wgfmu`, `manuals` | one family: `uv run pytest -q -m wgfmu` |

**Gate selections** (`src/b1500_test_agent/devtools/gate.py`, what CI runs). Core (every push): the entries of
`core.txt` with `-m "not hardware and not acceptance and not full" -n auto`, after ruff and four `dev` checks; Windows
runs the entries above its `[macos]` line (what the OS can break and a thin smoke), macOS all of them. Full (a
`v*` tag, a manual run): `-m "not hardware and not acceptance and not wall_clock and not rehearsal" -n auto` over the
whole tree; `-m "wall_clock and not hardware and not acceptance"` over the files with that marker; `-m "rehearsal and
not hardware and not acceptance"` over the rehearsal's two files; ruff and every `dev` check first. A new test is full
unless `core.txt` lists it ([maintainer guide](../docs/maintainer.md) §"The gate and the generated files").

| Golden (`fixtures/`) | Checked by | Regenerate |
|---|---|---|
| `plans/` FLEX previews | `integration/test_plan_goldens.py` | `uv run python -m tests.integration.test_plan_goldens --write`, only for an intended FLEX change (say why in the progress log) |
| `tables/` data tables | `integration/test_data_goldens.py` | `uv run python -m tests.integration.test_data_goldens --write`, same rule |
| `flex/`: `*.txt` instrument answers, `<group>/*.yaml` builder strings | parser and simulator format tests (`support/flex_fixtures.py`), `unit/test_driver_flex_*.py` | never from code: written from the manuals, each entry citing its PDF page |
| `manuals/` corpus | `unit/test_manuals_*.py`, `adapters/test_cli_manual.py` | after editing `fixtures/manuals/make_fixture.py` or `catalog.yaml` (sha256 and size: `fixture_pdf()` prints them): `uv run python -m tests.fixtures.manuals.make_fixture` |
| `runs/<release>/` stored runs | `integration/test_stored_run_compat.py` | never: each release archives one run with its own CLI into a new folder |
| `lab/` lab data, lab FLEX sequences | `unit/test_lab_fixtures.py`, `unit/test_analysis_lab_data.py` | never: anonymized copies, traced to the read-only lab code |
| `transcripts/<harness>-<version>/` real sessions | `acceptance/test_transcripts.py` | never edited: a new version's sessions come from `uv run b1500 dev harness qualify --pin` on a PASS; older ones stay |
| `transcripts/{contract,infra}/` real session lines | `acceptance/test_harness_contract.py`, `acceptance/test_infra_stop.py` | never edited: a new shape is a new file, described in its `meta.json` |

Not goldens: `transcripts/{scenarios,selftest}/` are hand-written agent scripts that `acceptance/fake_agent.py` plays
(changed with their scenario); `fixtures/skills/` holds the lint cases of `b1500 dev lint-skills`. Hardware evidence
comes only from the lab PC: `b1500 bringup capture` writes candidates in the `flex/` format to
`work/bringup/fixtures/`, the human reviews them and moves them to `tests/fixtures/hw/` (agents may not edit it), and a
developer adds their parser tests; reviewed records live in `validation/hw/` (its README).
