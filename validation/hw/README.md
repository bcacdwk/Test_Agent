# Hardware validation records (`validation/hw/`)

Reviewed records of the hardware bring-up (blueprint v2 7.1, 7.2, 7.4; skill `b1500-bringup`). This folder holds
human-reviewed records only. It is empty until the owner's hardware session: no record may exist without real
hardware runs, and none is ever written by a coding agent.

| File | Content |
|---|---|
| `<recipe_id>.yaml` | recipe record: the promotion evidence of one recipe (e.g. `mosfet.idvg.yaml`) |
| `stage-<stage>.yaml` | stage record: S0 checklist, L0 probe, L1 zero check, L10 handoff (e.g. `stage-l0.yaml`) |

Schema: `ValidationRecord` in `src/b1500_test_agent/models/validation.py`; annotated template:
`.agents/skills/b1500-bringup/records/_TEMPLATE.yaml`. Drafts are `schema_version: 2` (v2.1): they carry `steps`,
the step ledger's entries of the stage when the draft was made (step, how it was verified, verdict, time, who, the
evidence in one line, the entry's sha256). The ledger itself (`data/state/bringup/ledger-visa.jsonl`, written only by
`uv run b1500 bringup done`) stays on the lab PC; the step list travels with the record. Records without the key
(v2) are version 1 and still load. The station block keeps the instrument's serial number only as `serial_sha256`
(sha256 of the `*IDN?` serial field); `idn` has the serial replaced by 0, model and firmware stay in clear
(records are committed and pushed).

An entry's sha256 is computed from its ledger line as written (the canonical JSON of the line's object without the
`sha256` key) and covers the previous entry's sha256, and the evidence an entry pins is pinned by file bytes: each
run's `manifest.json`, the probe record, drafts, JUnit reports and fixture folders. None of these depends on the
code's data model, so a later code change that adds a field with a default to the ledger entry, the run manifest or
the probe report leaves the ledger, the evidence it pins and the `entry_sha256` values in records valid. A changed
value, a removed or added key, or a changed evidence file still breaks the chain or shows as a gap in
`uv run b1500 bringup check`.

## Review flow

1. On the lab PC the agent works a stage step by step (`uv run b1500 bringup next`, then `uv run b1500 bringup done
   STEP [STEP ...]`, which verifies each step's evidence and records it in the step ledger, one entry per step also
   when one call records a batch), runs the stage's plans (each confirmed by the human) and drafts the record with
   `uv run b1500 bringup record STAGE --run H... --operator NAME` into `work/bringup/records/`. The command refuses
   simulator runs (`S...`), a station on backend sim, runs whose files or recipe changed since the run, and runs of
   another backend. Measured values are copied from the run archive; references the human gave are added with
   `--reference CHECK=VALUE`; the ledger's steps of the stage are copied into `steps`; `reviewer` stays empty. Draft
   the stage record last: a stage record lists every step of the stage except the ones that come with or after the
   draft (record and review steps, `after_record` in `steps.yaml`), and the draft names any step still missing.
2. The human reviewer opens the draft next to the raw runs (`data/runs/.../<run_id>/`: `manifest.json`,
   `audit.jsonl`, `raw/`, `data.csv`, `analysis/`) and checks every value, reference, tolerance and run id, and the
   step list against `uv run b1500 bringup check STAGE` (exit 0: every step of the stage passed and still
   verifies). Items the stage leaves to observation (S0 checklist, L1 drill) are filled in from the reviewer's own
   observations.
3. The reviewer sets `result` (`pass` or `fail`), fills `reviewer` and `reviewed_on` and moves the file to the
   name its header gives: `validation/hw/<recipe_id>.yaml` or `validation/hw/stage-<stage>.yaml`. A failing
   record is not moved; the stage is repeated.
4. `uv run b1500 bringup done <stage>.R --human "..." --by NAME` records the review step. `uv run b1500 bringup
   status` shows the stage `signed` only when every record of the stage is reviewed and every step passed (in the
   ledger of the lab PC, or in the step lists of the stage's reviewed records on another machine); a simulator
   rehearsal ends `rehearsed`, never `signed`. Fixtures from `uv run b1500 bringup capture` go to
   `tests/fixtures/hw/` after the same review.
5. Transfer (owner decision OD30-9): the lab PC never commits. Copy `validation/hw/` and `tests/fixtures/hw/` to
   the shared folder; the maintainer commits them on the Mac and pushes. Before the next `uv run b1500 update` on
   the lab PC, delete the copies there: `update` names untracked files that an incoming commit adds and says
   whether their bytes are identical.
6. Promotion is a later developer change on the Mac: `status: hw_validated` in the recipe file (and the run ids in
   `provenance.validation_runs`) and its reviewed record here; the generated files follow (`uv run b1500 dev gen-index`,
   `uv run b1500 dev coverage --write`, `uv run b1500 dev sync-harness`). No test pins a recipe's status (the commit
   with the first record also deletes the empty-folder tripwire in `tests/unit/test_recipe_check_promotion.py`). The
   recipes of one card are promoted one at a time, each on its own record; the card's `status` is the lowest status of
   its recipes (`uv run b1500 dev lint-skills`), so it becomes `hw_validated` with its last recipe.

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
- Every file here must be such a reviewed record (or this README); a draft, a failing record, an unknown recipe
  or a misnamed file is a problem.
- The hardware suite (`tests/hardware/test_records.py`) also needs every passing stage record of schema version 2 to
  list every step of its stage as passed (`tests/hardware/records.py` check 7).
- A reviewed record whose recipe is not promoted yet is reported as a note (promotion pending).
