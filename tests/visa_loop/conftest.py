"""Fixtures of the visa-loop suite: a hermetic backend-visa world per test (``tests/support/visa_world.py``
``make_visa_world``) and ``lock_state``, every WGFMU library call with its arguments and the exclusive VISA lock at
the time (``LibraryCalls``). A test that requests ``lock_state`` and passes must have run ``check_library_calls`` on
it (the run helpers do): the registry coverage requires the fixture of every WGFMU recipe's run test."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.support.fake_visa import LoopWgfmuLibrary
from tests.support.visa_world import LibraryCalls, VisaWorld, make_visa_world


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Iterator[Any]:
    """Keep each phase's report on the item (``rep_call``), so that a fixture's teardown knows whether the test
    passed."""
    report = yield
    setattr(item, f"rep_{report.when}", report)
    return report


@pytest.fixture
def world(tmp_path: Path) -> Iterator[VisaWorld]:
    w = make_visa_world(tmp_path)
    yield w
    w.close()


@pytest.fixture
def lock_state(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Iterator[LibraryCalls]:
    """``(C function, exclusive VISA lock free)`` at each library call, the arguments in ``.args``."""
    seen = LibraryCalls()
    original = LoopWgfmuLibrary.dispatch

    def dispatch(self: LoopWgfmuLibrary, name: str, args: tuple[Any, ...]) -> int:
        seen.append((name, self.bus.lock_is_free()))
        seen.args.append(tuple(getattr(a, "value", a) for a in args))
        return original(self, name, args)

    monkeypatch.setattr(LoopWgfmuLibrary, "dispatch", dispatch)
    yield seen
    passed = getattr(request.node, "rep_call", None)
    if passed is not None and passed.passed and not seen.checked:
        pytest.fail("the test ran WGFMU library calls without check_library_calls (tests/support/visa_world.py)")
