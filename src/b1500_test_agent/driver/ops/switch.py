"""Switch operations: 16440A selector routes, ASU and SCUU paths, their read-back and the cleanup's rest step.

Every route (an SCUU's implied opens included) passes ``OutputGuard.check_route`` before the first byte of its phase is
written; ``rest_switch`` uses a guard that admits nothing but rest states. RSU routes belong to the WGFMU library and
are refused here. Every ``SSP`` switches a unit's output, so it is guarded; use ``SSP``, not ``CN``, for the SCUU's
modules (error 323, PG p583 (5-11)). Power-on and a device clear leave the selector control mode off and every output
open, so every route and cleanup sends ``ERMOD 1`` first and verifies with ``ERSSP?``
(TODO(verify)[L0.A2, L7.A2, L7.A12]). An SCUU at its power-on state (both outputs open) is left as it is: no ``SSP``
path opens both.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from b1500_test_agent.driver import flex
from b1500_test_agent.driver.cmu_data import parse_lrn_channel_items, parse_scuu_path
from b1500_test_agent.driver.discovery import parse_asu_1pa, parse_asu_paths, parse_ermod, parse_erssp
from b1500_test_agent.driver.errors import DriverError
from b1500_test_agent.driver.guard import OutputGuard
from b1500_test_agent.driver.ops.core import DriverBase
from b1500_test_agent.models.plan import CompiledEnvelope
from b1500_test_agent.models.routing import SELECTOR_KIND, Route, SwitchSpec, SwitchState
from b1500_test_agent.models.station import channel_canonical, scuu_side


def scuu_geometry(switch: SwitchSpec) -> tuple[int, dict[str, int]]:
    """``(MFCMU channel, {output name: 0 for output 1 / CMUH, 1 for output 2 / CMUL})`` of a declared SCUU.

    Raises:
        DriverError: If the switch is not an SCUU, its MFCMU input is unknown or differs between outputs, or an
            output's SMU is not in slot ``cmu_slot - 1`` or ``cmu_slot - 2``.
    """
    if switch.kind != "scuu":
        raise DriverError(f"{switch.id} is a {switch.kind}, not an SCUU")
    cmus = {port.inputs.get("cmu") for port in switch.ports.values()}
    if None in cmus or len(cmus) != 1:
        raise DriverError(f"{switch.id}: the MFCMU input of every output must be recorded and the same "
                          f"(got {sorted(str(c) for c in cmus)}); record the wiring at bring-up L6")
    cmu = int(next(iter(cmus)))  # type: ignore[arg-type]
    sides: dict[str, int] = {}
    for output, port in switch.ports.items():
        side = scuu_side(cmu, port.index)
        if side is None:
            raise DriverError(f"{switch.id}.{output}: channel {port.index} does not feed an SCUU output of MFCMU {cmu}")
        sides[output] = 0 if side == "H" else 1
    return cmu, sides


def scuu_path(states: tuple[SwitchState, SwitchState]) -> int:
    """The ``SSP`` path for (output 1 state, output 2 state); ``ValueError`` when no path gives that pair (e.g. both
    open, or one output to the MFCMU and the other to an SMU)."""
    for path, pair in flex.SSP_PATHS.items():
        if pair == states:
            return path
    raise ValueError(f"no SSP path connects output 1 to {states[0]!r} and output 2 to {states[1]!r} "
                     f"(paths: {flex.SSP_PATHS})")


def scuu_plan(switch: SwitchSpec, routes: Sequence[Route]) -> tuple[int, int, list[Route]]:
    """``(MFCMU channel, SSP path, every route the path sets)`` for ``routes`` on SCUU ``switch``: the named outputs
    plus an ``open`` route for each declared output the routes do not name.

    Raises:
        ValueError: If a route names another switch or an undeclared output, an output twice, or a state pair no
            ``SSP`` path gives.
        DriverError: If the SCUU's wiring is incomplete (``scuu_geometry``).
    """
    cmu, sides = scuu_geometry(switch)
    states: list[SwitchState] = ["open", "open"]
    seen: set[str] = set()
    for route in routes:
        if route.switch != switch.id or route.output not in sides or route.output in seen:
            raise ValueError(f"route {route} is not one distinct declared output of {switch.id}")
        seen.add(route.output)
        states[sides[route.output]] = route.state
    path = scuu_path((states[0], states[1]))
    implicit = [Route(switch=switch.id, output=output, state="open") for output in sides if output not in seen]
    return cmu, path, [*routes, *implicit]


def rest_guard(switches: Sequence[SwitchSpec]) -> OutputGuard:
    """A guard that admits no source and no route but the ``rest`` state of ``switches`` (the cleanup, also without a
    plan envelope)."""
    return OutputGuard(CompiledEnvelope(channels={}), switches=switches)


def selector_port(switch: SwitchSpec, output: str) -> int:
    """The ``ERSSP`` port of a declared selector output.

    Raises:
        ValueError: If ``switch`` is not a 16440A selector or has no output ``output``.
    """
    if switch.kind != SELECTOR_KIND or output not in switch.ports:
        raise ValueError(f"{switch.id}.{output} is not a declared 16440A selector output")
    return switch.ports[output].index


def _presence(switch: SwitchSpec) -> str:
    """How the station records ``switch`` (audit detail of a unit that does not answer its read-back)."""
    if switch.present is True:
        return "recorded present: check config/local/station.yaml against the hardware"
    return "presence unknown" if switch.present is None else "recorded absent"


def _scuu_states(path: int | None) -> tuple[SwitchState, SwitchState]:
    """(output 1, output 2) of an ``SSP`` path; ``None`` (both open, the power-on state) -> ("open", "open")."""
    return ("open", "open") if path is None else flex.SSP_PATHS[path]


class SwitchOps(DriverBase):
    """Selector control and routes, the ASU operations and the guarded SCUU path of ``B1500Driver``."""

    def selector_control_mode(self) -> int:
        """``ERMOD?`` -> the sum of the enabled digital I/O control modes, ``flex.ERMOD_SELECTOR`` (1) = 16440A
        (PG PDF 420-421); 0 after power-on and ``*RST``."""
        return parse_ermod(self._query(flex.ERMOD_Q))

    def selector_state(self, port: int) -> SwitchState:
        """``ERSSP? port`` -> the state of one selector output (PG PDF 434)."""
        return parse_erssp(self._query(flex.erssp_q(port)))

    def set_selector_control(self) -> None:
        """``ERMOD 1``: enable the 16440A control mode ``ERSSP`` needs; other modes stay on (PG PDF 419-420). No output
        change, no guard."""
        self._write(flex.ermod(flex.ERMOD_SELECTOR))

    def route_selector(self, route: Route, switch: SwitchSpec, *, guard: OutputGuard | None = None) -> None:
        """Guarded ``ERSSP port,status`` for one declared selector output (PG PDF 433), after ``set_selector_control``;
        ``guard`` replaces the driver's guard (the cleanup's rest-only guard).

        Raises:
            ValueError: If ``route`` is not an output of ``switch``, a selector, or a selector state.
            EnvelopeViolation: If the guard refuses the route (nothing is sent).
        """
        if route.switch != switch.id:
            raise ValueError(f"route {route} is not a route of {switch.id}")
        port = selector_port(switch, route.output)
        code = flex.ERSSP_CODES.get(route.state)
        if code is None:
            raise ValueError(f"route {route}: a 16440A selector has no state {route.state!r}")
        command = flex.erssp(port, code)  # syntax first (PGU open only on CH 1), then the guard
        (guard or self._require_guard("route_selector", port)).check_route(route)
        self._write(command)

    # -- routes over every switch kind --------------------------------------------------------------------------------

    def apply_routes(self, routes: Sequence[Route], switches: Mapping[str, SwitchSpec]) -> list[str]:
        """Apply one phase of routes, all checked before the first write: ``ERMOD 1`` once, ``ERSSP`` per selector
        output, one ``SSP`` per SCUU (its unnamed outputs open), ``SAP`` per ASU output. Returns the targets switched
        (``SEL1.OUT1`` ...) in order; the caller waits for settling.

        Raises:
            ValueError: If a route names an undeclared switch or output, an RSU (WGFMU library), or one output twice.
            EnvelopeViolation: If the guard refuses any route (nothing is sent).
            DriverError: If an SCUU's wiring is incomplete (``scuu_geometry``).
        """
        seen: set[str] = set()
        for route in routes:
            switch = switches.get(route.switch)
            if switch is None or route.output not in switch.ports:
                raise ValueError(f"route {route}: {route.switch}.{route.output} is not a declared switch output")
            if switch.kind == "rsu":
                raise ValueError(f"route {route}: an RSU is switched through the WGFMU library (connect/disconnect), "
                                 "not by FLEX")
            if route.target in seen:
                raise ValueError(f"route {route}: output {route.target} is named twice in one phase")
            seen.add(route.target)
        guard = self._require_guard("apply_routes", 0)
        checked = [r for r in routes if switches[r.switch].kind != "scuu"]
        for switch_id in dict.fromkeys(r.switch for r in routes if switches[r.switch].kind == "scuu"):
            checked.extend(scuu_plan(switches[switch_id], [r for r in routes if r.switch == switch_id])[2])
        for route in checked:  # the SCUUs' implied opens too: refuse the whole phase before anything is written
            guard.check_route(route)
            if switches[route.switch].kind == SELECTOR_KIND:
                flex.erssp(selector_port(switches[route.switch], route.output), flex.ERSSP_CODES[route.state])
        done: list[str] = []
        selector_routes = [r for r in routes if switches[r.switch].kind == SELECTOR_KIND]
        if selector_routes:
            self.set_selector_control()
            for route in selector_routes:
                self.route_selector(route, switches[route.switch])
                done.append(route.target)
        for switch_id in dict.fromkeys(r.switch for r in routes if switches[r.switch].kind == "scuu"):
            own = [r for r in routes if r.switch == switch_id]
            self.scuu_route(switches[switch_id], own)
            done.extend(r.target for r in own)
        for route in (r for r in routes if switches[r.switch].kind == "asu"):
            self.set_asu_path(route, switches[route.switch].ports[route.output].index)
            done.append(route.target)
        return done

    def switch_states(self, switches: Sequence[SwitchSpec], *, control_on: bool | None = None) \
            -> dict[str, SwitchState]:
        """The state of every declared output that can be read, keyed ``"<switch>.<output>"``: selectors by ``ERSSP?``
        (only while ``ERMOD?`` shows the 16440A mode), SCUUs by ``*LRN? 81``, ASUs by ``*LRN? 62``; silent units,
        incomplete SCUU wiring and RSUs are left out. ``control_on``: the selector control mode if known (``None``:
        ``ERMOD?`` is read).

        Raises:
            FlexParseError: If an answer does not match the manual's format.
        """
        states: dict[str, SwitchState] = {}
        selectors = [s for s in switches if s.kind == SELECTOR_KIND]
        if control_on is None and selectors:
            control_on = bool(self.selector_control_mode() & flex.ERMOD_SELECTOR)
        if selectors and control_on:
            for switch in selectors:
                for output, port in sorted(switch.ports.items(), key=lambda item: item[1].index):
                    states[f"{switch.id}.{output}"] = self.selector_state(port.index)
        scuus = [s for s in switches if s.kind == "scuu"]
        if scuus:
            items = parse_lrn_channel_items(self._query(flex.lrn_q(flex.LRN_SCUU_PATH)), flex.LRN_SCUU_ITEM)
            for switch in scuus:
                try:
                    cmu, sides = scuu_geometry(switch)
                except DriverError:
                    continue
                if channel_canonical(cmu) not in items:
                    continue
                pair = _scuu_states(self.scuu_path(cmu))
                states.update({f"{switch.id}.{output}": pair[side] for output, side in sides.items()})
        asus = [s for s in switches if s.kind == "asu"]
        if asus:
            paths = self.asu_paths()
            for switch in asus:
                for output, port in switch.ports.items():
                    if port.index in paths:
                        states[f"{switch.id}.{output}"] = paths[port.index]
        return states

    def rest_switch(self, switch: SwitchSpec) -> str:
        """Return ``switch`` to its ``rest`` state through a rest-only guard (cleanup); returns the audit detail.

        A selector always gets ``ERMOD 1`` and ``ERSSP port,rest`` on every port; an SCUU or ASU is read first and
        switched only when away from rest, and one that does not answer is not installed (an ASU also returns to its SMU
        side with every ``CL``, PG p505 (4-187)). RSUs are the WGFMU library cleanup's.

        Raises:
            DriverError: If an SCUU's wiring is incomplete (``scuu_geometry``).
            EnvelopeViolation: Never for a valid ``SwitchSpec`` (rest states always pass the rest-only guard).
        """
        guard = rest_guard([switch])
        rests = [Route(switch=switch.id, output=output, state=switch.rest) for output in switch.ports]
        if switch.kind == SELECTOR_KIND:
            self.set_selector_control()
            for route in sorted(rests, key=lambda r: switch.ports[r.output].index):
                self.route_selector(route, switch, guard=guard)
            ports = ", ".join(str(switch.ports[r.output].index) for r in rests)
            return f"{switch.id}: {flex.ermod(flex.ERMOD_SELECTOR)}; ports {ports} -> {switch.rest}"
        if switch.kind == "scuu":
            return self._rest_scuu(switch, rests, guard)
        if switch.kind == "asu":
            return self._rest_asu(switch, rests, guard)
        return f"{switch.id}: RSU, returned by the WGFMU library cleanup"

    def _rest_scuu(self, switch: SwitchSpec, rests: list[Route], guard: OutputGuard) -> str:
        cmu, sides = scuu_geometry(switch)
        items = parse_lrn_channel_items(self._query(flex.lrn_q(flex.LRN_SCUU_PATH)), flex.LRN_SCUU_ITEM)
        if channel_canonical(cmu) not in items:
            return (f"{switch.id}: no SCUU answers on MFCMU {cmu} ({_presence(switch)}); not installed, nothing to "
                    "restore")
        pair = _scuu_states(self.scuu_path(cmu))
        if all(switch.at_rest(output, pair[side]) for output, side in sides.items()):
            return f"{switch.id}: at rest ({', '.join(f'{o} {pair[k]}' for o, k in sorted(sides.items()))})"
        path = self.scuu_route(switch, rests, guard=guard)
        return f"{switch.id}: {flex.ssp(cmu, path)!r} -> {switch.rest}"

    def _rest_asu(self, switch: SwitchSpec, rests: list[Route], guard: OutputGuard) -> str:
        paths = self.asu_paths()
        done: list[str] = []
        for route in rests:
            ch = switch.ports[route.output].index
            if ch not in paths:
                done.append(f"{route.output}: no ASU answers on SMU {ch} ({_presence(switch)}); not installed")
            elif paths[ch] != switch.rest:
                self.set_asu_path(route, ch, guard=guard)
                done.append(f"{route.output}: {flex.sap(ch, flex.ASU_PATH_CODES[switch.rest])!r} -> {switch.rest}")
            else:
                done.append(f"{route.output}: at rest")
        return f"{switch.id}: " + "; ".join(done)

    # -- ASU -------------------------------------------------------------------------------------------------------

    def asu_paths(self) -> dict[int, SwitchState]:
        """``*LRN? 62`` -> ``{smu channel: "smu" | "cmu"}`` for every SMU with an ASU (PG PDF 451); empty when the
        mainframe reports none."""
        return parse_asu_paths(self._query(flex.lrn_q(flex.LRN_ASU_PATH)))

    def asu_1pa_auto(self) -> dict[int, bool]:
        """``*LRN? 63`` -> ``{smu channel: 1 pA auto ranging enabled}`` for every SMU with an ASU (PG PDF 451)."""
        return parse_asu_1pa(self._query(flex.lrn_q(flex.LRN_ASU_1PA)))

    def set_asu_path(self, route: Route, ch: int, *, guard: OutputGuard | None = None) -> None:
        """Guarded ``SAP ch,path`` (PG PDF 505-506): ``route`` is the ASU output in state ``smu`` or ``cmu`` (AUX
        input), ``ch`` its SMU channel; ``guard`` replaces the driver's guard (the cleanup's rest-only guard).

        Raises:
            ValueError: If the route's state is not an ASU path.
        """
        path = flex.ASU_PATH_CODES.get(route.state)
        if path is None:
            raise ValueError(f"route {route}: an ASU has no state {route.state!r} (paths: smu, cmu)")
        (guard or self._require_guard("set_asu_path", ch)).check_route(route)
        self._write(flex.sap(ch, path))

    # -- SCUU -------------------------------------------------------------------------------------------------------

    def scuu_route(self, switch: SwitchSpec, routes: Sequence[Route], *, guard: OutputGuard | None = None) -> int:
        """Guarded ``SSP cmu,path`` (PG PDF 519-521): ``routes`` set the SCUU's declared outputs, unnamed ones open.
        Every route, the implied opens included, passes the guard first; ``guard`` replaces the driver's guard. Returns
        the path sent.

        Raises:
            ValueError: If a route names another switch or an undeclared output, an output twice, or a state pair no
                ``SSP`` path gives.
            DriverError: If the SCUU's wiring is incomplete (``scuu_geometry``).
            EnvelopeViolation: If the guard refuses a route (nothing is sent).
        """
        cmu, path, every = scuu_plan(switch, routes)
        checker = guard or self._require_guard("scuu_route", cmu)
        for route in every:
            checker.check_route(route)
        self._write(flex.ssp(cmu, path))
        return path

    def scuu_path(self, cmu: int) -> int | None:
        """``*LRN? 81`` -> the ``SSP`` path (1-4) of the SCUU on MFCMU ``cmu``, ``None`` when both outputs are open or
        no SCUU answers (PG PDF 452)."""
        return parse_scuu_path(self._query(flex.lrn_q(flex.LRN_SCUU_PATH)), cmu)
