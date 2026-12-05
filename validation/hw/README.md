# Hardware validation records (`validation/hw/`)

Reviewed records of the hardware bring-up (blueprint v2 7.1, 7.2, 7.4; skill `b1500-bringup`). This folder holds
human-reviewed records and the owner's accepted exceptions only. It is empty until the owner's hardware session: no
record may exist without real hardware runs, and no file here is ever written by a coding agent.

| File | Content |
|---|---|
| `<recipe_id>.yaml` | recipe record: the promotion evidence of one recipe (e.g. `mosfet.idvg.yaml`) |
| `stage-<stage>.yaml` | stage record: S0 checklist, L0 probe, L1 zero check, L10 handoff (e.g. `stage-l0.yaml`) |
| `exceptions/<step>.yaml` | owner-accepted exception: a deferred step that can never pass on this station (e.g. `exceptions/L8.A2.yaml`); fields `step` (the step id, equal to the file name), `reason`, `accepted_by`, `accepted_on` (`YYYY-MM-DD`); written by the owner only, never by an agent |

Schema: `ValidationRecord` in `src/b1500_test_agent/models/validation.py`; annotated template:
`.agents/skills/b1500-bringup/records/_TEMPLATE.yaml`. Records are `schema_version: 2`: they carry `steps`, the
step ledger's entries of the stage when the draft was made (step, how it was verified, verdict, time, who, the
evidence in one line). The ledger itself (`data/state/bringup/ledger-visa.jsonl`, written only by `uv run b1500
bringup done`) stays on the lab PC; the step list travels with the record. The station block keeps the instrument's
serial number only as `serial_sha256` (sha256 of the `*IDN?` serial field); `idn` has the serial replaced by 0, model
and firmware stay in clear (records are committed and pushed). Each run in `evidence` carries the
`software_version` it ran with (from its manifest), so a record shows whether its runs came before or after a fix.

Each ledger entry records the sha256 of the evidence it was verified against, as the files were when `done` ran:
each run's `manifest.json`, the probe record, drafts, JUnit reports, fixture folders and adopted configuration.
`uv run b1500 bringup check` does not verify that evidence again: it reads the ledger as written and lists its gaps
(a line that does not parse, end steps owed by a session that ended with a break, required steps whose latest entry
is not a pass).

## Review flow

1. On the lab PC the agent works a stage step by step (`uv run b1500 bringup next`, then `uv run b1500 bringup done
   STEP`, which verifies the step's evidence now and records pass or fail in the step ledger, one entry per call),
   runs the stage's plans (each confirmed by the human) and drafts the record with `uv run b1500 bringup record
   STAGE --run H... --operator NAME` into `work/bringup/records/`. The command refuses simulator runs (`S...`), a
   station on backend sim, runs whose files or recipe changed since the run, and runs of another backend. Measured
   values and each run's `software_version` are copied from the run archive; references the human gave are added
   with `--reference CHECK=VALUE`; the ledger's steps of the stage are copied into `steps`; `reviewer` stays empty.
   `result` is set only when every judged check is decided; a miss of a check whose criterion says "(provisional)"
   leaves it empty for the reviewer. Draft the stage record last: a stage record lists every step of the stage
   except the ones that come with or after the draft (record and review steps, `after_record` in `steps.yaml`), and
   the draft names any step still missing; a step the human deferred is listed in its `notes`, never as passed.
2. The human reviews in batches, one stage at a time, at the session's end (step E5); `uv run b1500 bringup status`
   lists the stage's drafts and the records it still needs. Per draft:
   - Open it next to its raw runs (`data/runs/.../<run_id>/`: `manifest.json`, `audit.jsonl`, `raw/`, `data.csv`,
     `analysis/`): every run id is an `H...` run of this stage, and its `software_version` is the code you expect
     (after a fix: one that contains it).
   - Check every value, reference, tolerance and run id; fill the items the stage leaves to observation (S0
     checklist, L1 drill) from your own observations.
   - `result`: `pass` when every judged check passed, else `fail`. A provisional criterion has no checked basis yet:
     after a miss of one you decide, and say why in `notes`.
   - Fill `reviewer` and `reviewed_on` (`YYYY-MM-DD`).
   - Move a passing record to the name its header gives: `validation/hw/<recipe_id>.yaml` or
     `validation/hw/stage-<stage>.yaml`. A failing record is not moved; the stage's step is repeated.
3. After the stage's last record: `uv run b1500 bringup check STAGE` (exit 0: no damaged ledger line, no owed end
   step and a passing latest entry for every required step of the stage), then `uv run b1500 bringup done <stage>.R
   --human "..." --by NAME` records the review step. `uv run b1500 bringup status` shows the stage `signed` only when
   every record of the stage is reviewed and every step passed (in the ledger of the lab PC, or in the step lists of
   the stage's reviewed records on another machine), and `signed_with_exceptions` (never plain `signed`) when every
   step that did not pass is an owner-accepted exception (item 4); a simulator rehearsal ends `rehearsed`, never
   `signed`.
   Fixtures from `uv run b1500 bringup capture` go to `tests/fixtures/hw/` after the same review.
4. A deferred step keeps its stage unsigned: `bringup check STAGE` lists it as a gap, its recipe has no hardware run
   to record, and the stage record is not set to `pass` while its `notes` list a deferred step (draft it again once
   the step has passed). Review and move the stage's other records as usual. A deferred step that can never pass on
   this station becomes an owner-accepted exception only when the owner writes `exceptions/<step>.yaml` here
   (`step`, `reason`, `accepted_by`, `accepted_on`); the agent never writes it or records the acceptance.
   The file counts only for a step that may be deferred, whose latest ledger entry is `deferred` (or that
   a reviewed record of its stage lists as deferred) and that has not passed since; otherwise `bringup status` lists
   it as not counted. With the exception the step no longer keeps its stage open: `bringup check STAGE` and the
   review step pass, the stage record may be `pass` with the step named in its `notes` as an owner-accepted
   exception, the stage is `signed_with_exceptions`, a recipe record that only excepted steps needed is no longer
   required, and the L10 record names every exception. An exception changes no recipe status: its recipes stay
   `sim_validated`.
5. Transfer (owner decision OD30-9): the lab PC never commits. What travels with the records and fixtures, and when
   the lab copies are deleted: [operator.md](../../docs/operator.md) §"End of the measurement day". The maintainer
   commits the records and fixtures on the Mac and pushes.
6. Promotion is a later developer change on the Mac: `status: hw_validated` in the recipe file and its reviewed record
   here (the record lists the hardware runs); the generated files follow (`uv run b1500 dev gen-index`,
   `uv run b1500 dev sync-harness`). No test pins a recipe's status (the commit with the first record also deletes
   the empty-folder tripwire in `tests/unit/test_recipe_check_promotion.py`). The recipes of one card are promoted
   one at a time, each on its own record; the card's `status` is the lowest status of its recipes (`uv run b1500 dev
   lint-skills`), so it becomes `hw_validated` with its last recipe.

## Promotion rule (`uv run b1500 dev recipe-check`)

- A recipe with `status: hw_validated` needs `validation/hw/<recipe_id>.yaml` that validates, is reviewed
  (`reviewer` and `reviewed_on` set), has `result: pass`, lists hardware runs (`H...`) and whose `recipe_sha256`
  equals the definition digest of the current recipe file. The digest is the sha256 of the file's parsed YAML
  content without the keys `status`, `provenance` and `card`, written as canonical JSON (keys sorted, no whitespace,
  UTF-8). It covers what the recipe measures (roles, parameters, quality, analyses, kind, version; also title and
  device types), so any change of those values invalidates the record, while the promotion itself, the card link,
  comments, formatting and key order do not. It is computed from the file, not from the code's recipe schema: a
  field added to the schema with a default leaves the digest of an unchanged recipe file, and so its record, valid.
  A schema default that a recipe file leaves out is code, not recipe content, and outside the digest.
- Every file here must be such a reviewed record, an exception file under `exceptions/` that validates (its name
  equals its `step`), or this README; a draft, a failing record, an unknown recipe or a misnamed file is a problem.
- The hardware suite (`tests/hardware/test_records.py`) also needs every passing stage record of schema version 2 to
  list every step of its stage as passed (`tests/hardware/records.py` check 7).
- A reviewed record whose recipe is not promoted yet is reported as a note (promotion pending).
