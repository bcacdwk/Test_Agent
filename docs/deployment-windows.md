# Windows lab PC deployment

The one-time setup of the lab PC, which the owner executes with the instrument at hand. What can be checked without the
lab PC is checked: CI runs the core tier of the gate (`uv run b1500 dev gate`) on `windows-latest` for every push and
the whole gate (`--tier full`) for every release tag; Windows paths, encodings and the Windows-only code paths (the
WGFMU DLL probe, the registry, the console code page, the power plan) are tested on every OS by platform injection
(`tests/adapters/test_windows_readiness.py`, `tests/wgfmu_abi/`); the offline wheelhouse procedure below was built and
installed on the Mac. After the installation the bring-up follows the stage files and the step sequence of skill
`b1500-bringup` ([hardware-bringup.md](hardware-bringup.md) is their overview); daily use afterwards is
[operator.md](operator.md).

**The idea in one paragraph.** Everything lives in one folder, the `git clone` of this repository: the Python
environment (`.venv\`), your local configuration (`config\local\`), the run archive and state (`data\`) and the
agent's scratch (`work\`). Nothing needs administrator rights except the VISA driver for the GPIB adapter and the
WGFMU instrument library. Updating means one command, `uv run b1500 update`. The coding agent (Codex, optionally
Claude Code) reaches the B1500A only through the b1500 server; a measurement that needs your consent stops, shows
its summary in the chat and waits for your own words, then the harness asks you once more in its approval prompt.

## First session

Session 0 of the bring-up = the deployment steps D1-D12 of the step sequence
(`.agents/skills/b1500-bringup/steps.yaml`), then the bring-up sessions. Each line points to the step of
§"Procedure" that explains it; commands run in PowerShell in the clone folder from D6 on. Lines marked *human* are
yours: session 0 runs before the harness is wired, and only your own terminal installs a harness version. Each D step goes into the
step ledger, but record none before D7's `config init --visa`: until `config\local\` exists the clone runs on the
simulator, and a `done` lands in the simulator's ledger (`ledger-sim.jsonl`), which never counts for the hardware and
must be redone. From D7 on, `uv run b1500 bringup next` names the next step, and you record it in your own terminal
(`uv run b1500 bringup done D1 --human "WHAT YOU DID" --by NAME`, one step per call, the line `next` prints) or the
agent records it from your words in chat later.

1. **Mac (developer):** push `main` (`git push`, owner decisions OD-4, OD21-11); optionally copy the `1500A`
   manuals folder (~75 MB of PDFs) to the lab PC for figures and `manual build`.
2. **D1** (step 1): Git for Windows; `winget install astral-sh.uv`; `uv python install 3.12`.
3. **D2** (step 1, lab IT): Keysight IO Libraries Suite (the VISA stack) and the GPIB adapter's driver.
4. **D3** (step 1.5, lab IT): **B1530A WGFMU Instrument Library A.03.00 or later** (current A.04.00.2440.5403; its
   installer puts the x64 `wgfmu.dll` into `C:\Windows\System32`).
5. **D4** (step 1.6): Node.js LTS and the Codex CLI from npm (and/or Claude Code as the native build, its
   auto-update off with `DISABLE_AUTOUPDATER=1`), both signed in.
6. **D5** (step 1.7): `setx PYTHONUTF8 1`, then a new PowerShell window.
7. **D6** (step 2): `git clone REMOTE_URL C:\b1500\test_agent`; the manual PDFs in `C:\b1500\` (the clone's parent,
   the default `settings.manuals_dir`) or wherever `B1500_MANUALS_DIR` points.
8. **D7** (steps 3, 5): `uv sync --frozen`; `uv run b1500 manual status` (the committed corpus: 16 documents, 2,315
   pages); *human:* `uv run b1500 config init --visa` (it writes `config\local\` only, no instrument contact; stage L0
   checks it); `uv run b1500 doctor` without FAIL. From here on every step lands in the hardware ledger.
9. **D8** (step 7): `uv run b1500 harness init --codex` (and `--claude`); `uv run b1500 doctor` shows `harness
   files` PASS.
10. **D9** (steps 8.1-8.2, 9.2): start `codex` (and `claude`) in the clone once, trust the project, note the sandbox
    row of `codex doctor --summary` (approvals on or off, both supported); close it.
11. **D10** (step 8; [operator.md](operator.md) §"Updates"): *human:* `uv run b1500 update` in your own terminal
    ends with `Ready.` (it installs the validated harness versions); then the maintainer's
    `uv run b1500 dev harness qualify --windows` once.
12. **D11** (steps 8.5, 9.4-9.5): the interactive checks: the approval prompt shows the summary (or at bring-up L4,
    before the L1 files exist); Claude Code's `/hooks` lists the guard hook.
13. **D12**: the versions, the WGFMU library version and DLL path and the install route into the ledger, each as the
    `--observe KEY=VALUE` of the step (`uv run b1500 bringup next` names the keys).
14. **Sessions 1-9** (step 10; [hardware-bringup.md](hardware-bringup.md)): prompt "Use skill b1500-bringup and
    continue the hardware bring-up from the current stage." The agent works the loop `uv run b1500 bringup next`,
    the step, `uv run b1500 bringup done`: S0 (B1500A: File > Exit EasyEXPERT and leave the "Start EasyEXPERT"
    button on screen; in its Connection Expert GPIB address 17 and System Controller "No"; step 4), L0
    (`uv run b1500 doctor --probe --wgfmu-session`, `uv run b1500 bringup propose-station`; *human:* review the
    proposal and its diff, then on your word the agent (with `--by`, or you)
    `uv run b1500 config adopt work\bringup\station.proposed.yaml --as station`; pin maps and DUT profiles adopted
    the same way; `uv run b1500 config check`; step 6), then L1-L10. Do the physical steps; consent in chat in your
    own words; approve the harness prompt after comparing its summary.
15. End of each session (step 11; steps E1-E5): `$env:B1500_HW = "1"; uv run pytest -m hardware -rs` with the
    session's stage markers; back up `data\runs\`, `config\local\`, `data\state\bringup\`, `data\state\audit\`
    and `work\bringup\`; review `work\bringup\records\` into `validation\hw\` and `work\bringup\fixtures\` into
    `tests\fixtures\hw\`; copy them, with `work\bringup\`, `work\cases\`, the session's runs and the day's audit, to
    the shared folder for the maintainer, who commits the records and fixtures (OD30-9).
16. **Mac (developer):** one developer work package per module: fixture tests, simulator recalibration,
    `hw_validated` promotions from the reviewed records.

## Facts to collect first

Fill in the last column before step 1. Where a fact is unknown, the default applies.

| Fact | Why it matters | Where to find it | Default if unknown | Value |
|---|---|---|---|---|
| GPIB adapter model | Decides the VISA stack; USB adapters may need an even GPIB address (PG PDF 23) | Label on the adapter; Windows Device Manager | Keysight 82357B (USB/GPIB) | |
| VISA vendor, and whether a second VISA is installed | PyVISA loads the system default VISA; two stacks can conflict | Windows "Installed apps": Keysight IO Libraries Suite, NI-VISA | Keysight IO Libraries Suite only; `visa.library: ""` | |
| B1500A GPIB address | `visa.resource` in `config\local\settings.yaml` | B1500A Connection Expert (PG PDF 23) | 17, i.e. `GPIB0::17::INSTR` | |
| WGFMU instrument library version | WGFMU recipes load the x64 `wgfmu.dll` from 64-bit Python (ATV-15) | Windows "Installed apps": "B1530A WGFMU Instrument Library"; the file version of `C:\Windows\System32\wgfmu.dll` | A.04.00 installed by lab IT; `wgfmu.library: ""` (the System32 default) | |
| Internet access (PyPI, harness login and model use) | `uv sync`, `uv python install` and both harnesses need it | Open pypi.org in a browser; ask lab IT about a proxy | Online. The harnesses always need the internet; if only PyPI is blocked see §"Offline wheelhouse" | |
| Offline wheelhouse needed | Only if PyPI is blocked but the harness can still reach its service | Lab IT | Not needed | |
| EasyEXPERT coexistence | EasyEXPERT must be ended while b1500 controls the B1500A (PG PDF 23) | Ask the people who use EasyEXPERT on the instrument; is EasyEXPERT set to auto-start? | Never at the same time: EasyEXPERT ended (File > Exit, Start EasyEXPERT button left on screen) whenever b1500 works | |
| Harness choice and versions | Behaviour of approvals and rules depends on the version | `codex --version`, `claude --version`, `uv --version`, `git --version` | Codex only, at the version in `config/harness/validated.yaml` (`uv run b1500 update` installs it); Claude Code optional, same file | |
| Node.js LTS | npm is the one install method of Codex | `node --version` | Node.js LTS from WinGet (`OpenJS.NodeJS.LTS`), per user | |
| Manuals folder | Figures and `manual build` need the PDFs; search and page text come from the committed corpus | Copy of the developer's `1500A` folder | `C:\b1500\` (the clone's parent), or set `B1500_MANUALS_DIR` | |
| Backup of `data\runs\`, `data\state\bringup\` and `work\bringup\` | Runs, the step ledger, probe records and drafts exist only in the clone | Ask the owner: target folder and rhythm | No automatic backup; copy them and `config\local\` at the end of each measurement day (step 11) | |
| Shared folder | The transfer at each session's end (step 11, OD30-9) carries the reviewed records and fixtures, `work\bringup\`, `work\cases\`, the session's runs and the day's audit to the maintainer | The owner | A OneDrive folder outside both clones (the clone itself stays outside synced folders); only the records and fixtures get committed, the rest stays outside git on the Mac | |
| Clone folder | Long or non-ASCII paths cause Windows path problems; `doctor` warns above 80 characters. Keep it outside OneDrive, Dropbox and iCloud folders: their sync and antivirus handles can hold the state files longer than the write retry (`doctor` warns inside one) | Choose | `C:\b1500\test_agent` | |
| Windows account and admin rights | The VISA and WGFMU installers need admin rights once | Lab IT | Lab IT installs both; everything else installs per user without admin rights | |
| Power-line frequency | Run-time estimates and integration assume 50 Hz (ATV-31) | EasyEXPERT Configuration window, Main Frame tab | 50 Hz | |
| Git remote and branch | What `git clone` and `uv run b1500 update` fetch; the lab PC only pulls (records travel as copies, OD30-9) | The developer | The developer's remote, its default branch `main`; no push credentials | |

## Procedure

Run every command in **PowerShell**, in the clone folder from step 2 on. Native Windows only, not WSL (a Linux
process cannot load the vendor VISA DLL, the WGFMU library or see the USB/GPIB adapter).

### Step 1 — Install the prerequisites (once)

1. **Git for Windows** (a per-user install is fine). Claude Code also needs it for its Bash tool.
2. **uv**, without admin rights: `winget install astral-sh.uv` (or
   `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`). Open a new PowerShell
   window and check `uv --version`.
3. **Python 3.12 x64** through uv: `uv python install 3.12` (kept in uv's own folder, no admin rights).
4. **VISA stack and GPIB adapter driver — one vendor only:** Keysight IO Libraries Suite with a Keysight 82357B
   (the default: the lab's MATLAB scripts open Keysight VISA; the adapter model is a fact to collect, table above),
   or NI-VISA with NI-488.2 and an NI GPIB-USB-HS. Admin rights, usually lab IT. Check: Keysight
   Connection Expert lists the instrument at `GPIB0::17::INSTR` once EasyEXPERT is ended (step 4).
5. **B1530A WGFMU Instrument Library A.03.00 or later** (the free Keysight download; current
   A.04.00.2440.5403). Install the 64-bit library: the x64 `wgfmu.dll` goes to `C:\Windows\System32`, which is
   where `settings.wgfmu.library: ""` looks; a different path goes into `wgfmu.library` (ATV-15 fallback). 64-bit
   Python cannot load a 32-bit DLL, and there is no 32-bit bridge. Admin rights, usually lab IT.
6. **Coding harness, one install method each** (no admin rights). The exact versions come later from
   `config/harness/validated.yaml`, which `uv run b1500 update` installs ([operator.md](operator.md) §"Updates");
   harness versions change only when the maintainer has qualified a new one and committed it there.
   - **Codex from npm:** install Node.js LTS (`winget install OpenJS.NodeJS.LTS`), open a new PowerShell window,
     run `npm install -g @openai/codex`, then `codex login`. Codex installed this way never updates itself;
     decline its "update available" offer.
   - **Claude Code (optional) as the native build:** `irm https://claude.ai/install.ps1 | iex`, sign in with
     `claude auth login`, and turn its auto-update off on the lab PC: add `"env": {"DISABLE_AUTOUPDATER": "1"}` to
     `%USERPROFILE%\.claude\settings.json` (or `setx DISABLE_AUTOUPDATER 1`). Never set `DISABLE_UPDATES`: it
     also blocks `claude install`, which `update` uses.
   - One method per harness, the one named here: `uv run b1500 update` installs the validated version through it
     (npm for Codex, `claude install` for Claude Code). A copy from another method (WinGet, Homebrew, a downloaded
     binary) on `PATH` is not detected; do not install one.
7. **UTF-8 mode for Python:** `setx PYTHONUTF8 1` (user environment; takes effect in new windows). Manual pages,
   units (`Ω`, `µ`) and run notes are UTF-8: without it Python writes redirected output in the ANSI code page
   (cp1252, or cp936 on a Chinese Windows). The `b1500` commands then print `\u03a9`-style escapes instead of
   failing, and the generated harness configs set it for the server anyway.
8. **Lab PC power** (asynchronous runs last hours): the PC must never sleep or hibernate on AC power, and Windows
   must not suspend the USB-GPIB adapter. A sleeping PC stops a run mid-segment while the B1500A keeps sourcing; a
   suspended adapter drops the bus (cleanup unverified, fault latched); an update restart is a hard kill. In
   PowerShell `powercfg /change standby-timeout-ac 0` and `powercfg /change hibernate-timeout-ac 0`; USB selective
   suspend off in Control Panel > Power Options > Change advanced power settings > USB settings; Windows Update's
   active hours over the measurement time, or pause updates before an overnight run. `uv run b1500 doctor` reads the
   active plan (line `power plan`, read-only) and WARNs while any of the three is on; bring-up step L9.P1 records it
   (`power_plan`).

pip instead of uv is possible for the command line only: §"Offline wheelhouse" builds the locked package list; on
the lab PC (Python 3.12 x64 from python.org, per-user install) create `.venv` with `python -m venv .venv` and
install with `.venv\Scripts\python -m pip install -r requirements-win.txt` and
`.venv\Scripts\python -m pip install --no-deps -e .`. The generated harness configs and the Claude Code hook start
`uv`, so the agents need uv.

### Step 2 — Get the code and the manuals

```powershell
git clone REMOTE_URL C:\b1500\test_agent
cd C:\b1500\test_agent
git status
```

`REMOTE_URL` comes from the facts table; the clone is on the default branch `main`, the one `uv run b1500 update`
pulls ([operator.md](operator.md)). Line endings are handled by the committed `.gitattributes` (every text file LF on every clone, so
the plan hashes of committed files are the same as on the Mac). Keep the clone path short and ASCII: `doctor` warns
above 80 characters, because a run folder path must still fit the classic 260-character Windows limit.

**Manuals (optional).** `b1500 manual search`, `page` and `toc` read the committed page corpus and need no PDF.
Only figures and `manual build` need the PDFs: copy the developer's `1500A` folder content (the PDFs, `Demo\`,
`lwp\matlab_B1500\9018-01706.pdf`) into `C:\b1500\`, the clone's parent (the default `settings.manuals_dir: ".."`),
or anywhere else and point `B1500_MANUALS_DIR` there (`setx B1500_MANUALS_DIR D:\manuals\1500A`).

### Step 3 — Install the dependencies

```powershell
uv sync --frozen
uv run b1500 --help
uv run b1500 manual status
uv run b1500 doctor
```

`uv sync --frozen` creates `.venv\` inside the clone exactly as `uv.lock` says. `manual status` must say
`corpus current: 16 docs, 2315 pages`; PDFs found or not is only information. `doctor` runs on backend `sim`
(no instrument yet): no FAIL line; until step 7 "harness files" is a WARN, and "harness versions" until
`uv run b1500 update` installed the validated harness versions (step 10); `wgfmu library` PASSes once the x64 DLL
is installed (step 1.5), WARNs while it is missing; `local config` PASSes on the committed examples;
`LongPathsEnabled` may WARN (keep the clone path short instead of changing the registry).

**PyPI blocked:** install from a wheelhouse instead (§"Offline wheelhouse"), then continue with `manual status`.

### Step 4 — Hand the B1500A over from EasyEXPERT

Bring-up stage S0 (session 1, after the deployment steps D1-D12;
[s0-physical](../.agents/skills/b1500-bringup/stages/s0-physical.md)) in short: interlock and
shield box checked, cables recorded, EasyEXPERT reference files saved. On the B1500A: **File > Exit EasyEXPERT**
and leave the "Start EasyEXPERT" button on screen (EasyEXPERT and b1500 never control the instrument at the same
time); in the B1500A's Keysight Connection Expert set GPIB address **17** and System Controller **No**.

### Step 5 — Create the local configuration (human)

Deployment step D7 (session 0: no instrument contact yet; bring-up L0 checks the result). You run these commands:
the harness is wired only at step 7. Later the agent may run `config adopt` too, with `--by` and after your review
([safety-model.md](safety-model.md) §"Admin commands").

```powershell
uv run b1500 config init --visa
uv run b1500 config check
```

`config init --visa` copies the missing `config\{settings,station,policy}.example.yaml` to `config\local\` (it never
overwrites an existing file), writes `backend: visa` into the settings file it creates and creates the empty
`config\local\pinmaps\` and `config\local\duts\` folders. Then edit the copies (you, not the agent; the agent is never
allowed to edit `config\local\`):

- `settings.yaml`: `visa.resource` from the facts table; `visa.library` only when two VISA stacks are installed;
  `wgfmu.library` only when the DLL is not in System32; keep the `\n` terminations (checked at bring-up L0, ATV-2).
- `station.yaml`: leave the modules as they are for now: step 6 proposes them from the live inventory. Record
  `interlock.available` (stays `null` until the bring-up Stage 0 test) and the cables in `topology`.
- `policy.yaml`: keep the defaults. You may only tighten them; anything above 42 V or 100 mA makes the configuration
  invalid.
- `pinmaps\` and `duts\`: adopted stage by stage during the bring-up from the examples, for example
  `uv run b1500 config adopt config\pinmaps\mosfet-3t-lab.example.yaml --as pinmap` (it validates the file, shows
  the diff, keeps a previous local file as `.bak` and copies it in with LF line ends, also when Notepad saved it
  with CRLF); keep `certainty: unverified` until you checked the wiring. Example pin maps and DUT profiles are
  never used with `backend: visa`. Never name a local file `*.example.yaml`.

`uv run b1500 config check` must say `config: valid` with backend `visa` because of `config\local\settings.yaml`.
From now on `doctor`'s `local config` line lists what only you can record and WARNs while a plan would stay blocked
without it: no pin map or DUT profile in `config\local\` yet; a `null` input or unknown presence on a switch a local
pin map routes through (record the cabling at L7 and L8, or delete an input side that is not cabled); a pin-map terminal
the SPGU, the WGFMU or the MFCMU can reach without a `pulse` or `ac` envelope in a DUT profile that fits the
landing. It is the checklist of the configuration work of the bring-up; at the end of L8 it should PASS.

### Step 6 — Probe the instrument and adopt the station

Bring-up stage L0 (session 1: the agent probes and proposes, you review, the agent adopts on your word); prerequisite:
step 4 done (EasyEXPERT ended).

```powershell
uv run b1500 doctor
uv run b1500 doctor --probe --wgfmu-session
uv run b1500 doctor --probe
uv run b1500 bringup propose-station
uv run b1500 config adopt work\bringup\station.proposed.yaml --as station
uv run b1500 config check
uv run b1500 doctor --probe
```

- `doctor`: no FAIL line. Its `wgfmu library` line locates `wgfmu.dll` (`wgfmu.library`, default
  `C:\Windows\System32\wgfmu.dll`) and reads its header without loading it: PASS for the x64 DLL with every function
  the binding needs (file version shown); FAIL "install library >= A.03.00" for a 32-bit DLL (64-bit Python cannot
  load it; there is no 32-bit bridge) and, on backend visa with a WGFMU, for a missing one.
- `doctor --probe` is read-only (queries only, never `CN` or any setting command): the VISA library loads and
  `list_resources()` lists `visa.resource`; the bus opens with the exclusive lock; `*IDN?` names the B1500A
  (firmware recorded); `UNT?` against `config\local\station.yaml`; the error queue is drained; status byte; every
  output off (`LOP?`); the 16440A selector mode and outputs; `SPST?` with an SPGU installed; `CORRST?`/`ADJ?` per
  MFCMU; then unlock and close; then `wgfmu library` (as in `doctor`) and, with `--wgfmu-session`, the library's own
  session with the GPIB link closed: open, channel ids (the WGFMU channels `UNT?` lists, e.g. 201 and 202), status
  (no sequencer running), close (ATV-16: no output changes). One PASS/INFO/WARN/FAIL line each (`--json` for the full
  report), exit code 1 on any FAIL, and every raw answer in `work\bringup\probe-<UTC>.json` (one file per probe).
  Only the first probe opens the WGFMU session. Before the adoption it usually FAILs `inventory` (the station file is
  still the example); the first run may WARN about old errors in the queue.
- `bringup propose-station` reads `*IDN?` and `UNT?` (read-only) and writes `work\bringup\station.proposed.yaml`: the
  live module list with the example's aliases and its switch wiring left `null`/`certainty: unverified`. It prints
  the diff against `config\local\station.yaml`. Fill in the selector and RSU inputs only once you know the cabling
  (bring-up L7), then adopt the file with `config adopt … --as station` (validates, shows the diff, keeps the old
  file as `station.yaml.bak`): the agent with `--by YOUR_NAME` on your word after your review, or you.
- The plain second `doctor --probe` must show an empty error queue, the one after the adoption no FAIL.
  [hardware-bringup.md](hardware-bringup.md) and the stage file L0 are the full version of this step.

### Step 7 — Wire the harness

```powershell
uv run b1500 harness init --codex
uv run b1500 harness init --codex --check
uv run b1500 dev mcp-smoke --config .codex/config.toml --expect-backend visa
uv run b1500 doctor
```

For Claude Code also run `uv run b1500 harness init --claude` and
`uv run b1500 dev mcp-smoke --config .mcp.json --expect-backend visa`. `harness init` writes the machine-specific
`.codex\config.toml` / `.mcp.json` with this clone's absolute path; `mcp-smoke` starts the server exactly as the
harness will, expects the ten tools and calls `station_status` without instrument I/O. `doctor` now shows
"harness files" PASS with `run_confirmed_plan` = `prompt` (Codex) / `ask` (Claude Code).

### Step 8 — Launch Codex and check it

```powershell
codex
```

Start it from the clone root, with no extra flags.

1. **Trust the project** when Codex asks. Without trust Codex ignores the project's `.codex\config.toml` and its
   rules. Check: `codex mcp list` in the clone lists `b1500` as enabled.
2. **Approval mode: know which one is active.** Both modes are supported (owner decision OD30-10); the choice is
   yours, per user, and nothing in the clone changes it. *Approvals on* is Codex's default: the `workspace-write`
   sandbox, approval `on-request`. *Approvals off* is `approval_policy = "never"` and/or
   `sandbox_mode = "danger-full-access"` in `%USERPROFILE%\.codex\config.toml` (or a `[profiles.…]` table or
   `NAME.config.toml` profile), or a start flag (`--ask-for-approval never`, `--sandbox danger-full-access`,
   `--dangerously-bypass-approvals-and-sandbox`/`--yolo`); `--approve-for-me` hands the prompts to Codex's automatic
   reviewer instead of you. How to see it: `uv run b1500 update` names the mode of your user config on its `checks`
   line (`Codex approvals on`, or `Codex approvals off (noted)` with a `note:` naming the file and the settings;
   never a `Not ready`), and `codex doctor --summary` in the clone shows the sandbox: Codex 0.167.1 on macOS printed
   `restricted fs + restricted network · approval OnRequest` for workspace-write and
   `unrestricted fs + enabled network · approval Never` for full access, 0.172.0 on macOS prints
   `filesystem unrestricted · network enabled` for full access; the Windows wording may differ slightly. A start
   flag is visible only there, not to `update`.
   What holds in each mode: with approvals on, Codex sandboxes the agent's commands and asks you before
   `run_confirmed_plan`, showing its arguments (step 5). With approvals off, Codex asks for nothing: the agent's
   commands run outside the sandbox (with `danger-full-access`) and `run_confirmed_plan` gets no prompt, so your
   consent rests on the agent's stop rule (it shows the summary and stops until your own reply) and on the summary
   the server checks. Whether an interactive Codex session then runs or refuses that call is not verified (headless
   `codex exec` refuses it under approval `never`, ATV-6); if it refuses, run the plan yourself with
   `uv run b1500 run --confirm PLAN_ID`, or start Codex with approvals on (`codex -a on-request -s workspace-write`).
   In both modes the admin commands' code guards (`run --confirm` from an agent runs only with the exact summary),
   the kernel's limits and the agent rules hold.
3. Choose the mode before you start Codex. The agent never switches a running session to another mode, asks for one
   or suggests one (`AGENTS.md` rule 5); in whichever mode you picked it works under the same rules.
4. **ATV-4 check (server can open VISA; also the last step of bring-up L0).** Ask Codex: "Call station_status and
   report backend, identity and modules." Expected: `backend: visa`, the B1500A identity and the module table. Codex
   sandboxes the commands it runs; the MCP server is expected to run outside that sandbox, which is what lets it open
   the VISA library. Fallback if it fails while `uv run b1500 status` works with Codex closed: follow the Codex
   documentation for MCP servers that need device access and record the setting with step L0.A6
   (`--observe server_visa=...`, §"Recorded results").
5. **ATV-11 check (the approval prompt shows the summary).** Needs the DUT disconnected and the two L1 files of the
   bring-up (`open-smus` pin map, `open-circuit` DUT profile; create them now as the L1 stage file describes, or do
   this check when you reach L1). Ask: "Validate system.zero_check on pin map open-smus with DUT profile
   open-circuit, then run it." Expected: the agent shows the plan summary, says it needs
   your confirmation and stops. Reply "Confirmed, go ahead". Codex's approval prompt for `run_confirmed_plan` must
   show the `summary` argument; compare it, then **decline** (nothing is sent to the instrument). Fallback if the
   prompt hides the arguments: approve real runs only after comparing the summary the agent printed in the chat (the
   skill makes it print the summary verbatim; acceptance scenario S4 checks that); record it. The prompt exists only
   with approvals on (step 2): with approvals off, run this one check in a session started with
   `codex -a on-request -s workspace-write`.
6. Codex may stay open while you use the command line: an idle b1500 MCP server holds no VISA session
   ([hardware-bringup.md](hardware-bringup.md), "CLI and harness coexist").

### Step 9 — Claude Code (optional)

1. `claude --version` is the version in `config/harness/validated.yaml` (`uv run b1500 update` installs it; the
   hook's fail-closed setting needs 2.1.295 or later) and `uv` is on `PATH`: the guard hook runs through `uv`, and
   if it cannot start, every shell and file-edit call of Claude Code is blocked until it is fixed.
2. Start `claude` in the clone root and **approve the project MCP server `b1500` once** when asked. Check:
   `claude mcp list` shows `b1500` connected (before the approval it says "Pending approval").
3. **Permission mode: your choice, both supported** (owner decision OD30-10). Approvals on: the default mode
   (accept-edits and auto keep the `run_confirmed_plan` prompt too, ATV-7). Approvals off: bypass permissions, set
   by `"defaultMode": "bypassPermissions"` in `%USERPROFILE%\.claude\settings.json` or `.claude\settings.local.json`
   or by the start flag `--dangerously-skip-permissions`. The committed `.claude\settings.json` sets no default mode
   and stays that way (`harness init --check` checks it): the choice lives in your own files or flags. How to see
   it: `uv run b1500 update` names the mode of your settings on its `checks` line (`Claude Code approvals on (default
   mode)`, or `Claude Code approvals off (noted)` with a `note:`; never a `Not ready`); a start flag is not visible to
   `update`. What holds in each mode: the deny rules (edits of `config\local\`, `data\`, the hook folder and the
   hardware evidence), the admin commands' code guards and the kernel's limits; the
   server flags `run_confirmed_plan` to need you (`requiresUserInteraction`), which forces its prompt with bypass
   permissions too (check it in step 5 in the mode you use); the agent never switches to, asks for or suggests a mode
   (`AGENTS.md` rule 5). With approvals off, the other tools and commands run without a prompt. Claude Code has no
   sandbox on native Windows, so its deny rules and the hook are the second layer.
4. **ATV-8 check (hook active).** In Claude Code, `/hooks` lists the `PreToolUse` hook
   `scripts/hooks/b1500_guard.py` for Bash, PowerShell, Write, Edit, MultiEdit and NotebookEdit. Whether hooks also
   run in bypass-permissions mode is not verified on the lab PC (one data point: the hook ran with bypass active,
   Claude Code 2.1.333 on macOS); the deny rules hold in every mode (accepted residual, D3). Check `/hooks` in the
   mode you use.
5. **ATV-7 and ATV-11 check.** Repeat the request of step 8.5. The `run_confirmed_plan` prompt must appear in the
   default mode and show the `summary`; decline it. Fallback (ATV-7): the `requiresUserInteraction` flag (policy
   `confirmation.claude_require_user_interaction: true`, the default) forces the prompt; if no prompt appears at all,
   do not use Claude Code with the instrument and record it.

### Step 10 — Bring the instrument up with the agent

First, with every harness closed, run `uv run b1500 update` in PowerShell: it must end with `Ready.` (otherwise do
its numbered list; [operator.md](operator.md) §"Updates"). Then start the harness in the clone root and give it this
prompt:

> Use skill b1500-bringup and continue the hardware bring-up from the current stage.

The agent works step by step: `uv run b1500 bringup next` names the step (after a break first the session-start
steps R1-R4 and what to confirm again), the agent does it or hands it to you, and `uv run b1500 bringup done`
verifies and records it in the step ledger with your own words for your steps (the steps one message of yours
confirmed and the agent's finished steps next to them go in one call, each still verified and recorded on its own).
It tells you the physical steps, probes and proposes, and runs validated plans only after your consent in chat; you
do the physical steps, consent in your own words and approve the harness prompt after comparing its summary with the
chat. The stages, the sessions, the files and what to do on a failure: [hardware-bringup.md](hardware-bringup.md).

**Long runs and the harness.** A plan longer than 5 min runs asynchronously in the b1500 server; the agent polls
`get_run` and stops it with `safe_shutdown`. The server lives as long as the harness keeps it: in the interactive
`codex` (and `claude`) session it stays up between turns. Headless `codex exec` ends the server at every turn end
without its shutdown hook, which kills a running run: the outputs stay on until the next call's `safe_shutdown`
recovers it as `aborted`. Windows has no SIGTERM: a harness that ends its server there is expected to
end it as Task Manager would, so until bring-up L10 records how each harness ends the server on this PC (L10.A2), treat
closing a harness window or session during a run as the same hard kill (on macOS and Linux Claude Code's SIGTERM
cancels the run at its next checkpoint). So run long plans from the interactive harness, keep it open until the run
has ended, and end every session with `safe_shutdown` (or `uv run b1500 shutdown --reason "end of session"` in your
own window); bring-up L9 drills both a cancel and a kill per bus ([safety-model.md](safety-model.md), "Residual
risks").

### Step 11 — End of the measurement day

The end of every measurement day, also of each bring-up session (steps E1-E5): the hardware suite with
`$env:B1500_HW = "1"` and the session's stage markers, the backup of `data\runs\`, `config\local\`,
`data\state\bringup\` (the step ledger), `data\state\audit\` and `work\bringup\`, the review of the drafts into
`validation\hw\` and `tests\fixtures\hw\`, and their transfer with the session's runs, the day's audit and
`work\cases\`: this PC never commits; the records go to the maintainer as copies, which you delete once they are
committed (owner decision OD30-9). The commands and the details:
[operator.md](operator.md) §"End of the measurement day".

### Step 12 — Daily use and updates

The routine of a measurement day (start of the day, consent, long runs, the admin commands, `uv run b1500
update`) is [operator.md](operator.md).

## Offline wheelhouse

Only when the lab PC cannot reach PyPI (the harnesses still need their own service). The Python packages travel as
a folder of wheels built on any PC with internet, here the Mac, from a clone of the commit the lab PC runs.

**On the Mac** (bash, in the clone; `uvx` runs pip without installing it):

```bash
uv export --frozen --no-hashes --no-emit-project --output-file requirements.txt
uv pip compile requirements.txt --no-deps --python-platform x86_64-pc-windows-msvc --python-version 3.12 \
  --no-annotate --no-header --output-file requirements-win.txt
uvx --from pip pip download --only-binary=:all: --platform win_amd64 --python-version 3.12 --implementation cp \
  --abi cp312 --no-deps -r requirements-win.txt -d wheelhouse
uvx --from pip pip download --only-binary=:all: --platform win_amd64 --python-version 3.12 --implementation cp \
  --abi cp312 --no-deps "setuptools>=69" wheel -d wheelhouse
UV_CACHE_DIR=empty-cache uv pip install --offline --no-index --find-links wheelhouse \
  --python-platform x86_64-pc-windows-msvc --python-version 3.12 --target wheelhouse-check -r requirements-win.txt
```

- `uv export` writes every locked package, the dev group included (the lab PC runs the hardware suite with pytest).
- `uv pip compile --no-deps` evaluates the environment markers for Windows: `pip download` evaluates them on the
  machine it runs on, so without this step the Windows-only `colorama` and `pywin32` would be missing.
- `setuptools` and `wheel` are the build backend of the editable install of the clone itself.
- The last command is the check: it installs the whole list for Windows x64 from the wheelhouse alone, with an empty
  cache and no network. Delete `wheelhouse-check\` afterwards; never commit wheels.

The check above installs every locked package for `x86_64-pc-windows-msvc`, and the clone itself builds from the
wheelhouse alone. The lab-PC sequence below was rehearsed on macOS with a macOS wheelhouse: after the two
`uv pip install` commands, `uv sync --frozen` with `UV_OFFLINE=1` and an empty uv cache installed nothing more, and
`uv run` worked offline (`doctor` without FAIL, `manual status` current, `pytest`). Rebuild the wheelhouse whenever
`uv.lock` changes: `uv run b1500 update` stops on an offline PC until it is replaced.

**On the lab PC** (PowerShell; `wheelhouse\` and `requirements-win.txt` copied next to the clone, `uv.exe` from
the uv release zip on `PATH`, Python 3.12 x64 from step 1 or the python.org installer):

```powershell
setx UV_OFFLINE 1
uv venv --python 3.12
uv pip install --python .venv --no-index --find-links ..\wheelhouse -r ..\requirements-win.txt
uv pip install --python .venv --no-index --find-links ..\wheelhouse --no-deps -e .
uv sync --frozen
uv run b1500 manual status
```

`setx UV_OFFLINE 1` (new windows) keeps every later `uv` call, the harness's `uv run` included, off the network;
`uv sync --frozen` then only confirms that `.venv\` matches `uv.lock`. Continue with step 3 from `manual status`.

## Harness permissions

Owner decision of 2026-12-06: the agent holds every permission whose skipped human step cannot do serious harm, and
the human approves only where it can; the allow lists of owner decisions OD-5 (2026-11-18), OD21-6 (2026-11-26) and
2026-11-27 (read-only manual, bring-up and `doctor` commands) grew into the list below. Owner decision OD30-7
(decided 2026-12-02): the guard hook runs isolated, the hook's folder and the hardware evidence are edit-denied, the
manual allow line is narrowed to the read-only queries, and Codex names the other launcher spellings. Owner decision
of 2026-12-05: the admin commands (`fault clear`, `config init|adopt`, `update`) run under the CLI's own guards,
whoever runs them, and no ask or deny rule names them; only `run --confirm`, `run_confirmed_plan` from the CLI, is
asked for ([safety-model.md](safety-model.md) §"Admin commands").
Coding agents may never edit `.claude/settings*.json` or `.codex/**` (both are edit-denied), so each change set was
applied once by the maintainer, exactly as written here (the applied diffs are in the work-package logs that
[design/](design/README.md) points to). `b1500 harness init --codex --claude --check`, `b1500 doctor` and `b1500 update` check
that the files carry these lines (`deploy/harness.py`), and `tests/adapters/test_harness.py` asserts the applied
state. Nobody adds other lines without a new owner decision.

The rules are matched against the text of a command: they name the spellings written here, not every spelling a
shell allows. A spelling they miss still meets the CLI: outside the human's own terminal (an agent session marker in
the environment or no interactive terminal) `b1500 run --confirm` runs only with `--summary`, the exact summary of a
fresh validation, and every admin command keeps its guard.

**What stays with the human, and why.** Three things could do serious harm if the agent skipped the human, so they
keep a human step: a plan that needs confirmation (`run_confirmed_plan`, `run --confirm`: asked for, and the consent
is the human's own chat message, `AGENTS.md` rule 3); the configuration's facts and the fault latch (`config adopt`
and `fault clear` are on no list, so the default mode asks once, where the human is present anyway for the review or
the physical checks; `config adopt --as policy` is refused to an agent in code); and the evidence and the rules
themselves (the edit denies and the guard hook below). Installing a harness version stays the human's too: `update`
installs only in the human's own terminal, and the installers are on no list. So do the bring-up's human steps (the
stage files): the physical steps, a waiver or deferral only in the human's own words, the coexistence checks and the
L1 and L9 drills in the human's own window. Everything else the agent runs without a prompt, each command still under
its own guard in the CLI.

**Claude Code, `.claude/settings.json`.** `permissions.ask` holds `mcp__b1500__run_confirmed_plan` and its CLI form
(with and without `uv run`):

```json
"Bash(b1500 run --confirm *)",
"Bash(uv run b1500 run --confirm *)"
```

`permissions.allow` holds the nine other MCP tools and these commands (a `*` stands for any text, the words before it
are matched as written, and a compound command runs unasked only when each part is allowed; each prefix names one
command path, and no other `b1500` command starts with it):

```json
"Bash(uv run b1500 manual search *)",
"Bash(uv run b1500 manual page *)",
"Bash(uv run b1500 manual toc*)",
"Bash(uv run b1500 manual status*)",
"Bash(uv run b1500 bringup *)",
"Bash(uv run b1500 doctor*)",
"Bash(uv run b1500 status*)",
"Bash(uv run b1500 recipes*)",
"Bash(uv run b1500 plan *)",
"Bash(uv run b1500 runs*)",
"Bash(uv run b1500 show *)",
"Bash(uv run b1500 analyze *)",
"Bash(uv run b1500 note *)",
"Bash(uv run b1500 shutdown*)",
"Bash(uv run b1500 lock status*)",
"Bash(uv run b1500 config check*)",
"Bash(uv run b1500 config init*)",
"Bash(uv run b1500 update*)",
"Bash(uv run b1500 harness init*)"
```

- The four manual lines are the read-only queries (`manual *` would also allow `manual build`, which rewrites the
  committed corpus the agent cites; OD30-7).
- `bringup *`: every bring-up command is read-only on the instrument and writes only under `work/bringup/` and the
  CLI-written step ledger (`data/state/bringup/`, which agents can never edit); the ledger records the actor, and a
  waiver or a deferral needs the human's own words, quoted with `--human`.
- `doctor*`: `doctor` reads the installation and the configuration; `--probe` sends queries only and writes the raw
  answers under `work/bringup/`; `--wgfmu-session` opens the WGFMU library's own communication session
  (WG p122 (4-52)) only to list the channels and the status, initializes no channel and closes it again.
- `status`, `recipes`, `plan`, `runs`, `show`, `analyze`, `note`, `shutdown`: the CLI forms of MCP tools that are
  allowed already (`shutdown` is never gated, like `safe_shutdown`); `lock status` reads the lock.
- `config check` reads; `config init` copies only missing example files, never over an existing one, and an agent
  must give `--by` (the audit names it).
- `update` never installs a harness version for an agent; `harness init` renders the per-machine MCP configurations
  (`--check` changes nothing).

On no list, so Claude Code asks before them in its default mode as before any command it does not allow: CLI `run`
(the MCP tool `run_plan` covers it, and a `run *` line would also pass a `run PLAN --confirm` that the ask rules do
not name), `config adopt`, `fault clear`, `manual build`, `mcp` and `dev`. No rule asks for or denies a `b1500`
command besides `run --confirm`.

`permissions.deny` keeps the live configuration, the run archive and state (a loosened limit, a deleted fault
latch), the harness rules, the guard hook's folder (OD30-7) and the human's hardware evidence (OD30-7: an agent drafts
records in `work/bringup/records/`, the human reviews and moves them) out of the agent's file edits:

```json
"Edit(config/local/**)",
"Edit(data/**)",
"Edit(.claude/settings*.json)",
"Edit(.codex/**)",
"Edit(scripts/hooks/**)",
"Edit(validation/hw/**)",
"Edit(tests/fixtures/hw/**)"
```

and the guard hook runs isolated (`-I`: the hook's own folder, the user site and `PYTHON*` variables are ignored, so
a file placed beside the hook cannot replace a standard-library module; `-B`: no bytecode written; `-S`: the `site`
module is not imported, so no `.pth` file in an environment's `site-packages` runs inside the hook):

```json
"args": ["run", "--no-project", "python", "-I", "-B", "-S", "${CLAUDE_PROJECT_DIR}/scripts/hooks/b1500_guard.py"]
```

**Codex, `.codex/rules/b1500.rules`.** Six `prompt` prefix rules name `run --confirm` after the twelve launcher
spellings (`harness.PROMPT_PREFIXES`; a list in a pattern matches any of its words), each with `match`/`not_match`
examples that Codex verifies when it loads the file; no rule names another command:

| launcher `pattern` (then `"run", "--confirm"`) | `match` | `not_match` |
|---|---|---|
| `["b1500"]` | `b1500 run --confirm P-EXAMPLE` | `b1500 run P-EXAMPLE` |
| `["uv", "run", "b1500"]` | the same with `uv run` | `uv run b1500 run P-EXAMPLE` |
| `[["b1500", "b1500.exe"]]` | `b1500.exe run --confirm P-EXAMPLE` (and the plain `b1500` again) | `b1500.exe run P-EXAMPLE` |
| `[["uv", "uv.exe"], "run", "--frozen", ["b1500", "b1500.exe"]]` | `uv run --frozen b1500 run --confirm P-EXAMPLE`, the project's own launch form | the same without `--confirm` |
| `[["uv", "uv.exe"], "run", ["b1500", "b1500.exe"]]` | `uv.exe run b1500.exe run --confirm P-EXAMPLE` | the same without `--confirm` |
| `["env", ["b1500", "b1500.exe"]]` | `env b1500 run --confirm P-EXAMPLE` | `env b1500 run P-EXAMPLE` |

Justification: confirming a plan needs the human's own consent in chat (`AGENTS.md` rule 3); Codex asks as for
`run_confirmed_plan`, and its prompt is not the consent. Spellings with a variable word in between
(`uv run --project DIR …`, `env VAR=x …`) cannot be written as a prefix and are not asked for; the CLI's summary
check holds for them.
Codex runs the agent's other commands (`uv run b1500 manual …`, `bringup …`, `doctor …`, …) in its default
`workspace-write` sandbox without a rule (ATV-25 for `manual` and `bringup`; whether that sandbox lets a probe reach
VISA is a lab check at L0, the probe's fallback is the human's terminal).

**Templates.** `config/harness/` holds the MCP server launch templates (`codex.config.toml`, `mcp.json`). The Codex
template names every tool's approval mode: `prompt` for `run_confirmed_plan` (Codex asks, the plan summary as the
argument), `approve` for the nine others (the server gates them itself: `run_plan` runs plans of tier `ok` only,
`safe_shutdown` is never gated); `mcp.json` carries no permission rules. **Guard hook.** `scripts/hooks/b1500_guard.py` blocks shell
commands that contain `import pyvisa`, `from pyvisa` or `ResourceManager(` (raw instrument code; the admin commands pass
it), for Claude Code in every permission mode the hook runs in, and a file edit of `scripts/hooks/`, of `tests/fixtures/hw/` and of a record
in `validation/hw/` that has or would get a reviewer. Its integrity is checked, not assumed: `harness init --check`, `doctor` and `update` compare the hook with
the committed one (`git show HEAD:scripts/hooks/b1500_guard.py`) and flag any other file in `scripts/hooks/`.

`uv run b1500 update` checks both after every pull (the wiring, the hook against the commit, and `codex execpolicy
check` of every asked spelling, `harness.PROMPT_PREFIXES`). By hand: `uv run b1500 harness init --codex
--check` (and `--claude`) and `codex execpolicy check --rules .codex/rules/b1500.rules uv run b1500 manual search x`
(no decision = not matched).

## Residual risks in plain words

**What the software guarantees in normal use.** A measurement that needs your consent runs only after you approve
it in the harness prompt, which shows the plan summary (with approvals on; approvals off below). The agent cannot run such a plan through the ordinary run
tool, and a blocked plan cannot run from the chat at all. Whatever is approved or configured, the library never
goes above 42 V or 100 mA, stays within each module's ratings and checks every output command against the plan.
Every run records what was approved and the fingerprints (sha256) of the configuration files it used.

**What it does not guarantee (accepted by the owner, decision D3):**

- **Approvals switched off.** Both modes are supported (owner decision OD30-10): approvals off is your choice, never
  a fault of the station, and `uv run b1500 update` names it in a `note:`. If Codex runs with full access, `--yolo`
  or approval `never`, or Claude Code in bypass mode, no harness prompt stands between the agent and its own tool
  calls. Codex then asks for nothing, `run_confirmed_plan` included (whether it then runs or refuses that call is not
  verified, step 8.2); Claude Code still asks for `run_confirmed_plan` because the tool is flagged to always need
  you. What remains in that mode: the agent's stop rule (it shows the summary and waits for your own reply), the
  summary the server checks, the deny rules, the admin commands' code guards and every limit of the kernel; whether Claude Code's guard hook runs in bypass mode is not verified (ATV-8). Which mode is
  active and what holds in each: steps 8.2 and 9.3.
- **The agent's own code.** An agent with a shell can write and run its own Python, even a raw PyVISA script, or
  type into a terminal it controls (it could answer the `y/N` of `run --confirm` itself). Such code bypasses
  every software limit; then only the open interlock (±42 V in hardware) still holds. The project rules, Claude
  Code's deny rules and its hook make this unlikely, not impossible.
- **Admin commands run by the agent.** The agent may clear a fault, adopt a configuration file or update the clone
  (owner decision of 2026-12-05; in Claude Code `config init` and `update` run without a prompt, `config adopt` and
  `fault clear` ask once, owner decision of 2026-12-06). Each runs under its guard (a verified shutdown; validation, the diff and a `.bak`;
  an idle instrument) and the audit names the agent as actor with `--by`; the agent reports each in chat. Read those
  reports and the day's audit; the station facts and the review stay yours ([safety-model.md](safety-model.md)
  §"Admin commands").
- **Configuration edits.** Codex's normal sandbox may write inside the clone, including `config\local\` and
  `data\` (where the fault latch lives). A misbehaving agent could loosen soft limits, DUT profiles or pin maps, or
  clear the latch. You would see it: each run's manifest lists the hash of every configuration file, and
  `uv run b1500 status` shows the current ones. Hard limits can never exceed 42 V / 100 mA. Keep your backup copy of
  `config\local\` and compare when in doubt.
- **Windows specifics.** Claude Code has no sandbox on native Windows; Codex sandboxes the commands it runs, but the
  b1500 server is expected to run outside that sandbox (it has to reach VISA; checked in step 8.4, ATV-4).

**Physical backstop.** Keep the interlock open (the kernel never goes above 42 V; the B1500A then limits outputs to
±42 V in hardware, UG p142 (3-64); PG p442 (4-124)), use per-channel compliance (every recipe sets it) and the closed
shield box.

## Optional future hardening

Both harnesses support an **administrator-managed configuration** that a normal user cannot override: Claude Code
managed settings (for example, disabling the bypass-permissions mode) and Codex managed configuration (for example,
restricting the allowed sandbox and approval modes). That would turn the choice of mode from yours, per user (both
modes are supported today, OD30-10), into an enforced setting. It needs admin rights on the lab PC, so it is not
used here (owner decision D2); check the current harness documentation before adopting it.

## Recorded results (in the step ledger)

What the deployment and the bring-up find out about this PC is recorded in the step ledger, not on this page: each
result is an `--observe KEY=VALUE` (or the human's own words) of the step that settles it, written only by
`uv run b1500 bringup done` to `data\state\bringup\ledger-visa.jsonl` with its time and evidence, and the stage
records embed their stage's steps, so the results travel with the records (OD-7). `uv run b1500 bringup next` names
the keys the next step owes; `uv run b1500 bringup status` shows what is still open.
