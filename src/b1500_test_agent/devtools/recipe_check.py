"""``b1500 dev recipe-check``: load ``recipes/`` against the measurement kinds, list every problem with each recipe's
status and backends, and enforce the promotion rule against ``validation/hw/``.

**Promotion rule.** ``hw_validated`` iff ``validation/hw/<recipe_id>.yaml`` is a reviewed (``reviewer``,
``reviewed_on``), passed ``ValidationRecord`` of hardware ``H…`` runs that pins the current definition digest
(``recipe_sha256`` = the registry's ``definition_sha256``). Every file there is such a record (recipe or
``stage-<stage>.yaml``), the ``README.md`` or an owner-accepted exception ``exceptions/<step>.yaml`` (an
``AcceptedException`` named after its step; whether it counts against the ledger is ``b1500 bringup status``'s
check). A reviewed record of a recipe not promoted yet is a note, as is a stale
one; for an ``hw_validated`` recipe a stale record is a problem. The server applies the same rule (R-REC-01): an
``hw_validated`` recipe without its record counts as ``sim_validated``.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import Field, ValidationError

from b1500_test_agent.catalog.registry import RecipeRegistry, display_path, read_record
from b1500_test_agent.models.common import StrictModel, ValidationStatus
from b1500_test_agent.models.validation import EXCEPTIONS_DIR, VALIDATION_DIR, AcceptedException, ValidationRecord
from b1500_test_agent.paths import Paths

README = "README.md"


class RecipeRow(StrictModel):
    id: str
    kind: str
    status: ValidationStatus
    runnable: dict[str, bool]
    source: str
    card: str | None
    record: str | None = None


class RecordRow(StrictModel):
    """One file in ``validation/hw/`` and its verdict (``problems`` empty = a valid reviewed record, or with ``step``
    set a valid exception file)."""

    path: str
    key: str | None = None
    stage: str | None = None
    step: str | None = None
    """The step of an owner-accepted exception file (``exceptions/<step>.yaml``)."""
    problems: list[str] = Field(default_factory=list)


class RecipeCheckReport(StrictModel):
    ok: bool
    root: str
    validation_dir: str = ""
    recipes: list[RecipeRow] = Field(default_factory=list)
    records: list[RecordRow] = Field(default_factory=list)
    problems: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


def exception_row(path: Path, shown: str) -> RecordRow:
    """One file of ``validation/hw/exceptions/``: an ``AcceptedException`` named ``<step>.yaml``, else its problem."""
    if path.suffix != ".yaml":
        return RecordRow(path=shown, problems=["validation/hw/exceptions/ holds <step>.yaml exception files only"])
    try:
        accepted = AcceptedException.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError) as exc:
        reason = exc.errors()[0]["msg"] if isinstance(exc, ValidationError) else type(exc).__name__
        return RecordRow(path=shown, problems=[
            f"not an accepted exception (step, reason, accepted_by, accepted_on): {reason}"])
    stage = accepted.step.split(".", 1)[0]
    if path.name != f"{accepted.step}.yaml":
        return RecordRow(path=shown, stage=stage, step=accepted.step,
                         problems=[f"the exception of {accepted.step} is named {accepted.step}.yaml"])
    return RecordRow(path=shown, stage=stage, step=accepted.step)


def load_records(folder: Path, repo_root: Path) -> tuple[dict[str, ValidationRecord], list[RecordRow]]:
    """Every file of ``validation/hw/``: the valid reviewed records by key (recipe id or ``stage-<stage>``) and one
    row per file with its problems (``README.md`` is skipped; ``exceptions/`` files are checked as
    ``AcceptedException``)."""
    exceptions = folder / EXCEPTIONS_DIR[-1]
    records: dict[str, ValidationRecord] = {}
    rows: list[RecordRow] = []
    if not folder.is_dir():
        return records, rows
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        shown = display_path(path, repo_root)
        if path.parent == folder and path.name == README:
            continue
        if path.parent == exceptions:
            rows.append(exception_row(path, shown))
            continue
        if path.parent != folder or path.suffix != ".yaml":
            rows.append(RecordRow(path=shown, problems=[("validation/hw/ holds <recipe_id>.yaml, stage-<stage>.yaml, "
                                                        "README.md and exceptions/<step>.yaml only")]))
            continue
        record, problems = read_record(path)
        if record is None:
            rows.append(RecordRow(path=shown, problems=problems))
            continue
        rows.append(RecordRow(path=shown, key=record.key, stage=record.stage, problems=problems))
        if not problems:
            records[record.key] = record
    return records, rows


def promotion_problems(registry: RecipeRegistry, records: dict[str, ValidationRecord], rows: list[RecordRow]) \
        -> tuple[list[str], list[str]]:
    """``(problems, notes)`` of the promotion rule (module docstring)."""
    problems = [f"{row.path}: {problem}" for row in rows for problem in row.problems]
    notes: list[str] = []
    known = set(registry.ids())
    for row in rows:
        if row.key is not None and "." in row.key and row.key not in known:
            problems.append(f"{row.path}: no registered recipe {row.key}")
        if row.step is not None and not row.problems:
            notes.append(f"{row.path}: owner-accepted exception of {row.step} (whether it counts against the ledger: "
                         "`uv run b1500 bringup status`)")
    for recipe_id in registry.ids():
        entry = registry.entry(recipe_id)
        recipe, digest = entry.recipe, entry.definition_sha256
        record = records.get(recipe_id)
        if recipe.status == "hw_validated":
            if record is None:
                problems.append(f"{registry.source(recipe_id)}: status hw_validated without a reviewed record "
                                f"validation/hw/{recipe_id}.yaml (promotions follow the hardware review)")
            elif record.recipe_sha256 != digest:
                problems.append(f"{registry.source(recipe_id)}: status hw_validated, but validation/hw/{recipe_id}"
                                ".yaml pins another recipe definition (the recipe changed after its validation: "
                                "re-validate on hardware or set it back to sim_validated)")
        elif record is not None:
            stale = "" if record.recipe_sha256 == digest else " (stale: the recipe changed since)"
            notes.append(f"validation/hw/{recipe_id}.yaml is a reviewed record of a {recipe.status} recipe: "
                         f"promotion pending{stale}")
    return problems, notes


def check_recipes(root: Path | None = None, *, repo_root: Path | None = None,
                  validation_dir: Path | None = None) -> RecipeCheckReport:
    """Load the recipe tree (default: ``recipes/`` of the located repository) and the reviewed records (default:
    ``validation/hw/`` of the repository) and report their problems."""
    if root is None:
        paths = Paths.from_env()
        root, repo_root = paths.recipes_dir, paths.repo_root
    repo = Path(repo_root) if repo_root is not None else Path(root).parent
    folder = Path(validation_dir) if validation_dir is not None else repo.joinpath(*VALIDATION_DIR)
    registry = RecipeRegistry.load(root, repo_root=repo_root)
    records, record_rows = load_records(folder, repo)
    rows = []
    for recipe_id in registry.ids():
        recipe = registry.get(recipe_id)
        rows.append(RecipeRow(id=recipe.id, kind=recipe.kind, status=recipe.status, source=registry.source(recipe_id),
                              card=recipe.card, record=f"validation/hw/{recipe_id}.yaml" if recipe_id in records
                              else None,
                              runnable={backend: registry.runnable(recipe_id, backend)
                                        for backend in ("sim", "visa")}))
    promotion, notes = promotion_problems(registry, records, record_rows)
    problems = registry.problems() + promotion
    return RecipeCheckReport(ok=not problems, root=Path(root).as_posix(), validation_dir=display_path(folder, repo),
                             recipes=rows, records=record_rows, problems=problems, notes=notes)


def format_report(report: RecipeCheckReport) -> str:
    """Human-readable report: verdict, one line per recipe, the records, notes and problems."""
    exceptions = sum(row.step is not None for row in report.records)
    extra = f" and {exceptions} exception file(s)" if exceptions else ""
    lines = [(f"recipes: {'clean' if report.ok else 'PROBLEMS'} ({len(report.recipes)} loaded from {report.root}; "
             f"{len(report.records) - exceptions} hardware record(s){extra} in {report.validation_dir})")]
    if report.recipes:
        width = max(len(r.id) for r in report.recipes)
        kind_width = max(len(r.kind) for r in report.recipes)
        for row in report.recipes:
            lines.append(f"  {row.id:<{width}}  {row.kind:<{kind_width}}  {row.status:<15}  "
                         + "  ".join(f"{b}:{'runnable' if ok else 'NOT runnable'}" for b, ok in row.runnable.items())
                         + (f"  record:{row.record}" if row.record else ""))
    lines += [f"  note: {note}" for note in report.notes]
    if report.problems:
        lines.append("problems:")
        lines += [f"  - {problem}" for problem in report.problems]
    return "\n".join(lines)
