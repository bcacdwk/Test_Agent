"""Kernel-shaped library sequences run twice on identical simulated stations, on ``SimWgfmu`` directly and through
the real ``WgfmuDll`` over the fake library: every value, status, array, warning and error must be identical (the
binding adds the C marshalling, chunked readback and error-string handling and nothing else)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import numpy as np
import pytest

from b1500_test_agent.models.station import SimScenario
from b1500_test_agent.transport.wgfmu import api
from b1500_test_agent.transport.wgfmu.api import WgfmuError
from tests.support.wgfmu_harness import ADDRESS, Station, resistor, station
from tests.wgfmu_abi.conftest import make_binding

pytestmark = pytest.mark.wgfmu

PULSE = ([1e-4, 4e-4, 1e-4, 4e-4], [1.0, 1.0, 0.0, 0.0])
"""0.1 ms rise to 1 V, 0.4 ms hold, 0.1 ms fall, 0.4 ms base (WG p52-53 (3-12, 3-13))."""


def _run(st: Station, *, event: bool = True) -> dict[str, Any]:
    """Pattern, sequence, Fast IV, execute, poll ``status`` to the end, read every value, warnings."""
    wg = st.wg
    wg.clear()
    wg.create_pattern("pulse", 0.0)
    wg.add_vectors("pulse", *PULSE)
    if event:
        wg.set_measure_event("pulse", "evt", 0.0, 100, 1e-5, 0.0, False)
        wg.set_measure_event("pulse", "evt", 0.0, 100, 1e-5, 0.0, False)  # overwrites: a severe warning
    wg.add_sequence(101, "pulse", 10)
    wg.open_session(ADDRESS)
    wg.initialize()
    wg.set_operation_mode(101, "fastiv")
    wg.connect(101)
    wg.execute()
    states = [wg.status()]
    while states[-1][0] == api.STATUS_RUNNING:
        states.append(wg.status())
    size = wg.measure_value_size(101)
    data = wg.measure_values(101, 0, size[0]) if size[0] else (np.zeros(0), np.zeros(0))
    result = {"states": states, "size": size, "times": data[0], "values": data[1], "warnings": wg.warnings()}
    wg.initialize()
    wg.close_session()
    return result


def _dc(st: Station) -> dict[str, Any]:
    wg = st.wg
    wg.open_session(ADDRESS)
    wg.initialize()
    wg.set_operation_mode(101, "dc")
    wg.set_measure_mode(101, "current")
    wg.set_measure_current_range(101, "1ma")
    wg.connect(101)
    wg.dc_force_voltage(101, 1.5)
    current = wg.dc_measure_value(101)
    wg.disconnect(101)
    wg.close_session()
    return {"current": current}


def _errors(st: Station) -> dict[str, Any]:
    found: list[WgfmuError] = []
    for call in (lambda: st.wg.create_pattern("p", 0.0), lambda: st.wg.create_pattern("p", 0.0),
                 lambda: st.wg.add_sequence(101, "missing", 1), lambda: st.wg.connect(101)):
        try:
            call()
        except WgfmuError as exc:
            found.append(exc)
    return {"errors": found}


CASES: list[tuple[str, Callable[[Station], dict[str, Any]], Callable[[], SimScenario | None]]] = [
    ("pulse", _run, lambda: resistor(1e4, 101, "GNDU")),
    ("no-event", lambda st: _run(st, event=False), lambda: None),
    ("dc", _dc, lambda: resistor(1e4, 101, "GNDU")),
    ("errors", _errors, lambda: None),
]


def same(a: Any, b: Any, where: str = "result") -> None:
    """Assert ``a`` and ``b`` are identical (arrays element by element, errors by their codes and text)."""
    if isinstance(a, WgfmuError):
        assert isinstance(b, WgfmuError), where
        assert (a.wgfmu_code, a.rc, a.text, a.function, str(a)) == (b.wgfmu_code, b.rc, b.text, b.function,
                                                                    str(b)), where
    elif isinstance(a, np.ndarray):
        assert isinstance(b, np.ndarray) and a.shape == b.shape and np.array_equal(a, b), where
    elif isinstance(a, dict):
        assert isinstance(b, dict) and a.keys() == b.keys(), where
        for key in a:
            same(a[key], b[key], f"{where}.{key}")
    elif isinstance(a, list | tuple):
        assert type(a) is type(b) and len(a) == len(b), where
        for index, (x, y) in enumerate(zip(a, b, strict=True)):
            same(x, y, f"{where}[{index}]")
    else:
        assert a == b, (where, a, b)


@pytest.mark.parametrize(("name", "replay", "scenario"), CASES, ids=[c[0] for c in CASES])
def test_a_sequence_through_the_binding_equals_the_simulator(dll_path: str, name: str, replay, scenario) -> None:
    direct = station(scenario())
    expected = replay(direct)
    binding = make_binding(dll_path, scenario())
    got = replay(binding.st)
    same(expected, got, name)
    assert binding.dll.loaded and binding.lib.calls  # it really went through the C functions
    direct_calls = [(e.cmd, e.data, _message(e.error)) for e in direct.sink.events if e.ev == "wgfmu_call"]
    via_calls = [(e.cmd, e.data, _message(e.error)) for e in binding.st.wg.sink.events if e.ev == "wgfmu_call"]
    assert via_calls == direct_calls  # the same protocol calls with the same arguments, return codes and errors
    assert binding.st.flex.instrument.unsafe_reasons() == direct.flex.instrument.unsafe_reasons()


def test_the_pulse_sequence_measures_what_it_drives(dll_path: str) -> None:
    got = _run(make_binding(dll_path, resistor(1e4, 101, "GNDU")).st)
    assert got["size"] == (1000, 1000) and got["states"][-1][0] == api.STATUS_COMPLETED
    assert got["values"][10] == pytest.approx(1.0) and got["times"][100] == pytest.approx(1e-3)
    assert [line.split("]")[0] for line in got["warnings"]] == ["[severe"]


def _message(error: str | None) -> str | None:
    """An audited error without its exception class (a refusal is an ``ArgumentRefused``, a ``WgfmuError``)."""
    return None if error is None else error.split(": ", 1)[1]
