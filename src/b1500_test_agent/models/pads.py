"""Which instrument node reaches each DUT pad of a pin map, for R-DUT-01, R-PULSE-02, R-SPGU-01 and R-CMU-01.

A node is a channel (``n`` and ``n*100+1`` are one subchannel, PG Table 4-1), an MFCMU side (EX p319 (4-25)) or the
GNDU. A pad reaches its target's node or, through a switch output, the input of the ``rest`` state, of every route
the plan applies (``None``: any state) and, for an RSU, always its "From SMU" input (WG p19 (1-7)); an SCUU's MFCMU
input reaches that output's side (PG p520 (4-202)), an ASU's AUX both sides. An absent switch or unknown input
reaches nothing. Pads on one node other than the GNDU are co-wired: a plan is held to their smallest envelope.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Final, NamedTuple

from b1500_test_agent.models.routing import STATE_INPUT, Route, SwitchSpec
from b1500_test_agent.models.station import PinMap, StationProfile, cmu_side, scuu_side, switch_target


class Node(NamedTuple):
    """An instrument node: ``channel`` in the subchannel form (``4`` -> ``401``; ``0`` for the GNDU) and ``side``
    (``""`` for a channel, ``"H"``/``"L"`` for an MFCMU side, ``"GNDU"`` for the ground unit)."""

    channel: int
    side: str = ""


GNDU: Final = Node(0, "GNDU")
"""The ground unit's node."""


def node(channel: int, side: str = "") -> Node:
    """The node of ``channel`` (PG Table 4-1: ``n`` and ``n*100+1`` are one subchannel) on MFCMU ``side``."""
    return Node(channel * 100 + 1 if channel <= 10 else channel, side)


def pad_nodes(pin_map: PinMap, station: StationProfile,
              routes: Iterable[Route] | None = None) -> dict[str, frozenset[Node]]:
    """Terminal -> the nodes that can reach its pad (module docstring); ``routes`` are the routes the plan applies,
    ``None`` counts every state a switch output can take. An unconnected terminal reaches nothing."""
    applied = None if routes is None else {(r.switch, r.output, r.state) for r in routes}
    return {terminal: frozenset(_target_nodes(target, station, applied))
            for terminal, target in pin_map.terminals.items()}


def _target_nodes(target: object, station: StationProfile,
                  applied: set[tuple[str, str, str]] | None) -> Iterator[Node]:
    if target is None:
        return
    if target == "GNDU":
        yield GNDU
        return
    side = cmu_side(target)
    if side is not None:
        yield node(side[0], side[1])
        return
    ref = switch_target(target)
    if ref is None:
        yield node(int(target))  # type: ignore[call-overload]
        return
    switch = station.switch(ref[0])
    if switch is None or switch.present is False or ref[1] not in switch.ports:
        return
    for state in sorted(switch.states()):
        if switch.allows(ref[1], state) and _can_connect(switch, ref[1], state, applied):
            yield from _input_nodes(switch, ref[1], state)


def _can_connect(switch: SwitchSpec, output: str, state: str, applied: set[tuple[str, str, str]] | None) -> bool:
    if applied is None or state == switch.rest or (switch.id, output, state) in applied:
        return True
    return switch.kind == "rsu" and state == "smu"  # the RSU's normal path (WG p19 (1-7))


def _input_nodes(switch: SwitchSpec, output: str, state: str) -> Iterator[Node]:
    side = STATE_INPUT.get(state)
    channel = switch.ports[output].inputs.get(side) if side is not None else None  # type: ignore[call-overload]
    if channel is None:
        return
    if side != "cmu":
        yield node(channel)
        return
    found = scuu_side(channel, switch.ports[output].index) if switch.kind == "scuu" else None
    for item in (found,) if found is not None else ("H", "L"):
        yield node(channel, item)
