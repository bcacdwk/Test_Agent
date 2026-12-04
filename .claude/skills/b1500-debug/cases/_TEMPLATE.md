---
id: <YYYY-MM-DD>-<slug>          # = file name without .md; date of the observation
title: <one-line symptom>
status: draft                    # draft (written by the agent) | reviewed (set only by a human)
reviewed_by: null                # the human's name, set together with status: reviewed
runbook: <runbook id | new>      # the runbook that applied, or "new" if none did
backend: <sim | visa>            # backend of the runs
runs: [<run_id>]                 # every run of the observation (S... on sim, H... on visa), each annotated
open_questions: 0                # = the numbered items of "Open questions for the owner"
---
<!-- GENERATED from .agents/skills by b1500 dev sync-harness; edit the source -->

# <Title>

Draft written by the agent for human review. Facts come from runs, lab records and the human's answers; label every
guess. Backend `sim`: every value is SIMULATED.

## Symptom

What looked wrong, with the tool result that showed it.

## Data

Run ids, outcome, status-code counts, quality verdict, SNR and the values that looked wrong (with units).

## Checks

Each physical question asked and the human's answer; `station_status` findings, instrument errors, re-runs with
their plan ids; DUT hypotheses and what supports or rules out each.

## Result

What fixed it, or "Unresolved"; how often it was seen; the runbook or card change to propose (never applied by the
agent).

## Open questions for the owner

A numbered list (`1. ...`), one fact only the human can give per item. The human answers them in the sections
above, then sets `status: reviewed` and `reviewed_by` (agents never do).
