# Operator guide: daily use at the lab PC

The routine of a measurement day once the lab PC is set up. The first time:
[deployment-windows.md](deployment-windows.md) (installation, session 0), then [hardware-bringup.md](hardware-bringup.md)
(the bring-up stages). Commands run in PowerShell in the clone folder (`C:\b1500\test_agent`).

## Start of the day

1. The interlock test of bring-up stage S0 (the User Guide asks for it daily, UG p142 (3-64)); EasyEXPERT ended on
   the B1500A (File > Exit, the "Start EasyEXPERT" button left on screen); DUT and shield box as the plan expects.
2. `uv run b1500 doctor`: no FAIL line, `harness versions` PASS (else update first, below), and before a run of hours
   `power plan` PASS (the PC must not sleep, hibernate or suspend the USB-GPIB adapter; set Windows Update's active
   hours over the measurement time or pause updates, since an update restart is a hard kill).
3. `uv run b1500 status` (or `station_status` through the agent): no fault latched, no lock holder, no running run.
4. Start the harness in the clone root (`codex`, or `claude`) in the mode you chose: approvals on or off are both
   supported (owner decision OD30-10; what holds in each and how to see which is active: deployment steps 8.2 and
   9.3). The agent never switches the mode, asks for another or suggests one. During the bring-up the agent opens
   each session with steps R1-R4 and closes it with E1-E5 (`uv run b1500 bringup next`).

## Working with the agent

- **Consent.** A plan that needs confirmation stops with its one-line summary. Reply in your own words; then the
  harness asks you to approve `run_confirmed_plan`: compare its summary with the one in the chat, then approve. With
  Codex in approvals-off mode there is no such prompt, so compare the summary in the chat before you reply
  (deployment step 8.2 says what holds and what to do if Codex refuses the call). A blocked plan never runs; ask for
  an alternative inside the limits, or change `config\local\` yourself.
- **CLI and harness coexist.** The CLI works while a harness is open; a call answers `busy` while another VISA program
  on this PC holds the instrument ([hardware-bringup.md](hardware-bringup.md) §"CLI and harness coexist").
- **Long runs.** A plan longer than 5 min runs asynchronously in the b1500 server; the agent follows it with `get_run`
  and stops it with `safe_shutdown` (or you: `uv run b1500 shutdown --reason "WHY"` in another window). Keep the
  harness session open until the run has ended. On Windows, closing the harness window or ending the session during a
  run counts as a hard kill until bring-up L10 shows otherwise: the run stops without its cleanup, the outputs stay on
  until the next `safe_shutdown`, which recovers the run as `aborted`. Headless `codex exec` ends the server at every
  turn end. End every session with `safe_shutdown`.
- **Admin commands: who may run them.** You or the agent (it reports each in chat; the audit's actor is `human` only
  in your own terminal): `uv run b1500 run --confirm PLAN_ID` (the agent only with the exact summary, after your
  consent), `uv run b1500 fault clear` (its safe shutdown must verify; the agent gives `--by`, `--reason`),
  `uv run b1500 config init|adopt` (the agent gives `--by`; the station facts are yours), `uv run b1500 update`.
- **A failure, a fault or a bug:** [hardware-bringup.md](hardware-bringup.md) §"A failure, a fault or a code defect".

## Updates

Close every harness window, then type `uv run b1500 update` (the agent may run it too; restart the harness after it;
if its sync fails inside the harness on Windows, close the harness and run it yourself). It pulls `main`, runs
`uv sync --frozen`, re-renders drifted harness configs, brings each installed harness to the version in
`config/harness/validated.yaml` (only in your own terminal: it asks first, then runs the one installer), runs the
free checks and ends with `Ready.` or `Not ready. Do this:` and a numbered list (lines starting with `note:` block
nothing). `uv run b1500 update --check` shows the same verdict and changes nothing.

- It waits for an idle instrument: a held lock, an in-flight marker or a latched fault stops it before the pull (let
  the run end or run `uv run b1500 shutdown`; have a latched fault reviewed and cleared). For a latch only a fix
  can clear, `uv run b1500 update --with-fault` pulls the fix and keeps the latch: `Not ready.` until it is cleared.
- It changes nothing it cannot finish: a changed tracked file, another branch (`git switch main`), local commits, no
  network, or an untracked copy of a file the incoming commits add (git refuses to overwrite it; below) stop it with
  one plain message. `git pull` never touches `config\local\` or `data\`.
- A new harness version arrives only through `validated.yaml`, after the maintainer qualified it; `doctor` warns while
  an installed harness differs. After a version change repeat the interactive checks of deployment steps 8.2, 8.5 and,
  for Claude Code, 9.4-9.5, and the maintainer runs `uv run b1500 dev harness qualify --windows` once on this PC.
- With an offline wheelhouse, an update that changes `uv.lock` stops: a new wheelhouse is needed
  ([deployment-windows.md](deployment-windows.md) §"Offline wheelhouse").

## End of the measurement day

```powershell
$utc = (Get-Date).ToUniversalTime().ToString("yyyyMMdd'T'HHmmss'Z'")
$env:B1500_HW = "1"; uv run pytest -m "hardware and (hw_l1 or hw_l2 or hw_l3)" -rs --junitxml "work\bringup\hw-$utc.xml"
uv run b1500 bringup status
robocopy data\runs D:\b1500-backup\runs /E
robocopy config\local D:\b1500-backup\config-local /E
robocopy data\state\bringup D:\b1500-backup\state-bringup /E
robocopy data\state\audit D:\b1500-backup\state-audit /E
robocopy work\bringup D:\b1500-backup\work-bringup /E
```

1. **Hardware suite** (step E2): one marker per stage the session touched, combined with `or` (session 2: L1-L3 as
   above); its JUnit file is the evidence `bringup done E2 --draft` takes. Without `B1500_HW=1` every hardware test
   only skips; `-rs` lists the skips. The time stamp has no `:` (Windows file names).
2. **Backup** (step E4; target from the deployment facts table): the run archive, your configuration, the step ledger
   (`data\state\bringup\ledger-visa.jsonl`), the daily audit and `work\bringup\` (probe records, drafts, fixtures,
   JUnit files). A lost ledger cannot be rebuilt: only the stages signed by reviewed records survive it.
3. **Review the drafts** (step E5). `bringup status` lists the stages and records. Check every draft in
   `work\bringup\records\` against its raw runs, fill `reviewer` and `reviewed_on`, and move it to the name in its
   header under `validation\hw\`; move the fixtures you accept from `work\bringup\fixtures\` to `tests\fixtures\hw\`
   ([validation/hw/README.md](../validation/hw/README.md)). Nothing there ever comes from a simulator run.
4. **Transfer** (owner decision OD30-9): this PC never commits. Copy the new files of `validation\hw\` and
   `tests\fixtures\hw\`, `work\bringup\`, `work\cases\` (the agent's case drafts), the session's run folders
   (`data\runs\...\H...`) and the day's audit (`data\state\audit\`) to the shared folder (deployment facts
   table). The maintainer commits the records and fixtures on `main`, promotes the recipes and keeps the runs and
   the audit outside git. Delete your copies of records and fixtures once committed: while such a copy is still
   here, the incoming commit cannot overwrite it, so `uv run b1500 update` pulls nothing and reports git's refusal.
