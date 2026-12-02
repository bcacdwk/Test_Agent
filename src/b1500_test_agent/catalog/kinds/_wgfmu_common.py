"""Recipe-input helpers and rest routes the WGFMU kinds share (``wgfmu_waveform``, ``pulse_wgfmu``,
``stress_wgfmu``): a parameter's value, an integer, a role setting, and the routes that put the switches of a
measurement back in their rest state (a finite number: ``schema.finite_number``).

Imports no kind module (the kinds import this one), so any kind module can be imported first.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from b1500_test_agent.catalog.schema import CompileError, setting_value
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.recipe import RoleSpec
from b1500_test_agent.models.routing import Route
from b1500_test_agent.models.station import StationProfile


def param_value(params: Mapping[str, Quantity], name: str, default: Any = None) -> Any:
    """The value of the resolved parameter ``name`` (``default`` when the plan has none)."""
    quantity = params.get(name)
    return default if quantity is None else quantity.value


def integer(value: object, what: str) -> int:
    """``value`` as an integer (a float with an integer value is accepted).

    Raises:
        CompileError: If it is not one (booleans included).
    """
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int):
        raise CompileError(f"{what} must be an integer, got {value!r}")
    return value


def setting(spec: RoleSpec, params: Mapping[str, Quantity], key: str, default: Any = None) -> Any:
    """The role setting ``key`` with its ``$param`` reference resolved (``schema.setting_value``)."""
    return setting_value(spec, key, dict(params), default)


def rest_routes(routes: Sequence[Route], station: StationProfile) -> list[Route]:
    """Each route of a declared switch, set to that switch's rest state (outputs of unknown switches are left out)."""
    rest = []
    for route in routes:
        switch = station.switch(route.switch)
        if switch is not None:
            rest.append(Route(switch=route.switch, output=route.output, state=switch.rest))
    return rest
