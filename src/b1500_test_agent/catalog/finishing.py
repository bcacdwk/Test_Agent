"""Step 6 of ``Executor.run`` (``catalog/executor.py`` describes it), after the transaction's cleanup: the run table,
``quality.json``, the recipe's default analyses, the final progress, the manifest (built from the run's start record
``run.json``) and its index line, and the run's result. The MFCMU correction store is written before, at the end of
the transaction (``_record_corrections``, the transaction's ``on_cleanup`` hook: under the instrument lock, after the
cleanup). A step 6 that raises or is interrupted is archived by ``_finish_failed`` (``catalog/running.py``).
``_RunContext`` and ``_RunState`` carry one run from its transaction to step 6.

``RunFinishing`` is a mixin of ``Executor``. Archive writes only: nothing here talks to the instrument.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from b1500_test_agent.analysis.dataset import MANIFEST_FILE, PREVIEW_FILE, RunData, with_trust
from b1500_test_agent.analysis.plots import PlotSet
from b1500_test_agent.analysis.quality import assess_quality
from b1500_test_agent.analysis.registry import primary_columns, run_method
from b1500_test_agent.archive.audit import RUN_AUDIT_FILE
from b1500_test_agent.archive.corrections import CorrectionStore
from b1500_test_agent.archive.runfiles import PARTIAL_FILE, PROGRAM_FILE, PROGRESS_FILE
from b1500_test_agent.archive.store import QUALITY_FILE, RunFolder, analysis_payload, process_software_version
from b1500_test_agent.catalog.admission import _Checked, _flags
from b1500_test_agent.catalog.corrections import CorrectionChanges, record_run
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.catalog.running import progress_state
from b1500_test_agent.catalog.schema import RawAcquisition
from b1500_test_agent.config import ConfigBundle, SessionConfig
from b1500_test_agent.errors import B1500Error
from b1500_test_agent.models.analysis import ExtractionResult, QualityReport
from b1500_test_agent.models.audit import AuditEvent
from b1500_test_agent.models.common import ErrorCode, ResultStatus
from b1500_test_agent.models.plan import PlanRecord, RulesReport
from b1500_test_agent.models.policy import DutGeometry
from b1500_test_agent.models.recipe import Recipe
from b1500_test_agent.models.run import (
    AbortRequest,
    CleanupReport,
    ClientInfo,
    RunManifest,
    RunOutcome,
    RunStart,
    RunSummary,
)
from b1500_test_agent.models.station import LiveState
from b1500_test_agent.rules import RulesEngine
from b1500_test_agent.rules.builtin.cmu import correction_next_steps
from b1500_test_agent.session import FaultLatched, RunCancelled, RunControl, Session
from b1500_test_agent.transport.base import BusLocked


@dataclass
class _RunState:
    live: LiveState | None = None
    pre_report: RulesReport | None = None
    raw: RawAcquisition | None = None
    error: BaseException | None = None
    refused: bool = False
    correction_notes: list[str] = field(default_factory=list)
    wgfmu_phases: list[str] = field(default_factory=list)
    measuring: bool = False
    """True once the kind started (``kind.acquire``)."""
    outcome: RunOutcome | None = None
    """The outcome step 6 decided (its final progress state)."""
    interrupt: BaseException | None = None
    """The first interrupt of the run or its step 6 (re-raised by a synchronous run once it is archived)."""
    corrections: CorrectionChanges | None = None
    """What the end of the transaction changed in the MFCMU correction store (``_record_corrections``)."""
    archived: bool = False
    """True once the run's manifest and index line exist (its finalize record may go)."""


@dataclass
class _RunContext:
    """Everything one run needs on its (calling or worker) thread."""

    checked: _Checked
    bundle: ConfigBundle
    session: Session
    folder: RunFolder
    control: RunControl
    confirmed_summary: str | None
    dut_instance: str | None
    client: ClientInfo
    started: datetime
    start: RunStart
    """The run's start record (``run.json``), completed with the snapshot and the pre-execute report."""


class RunFinishing:
    """Step 6 of ``Executor.run`` (see the module docstring); the executor provides ``registry``, ``_engine`` and its
    clock, ``RunningRuns`` (``catalog/running.py``) ``_finish_failed`` and ``_final_progress``."""

    _clock: Callable[[], datetime]
    registry: Callable[..., RecipeRegistry]
    _engine: Callable[[ConfigBundle], RulesEngine]
    _finish_failed: Callable[..., RunSummary]
    _final_progress: Callable[..., None]

    def _cancelled(self, run: _RunContext, exc: RunCancelled, cleanup: CleanupReport | None) -> None:
        """After the verified cleanup of a cancelled run: remove the abort request and audit the cancel."""
        try:
            consumed = run.control.abort.consume()
        except OSError:
            consumed = False
        request: AbortRequest = exc.request
        progress = run.control.latest
        run.folder.audit.emit(AuditEvent.now("run_cancelled", run.bundle.backend, run=run.folder.run_id, data={
            "request": request.id, "reason": request.reason, "by": request.adapter, "pid": request.pid,
            "done": progress.done if progress else None, "total": progress.total if progress else None,
            "cleanup": cleanup.verified if cleanup else None, "consumed": consumed}))

    def _finish(self, run: _RunContext, state: _RunState, cleanup: CleanupReport | None, *,
                transaction_s: float) -> RunSummary:
        """Step 6 (``_finish_run``) such that no started run stays unarchived: whatever it raises, an interrupt
        included, ``_finish_failed`` (``catalog/running.py``) archives the run, and the final progress is recorded
        in every case, so ``progress.json`` never stays ``running``. ``state.archived`` says whether the manifest and
        the index line exist."""
        try:
            run.control.flush()  # an asynchronous run's rows and progress on disk before its archive is written
            if isinstance(state.error, RunCancelled):
                self._cancelled(run, state.error, cleanup)
            return self._finish_run(run, state, cleanup, transaction_s=transaction_s)
        except BaseException as exc:  # noqa: BLE001 - archived first; an interrupt is re-raised by _transact
            return self._finish_failed(run, state, cleanup, exc, transaction_s)
        finally:
            if not run.control.finished:
                self._final_progress(run.control, progress_state(state.outcome), run.folder.run_id)

    def _run_start(self, checked: _Checked, bundle: ConfigBundle, run_id: str, *, confirmed_summary: str | None,
                   dut_instance: str | None, client: ClientInfo, started: datetime) -> RunStart:
        """The run's start record before its transaction (``run.json``): the plan as the admission checked it, the
        recipe's definition digest, the consent, the client, the DUT instance and geometry, the configuration files,
        this process's code version and the run's assumptions."""
        plan = checked.plan
        return RunStart(
            run_id=run_id, plan=plan, recipe_definition_sha256=checked.registry.entry(plan.recipe_id).definition_sha256,
            recipe_status=checked.recipe.status, backend=bundle.backend,
            confirmed_summary=confirmed_summary.strip() if confirmed_summary is not None else None,
            confirmed_via=None if confirmed_summary is None else (
                "run_confirmed_plan" if client.adapter == "mcp" else "cli --confirm"),
            client=client, dut_instance=dut_instance, dut_geometry=self._dut_geometry(bundle, plan),
            config_files=list(bundle.files.values()), software_version=process_software_version(),
            assumptions=self._assumptions(bundle, plan), started_at=started)

    @staticmethod
    def _started_with(start: RunStart, live: LiveState | None, pre_report: RulesReport | None) -> RunStart:
        """``start`` completed with the pre-execute snapshot (identity, inventory, persistent settings) and report."""
        return start.model_copy(update={
            "identity": live.identity if live else None, "inventory": live.inventory if live else None,
            "persistent_settings": live.persistent_settings if live else None, "pre_execute": pre_report})

    def _record_corrections(self, run: _RunContext, state: _RunState, cleanup: CleanupReport) -> None:
        """The transaction's ``on_cleanup`` hook (under the instrument lock, after the cleanup, whatever ended the
        body): keep the MFCMU correction store in step with the instrument (``catalog/corrections.py``: the record
        of a completed correction run, records a device clear in the cleanup invalidated) and audit what changed. A
        failure is a note of the run, never its end: the run is measured and cleaned up, its table still follows, and
        the next MFCMU run reads ``CORRST?``/``ADJ?`` and reconciles the store before it runs (an interrupt is
        deferred by the transaction like any of its steps)."""
        raw = state.raw
        completed = state.error is None and not state.refused and raw is not None and raw.ok
        try:
            changes = record_run(CorrectionStore(run.bundle.paths.state_dir), plan=run.checked.plan, raw=raw,
                                 live=state.live, cleanup=cleanup, completed=completed, run_id=run.folder.run_id,
                                 now=self._clock(), station=run.bundle.station)
        except Exception as exc:  # noqa: BLE001 - bookkeeping; the measured run goes on to its archive
            changes = CorrectionChanges(notes=[f"correction store not updated: {type(exc).__name__}: {exc}"])
        state.corrections = changes
        if changes.changed:
            run.folder.audit.emit(AuditEvent.now("checkpoint", run.bundle.backend, run=run.folder.run_id,
                                                 data={"label": "corrections_after_run", **changes.audit()}))

    def _manifest(self, run: _RunContext, state: _RunState, cleanup: CleanupReport | None) -> RunManifest:
        """The run's manifest from its start record before step 6 decides its outcome (``completed``; no timings
        yet)."""
        return run.start.manifest(outcome="completed", cleanup=cleanup, extra_assumptions=[
            f"WGFMU phase {i}: GPIB link {how} while the WGFMU library had its own session (ATV-14)"
            for i, how in enumerate(state.wgfmu_phases, 1)])

    def _finish_run(self, run: _RunContext, state: _RunState, cleanup: CleanupReport | None, *,
                    transaction_s: float) -> RunSummary:
        checked, bundle, folder, control = run.checked, run.bundle, run.folder, run.control
        confirmed_summary, started = run.confirmed_summary, run.started
        plan, recipe, kind = checked.plan, checked.recipe, checked.kind
        backend = bundle.backend
        registry = self.registry(bundle)  # once per finalize: each call hashes every recipe file to see a change
        manifest = self._manifest(run, state, cleanup)
        error_code: ErrorCode | None = None
        message = ""
        quality: QualityReport | None = None
        analyses: list[ExtractionResult] = []
        flags: list[str] = []
        artifacts: dict[str, str] = {}
        table_rows: int | None = None  # the manifest records it before the table is written, a failed write too
        outcome: RunOutcome
        if isinstance(state.error, RunCancelled):
            outcome, error_code = "cancelled", "run_cancelled"
            progress = control.latest if control is not None else None
            at = f" at {progress.done}/{progress.total}" if progress is not None else ""
            verified = cleanup.verified if cleanup is not None else "not run"
            message = (f"cancelled{at} by an abort request ({state.error.request.reason}); cleanup {verified}; the "
                       "rows acquired before the cancel are in partial.csv (partial data, no data.csv)"
                       if state.measuring else
                       f"cancelled before the measurement started by an abort request ({state.error.request.reason}"
                       f"); cleanup {verified}; nothing was measured or sourced")
        elif state.error is not None:
            exc = state.error
            outcome = "aborted" if not isinstance(exc, Exception) else (
                "refused" if isinstance(exc, FaultLatched | BusLocked) else "failed")
            error_code = _error_code(exc)
            message = f"{type(exc).__name__}: {exc}"
        elif state.refused:
            outcome, error_code = "refused", "blocked_by_rules"
            assert state.pre_report is not None
            message = f"pre-execute rules blocked the run: {_flags(state.pre_report.findings, 'block')}"
        elif state.raw is None or not state.raw.ok:
            outcome, error_code = "failed", "instrument_error"
            message = state.raw.message if state.raw is not None else "no data acquired"
        else:
            outcome = "completed"
            try:
                table = kind.to_table(state.raw, plan)
                if table is not None:  # the default analyses see the kind_result the archived manifest gets
                    table_rows = len(table)
                    analysed = manifest.model_copy(update={"kind_result": dict(state.raw.kind_result),
                                                           "table_rows": table_rows})
                    quality, analyses, flags = self._analyse(folder, table, analysed, recipe, artifacts)
            except Exception as exc:  # noqa: BLE001 - the raw data stay archived; the run is failed
                outcome, error_code = "failed", _error_code(exc)
                message = f"processing the acquired data failed: {type(exc).__name__}: {exc}"
        corrections = state.corrections or CorrectionChanges()
        correction_notes = state.correction_notes + corrections.notes
        if outcome == "completed":
            flags.extend(correction_notes)
            if cleanup is not None and cleanup.errors:
                flags.append("instrument errors drained at cleanup: "
                             + ", ".join(f"{e.code} {e.message}".strip() for e in cleanup.errors))
            if flags:
                outcome = "completed_with_flags"
                message = "; ".join(flags)
        elif correction_notes:
            message = "; ".join([message, *correction_notes]) if message else "; ".join(correction_notes)
        if state.raw is not None:
            manifest = manifest.model_copy(update={"kind_result": dict(state.raw.kind_result)})
        counts = dict(quality.counts) if quality is not None else {}
        quality_findings = (self._engine(bundle).quality(counts, recipe=recipe,
                                                         recipe_source=registry.source(recipe.id))
                            if quality is not None else [])
        state.outcome = outcome
        self._final_progress(control, progress_state(outcome), folder.run_id)
        written = control.write_note(completed=outcome in ("completed", "completed_with_flags"))
        if written is not None:  # partial data with a gap, or a progress record that failed: named, never silent
            message = f"{message}; {written}" if message else written
            if outcome == "completed":
                outcome = state.outcome = "completed_with_flags"
        folder.audit.emit(AuditEvent.now("run_status", backend, run=folder.run_id, data={
            "outcome": outcome, "error_code": error_code, "verdict": quality.verdict if quality else None,
            "cleanup": cleanup.verified if cleanup else None}))
        finished = self._clock()
        manifest = manifest.model_copy(update={
            "outcome": outcome, "error_code": error_code, "message": message[:2000], "finished_at": finished,
            "status_counts": counts, "table_rows": table_rows, "quality_verdict": quality.verdict if quality else None,
            "quality_findings": quality_findings,
            "timings": {"transaction_s": round(transaction_s, 6),
                        "total_s": round(max(0.0, (finished - started).total_seconds()), 6)},
        })
        final = folder.finalize(manifest)
        state.archived = True
        run_dir = bundle.paths.display(folder.path)  # resolved once; files inside are named from it (WP6.5)
        artifacts = {"run_dir": run_dir,
                     "manifest": f"{run_dir}/{MANIFEST_FILE}",
                     "audit": f"{run_dir}/{RUN_AUDIT_FILE}",
                     **{name: f"{run_dir}/{rel}" for name, rel in artifacts.items()},
                     **_raw_artifacts(run_dir, folder.raw_files)}
        if (folder.path / PARTIAL_FILE).is_file() and "data" not in artifacts:
            artifacts["partial"] = f"{run_dir}/{PARTIAL_FILE}"
        if (folder.path / PROGRESS_FILE).is_file():
            artifacts["progress"] = f"{run_dir}/{PROGRESS_FILE}"
        if (folder.path / PROGRAM_FILE).is_file():
            artifacts["program"] = f"{run_dir}/{PROGRAM_FILE}"
        if corrections.path is not None:
            artifacts["corrections"] = bundle.paths.display(corrections.path)
        ok = outcome in ("completed", "completed_with_flags")
        latched = cleanup is not None and cleanup.latched_fault
        held = cleanup is not None and cleanup.latch_error is not None  # latch held in process, marker kept
        blocking = state.pre_report.findings if state.refused and state.pre_report is not None else []
        next_steps = list(dict.fromkeys(self._next_steps(outcome, latched, quality, error_code, held=held)
                                        + correction_next_steps(blocking, renew=bool(correction_notes))))
        status: ResultStatus = "ok" if ok else (
            "fault" if latched or held or error_code == "fault_latched" else
            "busy" if error_code == "instrument_busy" else ("blocked" if state.refused else "error"))
        return RunSummary(
            ok=ok, status=status, backend=backend, simulated=backend == "sim", message=final.message,
            error_code=None if ok else error_code,
            next_steps=next_steps,
            run_id=folder.run_id, plan_id=plan.plan_id, outcome=outcome, status_counts=counts,
            quality_verdict=quality.verdict if quality else None, analyses=analyses,
            cleanup_verified=cleanup.verified if cleanup else None, artifacts=artifacts,
            summary=plan.summary if confirmed_summary is not None else None,
        )

    def _analyse(self, folder: RunFolder, table: Any, manifest: RunManifest, recipe: Recipe,
                 artifacts: dict[str, str]) -> tuple[QualityReport, list[ExtractionResult], list[str]]:
        """Write the run table (``data.csv``, or ``data.npz`` + ``preview.csv``) and ``quality.json`` and run the
        recipe's default analyses."""
        tidy = with_trust(table, recipe.quality)
        artifacts["data"] = folder.write_table(tidy).name
        if (folder.path / PREVIEW_FILE).is_file():
            artifacts["preview"] = PREVIEW_FILE
        data = RunData(manifest=manifest, table=tidy, path=folder.path)
        quality = assess_quality(data, recipe.quality, primary=primary_columns(data))
        folder.write_quality(quality)
        artifacts["quality"] = QUALITY_FILE
        flags: list[str] = []
        if quality.verdict != "ok":
            flags.append(f"data quality {quality.verdict}")
        results: list[ExtractionResult] = []
        for spec in recipe.analysis_defaults:
            try:
                out = run_method(spec.method, data, spec.options, criteria=recipe.quality)
            except B1500Error as exc:
                rel = folder.add_analysis(spec.method, analysis_payload(spec.method, spec.options, None,
                                                                        source="analysis_defaults", error=str(exc),
                                                                        error_code=exc.code))
                flags.append(f"{spec.method}: {exc}")
                artifacts[rel] = rel
                continue
            plots = folder.add_plots(out) if isinstance(out, PlotSet) else None
            rel = folder.add_analysis(spec.method, analysis_payload(spec.method, spec.options, out,
                                                                    source="analysis_defaults", plots=plots))
            artifacts[rel] = rel
            if isinstance(out, list):
                results.extend(out)
                flags.extend(f"{r.method}: {r.outcome} ({r.error})" for r in out if r.outcome != "ok")
        return quality, results, flags

    @staticmethod
    def _dut_geometry(bundle: ConfigBundle, plan: PlanRecord) -> DutGeometry | None:
        """The geometry of the plan's DUT profile (``RunManifest.dut_geometry``), ``None`` without one."""
        name = plan.request.dut_profile
        profile = bundle.dut_profiles.get(name) if name is not None else None
        return profile.geometry if profile is not None else None

    @staticmethod
    def _assumptions(bundle: SessionConfig, plan: PlanRecord) -> list[str]:
        out = []
        if bundle.backend == "sim":
            scenario = bundle.sim_scenario.name if bundle.sim_scenario is not None else "unknown"
            out.append(f"SIMULATED: data come from the simulator scenario {scenario}, not from a device")
        if plan.kind in ("smu_staircase", "smu_stepped"):
            out.append("sweep with automatic abort on compliance/overflow/oscillation (WM 2,1); duration estimate "
                       "assumes 50 Hz line frequency")
        if plan.kind == "smu_stepped":
            out.append("host loop: one sweep per step value in one transaction; the loop stops after a sweep that "
                       "reported compliance/overflow/oscillation (see kind_result)")
        if plan.kind == "smu_sampling":
            out.append("sampling (MM 10) with automatic abort on compliance/overflow/oscillation (MSC 2,2): an "
                       "aborted block ends the run (see kind_result); t_s from the instrument time stamps since the "
                       "bias step; runs over 60 s of sampling are chains of 25 s blocks holding the stress")
        if plan.kind == "smu_pulsed":
            out.append("pulsed measurement (MM 3/4/5/27/28): each value is measured at the end of a pulse with the "
                       "pulsed ADC's time (AIT 2); sweeps abort on compliance/overflow/oscillation (WM 2,1); a host "
                       "list of pulse levels stops after a trigger that reported one (see kind_result)")
        if plan.kind == "smu_search":
            out.append("search measurement (linear or binary search, quasi-pulsed spot): one result found by the "
                       "instrument (the source value at the target, or the voltage at the breakdown detection), not a "
                       "curve; status G = target not found in the range, S = stopped early (see kind_result)")
        if plan.kind == "stress_measure":
            out.append("stress-measure: the stress and recovery holds are timed by the instrument (sampling blocks of "
                       "at most 25 s, one monitor sample each); t_s is the cumulative hold time (the reads interrupt "
                       "it); the run stops after a hold block or read that reported compliance/overflow/oscillation "
                       "(see kind_result)")
        if plan.kind == "pulse_read":
            out.append("program/read: each pulse operation (HV-SPGU or SMU pulses) is followed by a read through the "
                       "routes of its phases (selector PGU -> SMU, rest at the end; see kind_result.routes); phase of "
                       "a read row = the operation it follows; the run stops after a read or SMU pulse that reported "
                       "compliance/overflow/oscillation (see kind_result)")
            schedule = plan.program.get("schedule", "cycles")
            if schedule == "grid":
                out.append("switching kinetics: cycle of a read row = the grid point (amplitude and width in the "
                           "plan program's grid); the reads after the resets carry the reset operation as phase")
            elif schedule == "retention":
                out.append("retention: t_s = the time after the write (cumulative instrument-timed hold at the pulse "
                           "levels; the reads interrupt it); cycle = the read's index after its write")
            elif plan.program.get("cycle_reads", "every") != "every":
                out.append("endurance: cycle of a read row = the cumulative program/erase cycle count of its "
                           "checkpoint; the cycles between checkpoints ran as bipolar three-level SPGU bursts")
        if plan.kind == "wgfmu_waveform":
            out.append("WGFMU waveform (program.json): each value as the library returns it (averaged over its event's "
                       "window, t_s at the window centre); programmed levels (source columns) are computed from the "
                       "program, not measured; no compliance: a reading at its range's full scale is status V")
        if plan.mode == "async":
            out.append("asynchronous run: progress.json and partial.csv written at the checkpoints; auto-calibration "
                       "off (CM 0) during the run and restored by the cleanup (R-CAL-02)")
        return out

    @staticmethod
    def _next_steps(outcome: RunOutcome, latched: bool, quality: QualityReport | None,
                    error_code: ErrorCode | None = None, *, held: bool = False) -> list[str]:
        if latched:
            return ["the fault latch is set: call safe_shutdown and load skill b1500-debug; only a human clears it"]
        if held:
            return [("the cleanup could not verify the safe state and the fault latch could not be written: do not "
                     "measure; call safe_shutdown and load skill b1500-debug; a human checks the station")]
        if error_code == "instrument_busy":  # EasyEXPERT's effect on a FLEX client: TODO(verify)[L0.A8]
            return [("nothing was sent: another b1500 process holds the instrument lock (the message names it) or "
                     "another VISA client on this PC holds the bus; retry after it ends, or ask the human to close "
                     "that program; EasyEXPERT running on the B1500A itself is seen by neither lock, so the human "
                     "also checks that it is ended there (File > Exit)")]
        if outcome == "completed":
            return ["get_run for the data; analyze_run for further extractions"]
        if outcome == "completed_with_flags":
            steps = ["check the quality report before using any extracted value"]
            if quality is not None and quality.verdict == "untrusted":
                steps.append("never report values extracted from untrusted data; see skill b1500-debug")
            return steps
        if outcome == "refused":
            return ["read the blocking findings; only a human changes config/local/"]
        if outcome == "cancelled":
            return [("get_run(run_id, include=[progress, data]) shows the rows acquired before the cancel (partial "
                    "data); report them as partial")]
        return ["get_run for the audit excerpt; load skill b1500-debug"]


RAW_ARTIFACTS_LISTED = 8
"""Raw measurement files a run result names one by one; a run with more (a spot survey reads one block per spot
point, a long stepped run one per step) names the folder and the count instead, so ``run_plan`` stays within its
token budget (blueprint 5.1)."""


def _raw_artifacts(run_dir: str, raw_files: list[str]) -> dict[str, str]:
    """The raw-block entries of a run's artifacts: each file up to ``RAW_ARTIFACTS_LISTED``, else one ``raw`` entry
    with the folder, the count and the first and last file name."""
    if len(raw_files) <= RAW_ARTIFACTS_LISTED:
        return {rel: f"{run_dir}/{rel}" for rel in raw_files}
    first, last = raw_files[0].rsplit("/", 1)[-1], raw_files[-1].rsplit("/", 1)[-1]
    folder = raw_files[0].rsplit("/", 1)[0]
    return {folder: f"{run_dir}/{folder}/ ({len(raw_files)} files {first} .. {last})"}


def _error_code(exc: BaseException) -> ErrorCode:
    """The result error code of an exception raised during a run (``internal`` for anything unexpected, including
    an ``EnvelopeViolation``, which means a kind tried to leave its own compiled envelope)."""
    return exc.code if isinstance(exc, B1500Error) else "internal"
