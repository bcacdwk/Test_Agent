"""Fixtures of the executor-level integration tests: a hermetic ``world`` per test (``tests/support/world.py``
``make_world``)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.support.world import World, make_world


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    w = make_world(tmp_path)
    yield w
    for executor in w.executors:
        executor.close()
    for service in w.services:
        service.close()
