"""Fixtures of the visa-loop suite: a hermetic backend-visa world per test (``tests/support/visa_world.py``
``make_visa_world``) and ``lock_state``, the exclusive VISA lock at each WGFMU library call."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.support.fake_visa import LoopWgfmuLibrary
from tests.support.visa_world import VisaWorld, make_visa_world


@pytest.fixture
def world(tmp_path: Path) -> Iterator[VisaWorld]:
    w = make_visa_world(tmp_path)
    yield w
    w.close()


@pytest.fixture
def lock_state(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """``(C function, exclusive VISA lock free)`` at each library call."""
    seen: list[tuple[str, bool]] = []
    original = LoopWgfmuLibrary.dispatch

    def dispatch(self: LoopWgfmuLibrary, name: str, args: tuple[Any, ...]) -> int:
        seen.append((name, self.bus.lock_is_free()))
        return original(self, name, args)

    monkeypatch.setattr(LoopWgfmuLibrary, "dispatch", dispatch)
    return seen
