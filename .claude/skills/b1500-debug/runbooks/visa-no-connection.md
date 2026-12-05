---
id: visa-no-connection
title: No VISA connection to the B1500A
maturity: seed
sources: [config/settings.example.yaml (visa block), transport/visa.py, catalog/kinds/_smu_common.py (read_timeout_s), UG p90 (3-12) "GPIB address", EX p363 (4-69) "cannot be specified", lwp/matlab_B1500/test_IdVg.m (GPIB address 17)]
---
<!-- GENERATED from .agents/skills by b1500 dev sync-harness; edit the source -->

# No VISA connection

## Symptom

- Tool results with status `error` and `transport_error`: "Cannot load VISA library", "pyvisa is not installed",
  "`<action>` on GPIB0::17::INSTR failed: ...", or a timeout.
- `station_status` shows no identity or module list on backend `visa`.

On backend `sim` there is no VISA: a `transport_error` there comes from a simulated fault profile (for example a
disconnect or timeout in the scenario) or is a bug. Report it; nothing physical to check.

## Likely causes

1. Instrument off, still booting, or EasyEXPERT still running on the B1500A itself (it must be ended there,
   File > Exit, before external control: PG p23 (1-3); whether a FLEX client then sees a refusal, a timeout
   or answers is `TODO(verify)[L0.A8]`, recorded at bring-up L0).
2. Wrong resource string or GPIB address (factory default 17: UG p90 (3-12); the lab scripts use `GPIB0::17::INSTR`,
   `lwp/matlab_B1500/test_IdVg.m`) in the human's `config/local/settings.yaml`.
3. VISA library missing or the wrong one (`visa.library` empty means the vendor stack); two VISA stacks installed.
4. GPIB cable or USB-GPIB adapter loose; adapter not seen by the vendor connection tool.
5. Read timeout after `XE`: the link works (the audit shows the setup, then `XE`), but the measurement outlasted
   the computed read timeout (`2 x estimate + 10 s`, plus one power-line cycle per auto-ranged reading,
   `catalog/kinds/_smu_common.py`). The timeout shows near that value after `XE`, not at the open or a query.
   Auto-ranging overhead "cannot be specified" (EX p363 (4-69)), so a long auto-ranged sweep down to the lowest
   ranges, long integration or many points can exceed it. Remedy, as a new plan the human agrees to: limited
   ranging (`irange` where the recipe has it), shorter integration or fewer points; or the human raises
   `visa.read_timeout_scale` (1..10) in their `config/local/settings.yaml`. Never a raised limit, never a retry
   of the same plan unchanged.

Not this runbook: another VISA client on this PC holding the bus gives `busy` (`instrument_busy`, nothing sent),
and another b1500 process inside a transaction gives `busy` with the lock holder. b1500 itself holds the instrument
only during a call, so an open harness never blocks the CLI. Ask the human to close the other program, then retry
once. EasyEXPERT runs on the B1500A itself and is seen by neither lock: `busy` never means EasyEXPERT; its
effect on a FLEX client is cause 1 (the human also checks it is ended).

## First safe checks

1. `station_status`: backend, resource, config problems, lock holder, fault latch.
2. `uv run b1500 doctor` and `uv run b1500 config check` (read-only): Python, imports, config validity, data dir.
3. Read the exact error text; it names the step that failed (library, open, write, read). A read that timed
   out right after `XE` in the run's audit (`get_run(run_id, include=[audit])`) is cause 5, not the cable.
4. A run in progress when the link dropped could not verify its cleanup, so the fault latch is set; a
   `safe_shutdown` without a link latches it too (fail safe). Continue with
   [cleanup-failed-fault](cleanup-failed-fault.md) once the link is back.

## Physical checks to ask the human

- Is the B1500A powered and past its boot screen? Has EasyEXPERT released the instrument for external control?
- Is the GPIB cable seated at both ends; does the vendor connection tool (Keysight Connection Expert or NI MAX)
  list the instrument at the expected address?
- Is the address on the instrument the one in their `config/local/settings.yaml`?

## Do not

- Edit `config/local/settings.yaml` or switch the backend; the human edits their config.
- Write or run your own PyVISA script to "test the connection", or install drivers.
- Retry in a tight loop; one retry after the human answers is enough.

## Stop and call safe_shutdown

- The link dropped during a run: the instrument may still hold outputs, so the human checks the front panel
  first; call `safe_shutdown` once the link is back.
- The error persists after the human's checks: hand over with the exact error text and `b1500 doctor` output.
