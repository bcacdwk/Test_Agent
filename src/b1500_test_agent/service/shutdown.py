"""``safe_shutdown`` of the service facade and the human-only CLI operations (blueprint 5.1; v2 2.6, 2.9).

``safe_shutdown`` first cancels the run holding the instrument, whichever process runs it: it writes an abort request
(audited ``abort_requested``), waits for the run to stop at its next checkpoint and finish its verified cleanup (at
most one segment, ``policy.run_limits.segment_max_s``, plus ``CANCEL_MARGIN_S``), then runs the full safe shutdown as
in v1 (``AB`` → ``DZ`` → ``CL`` → ``ERRX?`` → verify under the instrument lock; never gated, also with a latched
fault). The result names the cancelled run and its outcome.

- This process's own run, synchronous or asynchronous, gets the request in its own abort file
  (``RunningRuns.request_stop``: the run's state folder, whatever the configuration says now; once per run), written
  before the service lock (``stop_own_run``): a synchronous run's tool call holds that lock for the whole run, so the
  shutdown body starts once the request has ended the run. The shutdown never runs while this process's run still
  holds the instrument (``busy`` after the cancel wait plus the lock timeout); the run withdraws a request it never
  honoured when it ends. The shutdown reads this process's run once (``Runner.local``) and looks for another
  process's run only when there is none, so a run of this process that ends meanwhile is still named by its own
  result (whatever folder it is in).
- Another process's run gets it in ``<state_dir>/abort-<resource slug>.json`` of the state folder both use; the
  shutdown withdraws that request when no run took it, unless a run is still running (then the request stays for it).

The result says how the run ended: ``cancelled_run`` names it only when it was cancelled; a run that completed, failed
or was aborted before the request took effect is named with that outcome. Another process's run archives after it
released the instrument, so the shutdown waits for its manifest up to ``ARCHIVE_WAIT_S`` (outputs already verified
off); one still unarchived then is named as "asked to stop". After its cleanup the shutdown archives the runs whose
process died before writing their archive (``Executor.sweep_unfinalized``; the in-flight recovery inside the shutdown
already archived a run that died inside its transaction) and names them.

While the configuration is invalid (``shutdown_invalid``) the shutdown still runs, from any process: on this process's
last valid configuration when it has one (the instrument and state folder its runs used), else on the files that load
(``ConfigLoader.shutdown_config``: the settings, the station profile when it loads, on the simulator the scenario), so
an unrelated broken file never leaves outputs on; the in-flight recovery and the orphan finalize run on it too. Only
settings that do not load, or that R-CFG-01 refuses (an example selecting visa, a test override or a relocated state
folder on visa), leave nothing to talk to: the result says outputs may be on and the human must fix the settings.

``B1500Admin`` holds the CLI operations that are never MCP tools: the human-only ``b1500 fault clear`` (a safe
shutdown and, in the same hold of the instrument lock, the clear of the latch it read first, only while that latch is
unchanged: no transaction of the resource runs in between, and a latch that changed meanwhile stays), and the
read-only ``b1500 lock status``, ``b1500 doctor --probe`` and the inventory reading of ``b1500 bringup
propose-station`` (``service/probe.py``, blueprint v2 7.1); ``call`` runs the other bring-up helpers (``b1500
bringup status | capture | record``, ``bringup.py``) through the same plumbing.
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
from b1500_test_agent.models.bringup import InventoryReading, ProbeReport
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
    """Cancel the running run (any process), then the full verified safe shutdown (see the module docstring).
    ``bundle``: the valid configuration or, while it is invalid, the ``ShutdownConfig``. ``own``: this process's run
    that ``stop_own_run`` asked to stop before the service lock (named in the result when it has ended by now, as a
    synchronous one has)."""
    executor = svc.executor
    session = executor.session(bundle)
    # One read of this process's run (its asynchronous one, as a rule); another process's run only without one, so a
    # run of this process that ends meanwhile is never taken for another process's run (module docstring).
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
    swept = executor.sweep_unfinalized(bundle, by="safe_shutdown")
    if swept:
        result = result.model_copy(update={
            "message": clip(f"{result.message}; archived {', '.join(swept)} as aborted (its process ended before "
                            "writing its archive)"),
            "next_steps": [*result.next_steps, f"get_run({swept[0]}) shows the archived run and its partial data"]})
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
    """``safe_shutdown`` while the configuration is invalid (module docstring): this process's last valid
    configuration, else the ``ShutdownConfig`` of the files that load, else a refusal that says outputs may be on."""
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
    """The v1 safe shutdown under the instrument lock and its result."""
    timeout = svc.lock_timeout_s if lock_timeout_s is None else lock_timeout_s
    report = session.safe_shutdown(reason=reason, lock_timeout_s=timeout)
    fault = session.fault_latch.get()
    if report.verified == "unverified":
        latch = ("the fault latch is set" if report.latch_error is None
                 else latch_not_written(report.latch_error))
        return ShutdownResult(ok=False, status="fault", error_code="cleanup_unverified", **svc._envelope(backend),
                              cleanup=report, fault=fault,
                              message=clip(f"safe shutdown could NOT verify that all outputs are off; {latch}"),
                              next_steps=[("do not measure; load skill b1500-debug; a human checks the station and "
                                          "runs b1500 fault clear")])
    message = f"cleanup verified ({report.verified}): all outputs zeroed and disconnected"
    next_steps: list[str] = []
    if fault is not None:
        message += f"; the fault latch is still set ({fault.reason}): only a human clears it (b1500 fault clear)"
        next_steps = ["load skill b1500-debug and report the fault to the human"]
    return ShutdownResult(ok=True, status="ok", **svc._envelope(backend), cleanup=report, fault=fault,
                          message=clip(message), next_steps=next_steps)


class B1500Admin:
    """CLI operations that are never MCP tools: human-only ``b1500 fault clear``; read-only ``b1500 lock status``,
    ``b1500 doctor --probe`` (``probe``) and the ``*IDN?``/``UNT?`` reading of ``b1500 bringup propose-station``
    (``read_inventory``).

    They share the service's configuration, session, error mapping and ``tool_call`` audit (tool names
    ``fault_clear``, ``lock_status``, ``probe`` and ``read_inventory``).
    """

    def __init__(self, service: B1500Service) -> None:
        self.service = service

    def fault_clear(self, by: str) -> FaultClearResult:
        """Run a safe shutdown and clear the fault latch only when it verified the safe state (outputs off at 0 V,
        ``ERRX?`` read and empty), in the same hold of the instrument lock and only while the latch is still the one
        read first; otherwise refuse with the reasons (``cleanup_unverified``)."""
        who = " ".join(str(by or "").split())[:80] or "unknown"
        return self.service._call("fault_clear", {"by": who}, FaultClearResult,
                                      lambda bundle: self._fault_clear(bundle, who))

    def _fault_clear(self, bundle: ConfigBundle, by: str) -> FaultClearResult:
        service = self.service
        session = service.executor.session(bundle)
        envelope = service._envelope(bundle.backend)
        record = session.fault_latch.get()
        if record is None:
            return FaultClearResult(ok=True, status="ok", **envelope, message="no fault is latched; nothing to clear")
        outcome: list[FaultClearRefused | None] = []

        def clear(shutdown: CleanupReport) -> None:  # under the instrument lock, right after the shutdown's cleanup
            try:
                session.fault_latch.clear(by=by, shutdown=shutdown, expected=record)
            except FaultClearRefused as exc:
                outcome.append(exc)
            else:
                outcome.append(None)

        report = session.safe_shutdown(reason=f"fault clear by {by}", lock_timeout_s=service.lock_timeout_s,
                                       then=clear)
        refused = outcome[0] if outcome else FaultClearRefused(  # no cleanup ran (no transport): unverified
            clear_refusals(report) or ["the safe shutdown ran no cleanup, so nothing proves the safe state"])
        if refused is not None:
            return FaultClearResult(ok=False, status="fault", error_code="cleanup_unverified", **envelope,
                                    message=clip(str(refused)), reasons=list(refused.reasons),
                                    fault=session.fault_latch.get(), cleanup=report,
                                    next_steps=[("fix the cause on the station (see the reasons), then run "
                                                "b1500 fault clear again")])
        restore = record.auto_calibration
        handed_on = "" if restore is None else (
            f"; auto-calibration ({restore.before} before the run) is restored by the next transaction on "
            f"{restore.resource} whose cleanup is verified")
        return FaultClearResult(ok=True, status="ok", **envelope, cleared=True, cleanup=report, fault=None,
                                message=f"fault latch cleared by {by} after a verified safe shutdown "
                                        f"({report.verified}); it was: {clip(record.reason, 300)}{handed_on}")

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
