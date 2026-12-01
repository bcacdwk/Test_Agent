"""Running runs of an ``Executor`` (blueprint v2 2.6): which run holds the instrument now (this process's
asynchronous run or any process's run seen through its in-flight marker and the held instrument lock), stopping this
process's run, synchronous or asynchronous (the MCP server's shutdown hook, ``safe_shutdown`` of the same process,
the CLI's Ctrl-C, ``Executor.close``, an interrupt while ``run`` waits for the run to start; always through the run's
own abort file), following it in the foreground (CLI), archiving the run of a process that died inside
its transaction (``Session.on_recovery``; only runs of the session's own resource) and archiving a run whose own
step 6 failed or was interrupted (``_finish_failed``), so every started run ends with a manifest and an index line.

``RunningRuns`` is a mixin of ``Executor`` (``catalog/executor.py``); it uses the executor's ``config``, ``runner``,
``adapter``, ``session``, ``registry``, ``_assumptions``, ``_manifest`` and ``_next_steps``. File reads and archive
writes only: nothing here talks to the instrument.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from b1500_test_agent.analysis.dataset import MANIFEST_FILE
from b1500_test_agent.archive.audit import RUN_AUDIT_FILE, read_audit
from b1500_test_agent.archive.corrections import CorrectionStore
from b1500_test_agent.archive.runfiles import read_progress
from b1500_test_agent.archive.store import RunStore, process_software_version
from b1500_test_agent.catalog.corrections import record_run
from b1500_test_agent.catalog.planner import PlanError, PlanStore
from b1500_test_agent.config import SessionConfig
from b1500_test_agent.errors import B1500Error, InvalidConfigError
from b1500_test_agent.models.audit import AuditEvent
from b1500_test_agent.models.common import ErrorCode, ResultStatus
from b1500_test_agent.models.plan import PlanRecord, RunProgress
from b1500_test_agent.models.run import (
    AbortRequest,
    Adapter,
    CleanupReport,
    ClientInfo,
    RunManifest,
    RunOutcome,
    RunSummary,
)
from b1500_test_agent.session import InflightMarker, RunCancelled, RunControl, RunJob
from b1500_test_agent.session.inflight import names_resource
from b1500_test_agent.session.runner import ProgressState

if TYPE_CHECKING:
    from b1500_test_agent.catalog.finishing import _RunContext, _RunState
    from b1500_test_agent.catalog.registry import RecipeRegistry
    from b1500_test_agent.config import ConfigLoader
    from b1500_test_agent.session import Runner, Session

CANCEL_MARGIN_S = 30.0
"""Allowance for a cancelled run's cleanup and archive, beyond one segment (``segment_max_s``)."""
DEFAULT_SEGMENT_S = 30.0
"""``policy.run_limits.segment_max_s`` default, used while the configuration cannot be read."""
ARCHIVE_ATTEMPTS = 3
"""Attempts to archive a run whose step 6 failed (a further interrupt or a transient file error is retried)."""

log = logging.getLogger("b1500.executor")


def progress_state(outcome: RunOutcome | None) -> ProgressState:
    """The final ``progress.json`` state of a run with ``outcome`` (``failed`` when there is none)."""
    if outcome in ("completed", "completed_with_flags"):
        return "completed"
    return "cancelled" if outcome == "cancelled" else "failed"


def fallback_outcome(error: BaseException | None, failure: BaseException) -> tuple[RunOutcome, ErrorCode]:
    """Outcome and error code of a run whose step 6 raised ``failure`` (``error``: what ended the run itself, if
    anything): ``aborted`` when an interrupt stopped either, ``cancelled`` for a cancelled run, else ``failed``."""
    if not isinstance(failure, Exception) or (error is not None and not isinstance(error, Exception)):
        return "aborted", "internal"
    if isinstance(error, RunCancelled):
        return "cancelled", "run_cancelled"
    return "failed", error.code if isinstance(error, B1500Error) else "internal"


@dataclass(frozen=True)
class ActiveRun:
    """The run holding the instrument now: an asynchronous run of this process (``job``) or a run of another process
    seen through its in-flight marker and the held instrument lock (``progress`` from its ``progress.json``, ``plan``
    from the plan store)."""

    run_id: str
    plan_id: str | None
    recipe_id: str | None
    mode: str
    adapter: str | None
    pid: int | None
    started_at: datetime | None
    progress: RunProgress | None
    plan: PlanRecord | None = None
    dut_instance: str | None = None
    confirmed_via: str | None = None
    job: RunJob | None = None

    def describe(self) -> str:
        """``run <id> (<done>/<total>)``, ``run <id> (starting)`` or ``run <id> (synchronous)``."""
        if self.progress is not None:
            return f"run {self.run_id} ({self.progress.done}/{self.progress.total})"
        return f"run {self.run_id} ({'starting' if self.mode == 'async' else 'synchronous'})"



class RunningRuns:
    """Running-run helpers of ``Executor`` (see the module docstring); the executor provides ``session``,
    ``registry`` and ``_assumptions``."""

    config: ConfigLoader
    runner: Runner
    adapter: Adapter
    session: Callable[[SessionConfig], Session]
    registry: Callable[..., RecipeRegistry]
    now: Callable[[], datetime]
    _assumptions: Callable[[SessionConfig, PlanRecord], list[str]]
    _manifest: Callable[..., RunManifest]
    _next_steps: Callable[..., list[str]]

    def _job_run(self, job: RunJob, bundle: SessionConfig | None = None) -> ActiveRun:
        plan = None
        if bundle is not None:
            try:
                plan = PlanStore(bundle.paths.state_dir).load(job.plan_id)
            except PlanError:
                plan = None
        return ActiveRun(run_id=job.run_id, plan_id=job.plan_id, recipe_id=job.recipe_id, mode=job.mode,
                         adapter=job.adapter, pid=os.getpid(), started_at=job.started_at, progress=job.progress,
                         plan=plan, dut_instance=job.dut_instance, confirmed_via=job.confirmed_via, job=job)

    def active_run(self, bundle: SessionConfig, *, include_local: bool = True,
                   include_foreign: bool = True) -> ActiveRun | None:
        """The run holding the instrument now (file reads only, no instrument I/O): this process's asynchronous run
        (``include_local``) or a run of any process seen through its in-flight marker and the held lock
        (``include_foreign``; its plan and progress come from the plan store and its ``progress.json``)."""
        job = self.runner.active() if include_local else None
        if job is not None:
            return self._job_run(job, bundle)
        if not include_foreign:
            return None
        marker = self.session(bundle).running_marker()
        if marker is None or marker.run is None:
            return None
        job = self.runner.last()
        if include_local is False and job is not None and job.run_id == marker.run and not job.done:
            return None
        progress: RunProgress | None = None
        plan: PlanRecord | None = None
        try:
            progress = read_progress(RunStore(bundle.paths.runs_dir).open(marker.run, unfinished=True).path)
        except B1500Error:
            progress = None
        if marker.plan_id is not None:
            try:
                plan = PlanStore(bundle.paths.state_dir).load(marker.plan_id)
            except PlanError:
                plan = None
        return ActiveRun(run_id=marker.run, plan_id=marker.plan_id, recipe_id=plan.recipe_id if plan else None,
                         mode=plan.mode if plan else "sync", adapter=marker.adapter, pid=marker.pid,
                         started_at=marker.since, progress=progress, plan=plan)

    def request_stop(self, job: RunJob, reason: str, *, adapter: Adapter | None = None) -> AbortRequest | None:
        """This process's stop request for its run ``job``: written once per run (``RunJob.request_stop``; a later call
        returns the same request) into the run's own abort file, whatever the configuration says now (its data folder
        may have changed since the run started), and audited (``abort_requested``) by the call that wrote it.
        ``None`` once the run has ended. Raises ``OSError`` when the request cannot be written (a later call writes
        it)."""
        abort = job.control.abort.file
        request, written = job.request_stop(
            lambda: abort.request(reason, adapter=adapter or self.adapter, run_id=job.run_id))
        if request is not None and written:
            try:
                bundle = self.config.get()
                self.session(bundle).audit.emit(AuditEvent.now(
                    "abort_requested", bundle.backend, run=job.run_id, data={
                        "request": request.id, "reason": request.reason, "target": job.run_id,
                        "by": request.adapter}))
            except (InvalidConfigError, OSError):
                pass  # the request itself is written; only its audit line is missing
        return request

    def stop_runs(self, reason: str, *, adapter: Adapter | None = None, wait_s: float | None = None) -> bool:
        """Ask this process's run, asynchronous or synchronous (``Runner.local``), to stop (``request_stop``: its own
        abort file, once per run) and wait up to ``wait_s`` (default: one segment plus ``CANCEL_MARGIN_S``) for its
        verified cleanup and archive; True when no run of this process is left. A call after a failed write writes
        the request (``OSError`` raised meanwhile). Used by the MCP server's shutdown hook, the CLI's Ctrl-C and
        ``Executor.close``; ``safe_shutdown`` does the same for any process's run."""
        job = self.runner.local()
        if job is None:
            return True
        request = self.request_stop(job, reason, adapter=adapter)
        if request is None:
            return True  # the run ended meanwhile
        finished = job.wait(self._cancel_wait() if wait_s is None else wait_s)
        if finished:
            job.control.abort.file.withdraw(request.id)  # no-op when the run consumed it
        return finished

    def wait_runs(self, wait_s: float | None = None) -> bool:
        """Wait up to ``wait_s`` (default: one segment plus ``CANCEL_MARGIN_S``) for this process's run to end,
        without asking it to stop and without taking any lock but the configuration's; True when none is left (a
        second caller while a stop is under way, e.g. the MCP server's SIGTERM during its stdin-closed stop)."""
        job = self.runner.local()
        return job is None or job.wait(self._cancel_wait() if wait_s is None else wait_s)

    def _cancel_wait(self) -> float:
        """One segment (``policy.run_limits.segment_max_s``, ``DEFAULT_SEGMENT_S`` while the configuration cannot be
        read) plus ``CANCEL_MARGIN_S``: how long a cancelled run may take to stop and clean up."""
        try:
            segment_s = self.config.get().policy.run_limits.segment_max_s
        except (InvalidConfigError, OSError):
            segment_s = DEFAULT_SEGMENT_S
        return segment_s + CANCEL_MARGIN_S

    def _stop_starting(self, job: RunJob, interrupt: BaseException) -> None:
        """``run`` was interrupted (a Ctrl-C of ``b1500 run``) while ``job`` was starting: ask the run to stop at once,
        so it is cancelled before its kind sends anything (the executor checks right before the kind) instead of
        running the whole plan unattended on its non-daemon worker. A further interrupt meanwhile does not keep the
        request from being written; a request that cannot be written is logged (the CLI's next Ctrl-C tries again)."""
        reason = f"run interrupted while starting ({type(interrupt).__name__})"
        for _ in range(ARCHIVE_ATTEMPTS):
            try:
                self.stop_runs(reason, wait_s=0)
                return
            except Exception as exc:  # noqa: BLE001 - the interrupt goes on; the run is still followed by the CLI
                log.error("run %s: the stop request could not be written: %s: %s", job.run_id, type(exc).__name__,
                          exc)
                return
            except BaseException:  # noqa: BLE001, S112 - another interrupt: the request first, the first one raised
                continue

    def follow(self, run_id: str, *, on_progress: Callable[[RunProgress], None] | None = None,
               poll_s: float = 0.5) -> RunSummary | None:
        """Wait for this process's asynchronous run ``run_id`` and return its final summary (``None`` when it is not
        a run of this process); ``on_progress`` sees every new progress record. A ``KeyboardInterrupt`` raised
        while waiting propagates (the caller asks the run to stop and follows again)."""
        job = self.runner.last()
        if job is None or job.run_id != run_id:
            return None
        seen: RunProgress | None = None
        while not job.wait(poll_s):
            progress = job.progress
            if on_progress is not None and progress is not None and progress != seen:
                seen = progress
                on_progress(progress)
        if on_progress is not None and job.progress is not None and job.progress != seen:
            on_progress(job.progress)
        if isinstance(job.result, RunSummary):
            return job.result
        error = job.error
        backend = "sim" if run_id.startswith("S") else "visa"
        return RunSummary(ok=False, status="error", backend=backend, simulated=backend == "sim", outcome="aborted",
                          error_code="internal", run_id=run_id, plan_id=job.plan_id,
                          message=f"run {run_id} ended with {type(error).__name__ if error else 'no result'}: "
                                  f"{error}")

    def _finalize_orphan(self, bundle: SessionConfig, session: Session, marker: InflightMarker,
                         report: CleanupReport) -> None:
        """``Session.on_recovery`` of ``session``: archive the run of a process that died inside its transaction
        (in-flight marker recovered) as ``aborted``, with the recovery cleanup as its cleanup report. Only a run of
        the session's own resource: a marker naming another resource may belong to a run that is still running
        there (that resource's lock says so, not this one), so it is never finalized here. Runs that are already
        finalized, unknown or whose plan is gone are left as they are. A run the human had confirmed keeps that
        record: its own ``tier_check`` audit event says ``confirmed``, and the executor runs a confirmed plan only when
        the echoed summary equals the plan's, so the manifest gets ``confirmed_summary`` = the plan summary (WP7.7: a
        harness that kills the MCP server mid-run otherwise lost the consent record)."""
        if marker.run is None or not names_resource(marker, session.transport.resource):
            return
        store = RunStore(bundle.paths.runs_dir)
        try:
            folder = store.open(marker.run, unfinished=True)
        except B1500Error:
            return
        if (folder.path / MANIFEST_FILE).is_file() or marker.plan_id is None:
            return
        try:
            plan = PlanStore(bundle.paths.state_dir).load(marker.plan_id)
        except PlanError:
            return
        registry = self.registry(bundle)
        status = registry.get(plan.recipe_id).status if plan.recipe_id in registry.ids() else "draft"
        progress = None
        try:
            progress = read_progress(folder.path)
            if progress is not None and progress.state == "running":
                folder.write_progress(progress.model_copy(update={"state": "failed", "eta_s": 0.0,
                                                                  "updated_at": datetime.now(UTC)}))
        except B1500Error:
            progress = None
        at = f" at {progress.done}/{progress.total}" if progress is not None else ""
        message = (f"the process running this run (pid {marker.pid}, {marker.adapter or 'unknown adapter'}) ended "
                   f"without finalizing it{at}; the in-flight recovery of the next transaction ran the cleanup "
                   f"({report.verified}); rows acquired so far, if any, are in partial.csv")
        started = marker.since or datetime.now(UTC)
        confirmed = any(e.data and e.data.get("confirmed") is True and e.data.get("plan_id") == plan.plan_id
                        for e in read_audit(folder.path, events=["tier_check"]))
        manifest = RunManifest(
            run_id=marker.run, plan=plan, plan_hash=plan.plan_hash, recipe_id=plan.recipe_id,
            recipe_version=plan.recipe_version, recipe_sha=plan.recipe_sha, recipe_status=status,
            backend=bundle.backend, simulated=bundle.backend == "sim", hashes=dict(plan.hashes), config_files=[],
            rules=[plan.rules], tier=plan.tier, client=ClientInfo(adapter=marker.adapter or "cli"),
            confirmed_summary=plan.summary if confirmed else None,
            confirmed_via=None if not confirmed else (
                "run_confirmed_plan" if marker.adapter == "mcp" else "cli --confirm"),
            software_version=process_software_version(), started_at=started, finished_at=datetime.now(UTC),
            outcome="aborted", error_code="internal", message=message, cleanup=report,
            assumptions=[*self._assumptions(bundle, plan), ("finalized by the in-flight recovery of a later "
                         "transaction (the run's own process ended without finalizing it)")],
        )
        folder.audit.emit(AuditEvent.now("run_status", bundle.backend, run=marker.run, data={
            "outcome": "aborted", "error_code": "internal", "cleanup": report.verified, "recovered": True}))
        folder.finalize(manifest)

    # -- a run whose step 6 failed ----------------------------------------------------------------------------------

    @staticmethod
    def _final_progress(control: RunControl, state: ProgressState, run_id: str) -> None:
        """Record the run's final progress (``RunControl.finish``: ``progress.json`` of an asynchronous run, the kept
        rows of a synchronous run that did not complete); a failure is logged (the manifest records the outcome)."""
        try:
            control.finish(state, warn=lambda what, exc: log.warning("run %s: %s: %s", run_id, what, exc))
        except Exception as exc:  # noqa: BLE001 - the manifest still records the outcome
            log.warning("run %s: final progress not written: %s", run_id, exc)

    def _finish_failed(self, run: _RunContext, state: _RunState, cleanup: CleanupReport | None,
                       failure: BaseException, transaction_s: float) -> RunSummary:
        """Step 6 of ``run`` raised ``failure``: archive the run with what is certain (plan, recipe, identity, cleanup
        report, the error and the files written so far), so no started run stays without a manifest and an index
        line and no ``progress.json`` stays ``running`` (``fallback_outcome``). A manifest already published (the
        index append failed) stays and gets its index line. An interrupt is kept in ``state.interrupt``: the executor
        re-raises it for a synchronous run once this returned; one arriving here waits until the archive is
        written."""
        folder = run.folder
        if not isinstance(failure, Exception) and state.interrupt is None:
            state.interrupt = failure
        log.error("run %s: step 6 failed: %s: %s", folder.run_id, type(failure).__name__, failure)
        outcome, error_code = fallback_outcome(state.error, failure)
        ended = f"{type(state.error).__name__}: {state.error}; " if state.error is not None else ""
        message = (f"{ended}finishing the run failed ({type(failure).__name__}: {failure}); archived with its plan, "
                   "cleanup report and the files written so far (data.csv or partial.csv when rows were acquired)")
        final: RunManifest | None = None
        error: Exception | None = None
        for _ in range(ARCHIVE_ATTEMPTS):
            try:
                final = self._archive_failed(run, state, cleanup, outcome, error_code, message, transaction_s)
                break
            except Exception as exc:  # noqa: BLE001 - a transient file error is retried, a lasting one reported
                error = exc
            except BaseException as exc:  # noqa: BLE001 - another interrupt: the archive first, raised afterwards
                if state.interrupt is None:
                    state.interrupt = exc
        return self._failed_summary(run, cleanup, final, error, outcome, message)

    def _archive_failed(self, run: _RunContext, state: _RunState, cleanup: CleanupReport | None,
                        outcome: RunOutcome, error_code: ErrorCode, message: str,
                        transaction_s: float) -> RunManifest:
        """One attempt of ``_finish_failed``: the published manifest with its index line, else the final progress, the
        correction store (records a device clear invalidated), the ``run_status`` audit line and the manifest."""
        folder, bundle = run.folder, run.bundle
        published = folder.published()
        if published is not None:
            folder.ensure_indexed(published)
            self._final_progress(run.control, progress_state(published.outcome), folder.run_id)
            return published
        self._final_progress(run.control, progress_state(outcome), folder.run_id)
        try:
            notes = record_run(CorrectionStore(bundle.paths.state_dir), plan=run.checked.plan, raw=state.raw,
                               live=state.live, cleanup=cleanup, completed=False, run_id=folder.run_id,
                               now=self.now(), station=bundle.station).notes
        except Exception as exc:  # noqa: BLE001 - the manifest matters more; the next MFCMU run reconciles
            notes = [f"correction store not updated: {type(exc).__name__}: {exc}"]
        try:
            folder.audit.emit(AuditEvent.now("run_status", bundle.backend, run=folder.run_id, data={
                "outcome": outcome, "error_code": error_code, "cleanup": cleanup.verified if cleanup else None}))
        except Exception as exc:  # noqa: BLE001 - the manifest matters more than its audit line
            log.warning("run %s: run_status not audited: %s", folder.run_id, exc)
        finished = self.now()
        manifest = self._manifest(run.checked, bundle, folder, state, cleanup,
                                  confirmed_summary=run.confirmed_summary, dut_instance=run.dut_instance,
                                  client=run.client, started=run.started)
        if state.raw is not None:
            manifest = manifest.model_copy(update={"kind_result": dict(state.raw.kind_result)})
        manifest = manifest.model_copy(update={
            "outcome": outcome, "error_code": error_code, "message": "; ".join([message, *notes])[:2000],
            "finished_at": finished,
            "timings": {"transaction_s": round(transaction_s, 6),
                        "total_s": round(max(0.0, (finished - run.started).total_seconds()), 6)}})
        return folder.finalize(manifest)

    def _failed_summary(self, run: _RunContext, cleanup: CleanupReport | None, final: RunManifest | None,
                        error: Exception | None, outcome: RunOutcome, message: str) -> RunSummary:
        """The result of ``_finish_failed``: the archived run's, or (archive impossible) an error naming the folder."""
        bundle, folder, plan = run.bundle, run.folder, run.checked.plan
        run_dir = bundle.paths.display(folder.path)
        artifacts = {"run_dir": run_dir}
        latched = cleanup is not None and cleanup.latched_fault
        held = cleanup is not None and cleanup.latch_error is not None
        if final is None:
            return RunSummary(ok=False, status="fault" if latched or held else "error", backend=bundle.backend,
                              simulated=bundle.backend == "sim", run_id=folder.run_id, plan_id=plan.plan_id,
                              outcome=outcome, error_code="internal", artifacts=artifacts,
                              cleanup_verified=cleanup.verified if cleanup else None,
                              message=(f"{message}; the run could NOT be archived ({type(error).__name__}: {error}): "
                                       f"{run_dir} has no manifest")[:2000],
                              next_steps=[*self._next_steps(outcome, latched, None, "internal", held=held),
                                          "tell the human: the run folder is incomplete (no manifest)"])
        ok = final.outcome in ("completed", "completed_with_flags")
        artifacts.update({"manifest": f"{run_dir}/{MANIFEST_FILE}", "audit": f"{run_dir}/{RUN_AUDIT_FILE}"})
        status: ResultStatus = "ok" if ok else "fault" if latched or held else "error"
        return RunSummary(ok=ok, status=status, backend=bundle.backend, simulated=bundle.backend == "sim",
                          message=final.message, error_code=None if ok else final.error_code,
                          next_steps=self._next_steps(final.outcome, latched, None, final.error_code, held=held),
                          run_id=folder.run_id, plan_id=plan.plan_id, outcome=final.outcome,
                          status_counts=dict(final.status_counts), quality_verdict=final.quality_verdict,
                          cleanup_verified=cleanup.verified if cleanup else None, artifacts=artifacts,
                          summary=plan.summary if run.confirmed_summary is not None else None)
