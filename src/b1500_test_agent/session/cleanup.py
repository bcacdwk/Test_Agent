"""``run_cleanup``: the cleanup sequence of a transaction, of ``safe_shutdown`` and of the in-flight recovery.

Steps: ``abort`` (``AB``; with ``XE`` pending, one read of what the abort left in the output buffer, PG p352 (4-34),
kept in ``raw/``: the manual answers a query ahead of buffered data, PG p28 (1-8) and p206 (3-26), but calls ``BC``'s
buffer the one of "measurement data and query command response data", p364 (4-46); which holds after an ``AB`` is
TODO(verify)[L1.A6]) -> ``spgu_stop`` -> ``wgfmu`` (``session/wgfmu_phase.py``) -> ``zero`` -> ``routes`` (declared
switches to rest) -> ``disconnect`` (``CL``) -> ``drain_errors`` (``ERRX?``) -> ``verify`` (outputs off and switches
at rest); after any failed step a device clear and one retry of the whole sequence. The caller latches the fault
when the result is unverified.

The hardware verification reads ``LOP?`` (every slot ``00``), with an HV-SPGU ``SPST?`` (0), and ``*LRN? 0``
(PG p447 (4-129)): ``LOP?`` has no SPGU code, so the output switch list is what shows an SPGU channel left ON. A
recognized answer (``CL``, or ``CN`` with channels) that lists an SMU or SPGU channel makes the cleanup unverified;
WGFMU and MFCMU channels are not judged. An answer outside the documented forms is quoted as INFO in the step detail
(audited with the step) and enforces nothing (the residual that ``docs/safety-model.md`` states); a transport error
fails the step like any other verification query.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from b1500_test_agent.driver import flex
from b1500_test_agent.driver.b1500 import B1500Driver
from b1500_test_agent.driver.discovery import LRN_OUTPUT_SWITCHES, all_outputs_off, switched_on_sources
from b1500_test_agent.models.routing import SwitchSpec
from b1500_test_agent.models.run import CleanupReport, CleanupStep, PositiveControl
from b1500_test_agent.models.station import MODULE_TYPE_BY_MODEL, InstrumentError, ModuleInventory
from b1500_test_agent.session.routes import cleanup_scope, restore_routes, verify_routes
from b1500_test_agent.session.wgfmu_phase import WgfmuLink
from b1500_test_agent.transport.base import TransportTimeout, unwrap

CleanupStepName = Literal["abort", "spgu_stop", "wgfmu", "zero", "routes", "disconnect", "drain_errors", "verify",
                          "device_clear", "restore"]

Emit = Callable[..., None]

_DETAIL_LIMIT = 500

_QUOTE_LIMIT = 80
"""How much of an unrecognized ``*LRN? 0`` answer the verify detail quotes."""

PARTIAL_READ_TIMEOUT_S = 1.0
"""How long the abort step waits for the data an ``AB`` left in the output buffer (host-side)."""


def sim_instrument(transport: object) -> Any | None:
    """The simulated instrument behind ``transport`` (looking through wrappers), ``None`` on hardware; the
    simulator's verification reads its state directly."""
    if getattr(transport, "backend", None) != "sim":
        return None
    instrument = getattr(unwrap(transport), "instrument", None)
    if callable(getattr(instrument, "unsafe_reasons", None)) and callable(getattr(instrument, "outputs", None)):
        return instrument
    return None


def _sim_output_text(state: Any) -> str:
    on = "on" if state.output_on else "off"
    if getattr(state, "mode", "V") == "I":
        return f"{on} {state.current:g} A"
    return on if state.voltage == 0 else f"{on} {state.voltage:g} V"


SPGU_MODULE_TYPE = "HVSPGU"
"""Module type whose installation adds the ``spgu_stop`` step."""


def spgu_installed(inventory: ModuleInventory | None) -> bool | None:
    """Whether ``inventory`` (an ``UNT?`` reading) lists an HV-SPGU; ``None`` when no inventory is known."""
    if inventory is None:
        return None
    return any(MODULE_TYPE_BY_MODEL.get(m.model) == SPGU_MODULE_TYPE for m in inventory.modules)


@dataclass
class CleanupOutcome:
    """A cleanup report plus a ``KeyboardInterrupt``/``SystemExit`` caught while cleaning up (re-raised by the
    caller once everything is released)."""

    report: CleanupReport
    deferred: BaseException | None


def run_cleanup(driver: B1500Driver, *, always_abort: bool, emit: Emit,
                positive: PositiveControl | None = None, spgu: bool | None = None,
                switches: Sequence[SwitchSpec] = (), wgfmu: WgfmuLink | None = None,
                shutdown: bool = False) -> CleanupOutcome:
    """The cleanup sequence; ``abort`` runs when ``always_abort`` or a measurement is pending.

    ``switches``: the station's declared switches; those in ``routes.cleanup_scope`` go to rest and are verified
    (``CleanupReport.switches_after``). ``spgu``: whether an HV-SPGU is installed (``None``: ``UNT?`` is read once, an
    unreadable inventory counts as installed); with one, ``SPP`` is sent when ``SPST?`` reads 1 or cannot be read, and
    the hardware verification needs ``SPST?`` = 0. ``wgfmu``: its step runs when the link says ``needed`` (with
    ``shutdown``: safe shutdown and recovery, on a mainframe with a WGFMU and an available library). ``positive``: the
    hardware ``LOP?`` positive control, copied into the report; a failed one fails the verification.

    Every step runs after a failure of an earlier one (``CL`` turns outputs off even when ``DZ`` failed) and is
    audited as ``cleanup_step``. Verified only when ``zero``, ``disconnect`` and ``verify`` succeeded in the last
    attempt. Never raises: step exceptions are recorded, interrupts returned as ``deferred``.
    """
    sim = sim_instrument(driver.transport)
    method: Literal["sim_state", "lop"] = "sim_state" if sim is not None else "lop"
    steps: list[CleanupStep] = []
    errors: list[InstrumentError] = []
    outputs: dict[int, str] = {}
    switches_after: dict[str, str] = {}
    deferred: list[BaseException] = []
    scope = cleanup_scope(switches)

    def step(name: CleanupStepName, attempt: int, action: Callable[[], tuple[bool, str]]) -> bool:
        error: str | None = None
        try:
            ok, detail = action()
        except BaseException as exc:  # noqa: BLE001 - cleanup must survive anything; interrupts are deferred
            if not isinstance(exc, Exception):
                deferred.append(exc)
            ok, detail = False, f"{type(exc).__name__}: {exc}"
            error = detail
        record = CleanupStep(step=name, ok=ok, attempt=attempt, detail=detail[:_DETAIL_LIMIT])
        steps.append(record)
        emit("cleanup_step", {"step": name, "ok": ok, "attempt": attempt, "detail": record.detail}, error=error)
        return ok

    def spgu_stop() -> tuple[bool, str]:
        try:
            active = driver.pulse_output_active()
        except Exception as exc:  # noqa: BLE001 - state unknown: stop anyway (SPP is harmless when nothing runs)
            driver.stop_pulses()
            return False, f"{flex.SPST_Q} unreadable ({type(exc).__name__}: {exc}); {flex.SPP} sent anyway"
        if not active:
            return True, f"{flex.SPST_Q} 0: no SPGU output active"
        driver.stop_pulses()
        return True, f"{flex.SPST_Q} 1: {flex.SPP} sent"

    def abort() -> tuple[bool, str]:
        pending = driver.measurement_pending
        try:
            driver.abort()
        except TransportTimeout as exc:
            driver.device_clear()  # also clears the output buffer
            driver.abort()
            return True, f"abort timed out ({exc}); device clear, then abort again"
        if not pending:
            return True, "sent alone"
        try:
            left = driver.transport.read(timeout_s=PARTIAL_READ_TIMEOUT_S, scaled=False)  # a fixed wait
        except TransportTimeout:
            return True, f"sent alone; no data left in the output buffer within {PARTIAL_READ_TIMEOUT_S:g} s"
        return True, f"sent alone; the {len(left)} characters measured before it read from the output buffer"

    def zero() -> tuple[bool, str]:
        # The MFCMUs this driver drove get DCV 0 and ACV 0 whatever LOP? reads (one at 0 V DC bias may read 00 with
        # its AC level on), then DZ zeros every channel; DZ is sent even when that failed (the step then fails).
        cmu_error: Exception | None = None
        zeroed: list[int] = []
        try:
            zeroed = driver.zero_cmu()
        except Exception as exc:  # noqa: BLE001 - recorded after DZ; the retry repeats both
            cmu_error = exc
        driver.zero()
        if cmu_error is not None:
            raise cmu_error
        cmu = f"; MFCMU {', '.join(str(ch) for ch in zeroed)} DC 0 V, AC 0 V" if zeroed else ""
        return True, "all channels" + cmu

    def routes() -> tuple[bool, str]:
        return restore_routes(driver, scope)

    def disconnect() -> tuple[bool, str]:
        driver.disconnect()
        return True, "all channels"

    def drain() -> tuple[bool, str]:
        found = driver.errors(drain=True)
        errors.extend(found)
        for item in found:
            emit("instrument_error", {"code": item.code, "message": item.message, "phase": "cleanup"})
        return True, ", ".join(f"{e.code} {e.message}".strip() for e in found) or "queue empty"

    def verify() -> tuple[bool, str]:
        ok, detail = verify_outputs()
        switches_after.clear()
        if wgfmu is not None:
            switches_after.update(wgfmu.rsu_states())  # what the library accepted (FLEX never reads an RSU)
        if wgfmu is not None and wgfmu_ran:
            w_ok, w_detail = wgfmu.verification(sim=sim is not None)
            ok, detail = ok and w_ok, f"{detail}; {w_detail}"
        if not scope:
            return ok, detail
        routed_ok, routed_detail, after = verify_routes(driver, scope)
        switches_after.update(after)
        return ok and routed_ok, f"{detail}; {routed_detail}"

    def verify_outputs() -> tuple[bool, str]:
        outputs.clear()
        if sim is not None:
            reasons = sim.unsafe_reasons()
            outputs.update({ch: _sim_output_text(state) for ch, state in sorted(sim.outputs().items())})
            return not reasons, "; ".join(reasons) or "simulator state safe"
        states = driver.output_state()
        outputs.update({slot: out.state for slot, out in sorted(states.items())})
        on = {slot: code for slot, code in outputs.items() if states[slot].output_on}
        if on:
            return False, f"outputs on: {on}"
        if spgu and driver.pulse_output_active():
            return False, f"SPGU output still active ({flex.SPST_Q} 1)"
        ok_switches, switches = switch_list()
        if not ok_switches:
            return False, switches
        if positive is not None and not positive.ok:
            return False, (f"all slots report 00, but the LOP? positive control failed ({positive.detail}): 00 does "
                           "not prove the outputs off")
        evidence = "" if positive is None else f"; positive control with the outputs on: {positive.detail}"
        spst = f"; {flex.SPST_Q} 0" if spgu else ""
        return all_outputs_off(states), "all slots report 00" + spst + f"; {switches}" + evidence

    def switch_list() -> tuple[bool, str]:
        """``*LRN? 0``: ``(False, reason)`` when a recognized answer lists an SMU or SPGU channel, else
        ``(True, what was read)``; an unrecognized answer is only quoted as INFO (shortened to
        ``_QUOTE_LIMIT`` characters, so that it cannot push the rest of the detail out)."""
        answer = driver.output_switches()
        query = flex.lrn_q(LRN_OUTPUT_SWITCHES)
        if answer.channels is None:
            return True, (f"INFO: {query} answer {answer.raw[:_QUOTE_LIMIT]!r} not in a documented form (PG p447 "
                          "(4-129)): not enforced")
        if answer.channels:
            inventory = driver.last_inventory if driver.last_inventory is not None else driver.modules()
            if switched_on_sources(answer.channels, inventory):
                return False, f"output switch on per {query}: {answer.raw}"
            return True, f"{query} {answer.raw} (WGFMU/MFCMU channels only)"
        return True, f"{query} {answer.raw}"

    def clear() -> tuple[bool, str]:
        driver.device_clear()
        return True, "before the retry"

    verified = False
    wgfmu_ran = False
    for attempt in (1, 2):
        if attempt == 2:
            step("device_clear", attempt, clear)
        results: dict[str, bool] = {}
        if always_abort or driver.measurement_pending:
            results["abort"] = step("abort", attempt, abort)
        if spgu is None:
            spgu = _read_spgu_installed(driver, deferred)
        if spgu:
            results["spgu_stop"] = step("spgu_stop", attempt, spgu_stop)
        if wgfmu is not None and wgfmu.needed(driver.last_inventory, all_channels=shutdown):
            wgfmu_ran = True
            results["wgfmu"] = step("wgfmu", attempt, wgfmu.cleanup_step)
        results["zero"] = step("zero", attempt, zero)
        if scope:
            results["routes"] = step("routes", attempt, routes)
        results["disconnect"] = step("disconnect", attempt, disconnect)
        results["drain_errors"] = step("drain_errors", attempt, drain)
        results["verify"] = step("verify", attempt, verify)
        verified = results["zero"] and results["disconnect"] and results["verify"]
        if all(results.values()):
            break
    report = CleanupReport(steps=steps, verified=method if verified else "unverified", outputs_after=dict(outputs),
                           latched_fault=False, errors=errors, positive_control=positive,
                           switches_after=dict(switches_after))
    return CleanupOutcome(report=report, deferred=deferred[0] if deferred else None)


def _read_spgu_installed(driver: B1500Driver, deferred: list[BaseException]) -> bool:
    """``UNT?`` once (cleanup without a known inventory); an unreadable answer counts as an installed SPGU, and an
    interrupt is deferred like one inside a cleanup step."""
    try:
        return bool(spgu_installed(driver.modules()))
    except BaseException as exc:  # noqa: BLE001 - the SPGU step then runs and reports what fails
        if not isinstance(exc, Exception):
            deferred.append(exc)
        return True
