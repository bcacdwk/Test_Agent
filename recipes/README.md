# Recipes

Every executable action of the kernel is a recipe: one YAML file per recipe, `recipes/<group>/<name>.yaml` with the
id `<group>.<name>` (`mosfet/idvg.yaml` is `mosfet.idvg`). A recipe is data: roles, parameters with ranges and units,
quality criteria, default analyses, its test card and its status. What it does on the instrument is the code of its
measurement kind (`src/b1500_test_agent/catalog/kinds/`); recipes hold no step language. `waveforms/` is the library
of committed waveform CSV files that a `file` parameter may name (ad-hoc files go to `work/waveforms/` and always need
confirmation).

| What | Where |
|---|---|
| Schema | `Recipe` in `src/b1500_test_agent/models/recipe.py`; loaded and checked against the kinds by `RecipeRegistry` (`src/b1500_test_agent/catalog/registry.py`) |
| List them | `uv run b1500 recipes` (families), `uv run b1500 recipes --family smu`; per module: [docs/coverage.md](../docs/coverage.md) |
| Check them | `uv run b1500 dev recipe-check` (schema, kind, card, analysis methods, `$param` references, waveform files, hardware promotion); part of `uv run b1500 dev gate` |
| Their cards | `.agents/skills/b1500-test/cards/<family>/` (each recipe names its card; the card lists its recipes) |
| Their analysis methods | the recipe lists in `src/b1500_test_agent/analysis/registry.py` |
| Add or change one | [docs/maintainer.md](../docs/maintainer.md) §"Cookbook" |

**Status.** `draft` (never `ok` on hardware), `sim_validated` (only with a model-truth test marked
`sim_truth("<id>")`) or `hw_validated` (only with a reviewed record in [validation/hw/](../validation/hw/README.md)
whose `recipe_sha256` matches the recipe's definition digest; otherwise the rules treat it as `sim_validated` and say
so). On the lab PC a `sim_validated` recipe's first run needs confirmation (`first_hw_run`).

**The definition digest** is the sha256 of the file's parsed content without `status`, `provenance` and `card`. A
promotion (status, provenance) keeps it; any other edit (a role, a parameter range, a quality or analysis key,
`version`) changes it and leaves the recipe's hardware record behind, so its next hardware run needs confirmation
again. Recipe ids are a public interface: a recorded recipe is never renamed.

**Who edits.** The maintainer, reviewed like code. Coding agents never write recipes (they run them through the
`b1500` tools); an ad-hoc measurement uses a `generic.*` recipe, which always needs confirmation on hardware.
