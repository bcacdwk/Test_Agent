"""The WGFMU phase of a transaction and the cleanup's ``wgfmu`` step.

The library opens its own VISA session, which cannot work while the FLEX link holds its exclusive lock. A phase
releases that lock (or closes the link with ``flex_during_phase: close`` unless ``flex_io``), opens and initializes the
library session and yields the guarded ``WgfmuDriver``; its exit ALWAYS runs the safe-state step and never replaces the
body's exception. The cleanup runs the step again when a phase left it unconfirmed, and in safe shutdown and recovery
whenever a WGFMU and the library are there. The library cannot read the RSU relays back: its acceptance is the
evidence. TODO(verify)[L8.P4, L8.A7, L8.A10]: the released lock suffices (else ``close``) and the relock is clean;
``initialize`` leaves an SMU bias alone; an accepted ``disconnect`` means the RSU relay opened.
"""

from __future__ import annotations

import contextlib
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from types import TracebackType
from typing import TYPE_CHECKING, Literal

from b1500_test_agent.driver.guard import OutputGuard
from b1500_test_agent.driver.wgfmu import (
    WgfmuDriver,
    WgfmuSafeStateFailed,
    find_rsu,
    rsu_rest_path,
)
from b1500_test_agent.models.routing import SwitchState
from b1500_test_agent.models.station import MODULE_TYPE_BY_MODEL, ModuleInventory
from b1500_test_agent.session.wgfmu_live import bound, read_channels
from b1500_test_agent.transport.base import state_hooks
from b1500_test_agent.transport.wgfmu.api import LIBRARY_ERROR, WgfmuApi, WgfmuError, error_text

if TYPE_CHECKING:
    from b1500_test_agent.session.transaction import Transaction

FlexRelease = Literal["unlock", "close"]
"""How the FLEX link makes room for the library session: exclusive lock released, or link closed."""

WGFMU_MODULE_TYPE = "WGFMU"
_DETAIL_LIMIT = 500


def wgfmu_installed(inventory: ModuleInventory | None) -> bool | None:
    """Whether ``inventory`` (an ``UNT?`` reading) lists a WGFMU; ``None`` when no inventory is known."""
    if inventory is None:
        return None
    return any(MODULE_TYPE_BY_MODEL.get(m.model) == WGFMU_MODULE_TYPE for m in inventory.modules)


@dataclass(frozen=True)
class StepOutcome:
    """One run of the safe-state step: ``ok`` = every part succeeded, ``deferred`` = an interrupt caught meanwhile
    (the caller re-raises it once its cleanup is complete)."""

    ok: bool
    detail: str
    deferred: BaseException | None = None


@dataclass(frozen=True)
class LiveRead:
    """The pre-execute read: the library's channel ids (``None`` = unread) and the RSU states it accepted."""

    channels: list[int] | None
    rsu_states: dict[str, SwitchState] = field(default_factory=dict)


class WgfmuLink:
    """The WGFMU side of one transaction (library, session, FLEX release, safe-state confirmation); made lazily."""

    def __init__(self, tx: Transaction) -> None:
        self._tx = tx
        session = tx._session
        self.api: WgfmuApi | None = session.bus.wgfmu
        self.resource = session.transport.resource
        self.session_open = False
        self.released: FlexRelease | None = None
        self.pending = False
        """A phase ran and its safe state is not confirmed yet (the cleanup's ``wgfmu`` step must run)."""
        self.active = False
        self.driver: WgfmuDriver | None = None
        self.after_run = False
        """A measurement may have driven the WGFMU outside this transaction (``assume_driven``): every driver this
        link builds starts driven, so a failed ``abort`` in its safe state is never covered as idle."""
        self.last: StepOutcome | None = None
        self.phases: list[str] = []
        """One entry per phase: how the FLEX link was released (``unlocked``, ``closed``, ``unlocked (flex_io)``)."""

    # -- plumbing ------------------------------------------------------------------------------------------------------

    @property
    def available(self) -> bool:
        """A library exists on this bus and, on visa, its DLL probe says loadable (no load happens here)."""
        if self.api is None:
            return False
        probe = self._tx._session.wgfmu_library()
        return probe is None or probe.loadable

    def bind(self) -> contextlib.AbstractContextManager[None]:
        """Audit the library calls of the block in the transaction's sink with its run, transaction and intent."""
        tx = self._tx
        assert self.api is not None
        return bound(self.api, tx._sink, run=tx.run_id, tx=tx.tx_id, intent=tx.intent)

    def host_wait(self, seconds: float) -> None:
        """Host time between status polls: the FLEX link's clock while it is open, else a real sleep on visa and
        nothing on the simulator (there its library's own polls move the virtual clock)."""
        tx = self._tx
        if self.released != "close":
            tx.driver.host_wait(seconds)
        elif tx._session.backend == "visa":
            time.sleep(seconds)

    @property
    def how(self) -> FlexRelease:
        """How the FLEX link makes room for the library outside a ``flex_io`` phase (``wgfmu.flex_during_phase``)."""
        return self._tx._session.settings.wgfmu.flex_during_phase

    def release_flex(self, how: FlexRelease) -> None:
        """Unlock (or close) the FLEX link for the library; no-op when already released."""
        if self.released is not None:
            return
        session = self._tx._session
        if how == "close":
            session._bus_close()
        else:
            session.transport.unlock()
        self.released = how

    def restore_flex(self) -> None:
        """Lock the FLEX link again (reopen and lock it after ``close``); ``BusLocked`` when another client took the
        bus meanwhile, leaving the link released for the cleanup to try again. Before a reopen the simulator saves its
        state: its link loads the state file on open, as a real instrument keeps what the library did."""
        how = self.released
        if how is None:
            return
        session = self._tx._session
        if how == "close":
            hooks = state_hooks(session.transport)
            if hooks is not None:
                hooks.save_state()
            session._bus_begin()
        else:
            session.transport.lock()
        self.released = None

    def assume_driven(self) -> None:
        """The cleanups of this transaction follow a run through another process (a stale in-flight marker: its
        sequencer may still run), so no ``abort`` here is idle."""
        self.after_run = True
        if self.driver is not None:
            self.driver.assume_driven()

    def _driver(self, guard: OutputGuard | None) -> WgfmuDriver:
        assert self.api is not None
        if self.driver is None:
            self.driver = WgfmuDriver(self.api, guard, switches=self._tx._session.switches, wait=self.host_wait)
            if self.after_run:
                self.driver.assume_driven()
        return self.driver

    def rsu_states(self) -> dict[str, SwitchState]:
        """The RSU states the library accepted in this transaction (``WgfmuDriver.rsu_states``)."""
        return {} if self.driver is None else self.driver.rsu_states()

    # -- safe-state step -----------------------------------------------------------------------------------------------

    def needed(self, inventory: ModuleInventory | None, *, all_channels: bool) -> bool:
        """Whether the cleanup's ``wgfmu`` step runs: a phase left something open or unconfirmed, or (``all_channels``:
        shutdown, recovery) the mainframe has a WGFMU (unknown inventory: assumed) and the library is available."""
        if self.pending or self.session_open or self.released is not None:
            return True
        if not all_channels:
            return False
        if inventory is None:
            live = self._tx._session.last_live
            inventory = live.inventory if live is not None else None
        return wgfmu_installed(inventory) is not False and self.available

    def safe_state_step(self, *, all_channels: bool) -> StepOutcome:
        """``abort`` -> ``initialize`` -> disconnect -> ``close_session`` -> relock, each part whatever failed before.
        ``all_channels`` (cleanup): open a session if none is open and disconnect every channel the library lists, else
        only what this phase connected. A failed idle ``abort`` covered by ``initialize`` (``WgfmuDriver.safe_state``)
        does not fail it; its text stays in the detail. Never raises; sets ``pending`` from the result."""
        parts: list[str] = []
        failures: list[str] = []
        deferred: list[BaseException] = []

        def attempt(name: str, action: object) -> bool:
            try:
                action()  # type: ignore[operator]
            except BaseException as exc:  # noqa: BLE001 - every part runs; interrupts are handed back
                if not isinstance(exc, Exception):
                    deferred.append(exc)
                failures.append(f"{name} FAILED ({type(exc).__name__}: {exc})")
                return False
            parts.append(name)
            return True

        api = self.api
        if api is None:
            failures.append("no WGFMU instrument library on this bus")
        else:
            with self.bind():
                # the cleanup needs the library: FLEX link released (also for a session a failed close left open)
                how = self.released or self.how
                released = all_channels and attempt("flex closed" if how == "close" else "flex released",
                                                    lambda: self.release_flex(how))
                if released and not self.session_open and attempt("open_session",
                                                                  lambda: api.open_session(self.resource)):
                    self.session_open = True
                if self.session_open:
                    channels: list[int] = []
                    if all_channels:
                        attempt("channel_ids", lambda: channels.extend(api.channel_ids()))
                    report = self._driver(None).safe_state(channels)
                    if report.deferred is not None:
                        deferred.append(report.deferred)
                    for name, ok, detail in report.steps:
                        if ok:
                            parts.append(detail or name)  # an idle abort covered by initialize keeps its text
                        else:
                            failures.append(f"{name} FAILED ({detail})")
                    if attempt("close_session", api.close_session):
                        self.session_open = False
        if self.released is not None:
            attempt("flex relocked", self.restore_flex)
        ok = not failures and not self.session_open and self.released is None
        self.pending = not ok
        detail = "; ".join([*failures, ", ".join(parts)]) if failures else ", ".join(parts) or "nothing to do"
        outcome = StepOutcome(ok=ok, detail=detail[:_DETAIL_LIMIT], deferred=deferred[0] if deferred else None)
        self.last = outcome
        return outcome

    def cleanup_step(self) -> tuple[bool, str]:
        """The cleanup's ``wgfmu`` step: ``(ok, detail)``; a caught interrupt is re-raised for the cleanup to defer."""
        outcome = self.safe_state_step(all_channels=True)
        if outcome.deferred is not None:
            raise outcome.deferred
        return outcome.ok, outcome.detail

    def verification(self, *, sim: bool) -> tuple[bool, str]:
        """The WGFMU part of the cleanup's verification: FLEX relocked and (hardware) the safe-state step complete."""
        if self.released is not None:
            return False, "the FLEX link is not locked again after the WGFMU session"
        rsu = self.rsu_states()
        listed = ", ".join(f"{t} {s}" for t, s in sorted(rsu.items()))
        if sim:
            return True, "WGFMU: FLEX relocked" + (f"; RSU {listed}" if listed else "")
        last = self.last
        if last is None or not last.ok or self.session_open:
            return False, f"WGFMU safe state not confirmed ({last.detail if last else 'step 3 did not run'})"
        return True, "WGFMU: every channel disconnected, session closed, FLEX relocked" + (
            f"; RSU {listed}" if listed else "")

    # -- pre-execute read ----------------------------------------------------------------------------------------------

    def read_live(self) -> LiveRead:
        """The pre-execute read with the FLEX link released: the channel ids and every declared RSU's rest path (a
        ``disconnect`` the library accepts; a refused one leaves it unread and R-ROUTE-01 blocks), then the relock
        (``BusLocked`` propagates). ``channels`` is ``None`` (audited) without an available library or on its error."""
        tx = self._tx
        probe = tx._session.wgfmu_library()
        if self.api is None or (probe is not None and not probe.loadable):
            reason = "no WGFMU instrument library on this bus" if self.api is None else (probe.message if probe
                                                                                         else "")
            tx._emit("checkpoint", {"label": "wgfmu_channels_unread"}, error=reason[:_DETAIL_LIMIT])
            return LiveRead(channels=None)
        api = self.api
        self.release_flex(self.how)
        states: dict[str, SwitchState] = {}
        try:
            with self.bind():
                channels = read_channels(api, self.resource, then=lambda ids: states.update(self._read_rsus(api, ids)))
                return LiveRead(channels=channels, rsu_states=states)
        except WgfmuError as exc:
            tx._emit("checkpoint", {"label": "wgfmu_channels_unread"}, error=str(exc)[:_DETAIL_LIMIT])
            return LiveRead(channels=None)
        finally:
            self.restore_flex()

    def _read_rsus(self, api: WgfmuApi, channels: list[int]) -> dict[str, SwitchState]:
        states: dict[str, SwitchState] = {}
        for ch in channels:
            rsu = find_rsu(self._tx._session.switches, ch)
            if rsu is None:
                continue
            target = f"{rsu[0].id}.{rsu[1]}"
            try:
                api.disconnect(ch)
            except WgfmuError as exc:
                self._tx._emit("checkpoint", {"label": "rsu_unread", "target": target}, error=str(exc)[:_DETAIL_LIMIT])
                continue
            states[target] = rsu_rest_path(rsu[0])
        return states


class WgfmuPhase:
    """``with tx.wgfmu_phase() as wg:``, single use; after a successful body a failed exit step raises
    ``WgfmuSafeStateFailed`` (or the interrupt it caught)."""

    def __init__(self, link: WgfmuLink, guard: OutputGuard | None, *, how: FlexRelease, flex_io: bool) -> None:
        self.link = link
        self.guard = guard
        self.how: FlexRelease = "unlock" if flex_io else how
        self.flex_io = flex_io
        self._stack = ExitStack()

    def __enter__(self) -> WgfmuDriver:
        link = self.link
        tx = link._tx
        if link.active:
            raise RuntimeError("a WGFMU phase is already open in this transaction")
        api = link.api
        if api is None or not link.available:
            reason = "no WGFMU instrument library on this bus" if api is None else "the WGFMU library is not loadable"
            raise WgfmuError(LIBRARY_ERROR, error_text(LIBRARY_ERROR, reason), function="open_session")
        label = {"unlock": "unlocked", "close": "closed"}[self.how] + (" (flex_io)" if self.flex_io and
                                                                        self.how == "unlock" else "")
        link.phases.append(label)
        link.active = True
        link.pending = True
        tx._emit("checkpoint", {"label": "wgfmu_phase", "flex": label})
        try:
            self._stack.enter_context(link.bind())
            link.release_flex(self.how)
            api.open_session(link.resource)
            link.session_open = True
            api.initialize()
            link.driver = None
            return link._driver(self.guard)
        except BaseException as exc:
            self.__exit__(type(exc), exc, exc.__traceback__)
            raise

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: TracebackType | None) -> Literal[False]:
        link = self.link
        if not link.active:
            return False
        try:
            outcome = link.safe_state_step(all_channels=False)
        finally:
            link.active = False
            self._stack.close()
        link._tx._emit("checkpoint", {"label": "wgfmu_phase_end", "ok": outcome.ok, "detail": outcome.detail},
                       error=None if outcome.ok else outcome.detail)
        if exc is None:
            if outcome.deferred is not None:
                raise outcome.deferred
            if not outcome.ok:
                raise WgfmuSafeStateFailed(f"WGFMU phase exit: safe state not confirmed: {outcome.detail}")
        return False
