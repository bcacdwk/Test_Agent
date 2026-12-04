"""The archived ``data.csv`` of each plan-golden measurement recipe is byte-identical to
``tests/fixtures/tables/<recipe_id>.csv``. Regenerate only for an intended data change:
``uv run python -m tests.integration.test_data_goldens --write``."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.analysis.dataset import DATA_FILE
from b1500_test_agent.models.plan import PlanRequest
from tests.support.data_goldens import FIXTURES, fixture_path
from tests.support.plan_goldens import CASES as PLAN_CASES
from tests.support.world import REPO_ROOT, World, make_world, run

CASES: list[dict[str, Any]] = [c for c in PLAN_CASES if not c["recipe_id"].startswith("system.")]
"""The measurement recipes of the plan goldens, with their request and scenario."""


def archived_table(case: dict[str, Any], world: World) -> bytes:
    """Plan and run ``case`` in ``world`` (confirming when the tier asks) and return the archived ``data.csv``."""
    world.use_scenario(case["scenario"])
    for rel, data in case.get("config", {}).items():
        world.write_config(rel, data)
    executor = world.executor()
    try:
        record = executor.plan(PlanRequest.model_validate({"recipe_id": case["recipe_id"], **case["request"]}))
        assert record.tier != "blocked", record.findings
        summary = record.summary if record.tier == "needs_confirmation" else None
        result = run(executor, record.plan_id, summary)
    finally:
        executor.close()
    assert result.ok, result.message
    assert result.run_id is not None
    (run_dir,) = world.run_dirs()
    return (run_dir / DATA_FILE).read_bytes()


@pytest.mark.parametrize("case", CASES, ids=[c["recipe_id"] for c in CASES])
def test_data_csv_is_byte_identical_to_the_golden(case: dict[str, Any], tmp_path: Path) -> None:
    golden = fixture_path(case["recipe_id"]).read_bytes()
    assert archived_table(case, make_world(tmp_path)) == golden


def test_every_golden_file_has_its_case() -> None:
    assert {p.name for p in FIXTURES.glob("*.csv")} == {fixture_path(c["recipe_id"]).name for c in CASES}


def write_goldens() -> None:
    """Regenerate every golden file from the current code (intended data changes only)."""
    FIXTURES.mkdir(parents=True, exist_ok=True)
    for case in CASES:
        with tempfile.TemporaryDirectory(prefix="b1500-data-golden-", ignore_cleanup_errors=True) as tmp:
            fixture_path(case["recipe_id"]).write_bytes(archived_table(case, make_world(Path(tmp))))
            print(f"wrote {fixture_path(case['recipe_id']).relative_to(REPO_ROOT).as_posix()}")


if __name__ == "__main__":
    if sys.argv[1:] != ["--write"]:
        raise SystemExit("usage: python -m tests.integration.test_data_goldens --write")
    write_goldens()
