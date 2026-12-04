"""The data goldens ``tests/fixtures/tables/<recipe_id>.csv`` (``fixture_path``) of
``tests/integration/test_data_goldens.py``."""

from __future__ import annotations

from pathlib import Path

from tests.support.world import REPO_ROOT

FIXTURES = REPO_ROOT / "tests" / "fixtures" / "tables"


def fixture_path(recipe_id: str) -> Path:
    return FIXTURES / f"{recipe_id}.csv"
