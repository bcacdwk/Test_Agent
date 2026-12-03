"""Bring-up records on the lab PC, one test per stage (``hw_s0`` ... ``hw_l10``): every reviewed record and draft of
the stage passes the checks of ``records.py`` (read-only; a stage without records is skipped). Run at the end of a
bring-up day: ``$env:B1500_HW = "1"; uv run pytest -m hardware -rs``."""

from __future__ import annotations

import pytest

from b1500_test_agent.catalog.registry import RecipeEntry
from b1500_test_agent.config import ConfigBundle
from tests.hardware.records import (
    RecordFile,
    RecordInvalid,
    RunArchive,
    check_file,
    read_record,
    record_files,
    required_steps,
    stage_of,
    stray_files,
)
from tests.hardware.support import STAGE_IDS, stage_marker

pytestmark = pytest.mark.hardware

STAGES = [pytest.param(stage, id=stage, marks=getattr(pytest.mark, stage_marker(stage))) for stage in STAGE_IDS]


@pytest.fixture(scope="session")
def files(hw_config: ConfigBundle) -> list[RecordFile]:
    return record_files(hw_config.paths.repo_root, hw_config.paths.work_dir)


@pytest.mark.parametrize("stage", STAGES)
def test_stage_records(stage: str, files: list[RecordFile], run_archive: RunArchive, recipes: dict[str, RecipeEntry],
                       hw_config: ConfigBundle) -> None:
    mine = [f for f in files if stage_of(f.path) == stage]
    if not mine:
        pytest.skip(f"no record of stage {stage} yet (validation/hw/, work/bringup/records/)")
    problems: list[str] = []
    stage_steps = required_steps(hw_config.paths.repo_root)
    for file in mine:
        problems += check_file(file, archive=run_archive, recipes=recipes,
                               repo_root=hw_config.paths.repo_root, stage_steps=stage_steps)
    assert not problems, f"{len(problems)} problem(s) in the stage {stage} records:\n" + "\n".join(problems)


@pytest.mark.hw_l10
def test_every_record_file_belongs_to_a_stage(files: list[RecordFile], hw_config: ConfigBundle) -> None:
    """Stage L10 (records reviewed and transferred): no record file escapes the per-stage checks."""
    stray = stray_files(hw_config.paths.repo_root)
    if not files and not stray:
        pytest.skip("no record files yet")
    problems = [f"{shown}: not a *.yaml record (validation/hw/ holds README.md and records only)" for shown in stray]
    for file in files:
        try:
            stage = read_record(file.path).get("stage")
        except RecordInvalid as exc:
            problems.append(f"{file.shown}: {exc}")
            continue
        if stage not in STAGE_IDS:
            problems.append(f"{file.shown}: stage {stage!r} is not one of {', '.join(STAGE_IDS)}")
    assert not problems, "\n".join(problems)
