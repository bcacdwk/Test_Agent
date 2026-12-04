"""Switch routes inside a transaction: apply and verify one phase, return every declared switch to rest (the
cleanup's ``routes`` step) and verify it (part of ``verify``). The driver holds every FLEX text.

Scope (``cleanup_scope``): the station's 16440A selectors, SCUUs and ASUs not recorded absent; RSUs belong to the
WGFMU library and its cleanup step. An SCUU or ASU that does not answer its ``*LRN?`` read-back is not installed:
nothing to restore or verify (R-ROUTE-01 blocks a plan routing through it). A selector always answers ``ERSSP?`` once
its control mode is on; an unreadable selector output fails the verification. Apply: every route through
``OutputGuard.check_route`` before the first write, the selector settle time, a read-back (``RouteNotVerified``).
Restore: one switch's failure does not stop the others, and ``CL`` follows (an ``SSP`` that switched SMUs on).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from b1500_test_agent.driver import flex
from b1500_test_agent.driver.b1500 import B1500Driver
from b1500_test_agent.driver.errors import DriverError, RouteNotVerified
from b1500_test_agent.models.routing import SELECTOR_KIND, SELECTOR_SETTLE_S, Route, SwitchSpec, SwitchState

FLEX_SWITCH_KINDS = frozenset({SELECTOR_KIND, "scuu", "asu"})
"""Switch kinds switched by FLEX commands (the RSU is switched by the WGFMU library)."""

UNREADABLE = "unreadable"
NOT_INSTALLED = "not installed"


def cleanup_scope(switches: Sequence[SwitchSpec]) -> list[SwitchSpec]:
    """The declared switches the cleanup restores and verifies (FLEX-switched, not recorded absent)."""
    return [s for s in switches if s.kind in FLEX_SWITCH_KINDS and s.present is not False]


def read_states(driver: B1500Driver, switches: Sequence[SwitchSpec], *, set_control: bool) -> dict[str, SwitchState]:
    """The read-back states of ``switches`` (``B1500Driver.switch_states``); with ``set_control`` the 16440A control
    mode is switched on first when it is off (``ERSSP?`` is defined only with it; a mode setting, no output change)."""
    if not switches:
        return {}
    control_on: bool | None = None
    if set_control and any(s.kind == SELECTOR_KIND for s in switches):
        if not driver.selector_control_mode() & flex.ERMOD_SELECTOR:
            driver.set_selector_control()
        control_on = True
    return driver.switch_states(switches, control_on=control_on)


def apply_phase(driver: B1500Driver, routes: Sequence[Route], switches: Mapping[str, SwitchSpec]) \
        -> dict[str, SwitchState]:
    """Apply ``routes`` (one phase), wait the selector settle time and verify the read-back; returns the states read.

    Raises:
        ValueError: If a route names an undeclared switch or output, an RSU or one output twice.
        EnvelopeViolation: If the guard refuses a route (nothing of the phase is sent).
        RouteNotVerified: If a touched output does not read the state its route set.
    """
    driver.apply_routes(routes, switches)
    touched = [switches[switch_id] for switch_id in dict.fromkeys(r.switch for r in routes)]
    selectors = any(s.kind == SELECTOR_KIND for s in touched)
    if selectors:
        driver.host_wait(SELECTOR_SETTLE_S)
    states = driver.switch_states(touched, control_on=True if selectors else None)
    wrong = [r for r in routes if states.get(r.target) != r.state]
    if wrong:
        listed = "; ".join(f"{r.target} reads {states.get(r.target) or UNREADABLE}, set {r.state}" for r in wrong)
        raise RouteNotVerified(f"route read-back differs: {listed}",
                               readback={r.target: states.get(r.target) for r in wrong})
    return states


def restore_routes(driver: B1500Driver, switches: Sequence[SwitchSpec]) -> tuple[bool, str]:
    """The cleanup's ``routes`` step: every switch back to rest (``B1500Driver.rest_switch``); ``(ok, detail)``. One
    switch's ``Exception`` is recorded and the others still run; an interrupt propagates (the cleanup defers it)."""
    done: list[str] = []
    failed: list[str] = []
    for switch in switches:
        try:
            done.append(driver.rest_switch(switch))
        except Exception as exc:  # noqa: BLE001 - one switch must not stop the others; verification decides
            failed.append(f"{switch.id}: {type(exc).__name__}: {exc}")
    if failed:
        return False, "; ".join([*failed, *done])
    return True, "; ".join(done) or "no switch in scope"


def verify_routes(driver: B1500Driver, switches: Sequence[SwitchSpec]) -> tuple[bool, str, dict[str, str]]:
    """The switch part of the cleanup's verification: every declared output reads a rest state. Returns ``(ok, detail,
    switches_after)`` (``unreadable``, or ``not installed`` for an SCUU/ASU that does not answer). Never raises an
    ``Exception``: an unreadable state fails the verification."""
    try:
        states = read_states(driver, switches, set_control=False)  # the routes step sent ERMOD 1; this only reads
    except DriverError as exc:
        states, error = {}, f"{type(exc).__name__}: {exc}"
    else:
        error = ""
    after: dict[str, str] = {}
    off_rest: list[str] = []
    for switch in switches:
        for output in sorted(switch.ports, key=lambda name: switch.ports[name].index):
            target = f"{switch.id}.{output}"
            state = states.get(target)
            if state is None:
                if not error and switch.kind != SELECTOR_KIND:
                    after[target] = NOT_INSTALLED
                    continue
                after[target] = UNREADABLE
                off_rest.append(f"{target} {UNREADABLE}")
            else:
                after[target] = state
                if not switch.at_rest(output, state):
                    off_rest.append(f"{target} {state} (rest {switch.rest})")
    if off_rest:
        reason = f"; read error {error}" if error else ""
        return False, "switches not at rest: " + ", ".join(off_rest) + reason, after
    return True, "switches at rest: " + ", ".join(f"{t} {s}" for t, s in after.items()), after
