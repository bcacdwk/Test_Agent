"""Simulator units: FLEX handlers registered by mnemonic (``units.base.handles``), one handler per mnemonic."""

from __future__ import annotations

import pytest

from b1500_test_agent.transport.sim import SimInstrument
from b1500_test_agent.transport.sim.units.base import HANDLES_ATTR, handler_table, handles
from b1500_test_agent.transport.sim.units.core import CoreUnit
from b1500_test_agent.transport.sim.units.smu import SmuUnit


def test_every_handled_mnemonic_has_exactly_one_handler() -> None:
    table = handler_table(SimInstrument)
    assert {"*IDN?", "DV", "XE", "SSP", "SRP"} <= set(table)
    assert all(callable(getattr(SimInstrument, name)) for name in table.values())


def test_instance_dispatch_uses_the_registered_methods(make_sim) -> None:
    sim = make_sim()
    handlers = sim.instrument._handlers  # dispatch table internals
    assert set(handlers) == set(handler_table(SimInstrument))
    assert handlers["DV"].__func__ is SmuUnit._cmd_dv and handlers["*IDN?"].__func__ is CoreUnit._cmd_idn


def test_a_mnemonic_claimed_twice_is_refused() -> None:
    class A:
        @handles("XE")
        def first(self) -> None: ...

    class B(A):
        @handles("XE")
        def second(self) -> None: ...

    with pytest.raises(TypeError, match="XE is handled by both"):
        handler_table(B)


def test_an_override_replaces_the_base_handler() -> None:
    class A:
        @handles("XE")
        def run(self) -> None: ...

    class B(A):
        @handles("XE")
        def run(self) -> None: ...

    assert handler_table(B) == {"XE": "run"}
    assert getattr(B.run, HANDLES_ATTR) == ("XE",)


def test_handles_needs_a_mnemonic() -> None:
    with pytest.raises(ValueError):
        handles()
