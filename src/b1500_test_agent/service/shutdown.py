"""``safe_shutdown`` of the service facade and the CLI-only operations (``B1500Admin``).

``safe_shutdown`` first cancels the run holding the instrument, whichever process runs it: an audited abort request
(this process's run: its own abort file, written before the service lock; another process's: ``abort-<resource
slug>.json``, withdrawn when no run took it), a wait for the run to stop at its next checkpoint and finish its verified
cleanup (one segment plus ``CANCEL_MARGIN_S``), then the full safe shutdown (``AB`` → ``DZ`` → ``CL`` → ``ERRX?`` →
verify under the instrument lock; never gated, also with a latched fault). The result names the run and how it ended.
While the configuration is invalid it still runs, on this process's last valid configuration or the files that load
(``ConfigLoader.shutdown_config``); settings that do not load or that R-CFG-01 refuses leave nothing to talk to.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, TypeVar

from b1500_test_agent.analysis.dataset import MANIFEST_FILE, load_manifest
from b1500_test_agent.archive.store import RunStore
from b1500_test_agent.catalog.running import CANCEL_MARGIN_S, DEFAULT_SEGMENT_S, ActiveRun
from b1500_test_agent.config import ConfigBundle, SessionConfig
from b1500_test_agent.errors import B1500Error, InvalidConfigError
from b1500_test_agent.models.audit import AuditEvent
from b1500_test_agent.models.bringup import AdminActor, InventoryReading, ProbeReport
from b1500_test_agent.models.common import Backend, ResultEnvelope
from b1500_test_agent.models.plan import printable_text
from b1500_test_agent.models.results import FaultClearResult, LockStatus, ShutdownResult
from b1500_test_agent.models.run import AbortRequest, CleanupReport, RunSummary
from b1500_test_agent.service import probe as probing
from b1500_test_agent.service.common import REASON_MAX, clip
from b1500_test_agent.service.status import other_marker_notes
from b1500_test_agent.session import (
    FaultClearRefused,
    InstrumentBusy,
    RunJob,
    Session,
    clear_refusals,
    latch_not_written,
)
from b1500_test_agent.session.fault import CLEAR_WHY_MAX

if TYPE_CHECKING:
    from b1500_test_agent.service.core import B1500Service

R = TypeVar("R", bound=ResultEnvelope)

log = logging.getLogger("b1500.shutdown")


def clean_reason(reason: str) -> str:
    """One line of printable text of at most ``REASON_MAX`` characters (``no reason given`` when empty): runs of
    white space (line breaks and U+2028 included) become one space, other characters that are not printable (controls,
    bidi overrides such as U+202E) are shown escaped (``printable_text``). Never refused: the stop goes through."""
    text = printable_text(" ".join(str(reason or "").split()))
    return clip(text, REASON_MAX) or "no reason given"


def _job_outcome(job: RunJob | None) -> tuple[str, str] | None:
    """``(outcome, cleanup verified)`` of this process's run once it has ended (its own result), else ``None``."""
    summary = job.result if job is not None and job.done else None
    if not isinstance(summary, RunSummary):
        return None
    return summary.outcome, summary.cleanup_verified or "not run"


def _archived_outcome(bundle: SessionConfig, run_id: str) -> tuple[str, str] | None:
    """``(outcome, cleanup verified)`` of a run that has finalized (its manifest in this configuration's archive),
    else ``None``."""
    try:
        folder = RunStore(bundle.paths.runs_dir).open(run_id, unfinished=True)
        if not (folder.path / MANIFEST_FILE).is_file():
            return None
        manifest = load_manifest(folder.path)
    except B1500Error:
        return None
    return manifest.outcome, manifest.cleanup.verified if manifest.cleanup is not None else "not run"


ARCHIVE_WAIT_S = 10.0
"""How long ``safe_shutdown`` waits, after its own verified cleanup, for another process's run it asked to stop to
publish its manifest (that run archives after it released the instrument), so the result can name the outcome.
The outputs are already verified off while it waits; a run still unarchived then is named as asked to stop."""


def _await_archived(bundle: SessionConfig, run_id: str, wait_s: float = ARCHIVE_WAIT_S) -> tuple[str, str] | None:
    """``_archived_outcome`` of ``run_id``, polled until its manifest exists or ``wait_s`` has passed."""
    deadline = time.monotonic() + wait_s
    while True:
        found = _archived_outcome(bundle, run_id)
        if found is not None or time.monotonic() >= deadline:
            return found
        time.sleep(0.1)


def _stopped_text(described: str, outcome: tuple[str, str] | None) -> str:
    """How the run the shutdown asked to stop ended, worded by its outcome (``cancelled run …`` only when it was)."""
    if outcome is None:
        return f"asked {described} to stop (its outcome is not archived yet)"
    state, cleanup = outcome
    if state == "cancelled":
        return f"cancelled {described} (cancelled, cleanup {cleanup})"
    return f"{described} ended before the stop request took effect ({state}, cleanup {cleanup})"


def _segment_s(bundle: SessionConfig) -> float:
    """``policy.run_limits.segment_max_s``; ``DEFAULT_SEGMENT_S`` while the policy does not load."""
    return bundle.policy.run_limits.segment_max_s if bundle.policy is not None else DEFAULT_SEGMENT_S


def stop_own_run(svc: B1500Service, reason: str) -> RunJob | None:
    """Before the service lock (``B1500Service.safe_shutdown``): ask this process's own run, synchronous or
    asynchronous, to stop (``RunningRuns.request_stop``: its own abort file, once per run, audited) and return it;
    ``None`` without one. A request that cannot be written now is logged: the shutdown body writes it while an
    asynchronous run still runs, and a synchronous run that never saw it ends as it would have."""
    job = svc.executor.runner.local()
    if job is None:
        return None
    try:
        svc.executor.request_stop(job, reason, adapter=svc.adapter)
    except OSError as exc:
        log.warning("run %s: the stop request could not be written: %s: %s", job.run_id, type(exc).__name__, exc)
    return job


def safe_shutdown(svc: B1500Service, bundle: SessionConfig, reason: str, *, own: RunJob | None = None,
                  ) -> ShutdownResult:
    """Cancel the running run (any process), then the full verified safe shutdown.
    ``bundle``: the valid configuration or, while it is invalid, the ``ShutdownConfig``. ``own``: this process's run
    that ``stop_own_run`` asked to stop before the service lock (named in the result when it has ended by now, as a
    synchronous one has)."""
    executor = svc.executor
    session = executor.session(bundle)
    # One read of this process's run (its asynchronous one, as a rule); another process's run only without one, so a
    # run of this process that ends meanwhile is never taken for another process's run.
    job = executor.runner.local()
    active: ActiveRun | None = None if job is not None else executor.active_run(bundle, include_local=False)
    cancel_wait = _segment_s(bundle) + CANCEL_MARGIN_S
    request: AbortRequest | None = None  # another process's run: the request this shutdown wrote for it
    if job is not None:
        executor.request_stop(job, reason, adapter=svc.adapter)  # its own abort file (the same request as before)
        if not job.wait(cancel_wait + svc.lock_timeout_s):  # its instrument lock may be another folder's by now
            raise InstrumentBusy(None, f"busy: {job.describe()} has not stopped yet (its segment or cleanup is still "
                                       "running); its stop request stays; call safe_shutdown again")
    elif active is not None or session.lock.is_held():
        request = session.abort_file.request(reason, adapter=svc.adapter,
                                             run_id=active.run_id if active is not None else None)
        session.audit.emit(AuditEvent.now("abort_requested", bundle.backend,
                                          run=active.run_id if active is not None else None, data={
            "request": request.id, "reason": request.reason, "by": svc.adapter,
            "target": active.run_id if active is not None else None}))
    lock_wait = svc.lock_timeout_s + (cancel_wait if request is not None else 0.0)
    try:
        result = shutdown_with(svc, session, bundle.backend, reason, lock_timeout_s=lock_wait)
    finally:
        if request is not None and executor.active_run(bundle) is None:
            session.abort_file.withdraw(request.id)
    stopped = job
    if stopped is None and active is None and own is not None and own.done:
        stopped = own  # the synchronous run that the request written before the service lock ended
    if stopped is not None:  # this process's run: its own result names the outcome (whatever folder it is in)
        run_id, described = stopped.run_id, stopped.describe()
        outcome = _job_outcome(stopped) or _archived_outcome(bundle, run_id)
    elif active is not None:  # another process's run: it archives after it released the instrument
        run_id, described, outcome = active.run_id, active.describe(), _await_archived(bundle, active.run_id)
    else:
        return result
    cancelled = outcome is not None and outcome[0] == "cancelled"
    data = ("shows the partial data of the cancelled run" if cancelled
            else "shows its outcome and data")
    return result.model_copy(update={"message": clip(f"{_stopped_text(described, outcome)}; {result.message}"),
                                     "cancelled_run": run_id if cancelled else None,
                                     "next_steps": [*result.next_steps,
                                                    f"get_run({run_id}, include=[progress, data]) {data}"]})


def shutdown_invalid(svc: B1500Service, exc: InvalidConfigError, reason: str, *,
                     own: RunJob | None = None) -> ShutdownResult:
    """``safe_shutdown`` while the configuration is invalid: this process's last valid configuration, else the
    ``ShutdownConfig`` of the files that load, else a refusal that says outputs may be on."""
    bundle = svc._last_bundle
    if bundle is not None:
        result = safe_shutdown(svc, bundle, reason, own=own)
        note = "the configuration is now invalid; the shutdown used this process's last valid configuration"
    else:
        emergency = svc.config.shutdown_config()
        if emergency is None:
            backend = svc._report_backend()
            problems = "; ".join(f"{p.file or 'config'}: {p.message}" for p in exc.problems[:3])
            return ShutdownResult(
                ok=False, status="error", error_code="invalid_config", **svc._envelope(backend),
                message=clip(f"safe shutdown could NOT reach the instrument: the settings do not load or put the "
                             f"state folder elsewhere ({problems}); outputs may still be on"),
                next_steps=[("tell the human now: outputs may still be on and safe_shutdown cannot run until "
                             "config/local/settings.yaml loads for this clone (b1500 config check); never edit "
                             "config/local/ yourself")])
        result = safe_shutdown(svc, emergency, reason, own=own)
        note = emergency.describe() + "; ask the human to fix config/local/ (b1500 config check)"
    return result.model_copy(update={"message": clip(f"{result.message} ({note})")})


def shutdown_with(svc: B1500Service, session: Session, backend: Backend, reason: str, *,
                  lock_timeout_s: float | None = None) -> ShutdownResult:
    """The verified safe shutdown under the instrument lock (no run cancel) and its result."""
    timeout = svc.lock_timeout_s if lock_timeout_s is None else lock_timeout_s
    report = session.safe_shutdown(reason=reason, lock_timeout_s=timeout)
    fault = session.fault_latch.get()
    if report.verified == "unverified":
        latch = ("the fault latch is set" if report.latch_error is None
                 else latch_not_written(report.latch_error))
        return ShutdownResult(ok=False, status="fault", error_code="cleanup_unverified", **svc._envelope(backend),
                              cleanup=report, fault=fault,
                              message=clip(f"safe shutdown could NOT verify that all outputs are off; {latch}"),
                              next_steps=[("do not measure; load skill b1500-debug and fix the cause; clear the latch "
                                          "after a verified safe shutdown: `uv run b1500 fault clear --by NAME "
                                          "--reason TEXT`")])
    message = f"cleanup verified ({report.verified}): all outputs zeroed and disconnected"
    next_steps: list[str] = []
    if fault is not None:
        message += (f"; the fault latch is still set ({fault.reason}): clear it after the cause is fixed: "
                    "`uv run b1500 fault clear --by NAME --reason TEXT`")
        next_steps = ["load skill b1500-debug and report the fault to the human"]
    return ShutdownResult(ok=True, status="ok", **svc._envelope(backend), cleanup=report, fault=fault,
                          message=clip(message), next_steps=next_steps)


class B1500Admin:
    """CLI operations that are never MCP tools: the guarded ``b1500 fault clear``; read-only ``b1500 lock status``,
    ``b1500 doctor --probe`` (``probe``) and the ``*IDN?``/``UNT?`` reading of ``b1500 bringup propose-station``
    (``read_inventory``).

    They share the service's configuration, session, error mapping and ``tool_call`` audit (tool names
    ``fault_clear``, ``lock_status``, ``probe`` and ``read_inventory``).
    """

    def __init__(self, service: B1500Service) -> None:
        self.service = service

    def fault_clear(self, by: str | None, *, reason: str | None = None,
                    actor: AdminActor = "human") -> FaultClearResult:
        """Run a safe shutdown and clear the fault latch only when it verified the safe state (outputs off at 0 V,
        ``ERRX?`` read and empty), in the same hold of the instrument lock and only while the latch is still the one
        read first; otherwise refuse with the reasons (``cleanup_unverified``). ``actor``: ``human`` in the human's
        own terminal, else ``agent``; an agent must name ``by`` (whose review it acts on) and ``reason`` (refused
        with nothing done otherwise). The ``fault_cleared`` event, the shutdown's intent and the ``tool_call`` event
        name the actor (the call's event also carries ``by`` and the reason ``why``, refused or not)."""
        who = " ".join(str(by or "").split())[:80]
        why = clip(printable_text(" ".join(str(reason or "").split())), CLEAR_WHY_MAX)
        args = {"by": who or "unknown", "actor": actor, "why": why}
        audit = {"actor": actor, "by": who or None, "why": why or None}
        if actor == "agent" and not (who and why):
            missing = " and ".join(name for name, value in (("--by NAME", who), ("--reason TEXT", why)) if not value)
            return self.service._call("fault_clear", args, FaultClearResult, lambda bundle: FaultClearResult(
                ok=False, status="refused", error_code="invalid_input", actor=actor,
                **self.service._envelope(bundle.backend),
                message=(f"an agent's fault clear needs {missing} (whose review it acts on and why the station is "
                         "safe again); nothing was done"),
                next_steps=[("follow skill b1500-debug to the cause first, then run b1500 fault clear --by NAME "
                             "--reason TEXT")]), audit=audit)
        return self.service._call("fault_clear", args, FaultClearResult,
                                  lambda bundle: self._fault_clear(bundle, who or "unknown", why, actor), audit=audit)

    def _fault_clear(self, bundle: ConfigBundle, by: str, why: str, actor: AdminActor) -> FaultClearResult:
        service = self.service
        session = service.executor.session(bundle)
        envelope = {**service._envelope(bundle.backend), "actor": actor}
        record = session.fault_latch.get()
        if record is None:
            return FaultClearResult(ok=True, status="ok", **envelope, message="no fault is latched; nothing to clear")
        outcome: list[FaultClearRefused | None] = []

        def clear(shutdown: CleanupReport) -> None:  # under the instrument lock, right after the shutdown's cleanup
            try:
                session.fault_latch.clear(by=by, shutdown=shutdown, expected=record, actor=actor, why=why or None)
            except FaultClearRefused as exc:
                outcome.append(exc)
            else:
                outcome.append(None)

        report = session.safe_shutdown(reason=f"fault clear by {by} ({actor})" + (f": {why}" if why else ""),
                                       lock_timeout_s=service.lock_timeout_s, then=clear)
        refused = outcome[0] if outcome else FaultClearRefused(  # no cleanup ran (no transport): unverified
            clear_refusals(report) or ["the safe shutdown ran no cleanup, so nothing proves the safe state"])
        if refused is not None:
            return FaultClearResult(ok=False, status="fault", error_code="cleanup_unverified", **envelope,
                                    message=clip(str(refused)), reasons=list(refused.reasons),
                                    fault=session.fault_latch.get(), cleanup=report,
                                    next_steps=[("fix the cause on the station (see the reasons), then run "
                                                "b1500 fault clear again")])
        return FaultClearResult(ok=True, status="ok", **envelope, cleared=True, cleanup=report, fault=None,
                                message=f"fault latch cleared by {by} ({actor}) after a verified safe shutdown "
                                        f"({report.verified}); it was: {clip(record.reason, 300)}")

    def lock_status(self) -> LockStatus:
        """The instrument lock holder, this resource's in-flight marker (and the other markers of the data folder),
        the running run and the fault latch (file reads only, no I/O)."""
        return self.service._call("lock_status", {}, LockStatus, self._lock_status)

    def _lock_status(self, bundle: ConfigBundle) -> LockStatus:
        session = self.service.executor.session(bundle)
        lock = session.lock
        holder = lock.holder()
        held = lock.is_held()
        inflight = session.inflight() is not None
        fault = session.fault_latch.get()
        active = self.service.executor.active_run(bundle)
        parts = [f"lock {'held' if held else 'free'}" + (f" by pid {holder.pid} on {holder.host} ({holder.adapter})"
                                                         if holder is not None else "")]
        if active is not None:
            parts.append(f"running: {active.describe()}")
        if inflight:
            parts.append("inflight marker present" + ("" if held else " (stale: the next transaction recovers it)"))
        others, _ = other_marker_notes(session)
        if others is not None:
            parts.append(others)
        if fault is not None:
            parts.append(f"FAULT LATCHED: {fault.reason}")
        return LockStatus(ok=True, status="ok", **self.service._envelope(bundle.backend), resource=lock.resource,
                          held=held, holder=holder, inflight_marker=inflight, fault=fault,
                          message=clip("; ".join(parts)))

    def probe(self, *, wgfmu_session: bool = False) -> ProbeReport:
        """The read-only bring-up probe (``service/probe.py``): PASS/INFO/WARN/FAIL lines, raw exchanges, record
        ``work/bringup/probe-<UTC>.json``; queries only, never a setting command. ``wgfmu_session`` adds the WGFMU
        library session check (open, channel ids, status, close with the FLEX link closed)."""
        args = {"wgfmu_session": True} if wgfmu_session else {}
        return self.service._call("probe", args, ProbeReport,
                                  lambda bundle: probing.probe(self.service, bundle, wgfmu_session=wgfmu_session))

    def call(self, tool: str, args: Mapping[str, Any], result_type: type[R], body: Callable[[ConfigBundle], R]) -> R:
        """Run a CLI-only operation ``body`` like a tool call: configuration reload, error mapping (never raises)
        and one ``tool_call`` audit event named ``tool`` (the ``b1500 bringup`` helpers: ``bringup_status``,
        ``bringup_capture``, ``bringup_record``)."""
        return self.service._call(tool, dict(args), result_type, body)

    def read_inventory(self) -> InventoryReading:
        """``*IDN?`` and ``UNT?`` through a read-only session (input of ``b1500 bringup propose-station``)."""
        return self.service._call("read_inventory", {}, InventoryReading,
                                  lambda bundle: probing.read_inventory(self.service, bundle))
