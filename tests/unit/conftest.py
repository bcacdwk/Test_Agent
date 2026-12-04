"""Shared fixtures for config and model tests: a hermetic copy of the committed config tree (without
``config/local/``) in a temporary repository root."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from b1500_test_agent.paths import Paths
from tests.support.repo import CONFIG_DIR


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A temporary repository root holding a copy of the committed config tree (without ``config/local/``)."""
    root = tmp_path / "repo"
    shutil.copytree(CONFIG_DIR, root / "config", ignore=shutil.ignore_patterns("local"))
    (root / "pyproject.toml").write_text("[project]\nname = 'copy'\n", encoding="utf-8")
    return root


@pytest.fixture
def repo_paths(repo: Path) -> Paths:
    return Paths.from_env({}, repo_root=repo)
