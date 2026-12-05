"""``spgu_pulse``: HV-SPGU pulse kind: the 16440A selector check (``route_only``) and the pulse modes ``pg`` and
``alwg`` with optional SMU readings during the train (``spgu_train.py``). The single-choice enum parameter ``mode``
selects the mode; any other value is a ``CompileError``.

**route_only** (no roles, no source: the envelope has no channel, so the ``OutputGuard`` refuses every source, ``CN``
included, and admits only the routes listed here or a switch's rest state). Every declared 16440A selector output
(station order, outputs by ``ERSSP`` port) steps on its own through SMU, PGU, PGU open (CH 1 only, ports 0 and 2, PG
p154 (2-66); parameter ``pgu_open``), all open, then back to rest: one phase per step (``check-NN``, one route each;
R-ROUTE-01). Each step goes through ``Transaction.apply_routes`` (guarded ``ERMOD 1`` + ``ERSSP``, settle time,
``ERSSP?`` read-back: a mismatch stops the run), then holds ``dwell_s`` (the human at bring-up L7 hears the relays and
sees the LEDs) and records a checkpoint. Before the first route ``LOP?`` must report every output switch off, with an
HV-SPGU ``SPST?`` no active output, and a recognized ``*LRN? 0`` answer no SMU or SPGU output switch on (decision D-7,
PG p447 (4-129); an answer outside the documented forms falls back to the first two): a route-only check never
connects a live source. The cleanup returns every declared output to rest and verifies it. No data; ``kind_result``
names the outputs, the states verified and the sequence. It works without recorded selector inputs (nothing is
sourced), which is how the human records the wiring at L7.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

import pandas as pd

from b1500_test_agent.catalog.kinds._smu_common import apply_plan_settings
from b1500_test_agent.catalog.kinds.base import MeasurementKind
from b1500_test_agent.catalog.kinds.spgu_train import (
    PULSE_MODES,
    PULSE_ROUTE,
    acquire_train,
    compile_train,
    stored_program,
    train_table,
)
from b1500_test_agent.catalog.schema import CompiledKindPlan, CompileError, RawAcquisition, param_value
from b1500_test_agent.driver import flex
from b1500_test_agent.driver.discovery import LRN_OUTPUT_SWITCHES, switched_on_sources
from b1500_test_agent.driver.errors import DriverError
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.plan import ChannelBinding, CompiledEnvelope, Estimate, PlanRecord
from b1500_test_agent.models.recipe import Recipe
from b1500_test_agent.models.routing import SELECTOR_KIND, SELECTOR_SETTLE_S, Route, SwitchSpec, SwitchState
from b1500_test_agent.models.station import MODULE_TYPE_BY_MODEL, StationProfile

if TYPE_CHECKING:
    from b1500_test_agent.session.transaction import Transaction

MODE_PARAM: Final = "mode"
PGU_OPEN_PARAM: Final = "pgu_open"
DWELL_PARAM: Final = "dwell_s"

ROUTE_ONLY: Final = "route_only"
SPGU_PULSE_MODES: Final = (ROUTE_ONLY, *PULSE_MODES)

CHECK_ORDER: Final[tuple[SwitchState, ...]] = ("smu", "pgu", "pgu_open", "open")
"""The states a selector check steps an output through before it returns to rest."""

STEP_OVERHEAD_S: Final = 0.05
"""Estimated bus time of one check step (``ERMOD 1``, ``ERSSP``, the ``ERSSP?`` read-backs, audit)."""

ROUTE_ONLY_ROUTES: Final = frozenset({f"{SELECTOR_KIND}:{state}" for state in ("smu", "pgu", "pgu_open")})
"""Card ``routes`` a route-only recipe may name (``switch_routes``; the skill lint reads it)."""


def selectors_of(station: StationProfile) -> list[SwitchSpec]:
    """The declared 16440A selectors a check steps (not recorded absent), in station order."""
    return [s for s in station.switches if s.kind == SELECTOR_KIND and s.present is not False]


def check_sequence(switch: SwitchSpec, output: str, *, pgu_open: bool) -> list[SwitchState]:
    """The states one output steps through: ``CHECK_ORDER`` without its rest state and states it cannot take (or
    ``pgu_open`` when not wanted), then its rest state."""
    states = [state for state in CHECK_ORDER if state != switch.rest and switch.allows(output, state)
              and (pgu_open or state != "pgu_open")]
    return [*states, switch.rest]


def _has_spgu(station: StationProfile) -> bool:
    """True when the station lists an HV-SPGU (the check then reads ``SPST?`` first)."""
    return any(MODULE_TYPE_BY_MODEL.get(m.model) == "HVSPGU" for m in station.modules)


class SpguPulseKind(MeasurementKind):
    """HV-SPGU pulse kind: the ``route_only`` selector check and the ``pg``/``alwg`` pulse modes."""

    kind_id = "spgu_pulse"

    def compile(self, recipe: Recipe, params: dict[str, Quantity], binding: ChannelBinding,
                station: StationProfile) -> CompiledKindPlan:
        mode = param_value(params, MODE_PARAM)
        if mode not in SPGU_PULSE_MODES:
            raise CompileError(f"{self.kind_id}: {MODE_PARAM} must be one of {list(SPGU_PULSE_MODES)}, got {mode!r}")
        if mode != ROUTE_ONLY:
            return compile_train(self.kind_id, str(mode), recipe, params, binding, station)
        return self._compile_route_only(recipe, params, station)

    def _compile_route_only(self, recipe: Recipe, params: dict[str, Quantity],
                            station: StationProfile) -> CompiledKindPlan:
        if recipe.roles:
            raise CompileError(f"{self.kind_id} {ROUTE_ONLY}: no DUT roles (nothing is sourced); {recipe.id} declares "
                               f"{sorted(recipe.roles)}")
        pgu_open = param_value(params, PGU_OPEN_PARAM)
        dwell = param_value(params, DWELL_PARAM)
        if not isinstance(pgu_open, bool):
            raise CompileError(f"{PGU_OPEN_PARAM} must be a bool, got {pgu_open!r}")
        if isinstance(dwell, bool) or not isinstance(dwell, int | float) or not 0.0 <= dwell <= 60.0:
            raise CompileError(f"{DWELL_PARAM} must be a number of seconds from 0 to 60, got {dwell!r}")
        selectors = selectors_of(station)
        if not selectors:
            raise CompileError("the station declares no 16440A selector (switches of kind selector_16440a, not "
                               "present: false); a human records them in config/local/station.yaml (bring-up L7)")
        steps: list[dict[str, object]] = []
        preview: list[str] = []  # writes only, as every kind's preview (the LOP?/SPST?/ERSSP? queries are not listed)
        allowed: set[Route] = set()
        phases: dict[str, list[Route]] = {}
        sequence: list[str] = []
        for switch in selectors:
            for output, port in sorted(switch.ports.items(), key=lambda item: item[1].index):
                states = check_sequence(switch, output, pgu_open=pgu_open)
                sequence.append(f"{switch.id}.{output} {','.join(states)}")
                for state in states:
                    route = Route(switch=switch.id, output=output, state=state)
                    phase = f"check-{len(steps) + 1:02d}"
                    phases[phase] = [route]
                    if state != switch.rest:
                        allowed.add(route)
                    steps.append({"phase": phase, "switch": switch.id, "output": output, "port": port.index,
                                  "state": state})
                    preview += [flex.ermod(flex.ERMOD_SELECTOR), flex.erssp(port.index, flex.ERSSP_CODES[state])]
        segment = SELECTOR_SETTLE_S + float(dwell) + STEP_OVERHEAD_S
        program: dict[str, object] = {
            "mode": ROUTE_ONLY, "dwell_s": float(dwell), "pgu_open": pgu_open, "spgu": _has_spgu(station),
            "steps": steps, "sequence": "; ".join(sequence),
        }
        return CompiledKindPlan(
            envelope=CompiledEnvelope(channels={}, routes=frozenset(allowed)),
            estimate=Estimate(points=0, duration_s=len(steps) * segment, max_segment_s=segment,
                              checkpoints=len(steps)),
            flex_preview=preview, program=program, routes_by_phase=phases)  # type: ignore[arg-type]

    @staticmethod
    def switch_routes(recipe: Recipe) -> frozenset[str]:
        """The ``<switch kind>:<state>`` routes a recipe of this kind can set besides its roles' (card lint): the
        selector check's states (no roles), or the PGU path of a pgu role through a selector."""
        if not recipe.roles:
            return ROUTE_ONLY_ROUTES
        return frozenset({PULSE_ROUTE}) if any(r.function == "pgu" for r in recipe.roles.values()) else frozenset()

    def acquire(self, tx: Transaction, plan: PlanRecord) -> RawAcquisition:
        program = plan.program
        apply_plan_settings(tx, plan)
        if program.get("mode") in PULSE_MODES:
            return acquire_train(tx, plan)
        steps: list[dict[str, Any]] = program["steps"]  # type: ignore[assignment]
        dwell = float(program["dwell_s"])  # type: ignore[arg-type]
        self._require_outputs_off(tx, spgu=bool(program.get("spgu")))
        verified: list[str] = []
        for index, step in enumerate(steps):
            route = Route.model_validate({"switch": step["switch"], "output": step["output"], "state": step["state"]})
            phase = str(step["phase"])
            states = tx.apply_routes([route], phase=phase)
            verified.append(f"{route.target}={states[route.target]}")
            if dwell:
                tx.driver.host_wait(dwell)
            tx.checkpoint(index + 1, len(steps), "route")
        outputs = len({entry.split("=", 1)[0] for entry in verified})
        return RawAcquisition(kind_result={
            "mode": ROUTE_ONLY, "outputs_checked": outputs, "states_verified": len(verified),
            "sequence": str(program.get("sequence", "")),
        }, message=f"{outputs} selector outputs stepped through {len(verified)} states, each read back")

    @staticmethod
    def _require_outputs_off(tx: Transaction, *, spgu: bool) -> None:
        """``LOP?`` all off, with an SPGU ``SPST?`` 0, and no SMU or SPGU channel in a recognized ``*LRN? 0`` answer,
        before the first route (``DriverError`` otherwise: the run is refused, no latch). An unrecognized ``*LRN? 0``
        answer is marked and the first two checks decide (D-7)."""
        driver = tx.driver
        on = {slot: out.state for slot, out in sorted(driver.output_state().items()) if out.output_on}
        if on:
            raise DriverError(f"route-only check refused: output switches on in slots {on}; run safe_shutdown first")
        if spgu and driver.pulse_output_active():
            raise DriverError("route-only check refused: an SPGU pulse output is active; run safe_shutdown first")
        switches = driver.output_switches()
        query = flex.lrn_q(LRN_OUTPUT_SWITCHES)
        if switches.channels is None:
            tx.mark(f"INFO: {query} answer {switches.raw[:80]!r} not in a documented form (PG p447 (4-129)): not "
                    "enforced, LOP? and SPST? decide")
        elif switches.channels:
            inventory = driver.last_inventory if driver.last_inventory is not None else driver.modules()
            listed = switched_on_sources(switches.channels, inventory)
            if listed:
                raise DriverError(f"route-only check refused: output switch on per {query}: {switches.raw} (channels "
                                  f"{', '.join(map(str, listed))}); run safe_shutdown first")
        tx.mark("outputs off before the selector check")

    def to_table(self, raw: RawAcquisition, plan: PlanRecord) -> pd.DataFrame | None:
        """``None`` for the selector check and pulse trains without SMU roles; else the readings' rows."""
        if plan.program.get("mode") not in PULSE_MODES:
            return None
        program, _ = stored_program(plan)
        if program.spot is None:
            return None
        if not raw.blocks:
            raise ValueError(f"{self.kind_id}: no SMU reading was acquired")
        return pd.DataFrame(train_table(program, raw.blocks))
