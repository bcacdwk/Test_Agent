---
id: cleanup-failed-fault
title: Failed cleanup and the fault latch
maturity: seed
sources: [session/fault.py, session/cleanup.py, session/transaction.py, service/shutdown.py, adapters/cli/core.py (fault clear)]
---
<!-- GENERATED from .agents/skills by b1500 dev sync-harness; edit the source -->

# Failed cleanup, fault latched

## Symptom

- A tool result with status `fault` and `fault_latched` (every sourcing call refuses) or `cleanup_unverified`
  (the run's cleanup could not prove the outputs safe).
- `station_status` shows `fault: LATCHED: <reason>`, possibly an in-flight marker (`interrupted_run`).
- A run whose cleanup report says `verified: unverified` or lists a FAILED step.

## Likely causes

After every run the core aborts, zeroes, disconnects, drains the error queue and verifies that every output is
off. When that cannot be verified, even after a device clear and one retry, it latches the fault (`fault.json`,
one per data folder, every instrument). The latch record holds the reason, the run id, the time and whether that
cleanup left the WGFMU unconfirmed (an unreadable record counts as unconfirmed); it keeps no auto-calibration
setting, so an asynchronous run's `CM 0` can stay, also after the clear.

1. The instrument link dropped or timed out during the run or the cleanup (see
   [visa-no-connection](visa-no-connection.md)).
2. An output did not go to 0 V (stuck output; simulator fault `ignore_dz`), or zero/disconnect commands failed.
3. A previous process died mid-run: its in-flight marker is recovered by the next transaction on that instrument
   or `safe_shutdown` (runbook [async-run-interrupted](async-run-interrupted.md)); an unverified recovery latches.
4. A `safe_shutdown` without an instrument link (fail safe), or an unreadable latch file (counts as latched). A
   latch that could not be written to disk is held by the process that set it and its in-flight marker stays, so
   every process recovers first.
5. Hardware only: the `LOP?` positive control failed (reason "LOP? positive control failed", audit line
   `lop_positive_control`): right after `CN` an output that had just been switched on read `00`, so `LOP?` cannot
   prove anything off on this instrument. The run stopped before applying any level; every later run
   ends the same way. A bring-up finding for the human and the developer, not a measurement problem.

## First safe checks

1. `safe_shutdown(reason)`: never gated, also runs with a latched fault or an invalid configuration (on the files
   that load). It may verify the outputs now, but it never clears the latch.
2. `station_status`: fault reason and run id, outputs on, instrument errors, lock holder.
3. `get_run(run_id, include=[summary, audit])` for the run named in the fault: which cleanup step failed, the
   outputs read back, errors drained.
4. Read-only tools keep working (`station_status`, `list_runs`, `get_run`, `analyze_run`); runs refuse until the
   latch is cleared. Do not retry them.

## Physical checks to ask the human

- Front panel: is any output still on, the high-voltage LED lit, an error shown?
- Is the DUT still biased? If an output may be on, the human makes the station safe by the lab's own procedure
  before anything else.
- Cables, GPIB link and instrument power, if the link dropped.

After these checks, and only once the human answered the physical ones, clear the latch yourself (the harness may
ask once; or the human runs it in their own terminal, where `--by` defaults to their login name, `--reason` optional):

```text
uv run b1500 fault clear --by NAME --reason TEXT
```

`--by` names whose checks the clear acts on, `--reason` why the station is safe again (at most 300 characters);
the day's audit records both and the actor (agent or human). It runs a safe shutdown first and clears the latch only
if every output reads off at 0 V and the error queue was read and empty; otherwise it refuses and clears nothing.
With the WGFMU unconfirmed, that shutdown also needs a WGFMU `abort` that works: a failed one is no longer covered
by `initialize` and refuses the clear. If it refuses and lists instrument errors, review them with the human before
running it again. Report the clear (or its refusal) in chat. The clear itself sends no further command and turns no
auto-calibration back on: R-CAL-01 reports its state before each run; tell the human if it is off.

Refused because the safe shutdown itself fails through a suspected code defect (the instrument answers as the
manual says, the kernel refuses, misreads or fails): draft the case (SKILL part 7) and end the session. The fix
comes by `uv run b1500 update --with-fault` (it pulls while the latch stays; a held lock or an in-flight marker
stops it) and a harness restart, then the clear on the new code and bring-up R1-R4 (`docs/hardware-bringup.md`
"A failure, a fault or a code defect", item 5).

## Do not

- Clear the latch before the checks above, without the human's answers to the physical checks, or with a reason
  you did not establish; never repeat a refused clear without a new finding.
- Delete or edit the latch file, an in-flight marker or anything under `data/**`.
- Work around the latch with the sim console, own scripts, another backend or config edits.
- Call the fault "probably harmless" and continue measuring.

## Stop and call safe_shutdown

- Always: a latched fault ends the measurement in progress. Call `safe_shutdown(reason)`, report the fault reason,
  the run id, the failed step and the outputs read back, ask the physical checks and wait for the human.
- After a verified clear: back to skill `b1500-test`; start with `station_status` and a new `validate_plan`.
