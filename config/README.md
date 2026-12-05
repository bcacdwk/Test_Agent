# Configuration

The committed files here are examples and templates; the live configuration of a station is `config/local/`
(gitignored, never edited by hand: created by `uv run b1500 config init --visa`, files adopted with
`uv run b1500 config adopt FILE --as KIND`). The agent may run both with `--by NAME`; station facts come only from the
human, and only a file the human reviewed is adopted (AGENTS.md rule 4). Each file resolves `B1500_CONFIG_DIR`
(tests, the acceptance runner) → `config/local/<file>` → `config/<file>.example.yaml`; backend `visa` never reads an
example. Never name a local file `*.example.yaml`.

| File (example here) | Model (`src/b1500_test_agent/models/`) | Holds |
|---|---|---|
| `settings.example.yaml` | `Settings` (`station.py`) | backend `sim`/`visa`, simulator scenario, VISA resource and library, WGFMU library path, paths |
| `station.example.yaml` | `StationProfile` (`station.py`) | modules per slot, interlock, topology, switches (selectors, SCUU, ASU, RSUs) with their inputs, MFCMU load standards |
| `policy.example.yaml` | `Policy` (`policy.py`) | hard and soft limits (never above the 42 V / 100 mA code ceiling), run limits, pulse and CMU soft bands, corrections, plan lifetime, quality classes |
| `pinmaps/<name>.example.yaml` | `PinMap` (`station.py`) | DUT terminal → channel, `GNDU`, MFCMU side or switch output; `certainty` |
| `duts/<name>.example.yaml` | `DutProfile` (`policy.py`) | per terminal max \|V\|, max \|I\|, impedance, pulse and AC envelopes; terminal pairs; device type; geometry |
| `sim/scenarios/`, `sim/faults/` | `SimScenario` (`station.py`), `sim.py` | the simulated station, its DUT wiring and device truth; fault profiles |
| `harness/` | `deploy/harness_versions.py` | MCP launch templates of `uv run b1500 harness init`; `validated.yaml` (written only by `uv run b1500 dev harness qualify`) |

**Checking.** `uv run b1500 config check` validates the whole bundle (schemas, cross-file checks, R-CFG-01) and lists
its warnings, among them `visa.exclusive_lock: false` and `policy.confirmation.claude_require_user_interaction: false`
on backend `visa`; `uv run b1500 doctor` (line `local config`) lists what only the human can record. YAML is read by
the YAML 1.2 core rules, so `010` is ten, `1:30` and `on` are text, and a repeated key is an error.

**One bad file disables one name.** A pin map or DUT profile that does not load (not UTF-8, a syntax error with its
line and column, a schema error, an unrenamed `x.example.yaml`, a switch target naming an undeclared switch or
output) is disabled with its reason as a warning: the configuration stays valid, no file of a lower layer stands in,
and R-PIN-01 / R-DUT-01 block the plans that name it. Settings, station profile, policy and the simulator's scenario
and fault profile that do not load make the whole configuration `invalid_config`; `safe_shutdown` still runs on what
loads. The wiring shapes the station refuses: the models named above and
[docs/safety-model.md](../docs/safety-model.md).
