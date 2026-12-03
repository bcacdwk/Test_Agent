"""The data goldens: the v1 data tables in ``tests/fixtures/tables/`` (``fixture_path``) that
``tests/integration/test_data_goldens.py`` compares byte for byte (regenerate them with ``uv run python -m
tests.integration.test_data_goldens --write``)."""

from __future__ import annotations

from pathlib import Path

from tests.support.world import REPO_ROOT

FIXTURES = REPO_ROOT / "tests" / "fixtures" / "tables"


def fixture_path(recipe_id: str) -> Path:
    return FIXTURES / f"v1_{recipe_id}.csv"
