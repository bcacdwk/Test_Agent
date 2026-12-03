"""pytest plugin of the read-only proof: the hardware suite against the visa-loop instead of a B1500A.

``test_readonly.py`` loads it in a child ``python -m pytest tests/hardware -m hardware`` with ``B1500_HW=1``, a
temporary repository whose ``config/local/`` selects backend visa and the visa-loop bus named by the environment. It
changes only the service factory (the real ``make_bus`` with the visa-loop resource manager and the temporary
repository as the repository), so the gate, the probe and every transport run unchanged. Never load it on the lab PC;
it refuses to load without the visa-loop environment.
"""

from __future__ import annotations

import os

import pytest

pytest.register_assert_rewrite("tests.support")  # as tests/conftest.py does: this plugin loads before it

from b1500_test_agent.service import B1500Service
from tests.hardware import support
from tests.support.fake_visa import ENV_DIR, ENV_SCENARIO, LoopBus
from tests.support.visa_world import bus_factory, loop_paths

_BUS = pytest.StashKey[LoopBus]()


def pytest_configure(config: pytest.Config) -> None:
    missing = [name for name in (ENV_DIR, ENV_SCENARIO) if not os.environ.get(name)]
    if missing:
        raise pytest.UsageError(f"tests.hardware.loop_plugin needs the visa-loop environment ({', '.join(missing)} "
                                "unset); it is only for test_readonly.py, never for the lab PC")
    bus = LoopBus.from_env()
    config.stash[_BUS] = bus
    support.make_service = lambda: B1500Service(adapter="cli", bus_factory=bus_factory(bus), paths=loop_paths())


def pytest_unconfigure(config: pytest.Config) -> None:
    support.make_service = support.default_service


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    bus = terminalreporter.config.stash.get(_BUS, None)
    if bus is not None:
        terminalreporter.write_line(f"VISA-LOOP REHEARSAL: the hardware suite read the simulator ({bus.scenario.name}"
                                    f" at {bus.resource}) through the real VisaTransport, not a B1500A")
