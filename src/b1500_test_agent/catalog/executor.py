"""``Executor``: validate → plan id → run, with the tier and summary checks of blueprint 2.6 and 4.3.

``Executor.plan(req)`` resolves, binds, compiles, evaluates the plan-phase rules and stores the frozen plan
(``catalog/planner.py``). ``Executor.run(plan_id, confirmed_summary=..., dut_instance=..., client=...)`` follows the
blueprint 2.6 docstring:

1. load the plan (unknown, or content not hashing to its id → ``unknown_plan``; past its TTL → ``plan_expired``;
   recipe, config hashes, a ``file`` parameter's CSV or backend changed → ``plan_stale``);
2. (merged into 3 since WP11.2: a recipe whose kind has no code path on the backend is blocked by R-REC-01);
3. re-run the plan-phase rules, never trusting the stored tier: ``blocked`` → ``blocked_by_rules``;
   ``needs_confirmation`` without a summary → ``confirmation_required``; a summary that differs from the fresh
   ``plan_summary`` → ``summary_mismatch`` (the fresh summary is returned). Steps 1-3 do ZERO transport I/O (they
   read only plan, config, recipe and state files);
4. the run's start record ``run.json`` (``RunStart``: the plan as checked in 3, the consent, the client, the DUT
   instance, the configuration files) is written, then ``Session.transaction`` (fault-latch check, lock, bus open +
   lock (``BusLocked`` -> refused, ``busy``, nothing sent), inflight marker, recovery, baseline drain), a live
   snapshot and the ``pre_execute`` rules under the lock (``blocked`` → refuse; no source command is ever sent);
   ``run.json`` gets the snapshot's identity, inventory and settings and the pre-execute report before the kind;
5. ``kind.acquire`` through the guarded driver; every raw read lands in ``raw/block-NNN.txt`` before parsing; at the
   end of the transaction, after its cleanup and still under the lock, the MFCMU correction store
   (``catalog/corrections.py``: a record after a successful correction run, records the instrument lost discarded,
   all cleared after a device clear) and the run's finalize record (``session/inflight.py``) before the marker goes;
6. after the transaction: table (``data.csv`` or ``data.npz``), ``quality.json``, the recipe's default analyses
   (``analysis/<method>-<n>.json``), then the manifest (written once, from ``run.json``) and the index line; then the
   finalize record goes.

``run`` never raises to adapters (except a ``KeyboardInterrupt``/``SystemExit``, re-raised after the run folder is
finalized as ``aborted``); every outcome is a ``RunSummary``. The run folder is created right before the
transaction so that the lock, the snapshot and the cleanup I/O are in the run's ``audit.jsonl``; when the
transaction is refused before anything was recorded (instrument busy, fault latched), or anything fails before the
transaction, the empty folder is removed. Every run that reached its transaction is archived: when step 6 itself
raises or is interrupted (a second Ctrl-C included), ``_finish_failed`` (``catalog/running.py``) still writes the
manifest (``aborted`` for an interrupt, else ``failed`` or ``cancelled``, with the cleanup report and the error), the
index line and the final progress, and the interrupt is raised only afterwards. A stop requested while the run
started (the CLI's Ctrl-C, ``safe_shutdown``) cancels it right before its kind, so nothing is sourced.

Asynchronous runs (blueprint v2 2.6; ``plan.mode == "async"``, set by the planner above
``policy.run_limits.max_sync_run_s``): steps 4-6 run on a non-daemon worker thread (``session.Runner``) and ``run``
returns ``outcome: running`` with the run id and ``eta_s`` as soon as the transaction holds the instrument and the
pre-execute rules passed (a refusal before that is returned as for a synchronous run). The run sends ``CM 0`` before the
kind (R-CAL-02; the cleanup restores the state read by ``*LRN? 31``), records ``progress.json``/``partial.csv`` at the
kind's checkpoints and stops at the next checkpoint when an abort is requested (``safe_shutdown`` from any process, the
MCP server's shutdown hook, the CLI's Ctrl-C): outcome ``cancelled`` after the verified cleanup, the rows acquired so
far in ``partial.csv``. An interrupt while ``run`` waits for the run to start (the CLI's Ctrl-C during the lock wait,
recovery, snapshot and rules) first asks the run to stop (``RunningRuns._stop_starting``), so the non-daemon worker
never runs the plan unattended; the CLI then follows it to its ``cancelled`` end. Every run, synchronous too, polls its
own abort file at its checkpoints and once more right before its kind starts, and is held as this process's run while it
runs (``Runner.local``): the MCP server's shutdown hook and ``safe_shutdown`` of the same process stop a synchronous run
as they stop an asynchronous one. One run at a time per process (a second request is ``busy`` at once) and per
instrument (the lock). A run whose process died is finalized as ``aborted`` by the transaction that recovers its
in-flight marker (``Session.on_recovery``). Before the pre-execute rules the snapshot reads the settings that outlive a
transaction (``*LRN?`` 30, 53, 54, 56, 57, 60; kept in the manifest), the auto-calibration state (``*LRN? 31``;
R-CAL-01, R-CAL-02) and, for an MFCMU plan, its correction state (``CORRST?``, ``ADJ?``; R-CORR-01, WP8.2).

Unfinalized runs: the process running a run holds the run's lock (``RunLock``, ``session/lock.py``) from before its
transaction until the finalize record is gone. A process that dies after the cleanup (a hard kill while step 6 writes
the table) leaves the record; the next run of any process, ``safe_shutdown`` and ``list_runs`` archive such a run as
``aborted`` from its ``run.json`` (``RunningRuns.sweep_unfinalized``), so a run is never left without a manifest, and
the consent it records is the one the human gave when it started, whatever the plan store says by then.

Steps 1-3 are ``RunAdmission`` (``catalog/admission.py``), step 6 is ``RunFinishing`` (``catalog/finishing.py``) and
the running runs are ``RunningRuns`` (``catalog/running.py``), the mixins of ``Executor``.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from b1500_test_agent.archive.corrections import CorrectionStore, records_for
from b1500_test_agent.archive.runfiles import PARTIAL_FILE, PROGRESS_FILE
from b1500_test_agent.archive.store import RunFolder, RunStore
from b1500_test_agent.catalog.admission import RunAdmission, _Checked, _flags, _Refusal
from b1500_test_agent.catalog.corrections import read_live_corrections
from b1500_test_agent.catalog.finishing import RunFinishing, _RunContext, _RunState
from b1500_test_agent.catalog.planner import Planner, PlanStore
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.catalog.running import ActiveRun, RunningRuns
from b1500_test_agent.config import ConfigBundle, ConfigLoader, SessionConfig
from b1500_test_agent.driver.errors import DriverError
from b1500_test_agent.errors import InvalidConfigError
from b1500_test_agent.models.audit import AuditEvent, AuditEventName
from b1500_test_agent.models.common import Backend, ResultStatus
from b1500_test_agent.models.plan import PlanRecord, PlanRequest
from b1500_test_agent.models.run import Adapter, CleanupReport, ClientInfo, RunSummary
from b1500_test_agent.models.sources import SOURCE_PLAN_KEY
from b1500_test_agent.models.station import LiveState
from b1500_test_agent.rules import CalibrationState, RulesEngine
from b1500_test_agent.session import (
    AbortWatch,
    CleanupUnverified,
    FaultLatched,
    InstrumentBusy,
    RunControl,
    RunJob,
    RunLock,
    Runner,
    RunnerBusy,
    Session,
    Transaction,
    state_audit_sink,
)
from b1500_test_agent.session.inflight import remove_finalizing
from b1500_test_agent.transport.audit import AuditSink
from b1500_test_agent.transport.base import Bus, Transport
from b1500_test_agent.transport.factory import make_bus

BusFactory = Callable[[ConfigBundle, AuditSink], Bus | Transport]
"""Builds the instrument bus of a config bundle (default ``make_bus``; tests inject e.g. the visa-loop)."""
SELF_CAL_RECIPE = "system.self_cal"
DUT_INSTANCE_MAX = 200
START_MARGIN_S = 120.0
"""How long ``run`` waits, beyond the lock timeout, for an asynchronous run to start (recovery, snapshot, rules)."""
_PLAN_ID = re.compile(r"^P-[A-Z2-7]{10}$")

log = logging.getLogger("b1500.executor")


def _uses_wgfmu(plan: PlanRecord) -> bool:
    """Whether the plan drives a WGFMU channel or opens the library without one (``SourcePlan.library``: the WGFMU
    self-test and self-calibration); its pre-execute snapshot then reads the library's channel ids."""
    if plan.envelope is not None and any(ch.function == "wgfmu" for ch in plan.envelope.channels.values()):
        return True
    raw = plan.program.get(SOURCE_PLAN_KEY)
    return isinstance(raw, dict) and raw.get("library") is True


class Executor(RunAdmission, RunFinishing, RunningRuns):
    """Plans and runs recipes for one process (blueprint 2.6). ``config`` is re-read on every call (digest cache).

    ``registry`` defaults to ``recipes/`` of the configured repository and is reloaded when a recipe file changes;
    ``bus_factory`` replaces ``make_bus`` (tests: the visa-loop resource manager); ``clock`` stamps plans and run
    ids. ``runner`` holds this process's asynchronous run (one at a time).
    """

    def __init__(self, config: ConfigLoader, *, registry: RecipeRegistry | None = None, adapter: Adapter = "cli",
                 clock: Callable[[], datetime] | None = None, bus_factory: BusFactory | None = None,
                 lock_timeout_s: float = 5.0) -> None:
        self.config = config
        self.adapter: Adapter = adapter
        self.lock_timeout_s = lock_timeout_s
        self._registry = registry
        self._clock = clock or (lambda: datetime.now(UTC))
        self._bus_factory = bus_factory
        self._session: Session | None = None
        self._session_key: str | None = None
        self.runner = Runner()

    # -- plumbing ---------------------------------------------------------------------------------------------------

    def registry(self, bundle: SessionConfig | None = None) -> RecipeRegistry:
        """The recipe registry (loaded lazily, reloaded when a recipe file changed)."""
        if self._registry is None:
            paths = (bundle or self.config.get()).paths
            self._registry = RecipeRegistry.load(paths.recipes_dir, repo_root=paths.repo_root)
        else:
            self._registry = self._registry.reload_if_changed()
        return self._registry

    def session(self, bundle: SessionConfig) -> Session:
        """The session for ``bundle``'s backend, scenario and state directory (rebuilt when they change). ``bundle``
        is a valid configuration or, for ``safe_shutdown``, ``station_status`` and the in-flight recovery while the
        configuration is invalid, its ``ShutdownConfig``."""
        state_dir = bundle.paths.state_dir
        station = bundle.station
        key = json.dumps([
            bundle.settings.model_dump(mode="json"),
            None if bundle.sim_scenario is None else bundle.sim_scenario.model_dump(mode="json"),
            None if bundle.sim_faults is None else bundle.sim_faults.model_dump(mode="json"),
            state_dir.as_posix(),
            [] if station is None else [s.model_dump(mode="json") for s in station.switches],
        ], sort_keys=True)
        if self._session is None or key != self._session_key:
            if self._session is not None and self.runner.local() is None:
                self._session.close()  # a running run keeps its own session (and bus) to the end
            sink = state_audit_sink(state_dir)
            custom = self._bus_factory

            def factory() -> Bus | Transport:
                if custom is not None:
                    return custom(bundle, sink)
                return make_bus(bundle.settings, sink, scenario=bundle.sim_scenario, faults=bundle.sim_faults,
                                state_dir=state_dir)

            previous = self._session
            # The planning station: the switches the plan rules read (on the simulator a null selector or RSU input
            # takes the scenario's cabling), so the guard holds an SMU on an RSU's From SMU input as R-RSU-01 does.
            self._session = Session(bundle.settings, factory, sink, state_dir=state_dir, adapter=self.adapter,
                                    switches=bundle.planning_switches())
            if previous is not None:  # a latch this process holds (fault.json unwritable) outlives the rebuild
                self._session.fault_latch.adopt(previous.fault_latch)
            self._session.on_recovery = functools.partial(self._finalize_orphan, bundle, self._session)
            self._session_key = key
        return self._session

    def close(self, *, wait_s: float | None = None) -> None:
        """Stop this process's run, if any (abort request, wait ``wait_s``, default one segment plus cleanup), then
        close the session's bus if it is still open (a later call opens it again)."""
        job = self.runner.local()
        if job is not None:
            self.stop_runs("executor closing", wait_s=wait_s)
            if not job.done:
                return  # the worker still owns the session; it releases the bus at the end of its transaction
        if self._session is not None:
            self._session.close()

    def now(self) -> datetime:
        """The executor's clock (plans, run ids, correction records)."""
        return self._clock()

    def _planner(self, bundle: ConfigBundle, registry: RecipeRegistry | None = None) -> Planner:
        """A planner over the registry (``registry``, else the current one) with the server-written MFCMU correction
        store (R-CORR-01)."""
        return Planner(registry if registry is not None else self.registry(bundle), clock=self._clock,
                       corrections=functools.partial(records_for, state_dir=bundle.paths.state_dir))

    def _engine(self, bundle: ConfigBundle) -> RulesEngine:
        return RulesEngine(bundle, clock=self._clock)

    def _fault_state(self, session: Session) -> tuple[Any, bool]:
        """Latched fault (one for every resource of the state folder) and whether a stale in-flight marker of this
        session's resource waits for recovery (R-FAULT-01; another resource's marker is that resource's; file reads
        only, no I/O)."""
        marker = session.inflight()
        unrecovered = marker is not None and not session.lock.is_held()
        return session.fault_latch.get(), unrecovered

    def _calibration(self, bundle: ConfigBundle) -> CalibrationState:
        """The newest completed self-calibration of the archive (``RunStore.latest`` skips malformed index lines)."""
        entry = RunStore(bundle.paths.runs_dir).latest(SELF_CAL_RECIPE, backend=bundle.backend)
        if entry is None:
            return CalibrationState()
        try:
            return CalibrationState(last_self_calibration=datetime.fromisoformat(str(entry["finished_at"])),
                                    last_self_calibration_run=str(entry["run_id"]))
        except ValueError:  # pydantic's ValidationError included: R-CAL-01 then says none is recorded
            return CalibrationState()

    # -- plan -------------------------------------------------------------------------------------------------------

    def plan(self, req: PlanRequest, *, live: LiveState | None = None) -> PlanRecord:
        """Resolve, bind, compile, evaluate the plan-phase rules (with ``live`` if given; no I/O here) and store
        the frozen plan. Raises ``InvalidConfigError``, ``UnknownRecipeError`` or ``InvalidInputError``."""
        bundle = self.config.get()
        session = self.session(bundle)
        fault, unrecovered = self._fault_state(session)
        plan = self._planner(bundle).plan(req, bundle, self._engine(bundle), live=live, fault=fault,
                                          inflight_unrecovered=unrecovered)
        PlanStore(bundle.paths.state_dir).save(plan)
        return plan

    def load_plan(self, plan_id: str) -> PlanRecord:
        """The stored plan, verified against its hash (``UnknownPlanError`` otherwise); rules not re-run."""
        return PlanStore(self.config.get().paths.state_dir).load(plan_id)

    def revalidate(self, plan_id: str) -> PlanRecord:
        """Steps 1 and 3 without a run: the stored plan with fresh plan-phase rules, tier and summary. Raises
        ``PlanError`` (``unknown_plan``, ``plan_expired``, ``plan_stale``) or ``InvalidConfigError``."""
        bundle = self.config.get()
        registry = self.registry(bundle)
        plan, _, _ = self._load_checked(plan_id, bundle, registry)
        return self._fresh(plan, bundle, registry)[0]

    # -- run --------------------------------------------------------------------------------------------------------

    def run(self, plan_id: str, *, confirmed_summary: str | None, dut_instance: str | None,
            client: ClientInfo) -> RunSummary:
        """confirmed_summary: None from run_plan, the echoed argument from run_confirmed_plan.
        1 load plan (unknown/hash ≠ plan_id → unknown_plan; expired → plan_expired; config hashes changed → plan_stale)
        2-3 re-run plan-phase rules, never trusting the stored tier (R-REC-01: kind runnable on the backend): blocked →
          blocked_by_rules; needs_confirmation without summary → confirmation_required; summary ≠ fresh plan_summary →
          summary_mismatch (returns it). Steps 1–3: ZERO transport I/O  4 Session.transaction: pre_execute rules with
          live state (block → refuse, zero source commands)  5 archive.create; kind.acquire  6 raw saved even on
          failure; to_table; quality; analysis_defaults; archive.finalize. Never raises to adapters."""
        started = self._clock()
        try:
            bundle = self.config.get()
        except InvalidConfigError as exc:
            report = self.config.check()
            backend: Backend = report.backend or "sim"
            return RunSummary(ok=False, status="error", backend=backend, simulated=backend == "sim",
                              message=str(exc), error_code="invalid_config", plan_id=None, outcome="refused",
                              next_steps=["ask the human to fix config/local/ (b1500 config check)"])
        if dut_instance is not None and (not dut_instance.isprintable() or len(dut_instance) > DUT_INSTANCE_MAX):
            return self._summary(bundle, plan_id, ok=False, status="refused", outcome="refused",
                                 error_code="invalid_input",
                                 message=f"dut_instance must be printable text of at most {DUT_INSTANCE_MAX} "
                                         "characters")
        try:
            checked = self._check(plan_id, bundle, confirmed_summary)
        except _Refusal as refusal:
            self._audit_refusal(bundle, plan_id, refusal)
            return self._summary(bundle, plan_id, ok=False, status=refusal.status, outcome=refusal.outcome,
                                 error_code=refusal.error_code, message=refusal.message,
                                 next_steps=refusal.next_steps, summary=refusal.summary)
        except Exception as exc:  # noqa: BLE001 - never raise to adapters
            return self._summary(bundle, plan_id, ok=False, status="error", outcome="failed", error_code="internal",
                                 message=f"internal error while checking plan {plan_id}: {type(exc).__name__}: {exc}")
        busy = self.active_run(bundle, include_foreign=False)
        if busy is not None:
            return self._busy_summary(bundle, checked.plan.plan_id, busy)
        self.sweep_unfinalized(bundle, by="the next run")  # runs whose process died before their archive
        try:
            return self._execute(checked, bundle, confirmed_summary=confirmed_summary, dut_instance=dut_instance,
                                 client=client, started=started)
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception as exc:  # noqa: BLE001 - never raise to adapters
            return self._summary(bundle, plan_id, ok=False, status="error", outcome="failed", error_code="internal",
                                 message=f"internal error during run of plan {plan_id}: {type(exc).__name__}: {exc}")

    def _summary(self, bundle: ConfigBundle, plan_id: str | None, **fields: Any) -> RunSummary:
        return RunSummary(backend=bundle.backend, simulated=bundle.backend == "sim",
                          plan_id=plan_id if _is_plan_id(plan_id) else None, **fields)

    def _audit_refusal(self, bundle: ConfigBundle, plan_id: str, refusal: _Refusal) -> None:
        try:
            state_audit_sink(bundle.paths.state_dir).emit(AuditEvent.now("run_status", bundle.backend, data={
                "plan_id": plan_id[:40], "outcome": refusal.outcome, "error_code": refusal.error_code,
            }))
        except OSError:
            pass  # auditing a refusal must not turn it into an error

    def _busy_summary(self, bundle: ConfigBundle, plan_id: str | None, active: ActiveRun) -> RunSummary:
        """``busy: run <id> (<done>/<total>)``: a run holds the instrument; nothing was sent."""
        return self._summary(bundle, plan_id, ok=False, status="busy", outcome="refused", error_code="instrument_busy",
                             message=f"busy: {active.describe()} holds the instrument; nothing was sent",
                             next_steps=[(f"get_run({active.run_id}, include=[progress]) follows it; safe_shutdown "
                                         "cancels it; retry after it ends")])

    def _execute(self, checked: _Checked, bundle: ConfigBundle, *, confirmed_summary: str | None,
                 dut_instance: str | None, client: ClientInfo, started: datetime) -> RunSummary:
        plan = checked.plan
        session = self.session(bundle)
        folder = RunStore(bundle.paths.runs_dir).create(bundle.backend, now=self._clock())
        asynchronous = plan.mode == "async"
        watch = AbortWatch(session.abort_file, run_id=folder.run_id)  # the request found now is never honoured
        quality = checked.recipe.quality
        control = RunControl(run_id=folder.run_id, mode=plan.mode, abort=watch,
                             progress_sink=folder.write_progress if asynchronous else None,
                             partial_sink=lambda rows, resume=False: folder.append_partial(rows, quality,
                                                                                         resume=resume),
                             estimate_s=plan.estimate.duration_s)
        try:
            start = self._run_start(checked, bundle, folder.run_id, confirmed_summary=confirmed_summary,
                                    dut_instance=dut_instance, client=client, started=started)
        except BaseException:
            folder.discard()
            raise
        run = _RunContext(checked=checked, bundle=bundle, session=session, folder=folder, control=control,
                          confirmed_summary=confirmed_summary, dut_instance=dut_instance, client=client,
                          started=started, start=start)
        job = RunJob(run_id=folder.run_id, plan_id=plan.plan_id, recipe_id=plan.recipe_id, control=control,
                     adapter=client.adapter + (f":{client.session_tag}" if client.session_tag else ""),
                     started_at=started, mode=plan.mode, dut_instance=dut_instance,
                     confirmed_via=None if confirmed_summary is None else (
                         "run_confirmed_plan" if client.adapter == "mcp" else "cli --confirm"))
        if not asynchronous:  # held as this process's run: a stop from another thread reaches it (Runner.hold)
            try:
                with self.runner.hold(job):
                    job.result = summary = self._transact(run, on_started=None)
            except RunnerBusy as exc:
                if job.done:
                    raise
                folder.discard()
                return self._busy_summary(bundle, plan.plan_id, self._job_run(exc.job, bundle))
            return summary
        try:
            self.runner.start(job, lambda on_started: self._transact(run, on_started=on_started))
            job.wait_started(self.lock_timeout_s + START_MARGIN_S)
        except RunnerBusy as exc:
            folder.discard()
            return self._busy_summary(bundle, plan.plan_id, self._job_run(exc.job, bundle))
        except BaseException as exc:  # an interrupt (Ctrl-C of b1500 run) while the run starts
            if job.thread is None or job.thread.ident is None:
                folder.discard()  # no worker started: nothing was recorded
            else:
                self._stop_starting(job, exc)
            raise
        if not job.started.is_set() and job.done:  # refused, busy or failed before the run started
            if isinstance(job.result, RunSummary):
                return job.result
            error = job.error
            if error is not None and not isinstance(error, Exception):
                raise error
            kept = folder.path.is_dir()  # a failure before the transaction removed the empty folder
            return self._summary(bundle, plan.plan_id, ok=False, status="error", outcome="failed",
                                 error_code="internal", run_id=folder.run_id if kept else None,
                                 message=f"run {folder.run_id} ended before it started"
                                         f"{'' if kept else ' (nothing was sent)'}: "
                                         f"{type(error).__name__ if error else 'no result'}: {error}")
        paths = bundle.paths
        return RunSummary(
            ok=True, status="ok", backend=bundle.backend, simulated=bundle.backend == "sim", run_id=folder.run_id,
            plan_id=plan.plan_id, outcome="running", eta_s=round(plan.estimate.duration_s, 3),
            message=(f"run {folder.run_id} is running asynchronously (estimated {plan.estimate.duration_s:.0f} s"
                     + (", SIMULATED" if bundle.backend == "sim" else "") + ")"),
            next_steps=[(f"get_run({folder.run_id}, include=[progress]) follows it (rows so far with data); "
                        "safe_shutdown cancels it with a verified cleanup; station_status answers busy until it ends")],
            artifacts={"run_dir": paths.display(folder.path), "progress": paths.display(folder.path / PROGRESS_FILE),
                       "partial": paths.display(folder.path / PARTIAL_FILE)},
            summary=plan.summary if confirmed_summary is not None else None,
        )

    def _read_auto_calibration(self, folder: RunFolder, tx: Transaction) -> bool | None:
        """The auto-calibration switch (``*LRN? 31``) for R-CAL-01/02; ``None`` (audited) when the answer does not
        parse. Link errors propagate (the run fails with its cleanup)."""
        try:
            return tx.driver.auto_calibration()
        except DriverError as exc:
            self._emit(folder, tx, "checkpoint", {"label": "auto_calibration_unread", "error": str(exc)[:300]})
            return None

    def _transact(self, run: _RunContext, *, on_started: Callable[[], None] | None) -> RunSummary:
        """Steps 4-6 of one run on the calling (synchronous) or worker (asynchronous) thread; ``on_started`` is
        called once the pre-execute rules passed (and, asynchronously, auto-calibration is off). The run's lock is
        held throughout, and its finalize record removed once the run is archived (module docstring)."""
        state = _RunState()
        claim = RunLock(run.bundle.paths.state_dir, run.folder.run_id)
        try:
            if not claim.try_acquire():  # a new run id: nothing else can hold its lock
                raise RuntimeError(f"the lock of run {run.folder.run_id} is held elsewhere")
        except BaseException:
            with contextlib.suppress(OSError):
                run.folder.discard()  # nothing was recorded or sent
            raise
        try:
            return self._transact_held(run, state, on_started=on_started)
        finally:
            try:
                if state.archived:  # manifest and index line exist: the run needs no sweep
                    with contextlib.suppress(OSError):
                        remove_finalizing(run.bundle.paths.state_dir, run.folder.run_id)
            finally:
                claim.release()

    def _transact_held(self, run: _RunContext, state: _RunState, *,
                       on_started: Callable[[], None] | None) -> RunSummary:
        """``_transact`` with the run's lock held."""
        checked, bundle, session, folder = run.checked, run.bundle, run.session, run.folder
        plan, kind = checked.plan, checked.kind

        def on_cleanup(report: CleanupReport) -> None:
            self._record_corrections(run, state, report)

        try:
            folder.write_start(run.start)  # before the marker exists: a run with a marker always has its record
            calibration = self._calibration(bundle)
            planner = self._planner(bundle, checked.registry)
            tx = session.transaction(intent=f"run {plan.recipe_id} ({plan.plan_id})", envelope=plan.envelope,
                                     run=folder, lock_timeout_s=self.lock_timeout_s, plan_id=plan.plan_id,
                                     control=run.control, on_cleanup=on_cleanup)
        except BaseException:
            with contextlib.suppress(OSError):
                folder.discard()  # nothing was recorded or sent: no empty run folder stays behind
            raise
        t0 = time.monotonic()
        try:
            with tx:
                self._emit(folder, tx, "tier_check", {
                    "plan_id": plan.plan_id, "tier": checked.report.tier,
                    "confirm_reasons": ", ".join(checked.report.confirm_reasons),
                    "confirmed": run.confirmed_summary is not None, "mode": plan.mode})
                state.live = tx.snapshot(wgfmu=_uses_wgfmu(plan))
                state.live, changes = read_live_corrections(tx.driver, plan, state.live,
                                                            CorrectionStore(bundle.paths.state_dir))
                if changes.changed:
                    self._emit(folder, tx, "checkpoint", {"label": "corrections_before_run", **changes.audit()})
                    state.correction_notes += changes.notes
                auto = self._read_auto_calibration(folder, tx)
                calibration = calibration.model_copy(update={"auto_calibration": auto})
                ctx = planner.context(plan, bundle, live=state.live, fault=session.fault_latch.get(),
                                      calibration=calibration)
                state.pre_report = self._engine(bundle).evaluate(ctx, "pre_execute")
                self._emit(folder, tx, "rule_report", {
                    "phase": "pre_execute", "tier": state.pre_report.tier,
                    "blocks": _flags(state.pre_report.findings, "block")[:500],
                    "warnings": _flags(state.pre_report.findings, "warn")[:500]})
                run.start = self._started_with(run.start, state.live, state.pre_report)
                folder.write_start(run.start)  # identity, inventory, settings, pre-execute report: before any source
                if state.pre_report.tier == "blocked":
                    state.refused = True
                else:
                    run.control.check_abort()  # a stop asked for while the run started: cancelled, nothing sourced
                    if plan.mode == "async":
                        tx.suspend_auto_calibration(auto)
                        run.control.begin(total=_checkpoint_total(kind, plan))
                    if on_started is not None:
                        on_started()
                    state.measuring = True
                    state.raw = kind.acquire(tx, plan)
        except (InstrumentBusy, FaultLatched) as exc:
            if folder.is_empty():
                folder.discard()
                status: ResultStatus = "busy" if isinstance(exc, InstrumentBusy) else "fault"
                message = str(exc)
                if isinstance(exc, InstrumentBusy):
                    holder = self.active_run(bundle, include_local=False)
                    if holder is not None:
                        message = f"busy: {holder.describe()} holds the instrument; {message}"
                next_steps = ([("retry later; another process holds the instrument (get_run follows its run; "
                               "safe_shutdown cancels it)")] if status == "busy"
                              else ["call safe_shutdown and load skill b1500-debug; only a human clears the fault"])
                return self._summary(bundle, plan.plan_id, ok=False, status=status, outcome="refused",
                                     error_code=exc.code, message=message, next_steps=next_steps)
            state.error = exc
        except BaseException as exc:  # noqa: BLE001 - recorded in the run; interrupts re-raised after finalize
            state.error = exc
            if not isinstance(exc, Exception):
                state.interrupt = exc
        transaction_s = time.monotonic() - t0
        state.wgfmu_phases = tx.wgfmu_phases
        cleanup = tx.cleanup
        if isinstance(state.error, CleanupUnverified):
            cleanup = state.error.report
        summary = self._finish(run, state, cleanup, transaction_s=transaction_s)
        if state.interrupt is not None and on_started is None:
            raise state.interrupt  # a synchronous run re-raises it once archived; a worker records it (aborted)
        return summary

    @staticmethod
    def _emit(folder: RunFolder, tx: Transaction, ev: AuditEventName, data: dict[str, Any]) -> None:
        folder.audit.emit(AuditEvent.now(ev, tx.driver.transport.backend, run=folder.run_id, tx=tx.tx_id,
                                         intent=tx.intent, data=data))


def _is_plan_id(value: str | None) -> bool:
    return isinstance(value, str) and _PLAN_ID.match(value) is not None


def _checkpoint_total(kind: Any, plan: PlanRecord) -> int:
    """The number of checkpoints the kind will report for ``plan`` (``kind.checkpoint_total(plan)``; 0 = unknown)."""
    counter = getattr(kind, "checkpoint_total", None)
    try:
        return int(counter(plan)) if callable(counter) else 0
    except (TypeError, ValueError):
        return 0
