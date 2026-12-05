"""Run lifecycle models: cleanup report, fault latch and lock records, abort request, run start record, run manifest,
run program and run summary.

``RunStart`` is ``<run>/run.json`` (what a run started with); ``RunManifest`` is ``<run>/manifest.json``, written
once at finalize from it; ``RunProgram`` is ``<run>/program.json``; ``RunSummary`` is what ``run_plan`` and
``run_confirmed_plan`` return; ``AbortRequest`` is ``<state_dir>/abort-<resource slug>.json``.
"""

from __future__ import annotations

from typing import Annotated, Final, Literal

from pydantic import AwareDatetime, Field, JsonValue, model_validator

from b1500_test_agent.models.analysis import ExtractionResult, RunId, TrustLevel
from b1500_test_agent.models.common import (
    Backend,
    ConfigFile,
    ErrorCode,
    JsonScalar,
    ResultEnvelope,
    Sha256Hex,
    StrictModel,
    Tier,
    ValidationStatus,
)
from b1500_test_agent.models.plan import ParamFile, PlanId, PlanRecord, RuleFinding, RulesReport
from b1500_test_agent.models.policy import DutGeometry
from b1500_test_agent.models.recipe import RecipeId
from b1500_test_agent.models.station import Identity, InstrumentError, ModuleInventory

Adapter = Literal["mcp", "cli"]
RunOutcome = Literal[
    "completed", "completed_with_flags", "failed", "aborted", "refused", "confirmation_required", "running",
    "cancelled",
]  # fmt: skip
"""``aborted``: interrupted by a fault or an interrupt; ``running``: an asynchronous run is still going; ``cancelled``:
``safe_shutdown`` stopped it at a checkpoint (verified cleanup, rows so far in ``partial.csv``)."""

CleanupVerification = Literal["lop", "sim_state", "unverified"]
ConfirmedVia = Literal["run_confirmed_plan", "cli --confirm"]
"""How a human confirmed a run: the MCP tool or the CLI's ``run --confirm``."""
AutoCalibrationState = Literal["on", "off", "unknown"]
"""An auto-calibration switch state as markers and the audit spell it (``unknown``: not read)."""


class ClientInfo(StrictModel):
    """Who asked for an action: the adapter and the optional ``B1500_SESSION_TAG`` of the harness session."""

    adapter: Adapter
    session_tag: str | None = None


class LockHolder(StrictModel):
    """JSON sidecar of the instrument lock."""

    pid: int = Field(ge=0)
    host: str
    adapter: Adapter
    plan_id: PlanId | None = None
    since: AwareDatetime


class CleanupStep(StrictModel):
    """One step of the cleanup ``AB → SPP → WGFMU → DZ → routes → CL → ERRX drain → verify`` (``session/cleanup.py``);
    ``restore`` follows the verification and puts back the auto-calibration state (R-CAL-02), never an output."""

    step: Literal["abort", "spgu_stop", "wgfmu", "zero", "routes", "disconnect", "drain_errors", "verify",
                  "device_clear", "restore"]
    ok: bool
    attempt: int = Field(default=1, ge=1)
    detail: str = ""


class PositiveControl(StrictModel):
    """The hardware ``LOP?`` positive control: read once right after ``CN``, before any level, ``codes`` per slot
    (PG p446-447 (4-128) Table 4-26: ``00`` = off). ``ok`` = every slot read non-``00``, so ``LOP?`` sees this
    instrument's output switches and the cleanup's all-``00`` answer proves the outputs off (``verified: lop``). A
    failed control stops the run before any level and leaves the cleanup unverified (fault latched)."""

    channels: list[int] = Field(min_length=1)
    """The channels the run switched on with ``CN``."""
    codes: dict[int, str]
    """Slot -> ``LOP?`` code read after ``CN`` (the slots of ``channels``)."""
    ok: bool
    detail: str = ""


class CleanupReport(StrictModel):
    """Result of a cleanup: the steps, how the safe state was verified, the outputs afterwards and whether the fault
    latch was set. ``errors``: the ``ERRX?`` entries the cleanup drained (``FaultLatch.clear`` requires none)."""

    steps: list[CleanupStep]
    verified: CleanupVerification
    outputs_after: dict[int, str]
    latched_fault: bool
    errors: list[InstrumentError] = Field(default_factory=list)
    positive_control: PositiveControl | None = None
    switches_after: dict[str, str] = Field(default_factory=dict)
    """Declared switch output (``SEL1.OUT1``) -> the state read back (``unreadable``, ``not installed`` possible)."""
    latch_error: str | None = None
    """Why ``fault.json`` could not be written after this unverified cleanup (``latched_fault`` false): the process
    holds the latch in memory and the in-flight marker stays."""


class FaultRecord(StrictModel):
    """Contents of ``<state_dir>/fault.json`` while the fault latch is set; every sourcing path then refuses."""

    reason: str = Field(min_length=1)
    run_id: RunId | None = None
    set_at: AwareDatetime
    wgfmu_unconfirmed: bool
    """The cleanup that latched (or a later one while latched) left the WGFMU safe state unconfirmed, or none could
    run on a station that may have a WGFMU: a sequencer may still run, so a later cleanup's failed WGFMU ``abort`` is
    never covered as idle by ``initialize``. Required: every writer decides, and a record that cannot be read counts
    as true."""


FAULT_CLEAR_AFTER: Final = ("after runbook cleanup-failed-fault's checks (the human answers the physical ones) and a "
                            "verified safe shutdown")
"""When a fault latch may be cleared. The clear itself verifies the shutdown; the human's answers to the runbook's
physical checks are not machine-checked, so every agent-facing text that offers the clear names them."""

FAULT_CLEAR_STEP: Final = (f"clear the latch only {FAULT_CLEAR_AFTER}: "
                           "`uv run b1500 fault clear --by NAME --reason TEXT`")
"""The next step that offers the guarded clear of a latched fault (an agent gives ``--by`` and ``--reason``)."""


class AbortRequest(StrictModel):
    """``<state_dir>/abort-<resource slug>.json``: a request to cancel the running run of that resource
    (``session/abort.py``). ``run_id`` names the target run (``None`` = whichever runs)."""

    id: str = Field(pattern=r"^[0-9a-f]{8,32}$")
    requested_at: AwareDatetime
    reason: str = Field(min_length=1, max_length=300)
    adapter: Adapter | None = None
    pid: int = Field(default=0, ge=0)
    host: str = "unknown"
    run_id: RunId | None = None


ProgramSource = Literal["spgu", "smu", "wgfmu"]
"""Module family that executes a pulse/waveform program: HV-SPGU pulses, SMU pulses, WGFMU waveforms."""


class ProgramEntry(StrictModel):
    """One pulse or waveform program of a run: ``spec`` is the kind's program object as JSON, ``preview`` its
    human-readable lines."""

    source: ProgramSource
    channels: list[int] = Field(min_length=1)
    spec: dict[str, JsonValue]
    preview: list[str] = Field(default_factory=list)


class RunProgram(StrictModel):
    """``<run>/program.json``: the pulse/waveform programs a run executed, by name, and the ``file`` parameters they
    were built from; written by the kind before the source starts."""

    kind: str = Field(min_length=1)
    programs: dict[str, ProgramEntry] = Field(min_length=1)
    files: dict[str, ParamFile] = Field(default_factory=dict)


class RunRecord(StrictModel):
    """The fields ``RunStart`` and ``RunManifest`` share."""

    run_id: RunId
    plan: PlanRecord
    recipe_definition_sha256: Sha256Hex | None = None
    """The recipe's definition digest at run time (``models.validation.recipe_definition_sha256``: what a hardware
    record pins)."""
    recipe_status: ValidationStatus
    backend: Backend
    confirmed_summary: str | None = None
    confirmed_via: ConfirmedVia | None = None
    client: ClientInfo
    dut_instance: str | None = None
    dut_geometry: DutGeometry | None = None
    """The DUT profile's ``geometry`` at run time: analyses that need an area, a width or a length read it here."""
    config_files: list[ConfigFile]
    software_version: str
    assumptions: list[str] = Field(default_factory=list)
    started_at: AwareDatetime
    identity: Identity | None = None
    inventory: ModuleInventory | None = None
    persistent_settings: dict[str, str] | None = None
    """``*LRN?`` query -> answer, as the pre-execute snapshot read them before the run set its initial values."""

    @model_validator(mode="after")
    def _run_consistent(self) -> RunRecord:
        if self.run_id[0] != ("S" if self.backend == "sim" else "H"):
            raise ValueError("Simulator run ids start with S, hardware run ids with H.")
        if (self.confirmed_summary is None) != (self.confirmed_via is None):
            raise ValueError("confirmed_summary and confirmed_via are set together.")
        return self


class RunManifest(RunRecord):
    """``manifest.json`` of a run folder. ``hashes`` are the plan's config hashes, ``rules`` the plan and pre-execute
    reports, ``files`` the sha256 of every file in the run folder (POSIX paths relative to it)."""

    plan_hash: Sha256Hex
    recipe_id: RecipeId
    recipe_version: int = Field(ge=1)
    recipe_sha: Sha256Hex
    simulated: bool
    hashes: dict[str, Sha256Hex]
    rules: list[RulesReport]
    tier: Tier
    finished_at: AwareDatetime | None = None
    outcome: RunOutcome
    cleanup: CleanupReport | None = None
    files: dict[str, Sha256Hex] = Field(default_factory=dict)
    message: str = ""
    """Why the run ended as it did; empty for a clean completion."""
    error_code: ErrorCode | None = None
    status_counts: dict[str, Annotated[int, Field(ge=0)]] = Field(default_factory=dict)
    """Measured values per status letter over all measured columns."""
    table_rows: Annotated[int, Field(ge=0)] | None = None
    """Rows of the run table the run built (recorded also when writing it failed); ``load_run`` refuses a table with
    another number of rows. ``None``: the run built no table."""
    quality_verdict: TrustLevel | None = None
    quality_findings: list[RuleFinding] = Field(default_factory=list)
    """R-QUAL-* findings of the post-run classification."""
    kind_result: dict[str, JsonScalar] = Field(default_factory=dict)
    """Kind-specific result facts, e.g. ``{"operation": "self_test", "result": 0}``."""
    timings: dict[str, Annotated[float, Field(ge=0)]] = Field(default_factory=dict)
    """Durations in seconds (``transaction_s``, ``total_s`` ...)."""

    @model_validator(mode="after")
    def _consistent(self) -> RunManifest:
        if self.simulated != (self.backend == "sim"):
            raise ValueError("simulated must be true exactly when backend is 'sim'.")
        if self.plan_hash != self.plan.plan_hash:
            raise ValueError("plan_hash differs from the plan.")
        return self


class RunStart(RunRecord):
    """``<run>/run.json`` (``archive/runfiles.py``): the plan as the admission checked it, the echoed consent, the
    client, the DUT, the configuration files; after the pre-execute snapshot also identity, inventory, persistent
    settings and the pre-execute report. Written before the run's transaction and again before the kind sources
    anything; a run is archived from it (``manifest``), also when its process died, never from the plan store."""

    pre_execute: RulesReport | None = None
    """The pre-execute report (``None`` until the snapshot and the pre-execute rules ran)."""

    @property
    def rules(self) -> list[RulesReport]:
        """The plan-phase report the admission checked and, once known, the pre-execute report."""
        return [self.plan.rules, *([self.pre_execute] if self.pre_execute is not None else [])]

    def manifest(self, *, outcome: RunOutcome, extra_assumptions: list[str] | tuple[str, ...] = (),
                 **fields: object) -> RunManifest:
        """The run's manifest with everything this record holds, ``outcome`` and the other ``RunManifest`` ``fields``
        (cleanup, message, timings ...); ``extra_assumptions`` follow the record's own."""
        plan = self.plan
        shared = {name: getattr(self, name) for name in RunRecord.model_fields}
        return RunManifest.model_validate({
            **shared, "plan_hash": plan.plan_hash, "recipe_id": plan.recipe_id, "recipe_version": plan.recipe_version,
            "recipe_sha": plan.recipe_sha, "simulated": self.backend == "sim", "hashes": dict(plan.hashes),
            "config_files": list(self.config_files), "rules": self.rules, "tier": plan.tier, "outcome": outcome,
            "assumptions": [*self.assumptions, *extra_assumptions], **fields,
        })


class RunSummary(ResultEnvelope):
    """Result of ``run_plan``/``run_confirmed_plan``. ``run_id`` is ``None`` when refused before a run folder existed;
    on ``summary_mismatch`` ``summary`` is the current plan summary; an asynchronous run returns ``outcome: running``
    with ``eta_s`` as soon as it started."""

    run_id: RunId | None = None
    plan_id: PlanId | None = None
    outcome: RunOutcome
    status_counts: dict[str, Annotated[int, Field(ge=0)]] = Field(default_factory=dict)
    quality_verdict: TrustLevel | None = None
    analyses: list[ExtractionResult] = Field(default_factory=list)
    cleanup_verified: CleanupVerification | None = None
    artifacts: dict[str, str] = Field(default_factory=dict)
    summary: str | None = None
    eta_s: float | None = Field(default=None, ge=0)
