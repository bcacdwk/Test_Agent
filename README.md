# B1500A Test Agent

A safety-gated measurement kernel for the Keysight B1500A Semiconductor Device Analyzer, built to be driven by
coding agents (Codex CLI and Claude Code) without letting them send raw instrument commands.

A typed Python core plans, checks, runs, archives and analyzes measurements. Two thin adapters expose it: an MCP
server with ten outcome-level tools and the `b1500` CLI. Every executable action is a **recipe**. It runs only
through `validate_plan → run_plan` or, when a human must confirm, `run_confirmed_plan`, and the core enforces
limits, tiers, per-command output guards and a verified safe shutdown. A simulator of the whole station stands in
for the instrument, so everything is developed and tested without hardware.

> **Status (3.3.0):** the whole station runs on the simulator, with harness acceptance on Codex and Claude Code.
> 3.3.0 prepares the first hardware session: the bring-up procedure and its files, admin commands the agent may run
> under code guards, SPGU, WGFMU and SMU fixes, and owner-accepted exceptions for steps that cannot pass. **No code
> path has run against a real instrument yet:** the lab bring-up M12 is the owner's session
> ([docs/roadmap.md](docs/roadmap.md)).

## Where to start

Everyone starts with this page. Then, by who you are:

| You are | Read, in this order |
|---|---|
| Operator at the lab PC | [docs/operator.md](docs/operator.md) (every day) → the first time [docs/deployment-windows.md](docs/deployment-windows.md) (§"First session") → [docs/hardware-bringup.md](docs/hardware-bringup.md) |
| Owner | [docs/roadmap.md](docs/roadmap.md) → [docs/open-questions.md](docs/open-questions.md) → [docs/design/README.md](docs/design/README.md) (the open decisions) |
| Maintainer or developer | [docs/architecture.md](docs/architecture.md) → [docs/safety-model.md](docs/safety-model.md) → [docs/maintainer.md](docs/maintainer.md) → [tests/README.md](tests/README.md) → the nested `AGENTS.md` of `src/b1500_test_agent/{driver,analysis,transport/wgfmu}/` → [docs/design/README.md](docs/design/README.md) for why the code is the way it is |
| Coding agent | [AGENTS.md](AGENTS.md) (Claude Code: [CLAUDE.md](CLAUDE.md)) → the skills in `.agents/skills/` |

## Scope

The whole station: SMUs with the GNDU, the MFCMU (+SCUU, QSCV), the HV-SPGU with two 16440A selectors and the
WGFMU with its RSUs, in 68 recipes, 14 measurement kinds and 34 test cards. Every recipe is compared with the
simulator's device models by a model-truth test and runs through the real VISA transport against the simulator
(visa-loop); the WGFMU recipes also run through a fake of the WGFMU library's C interface.

| Module | What runs |
|---|---|
| SMU (HRSMU, MPSMU) + GNDU | spot, staircase sweeps (V/I, lin/log, double, synchronous, multi-channel), pulsed spot/sweep, sampling with time stamps, linear/binary search, quasi-pulsed breakdown, QSCV, stress-measure (BTI, HCI, SILC, IGZO bias stress, TDDB), compact-model fit and SPICE netlist |
| MFCMU (+SCUU) | phase compensation and open/short/load correction with a correction store, spot C, C-V, pulsed C-V, C-f, C-t, C vs AC level, multi-frequency C-V and Dit, split C-V, FeCap butterfly |
| HV-SPGU + 16440A | 2-/3-level pulse trains and ALWG sequences through the selectors, charge pumping, FeFET program/read, switching kinetics, endurance, retention |
| WGFMU + RSU | pulsed and fast I-V, pulse trains, the lab's waveform CSV files, DC spot, RTN and 1/f noise, fast BTI, FeCap PUND and endurance, fast FeFET program/read |
| Mainframe | identity, inventory, errors, self-test and self-calibration (FLEX and WGFMU library), zero check, selector check |

Out of scope, with reasons: above 42 V or 100 mA, free-running pulses, EasyEXPERT remote control, program memory,
running an external SPICE simulator. The eight layers, from physical safety to the agent, and the dependency rules
between them: [docs/architecture.md](docs/architecture.md); the safety design and its residual risks:
[docs/safety-model.md](docs/safety-model.md).

## Quick start (development machine, simulator only)

Requires [uv](https://docs.astral.sh/uv/) and Python 3.11–3.13. From the repository root:

```bash
uv sync                                                        # creates .venv/ in the clone from uv.lock
uv run b1500 doctor                                            # installation and config checks (PASS/WARN/FAIL)
uv run b1500 dev gate                                          # the developer gate, as CI runs it on a push
uv run b1500 --help                                            # operator, admin and developer commands
```

A first measurement on the simulator (every value is marked SIMULATED):

```bash
uv run b1500 status
uv run b1500 recipes --family smu
uv run b1500 plan mosfet.idvg --pin-map mosfet-4t --dut nmos-generic   # prints plan_id, tier and summary
uv run b1500 run PLAN_ID                                                # tier ok: runs; archives data/runs/...
uv run b1500 analyze RUN_ID vth_linear_extrapolation                    # Vth, derived, with its fit window
```

`dev gate` is the core tier CI runs on every push, `--tier full` the one a release tag runs, and `dev regen`
refreshes every generated file ([tests/README.md](tests/README.md), [docs/maintainer.md](docs/maintainer.md)).

Everything stays inside the clone: `.venv/`, `data/` (run archive and state), `config/local/` (human-owned live
configuration) and `work/` (agent scratch) are gitignored. Only `*.example.yaml` configuration is committed.

Facts only the owner knows (devices, films, station, lab practice) are left blank in the skills, config and recipes
with a marker and an exact question; [docs/open-questions.md](docs/open-questions.md) lists them all, generated by
`uv run b1500 dev gen-index`. Answer one in the linked file, then regenerate.

## Connect a coding agent

Launch the harness from the repository root. The MCP config is machine-specific (it holds the clone's absolute
path), so it is generated, not committed:

```bash
uv run b1500 harness init --codex     # writes .codex/config.toml (Codex loads it for trusted projects)
uv run b1500 harness init --claude    # writes .mcp.json (Claude Code asks once to approve the server)
uv run b1500 harness init --codex --claude --check    # drift and approval wiring check
uv run b1500 dev mcp-smoke --config .mcp.json         # starts the server as configured: 10 tools, backend sim
```

Committed alongside: `.codex/rules/b1500.rules` (Codex `prompt` rules), `.claude/settings.json` (Claude Code
allow/ask/deny rules and the `scripts/hooks/b1500_guard.py` hook). `run_confirmed_plan` and its CLI form
`b1500 run --confirm` ask the human (Codex `prompt`, Claude Code `ask`); `run_plan` and `safe_shutdown` never do. Running a harness with approvals on or off is
the human's choice, both supported (what holds in each: [deployment steps 8.2 and 9.3](docs/deployment-windows.md));
the agent never switches the mode. The admin commands (`b1500 fault clear`, `b1500 run --confirm`,
`b1500 config init|adopt`, `b1500 update`) run under code guards, whether the human or the agent runs them
([safety-model.md](docs/safety-model.md) §"Admin commands").

## How a measurement runs

1. The agent reads `station_status` and the recipe list, then calls `validate_plan` with a recipe, parameters, a
   pin map and a DUT profile.
2. The plan gets a tier: `ok` → `run_plan(plan_id)`; `needs_confirmation` → the agent shows the one-line summary,
   stops, and only after the human agrees in chat calls `run_confirmed_plan(plan_id, summary)`, which the harness
   puts in front of the human; `blocked` → never runs.
3. The run executes inside a locked transaction that always ends in a verified safe state (abort, SPGU stop, WGFMU
   safe state, zero, rest, disconnect) and archives raw data, parsed data, the audit log and the manifest under
   `data/runs/`. A plan longer than 5 min runs asynchronously: `get_run` shows its progress and partial data, and
   `safe_shutdown` from any process stops it at its next checkpoint.
4. `analyze_run` extracts parameters (the card's default method, for example Vth by linear extrapolation) from
   trusted points only and reports them as derived, with method and fit window.

Manual facts come from the committed page corpus of the 16 Keysight manuals (2,315 pages), without the PDFs:
`uv run b1500 manual search "ERSSP status"` → `uv run b1500 manual page PG 433` ([docs/manuals.md](docs/manuals.md)).

## Lab PC

The real station is a Windows PC wired to the B1500A over GPIB that runs the same clone; `uv run b1500 update`,
typed by the operator, keeps it current ([docs/operator.md](docs/operator.md)). Its first session is
[docs/deployment-windows.md](docs/deployment-windows.md), the staged bring-up with the agent
[docs/hardware-bringup.md](docs/hardware-bringup.md); reviewed hardware records go to
[validation/hw/](validation/hw/README.md) and only they promote a recipe to `hw_validated`.

## Documentation

| For | Document | Content |
|---|---|---|
| Operator | [docs/operator.md](docs/operator.md) | Daily use at the lab PC: start of the day, consent, long runs, admin commands, `uv run b1500 update`, end of the day (backup, review, transfer) |
| Operator | [docs/deployment-windows.md](docs/deployment-windows.md) | Windows lab PC, once: first session, procedure, offline wheelhouse, harness permissions, residual risks |
| Operator | [docs/hardware-bringup.md](docs/hardware-bringup.md) | Bring-up overview: stages S0–L10, who does what, records |
| Operator | [docs/manuals.md](docs/manuals.md) | Manual corpus: `b1500 manual search\|page\|toc`, catalog, citations |
| Owner | [docs/roadmap.md](docs/roadmap.md) | Milestones and their status, what the hardware session settles, what comes next |
| Owner | [docs/open-questions.md](docs/open-questions.md) | GENERATED: the questions only the owner can answer (devices, films, station, lab practice), each with its file |
| Maintainer | [docs/architecture.md](docs/architecture.md) | As built: layers, dependency rules, per package what it owns, key files, extension point, tests; adding a module family |
| Maintainer | [docs/safety-model.md](docs/safety-model.md) | Rules, tiers, confirmation, guard, cleanup, async runs, residual risks |
| Maintainer | [docs/maintainer.md](docs/maintainer.md) | The gate and the generated files, how we work, acceptance policy, a cookbook per kind of change, upkeep, supporting a coding harness, provenance, conventions |
| Maintainer | [tests/README.md](tests/README.md) | Test folders, markers, the gate's selections, shared test code, goldens |
| Maintainer | [recipes/README.md](recipes/README.md), [config/README.md](config/README.md) | Where recipes and configuration files live, how they are checked, who edits them |
| Maintainer | [docs/acceptance/](docs/acceptance/README.md) | Harness acceptance runner, scenarios, session reports; the maintainer's `uv run b1500 dev harness qualify` for a new harness version |
| Maintainer | [validation/hw/](validation/hw/README.md) | Reviewed hardware records, the only evidence that promotes a recipe to `hw_validated` |
| Agent | [AGENTS.md](AGENTS.md) | Instructions for coding agents (also loaded by Claude Code via `CLAUDE.md`) |
| Agent | [.agents/skills/](.agents/skills/) | The skills `b1500-test`, `b1500-debug` and `b1500-bringup` (Claude Code reads the generated copy in `.claude/skills/`) |
| Design | [docs/design/](docs/design/README.md) | Why the code is the way it is: the design decisions, their ids and the milestones behind them |

## License

To be decided before publishing.
