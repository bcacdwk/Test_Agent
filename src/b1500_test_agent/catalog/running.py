"""Running runs of an ``Executor`` (blueprint v2 2.6): which run holds the instrument now (this process's
asynchronous run or any process's run seen through its in-flight marker and the held instrument lock), stopping this
process's run, synchronous or asynchronous (the MCP server's shutdown hook, ``safe_shutdown`` of the same process,
the CLI's Ctrl-C, ``Executor.close``, an interrupt while ``run`` waits for the run to start; always through the run's
own abort file), following it in the foreground (CLI), archiving the run of a process that died inside
its transaction (``Session.on_recovery``; only runs of the session's own resource), archiving a run whose own
step 6 failed or was interrupted (``_finish_failed``) and sweeping the runs whose process died after their
transaction (``sweep_unfinalized``), so every started run ends with a manifest and an index line.

A run whose process died is archived from its start record ``run.json`` (``RunStart``: the plan as approved, the
consent, the client, the DUT instance, identity and inventory), never from the plan store (a later validation of the
same request rewrites the stored plan's tier and summary), with the cleanup report of its finalize record
(``session/inflight.py``). Whoever archives a run holds its lock (``RunLock``), so a run whose own process is still
writing its archive is left to it, and two sweepers never archive one run at once.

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

from b1500_test_agent.analysis.dataset import DATA_FILE, MANIFEST_FILE, NPZ_FILE
from b1500_test_agent.archive.audit import RUN_AUDIT_FILE, read_audit
from b1500_test_agent.archive.runfiles import PARTIAL_FILE, RAW_DIR, read_partial, read_progress
from b1500_test_agent.archive.store import RunFolder, RunStore, process_software_version
from b1500_test_agent.catalog.planner import PlanError, PlanStore
from b1500_test_agent.config import SessionConfig
from b1500_test_agent.errors import B1500Error, InvalidConfigError
from b1500_test_agent.models.audit import AuditEvent
from b1500_test_agent.models.common import ErrorCode, ResultStatus, Tier
from b1500_test_agent.models.plan import PlanRecord, RunProgress
from b1500_test_agent.models.run import (
    AbortRequest,
    Adapter,
    CleanupReport,
    ClientInfo,
    RunManifest,
    RunOutcome,
    RunStart,
    RunSummary,
)
from b1500_test_agent.session import InflightMarker, RunCancelled, RunControl, RunJob, RunLock, state_audit_sink
from b1500_test_agent.session.inflight import (
    FinalizeRecord,
    finalizing_path,
    finalizing_records,
    marker_files,
    names_resource,
    read_finalizing,
    remove_finalizing,
)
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
    seen through its in-flight marker and the held instrument lock (``progress`` from its ``progress.json``; ``plan``,
    ``dut_instance`` and ``confirmed_via`` from its start record ``run.json``: the plan as approved, not as a later
    validation stored it)."""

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
            start = start_record(bundle, job.run_id)
            plan = start.plan if start is not None else stored_plan(bundle, job.plan_id)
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
        try:
            progress = read_progress(RunStore(bundle.paths.runs_dir).open(marker.run, unfinished=True).path)
        except B1500Error:
            progress = None
        start = start_record(bundle, marker.run)
        plan = start.plan if start is not None else stored_plan(bundle, marker.plan_id)
        return ActiveRun(run_id=marker.run, plan_id=marker.plan_id, recipe_id=plan.recipe_id if plan else None,
                         mode=plan.mode if plan else "sync", adapter=marker.adapter, pid=marker.pid,
                         started_at=marker.since, progress=progress, plan=plan,
                         dut_instance=start.dut_instance if start is not None else None,
                         confirmed_via=start.confirmed_via if start is not None else None)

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
        (in-flight marker recovered) as ``aborted``, with the recovery cleanup as its cleanup report
        (``_archive_unfinalized``: from the run's start record, so the consent record is the one given at run start).
        Only a run of the session's own resource: a marker naming another resource may belong to a run that is still
        running there (that resource's lock says so, not this one), so it is never finalized here. A run whose own
        process still holds the run's lock (it lives on and archives the run itself) is left to it. Raises when the
        archive fails: the recovering transaction audits ``orphan_finalize_failed`` and the run's finalize record
        stays for ``sweep_unfinalized``."""
        if marker.run is None or not names_resource(marker, session.transport.resource):
            return
        record = FinalizeRecord.of(marker, marker.run, report, recovered=True)
        claim = RunLock(bundle.paths.state_dir, marker.run)
        if not claim.try_acquire():
            return  # its own process is alive and archives it
        try:
            self._archive_unfinalized(bundle, record, by="the in-flight recovery of a later transaction")
        finally:
            claim.release()

    def sweep_unfinalized(self, bundle: SessionConfig, *, by: str) -> list[str]:
        """Archive every run whose finalize record is left while no process holds the run's lock (its process died
        after the run's transaction, or a recovery's or an earlier sweep's archive failed): as ``aborted`` from its
        start record, or only its index line when the manifest exists already. ``by`` names the sweeper in the
        manifest (the next run, ``safe_shutdown``, ``list_runs``). Returns the run ids archived now; a run that cannot
        be archived yet keeps its record (logged), and nothing here ever raises an ``Exception``. File reads and
        archive writes only."""
        archived: list[str] = []
        try:
            records = finalizing_records(bundle.paths.state_dir)
        except OSError as exc:
            log.warning("finalize records unreadable: %s", exc)
            return archived
        for record in records:
            claim = RunLock(bundle.paths.state_dir, record.run)
            try:
                if not claim.try_acquire():
                    continue  # its process is still writing its archive (or another sweeper is)
            except OSError as exc:
                log.warning("run %s: its lock cannot be taken: %s", record.run, exc)
                continue
            try:
                if self._archive_unfinalized(bundle, record, by=by) is not None:
                    archived.append(record.run)
            except Exception as exc:  # noqa: BLE001 - the record stays; the next sweep tries again
                log.warning("run %s: not archived yet: %s: %s", record.run, type(exc).__name__, exc)
            finally:
                claim.release()
        return archived

    def _archive_unfinalized(self, bundle: SessionConfig, record: FinalizeRecord, *, by: str) -> RunManifest | None:
        """Archive ``record``'s run (its lock held by the caller): the index line of a manifest already published, else
        the ``aborted`` manifest built from its start record (``_orphan_manifest``); then the finalize record goes.
        ``None`` when the run is archived already or cannot be (its folder is gone, or neither a start record nor its
        stored plan describes it: a run of an earlier release), the record then removed too."""
        state_dir = bundle.paths.state_dir
        try:
            folder = RunStore(bundle.paths.runs_dir).open(record.run, unfinished=True)
        except B1500Error:
            log.warning("run %s: its folder is gone; its finalize record is dropped", record.run)
            remove_finalizing(state_dir, record.run)
            return None
        published = folder.published()
        if published is not None:
            folder.ensure_indexed(published)
            remove_finalizing(state_dir, record.run)
            return None
        manifest = self._orphan_manifest(bundle, folder, record, by)
        if manifest is None:
            log.warning("run %s: no run start record and no stored plan: it cannot be archived", record.run)
            state_audit_note(bundle, record, "run_not_archivable")
            remove_finalizing(state_dir, record.run)
            return None
        try:
            progress = read_progress(folder.path)
            if progress is not None and progress.state == "running":
                folder.write_progress(progress.model_copy(update={"state": "failed", "eta_s": 0.0,
                                                                  "updated_at": datetime.now(UTC)}))
        except B1500Error:
            pass  # an unreadable progress record stays as it is; the manifest records the outcome
        folder.audit.emit(AuditEvent.now("run_status", manifest.backend, run=record.run, data={
            "outcome": "aborted", "error_code": "internal",
            "cleanup": record.cleanup.verified if record.cleanup else None, "recovered": True}))
        try:
            final = folder.finalize(manifest)
        except FileExistsError:  # published meanwhile: complete its index line
            published = folder.published()
            if published is None:
                raise
            folder.ensure_indexed(published)
            final = published
        remove_finalizing(state_dir, record.run)
        return final

    def _orphan_manifest(self, bundle: SessionConfig, folder: RunFolder, record: FinalizeRecord,
                         by: str) -> RunManifest | None:
        """The ``aborted`` manifest of a run whose process died: from its start record (consent, tier, client, DUT
        instance, identity and inventory as at its start). A run of an earlier release without one falls back to its
        stored plan for the plan's content (hashed into its id) and to its ``tier_check`` audit event for the tier;
        its consent text is then unknown (never taken from the plan store); so does a run whose start record cannot be
        read (the manifest says why). ``None`` without either."""
        missing = "no run start record (a run of an earlier release)"
        try:
            start = folder.start()
        except B1500Error as exc:  # never a dead end: the stored plan, if any, still describes the run
            start, missing = None, f"its run start record is unreadable ({exc})"
        progress = None
        try:
            progress = read_progress(folder.path)
        except B1500Error:
            progress = None
        at = f" at {progress.done}/{progress.total}" if progress is not None else ""
        cleanup = record.cleanup
        verified = cleanup.verified if cleanup is not None else "no cleanup report"
        when = (f"inside its transaction; the in-flight recovery of a later transaction ran the cleanup ({verified})"
                if record.recovered else
                f"after the run's own cleanup ({verified}), before its archive was written")
        message = (f"the process running this run (pid {record.pid}, {record.adapter or 'unknown adapter'}) ended "
                   f"without finalizing it{at}, {when}; archived by {by}; {rows_kept(folder)}")
        if record.note:
            message += f"; {record.note}"
        extra = [f"finalized by {by} (the run's own process ended without finalizing it)"]
        fields: dict[str, object] = {"error_code": "internal", "cleanup": cleanup, "finished_at": datetime.now(UTC)}
        if start is not None:
            return start.manifest(outcome="aborted", message=message[:2000], extra_assumptions=extra, **fields)
        plan = stored_plan(bundle, record.plan_id)
        if plan is None:
            return None
        events = [e for e in read_audit(folder.path, events=["tier_check"])
                  if e.data and e.data.get("plan_id") == plan.plan_id]
        tier = next((str(e.data["tier"]) for e in events if e.data and e.data.get("tier") in TIERS), plan.tier)
        confirmed = any(e.data and e.data.get("confirmed") is True for e in events)
        message += (f"; {missing}: the consent text is not recorded"
                    + (" (its tier_check audit event says the human confirmed it)" if confirmed else ""))
        registry = self.registry(bundle)
        status = registry.get(plan.recipe_id).status if plan.recipe_id in registry.ids() else "draft"
        backend = record.backend or plan.backend
        return RunManifest(
            run_id=record.run, plan=plan, plan_hash=plan.plan_hash, recipe_id=plan.recipe_id,
            recipe_version=plan.recipe_version, recipe_sha=plan.recipe_sha, recipe_status=status,
            backend=backend, simulated=backend == "sim", hashes=dict(plan.hashes), config_files=[],
            rules=[plan.rules], tier=tier, client=ClientInfo(adapter=record.adapter or "cli"),
            software_version=process_software_version(), started_at=record.since or datetime.now(UTC),
            outcome="aborted", message=message[:2000],
            assumptions=[*self._assumptions(bundle, plan), *extra], **fields)  # type: ignore[arg-type]

    def describe_unfinished(self, bundle: SessionConfig, run_id: str, folder: RunFolder) -> tuple[str, list[str]]:
        """What ``get_run`` says about a run folder without a manifest that is not this configuration's running run:
        what holds it and what, if anything, will archive it (file reads only). Never a promise nothing keeps."""
        state_dir = bundle.paths.state_dir
        owned = RunLock(state_dir, run_id).is_held()
        for found in marker_files(state_dir):
            if found.marker.run != run_id and all(m.run != run_id for m in found.marker.recovering):
                continue
            where = found.marker.resource
            if found.running(state_dir):
                return ((f"run {run_id} has no manifest yet: it is running on {where} (another process holds that "
                         "instrument)"), [f"get_run({run_id}, include=[progress]) again later"])
            return ((f"run {run_id} has no manifest yet: it was interrupted inside its transaction (its process "
                     f"ended; outputs may still be on); safe_shutdown on {where} runs the recovery cleanup and "
                     "archives it as aborted (new runs are refused until then)"),
                    ["call safe_shutdown now: it runs the recovery cleanup and archives the run"])
        record = read_finalizing(finalizing_path(state_dir, run_id))
        if record is not None:
            verified = record.cleanup.verified if record.cleanup is not None else "no cleanup report"
            if owned:
                return ((f"run {run_id} has no manifest yet: it has ended (cleanup {verified}) and its process is "
                         "writing its archive now"), [f"get_run({run_id}) again in a moment"])
            return ((f"run {run_id} has no manifest yet: it has ended (cleanup {verified}) but its process stopped "
                     "before writing its archive; list_runs or safe_shutdown archives it now as aborted"),
                    ["call list_runs: it archives the run; then get_run shows its outcome"])
        if owned:
            return ((f"run {run_id} has no manifest yet: it is starting (its process holds it and archives it when "
                     "it ends)"), [f"get_run({run_id}, include=[progress]) again in a moment"])
        raw = raw_count(folder)
        what = (f"; raw/ holds {raw} raw instrument response file(s) it recorded" if raw else
                "; it recorded no measurement")
        return ((f"run {run_id} has no manifest and nothing will archive it: no in-flight marker or finalize record "
                 "names it and no process holds it (its process ended before the run reached the instrument, or it "
                 f"is a run of an earlier release){what}"), ["station_status shows the instrument state"])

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
                state.archived = True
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
        ``run_status`` audit line and the manifest (the correction store was written at the end of the transaction;
        its notes are kept)."""
        folder, bundle = run.folder, run.bundle
        published = folder.published()
        if published is not None:
            folder.ensure_indexed(published)
            self._final_progress(run.control, progress_state(published.outcome), folder.run_id)
            return published
        self._final_progress(run.control, progress_state(outcome), folder.run_id)
        notes = [*state.correction_notes, *(state.corrections.notes if state.corrections is not None else [])]
        written = run.control.write_note(completed=False)
        if written is not None:
            notes.append(written)
        try:
            folder.audit.emit(AuditEvent.now("run_status", bundle.backend, run=folder.run_id, data={
                "outcome": outcome, "error_code": error_code, "cleanup": cleanup.verified if cleanup else None}))
        except Exception as exc:  # noqa: BLE001 - the manifest matters more than its audit line
            log.warning("run %s: run_status not audited: %s", folder.run_id, exc)
        finished = self.now()
        manifest = self._manifest(run, state, cleanup)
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
                              message=(f"{message}; the run could NOT be archived now ({type(error).__name__}: "
                                       f"{error}): {run_dir} has no manifest yet; its finalize record stays, so "
                                       "list_runs, safe_shutdown or the next run archives it as aborted")[:2000],
                              next_steps=[*self._next_steps(outcome, latched, None, "internal", held=held),
                                          ("call list_runs later: it archives the run; tell the human if it stays "
                                           "without a manifest")])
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


TIERS: frozenset[Tier] = frozenset({"ok", "needs_confirmation", "blocked"})


def start_record(bundle: SessionConfig, run_id: str) -> RunStart | None:
    """The start record of ``run_id`` in this configuration's archive (``None`` when there is none or it is
    unreadable)."""
    try:
        return RunStore(bundle.paths.runs_dir).open(run_id, unfinished=True).start()
    except B1500Error:
        return None


def stored_plan(bundle: SessionConfig, plan_id: str | None) -> PlanRecord | None:
    """The stored plan ``plan_id`` (verified against its id), ``None`` when unknown or gone."""
    if plan_id is None:
        return None
    try:
        return PlanStore(bundle.paths.state_dir).load(plan_id)
    except PlanError:
        return None


def raw_count(folder: RunFolder) -> int:
    """The raw instrument response files of a run folder (``raw/``)."""
    directory = folder.path / RAW_DIR
    return sum(1 for p in directory.iterdir() if p.is_file()) if directory.is_dir() else 0


def rows_kept(folder: RunFolder) -> str:
    """What a run whose process died left of its rows, for its manifest message."""
    parts: list[str] = []
    try:
        partial = read_partial(folder.path)
    except B1500Error as exc:
        partial = None
        parts.append(f"partial.csv is unreadable ({exc})")
    if partial is not None and len(partial):
        parts.append(f"the {len(partial)} row(s) acquired before it ended are in {PARTIAL_FILE} (partial data)")
    raw = raw_count(folder)
    if raw:
        parts.append(f"the instrument's raw responses are in {RAW_DIR}/ ({raw} file(s))"
                     + ("" if partial is not None and len(partial) else
                        "; no rows were written as a table (a synchronous run keeps its rows in memory until it "
                        "ends)"))
    for name in (DATA_FILE, NPZ_FILE):
        if (folder.path / name).is_file():
            parts.append(f"{name} was being written when the process ended and may be incomplete")
    return "; ".join(parts) if parts else "no rows or raw data were recorded"


def state_audit_note(bundle: SessionConfig, record: FinalizeRecord, label: str) -> None:
    """A ``checkpoint`` event in the state folder's daily audit about ``record``'s run (never raises)."""
    try:
        state_audit_sink(bundle.paths.state_dir).emit(AuditEvent.now(
            "checkpoint", record.backend or bundle.backend, run=record.run, data={"label": label}))
    except Exception as exc:  # noqa: BLE001 - only an audit line
        log.warning("run %s: %s not audited: %s", record.run, label, exc)
