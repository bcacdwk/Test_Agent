# Configuration

The committed files here are examples and templates; the live configuration of a station is `config/local/`
(gitignored, written by a human only: created by `uv run b1500 config init --visa`, files adopted with
`uv run b1500 config adopt FILE --as KIND`). Each file resolves `B1500_CONFIG_DIR` (tests, the acceptance runner) →
`config/local/<file>` → `config/<file>.example.yaml`; backend `visa` never reads an example. Never name a local file
`*.example.yaml`.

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
its warnings; `uv run b1500 doctor` (line `local config`) lists what only the human can record. A file that does not
load is reported with its reason: not UTF-8, or a YAML syntax error with its line and column.

**One bad file disables one name.** A pin map or DUT profile that does not load (encoding, syntax, schema, a file
name that is no configuration name, an unrenamed `x.example.yaml`, a switch target naming an undeclared switch or
output) is disabled with a warning: the configuration stays valid, no file of a lower layer stands in, and R-PIN-01 /
R-DUT-01 block the plans that name it. Settings, station profile, policy and the simulator's scenario and fault
profile that do not load make the whole configuration `invalid_config`; `safe_shutdown` still runs on what loads.

**YAML is read by the YAML 1.2 core rules** for booleans and integers: `010` is ten (no octal), `1:30` is text (no
base-60 time), `yes`, `no`, `on`, `off` are text (only `true` and `false` are booleans), and a repeated key is an
error.

**Warnings of `config check`** (the configuration stays valid): YAML-looking files the loader never reads (`*.yml`,
`*.YAML`, an example without `.example`, unscanned folders and names); envelopes that can never limit a plan (a DUT
limit above the hard limit, a pair limit above twice the hard voltage, an AC envelope above the MFCMU's largest level,
a pulse width above the longest SMU pulse); policy soft bands that can never ask; on backend `visa`
`visa.exclusive_lock: false` and `policy.confirmation.claude_require_user_interaction: false`.

**The station refuses** unknown wiring shapes: two RSUs of one WGFMU channel, one SMU on several RSU "From SMU" inputs,
an RSU recording an SMU there that does not rest on it (`rest: smu`), a one-channel module's second channel, a
two-slot module (HPSMU, HCSMU, HVSMU) without its free next slot or in slot 10. Details: the models named above and
[docs/safety-model.md](../docs/safety-model.md).
