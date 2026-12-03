"""Fixtures of the adapter tests: a hermetic world (temporary repository root with the committed config, temporary
``B1500_CONFIG_DIR`` and ``B1500_DATA_DIR``) and the CLI environment over it (helpers: ``tests/support/world.py``)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.support.world import World, make_world


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    w = make_world(tmp_path)
    yield w
    for service in w.services:
        service.close()
    for executor in w.executors:
        executor.close()


@pytest.fixture
def cli_world(world: World, monkeypatch: pytest.MonkeyPatch) -> World:
    """``world`` with ``B1500_HOME``/``B1500_CONFIG_DIR``/``B1500_DATA_DIR`` set, as a CLI process would see it."""
    for key, value in world.env().items():
        monkeypatch.setenv(key, value)
    return world
