---
id: async-run-interrupted
title: Asynchronous run interrupted (harness closed, server killed at turn end, host crash, stop request)
maturity: seed
sources: [blueprint v2 2.6 (async runs, abort file, shutdown hook, residual), blueprint v2 7.4 stage L9, progress WP5.6, progress WP7.7 (codex-cli headless turn end), session/transaction.py (in-flight recovery), session/inflight.py (markers per resource, finalize records), catalog/running.py (orphaned and unfinalized runs), service/status.py (interrupted_run)]
---
<!-- GENERATED from .agents/skills by b1500 dev sync-harness; edit the source -->

# Asynchronous run interrupted

## Symptom

- A long run that returned `outcome: running` is no longer followed: the turn ended, the coding agent or its MCP
  server was closed or restarted, the PC rebooted.
- `get_run(run_id, include=[summary, progress])`: `cancelled` with "MCP server stopping (stdin closed)" or
  "(SIGTERM)"; or "has no manifest yet" with what holds the run and what will archive it; or `aborted` with
  "ended without finalizing it ... archived by ...".
- `station_status`: status `fault`, `error_code` `interrupted_run` ("INTERRUPTED: ... outputs may be on", or outputs
  on while no run holds the instrument), first next step `safe_shutdown`; `run_plan` refused with "in-flight marker"
  (R-FAULT-01).

## Likely causes

1. The harness closed the server's stdin or sent SIGTERM (Claude Code ending a session on macOS or Linux): the
   server's shutdown hook asked the run to stop; it cancelled at its next checkpoint with a verified cleanup and
   auto-calibration restored: `cancelled`, rows in `partial.csv`. Nothing is left to recover. Windows has no
   SIGTERM: until bring-up L10 records how each harness ends its server on the lab PC, a closed session there
   counts as cause 2.
2. The server died without its hook: codex-cli ends the MCP server at the end of every headless turn (WP7.7), a
   closed session on Windows (see 1), Task Manager, a crash, a power cut. The run's transaction never ended:
   outputs stay as they were (SMU bias, SPGU output and selector route, WGFMU connection, `CM 0`) until the next
   transaction on that instrument, and its in-flight marker (one per resource) stays. That transaction (call
   `safe_shutdown` first) runs the recovery cleanup over every bus, restores auto-calibration from the marker and
   archives the run `aborted` from its start record (its consent record and summary) with its partial rows or raw
   responses. A process that died after its cleanup but before its archive left a finalize record: the next run,
   `safe_shutdown` or `list_runs` archives that run `aborted`.
3. A stop request from another process (`safe_shutdown`, or the human's `uv run b1500 shutdown`): `cancelled` at a
   checkpoint. Not a fault.
4. The recovery could not verify the outputs (link lost, stuck output): fault latched.

## First safe checks

1. `safe_shutdown("interrupted run <id>")`: never gated; cancels the run if it still runs in any process, else its
   transaction is the recovery. Read "cleanup verified (...)", `cancelled_run` and the cleanup's `restore` step.
2. `station_status`: status `ok` again (no `interrupted_run`), no in-flight marker, no `active_run`, lock free, no
   fault latched. A marker of another resource or a legacy one that names none is reported, never recovered from
   here: tell the human.
3. `get_run(run_id, include=[summary, progress, data, audit])`: outcome `cancelled` or `aborted`,
   `cleanup_verified`, done/total, the data note PARTIAL, audit `run_cancelled` or `recovery_cleanup`. Still "has no
   manifest yet": do what its next step says (`safe_shutdown` or `list_runs` archives it); "nothing will archive
   it" is final: report the folder as unarchived, never write its files.
4. `list_runs()` archives ended runs whose process died and lists them `aborted`; `list_runs(status="running")` is
   empty afterwards.

## Physical checks to ask the human

- Hardware, cause 2: how long the station sat between the kill or closed session and the recovery (the stress,
  pulse or WGFMU level stayed on that long: extra stress on the DUT); front panel outputs and the high-voltage LED;
  is the same DUT still landed.
- Whether the session was ended on purpose. Long plans need a session that stays open while they run: an
  interactive one, or the human polls `uv run b1500 runs --status running` in their own terminal.
- Whether to repeat the measurement, on this DUT (pre-stressed: say so) or on a fresh one.

## Do not

- Restart, resume or "continue" the run: a repeat is a new `validate_plan` and, for `needs_confirmation`, the
  human's new consent.
- Report partial rows as a complete run, merge them with another run, or derive values the card does not allow
  from partial data (label them partial, with the time or cycles reached).
- Delete or edit in-flight markers (`inflight-<resource>.json`, legacy `inflight.json`), abort files
  (`abort-<resource>.json`), finalize records, lock files or anything under `data/**`; kill processes; run
  `b1500 fault clear` (human only).
- Write "cleanup verified" before a tool result says so.

## Stop and call safe_shutdown

- Always first (check 1). Report: run id, outcome, cleanup verified or not, the `restore` step, partial rows with
  done/total, and (cause 2) that the outputs stayed on until the recovery.
- Recovery unverified, a fault latched, the lock held by a process that is gone, or the run still `running` after
  `safe_shutdown`: stop, runbook [cleanup-failed-fault](cleanup-failed-fault.md), wait for the human.
