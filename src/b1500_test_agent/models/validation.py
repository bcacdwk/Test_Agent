"""Bring-up stages, steps, the step ledger, hardware validation records and the ``b1500 bringup`` results.

Stage files (``StageFrontmatter``) and ``steps.yaml`` (``StepsFile``) live in skill ``b1500-bringup``; the ledger
``<data>/state/bringup/ledger-<backend>.jsonl`` holds one ``LedgerEntry`` per recorded step (written only by the CLI).
A ``ValidationRecord`` is drafted from hardware runs (``H…``) into ``work/bringup/records/``; only a human reviewer
moves it to ``validation/hw/``. ``recipe_definition_sha256`` hashes the recipe file's parsed mapping without
``DEFINITION_EXCLUDED`` (the keys a promotion edits), so a reviewed record stays valid exactly as long as what the
recipe measures is unchanged, whatever the code's schema defaults.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections.abc import Mapping
from typing import Annotated, Any, Final, Literal, get_args

from pydantic import AwareDatetime, Field, JsonValue, model_validator

from b1500_test_agent.models.analysis import ExtractionResult, Identifier, QualityReport, RunId
from b1500_test_agent.models.bringup import ProbeReport
from b1500_test_agent.models.common import Backend, ConfigName, ResultEnvelope, Sha256Hex, StrictModel
from b1500_test_agent.models.plan import ParamInput
from b1500_test_agent.models.recipe import RecipeId
from b1500_test_agent.models.run import RunManifest, RunOutcome

StageId = Literal["S0", "L0", "L1", "L2", "L3", "L4", "L5", "L7", "L8", "L6", "L9", "L10"]
"""The bring-up stages in execution order, the one source of that order. The ids keep their numbers: L7 (SPGU) and
L8 (WGFMU) run before L6 (CMU), and L9 after L6, whose corrections it needs."""

STAGE_ORDER: Final[tuple[str, ...]] = get_args(StageId)

STAGES: Final[dict[str, tuple[str, str]]] = {
    "S0": ("s0-physical", "prerequisites: EasyEXPERT exited, GPIB 17, shield box, DUT set at hand"),
    "L0": ("l0-probe-config", "bus, identity, inventory, errors, WGFMU library; configuration adopted"),
    "L1": ("l1-smu-zero", "outputs safe at 0 V; cleanup verified; mid-run safe_shutdown once"),
    "L2": ("l2-resistors", "DC accuracy on known resistors; Kelvin"),
    "L3": ("l3-diode", "voltage and current forcing, compliance"),
    "L4": ("l4-mosfet", "MOSFET DC set against EasyEXPERT"),
    "L5": ("l5-smu-advanced", "pulsed, sampling, search, QSCV leakage"),
    "L7": ("l7-spgu-selector", "selector map, pulses into 1 MOhm, FeFET program/read"),
    "L8": ("l8-wgfmu", "library session, self-test/cal, DC via RSU, fast vs DC, lwp waveform"),
    "L6": ("l6-cmu", "phase compensation, open/short, known capacitor, MOS-C"),
    "L9": ("l9-long-runs", "async run, cancel, recovery; auto-calibration restored"),
    "L10": ("l10-harness-handoff", "acceptance prompts on hardware; records reviewed and transferred"),
}
"""Stage id -> (stage file stem under ``b1500-bringup/stages/``, goal), in stage order."""

BRINGUP_SKILL: Final = "b1500-bringup"
STAGE_FILES_DIR: Final[tuple[str, ...]] = (".agents", "skills", BRINGUP_SKILL, "stages")
VALIDATION_DIR: Final[tuple[str, ...]] = ("validation", "hw")
BRINGUP_WORK_DIR: Final = "bringup"
"""Folder under ``work/`` of probe records, proposals, ``records/`` (drafts) and ``fixtures/``."""
DRAFTS_DIR: Final = "records"
FIXTURES_DIR: Final = "fixtures"
STAGE_RECORD_PREFIX: Final = "stage-"
"""A reviewed stage record is ``validation/hw/stage-<stage, lower case>.yaml`` (a recipe id has a dot)."""
STEPS_FILE: Final[tuple[str, ...]] = (".agents", "skills", BRINGUP_SKILL, "steps.yaml")
LEDGER_DIR: Final = "bringup"
"""Folder under ``<data>/state/`` of the step ledgers ``ledger-<backend>.jsonl``."""
EXCEPTIONS_DIR: Final[tuple[str, ...]] = (*VALIDATION_DIR, "exceptions")
"""``validation/hw/exceptions/<step>.yaml``: one ``AcceptedException`` per deferred step the owner accepted (written
by the human only, like the reviewed records)."""

DEFINITION_EXCLUDED: Final[frozenset[str]] = frozenset({"status", "provenance", "card", "sha256"})

QuantityName = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")]
"""An extraction quantity, ``noise_<column>``, a ``kind_result`` key, ``cleanup`` or a probe line."""

NonEmptyStr = Annotated[str, Field(min_length=1)]
NonBlankStr = Annotated[str, Field(pattern=r"\S")]
"""Text with at least one character that is not white space."""


def stage_file_name(stage: str) -> str:
    """``L4`` -> ``l4-mosfet.md``."""
    return f"{STAGES[stage][0]}.md"


def stage_index(stage: str) -> int:
    return STAGE_ORDER.index(stage)


# == Stage files ======================================================================================================


class Tolerance(StrictModel):
    """Exactly one of: ``rel`` (|v − ref| ≤ rel·|ref|), ``absolute`` (|v − ref| ≤ absolute), ``factor`` (ref/factor ≤
    v ≤ ref·factor, same sign) or ``max_abs`` (|v| ≤ max_abs; needs no reference)."""

    rel: float | None = Field(default=None, gt=0)
    absolute: float | None = Field(default=None, gt=0)
    factor: float | None = Field(default=None, gt=1)
    max_abs: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _exactly_one(self) -> Tolerance:
        if sum(v is not None for v in (self.rel, self.absolute, self.factor, self.max_abs)) != 1:
            raise ValueError("give exactly one of rel, absolute, factor and max_abs")
        return self

    @property
    def needs_reference(self) -> bool:
        return self.max_abs is None

    def check(self, value: float | None, reference: float | None) -> bool | None:
        """``None`` when the value or a needed reference is missing."""
        if value is None:
            return None
        if self.max_abs is not None:
            return abs(value) <= self.max_abs
        if reference is None:
            return None
        if self.rel is not None:
            return abs(value - reference) <= self.rel * abs(reference)
        if self.absolute is not None:
            return abs(value - reference) <= self.absolute
        assert self.factor is not None
        if reference == 0 or (value > 0) != (reference > 0):
            return False
        return abs(reference) / self.factor <= abs(value) <= abs(reference) * self.factor


class StageCheck(StrictModel):
    """One row of a stage's "Expected values": ``recipe`` ``None`` = the stage record; ``method`` ``None`` = any
    method or a run fact; ``tolerance`` ``None`` = recorded only (the reviewer judges it)."""

    id: Identifier
    recipe: RecipeId | None = None
    quantity: QuantityName
    method: Identifier | None = None
    unit: str = ""
    reference: NonEmptyStr
    tolerance: Tolerance | None = None
    text: NonEmptyStr


class StageFrontmatter(StrictModel):
    """Frontmatter of a stage file: stage id, title, the recipes it runs, its checks and a version."""

    stage: StageId
    title: NonEmptyStr
    recipes: list[RecipeId]
    checks: list[StageCheck] = Field(default_factory=list)
    version: Annotated[int, Field(ge=1)]

    @model_validator(mode="after")
    def _consistent(self) -> StageFrontmatter:
        if len(set(self.recipes)) != len(self.recipes):
            raise ValueError("recipes lists a recipe twice")
        ids = [c.id for c in self.checks]
        if len(set(ids)) != len(ids):
            raise ValueError("checks: every id must be unique within the stage")
        stray = sorted({c.recipe for c in self.checks if c.recipe is not None} - set(self.recipes))
        if stray:
            raise ValueError(f"checks name recipes the stage does not run: {stray}")
        return self

    def checks_for(self, recipe_id: str | None) -> list[StageCheck]:
        """The checks of one record (``None``: the stage-level checks)."""
        return [c for c in self.checks if c.recipe == recipe_id]

    def record_keys(self) -> list[str | None]:
        """The records that sign the stage off: one per recipe with checks, plus the stage record (``None``) when
        the stage has stage-level checks or none at all."""
        keys: list[str | None] = [r for r in self.recipes if self.checks_for(r)]
        if self.checks_for(None) or not self.checks:
            keys.append(None)
        return keys


# == Bring-up steps and the step ledger ===============================================================================

StepId = Annotated[str, Field(pattern=r"^(?:[DRE][1-9][0-9]?|(?:S0|L[0-9]|L10)\.(?:[PA][1-9][0-9]?|R))$")]
"""``D1`` (deployment), ``R1`` (session start), ``E1`` (session end), ``L1.P1`` / ``L1.A4`` (physical / agent item of a
stage file), ``L1.R`` (the stage's review step)."""
StepWho = Literal["agent", "human", "both"]
VerifyKind = Literal["run", "probe", "config", "proposal", "record", "capture", "observation", "hw_suite", "confirm",
                     "review", "station", "doctor", "ledger"]
"""How ``b1500 bringup done`` verifies a step (``bringup/verify.py`` has one verifier per kind)."""
RehearsalMode = Literal["run_sim", "refusal", "human_done", "skip"]
"""How the simulator ledger takes a step: verified like on hardware, ``refusal`` (records and fixtures are refused
on the simulator by design), the human's ``done`` (kind ``confirm``) or ``skip`` (lab only)."""
ConfigItemKind = Literal["settings", "station", "policy", "pinmap", "dut"]
StepVerdict = Literal["pass", "fail", "deferred"]
"""``deferred``: the human deferred a stage step of L2..L9 in their own words (``done --defer``): nothing verified;
the order walks past it, but it never counts as passed, so its stage stays unsigned."""
LedgerActor = Literal["agent", "human_via_agent", "human"]
"""``human`` only in the human's own terminal; ``human_via_agent`` when an agent recorded the human's words."""
EffectiveKind = Literal["run", "probe", "config", "proposal", "record", "capture", "observation", "hw_suite",
                        "confirm", "review", "station", "doctor", "ledger", "refusal", "waiver", "deferral"]
"""A ``VerifyKind``, ``refusal`` (a record or capture rehearsed on the simulator), ``waiver`` (an owed end step the
human waived in their own words: nothing verified) or ``deferral`` (a stage step the human deferred in their own
words: nothing verified, verdict ``deferred``)."""
DEFAULT_STEP_OUTCOMES: Final[tuple[RunOutcome, ...]] = ("completed", "completed_with_flags")
RunbookId = Annotated[str, Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")]
GROUPS: Final[dict[str, str]] = {"deployment": "D", "session_start": "R", "session_end": "E"}


def step_group(step_id: str) -> str:
    """``D``, ``R``, ``E`` or the stage id of a step (``L1.A4`` -> ``L1``)."""
    return step_id.split(".", 1)[0] if "." in step_id else step_id[0]


class StepSpec(StrictModel):
    """One step of ``steps.yaml`` (its header explains the fields). A stage step's text is its stage file item, or
    ``text`` while the stage file has no item for it (``b1500 dev lint-skills``: exactly one of the two)."""

    id: StepId
    who: StepWho
    verify: VerifyKind
    rehearsal: RehearsalMode
    text: str | None = None
    recipes: list[RecipeId] = Field(default_factory=list)
    optional: list[RecipeId] = Field(default_factory=list)
    outcomes: list[RunOutcome] = Field(default_factory=list)
    keys: list[Identifier] = Field(default_factory=list)
    config: list[ConfigItemKind] = Field(default_factory=list)
    must_pass: list[NonEmptyStr] = Field(default_factory=list)
    feeds: list[Identifier] = Field(default_factory=list)
    on_fail: list[RunbookId] = Field(default_factory=list)
    reconfirm: bool = False
    after_record: bool = False
    params: dict[Identifier, ParamInput] = Field(default_factory=dict)
    pin_map: ConfigName | None = None
    outcomes_required: list[Annotated[list[RunOutcome], Field(min_length=1)]] = Field(default_factory=list)
    reuse: bool = False

    @property
    def group(self) -> str:
        return step_group(self.id)

    @property
    def after_drafting(self) -> bool:
        """Comes with or after the drafting of the stage's records: a record cannot list it; the reviewed records
        stand for it."""
        return self.verify in ("record", "review") or self.after_record

    @property
    def is_review(self) -> bool:
        return self.id.endswith(".R")

    @property
    def required_recipes(self) -> list[str]:
        return [r for r in self.recipes if r not in self.optional]

    @model_validator(mode="after")
    def _consistent(self) -> StepSpec:
        stage_step = "." in self.id
        problems = []
        if not stage_step and self.text is None:
            problems.append("a deployment or session step needs text")
        if not stage_step and (self.reconfirm or self.feeds or self.after_record):
            problems.append("reconfirm, feeds and after_record belong to stage steps")
        kind = self.id.split(".")[-1][:1] if stage_step else ""
        if kind == "P" and self.who != "human":
            problems.append("a physical item (P) is the human's")
        if kind == "A" and self.who == "human":
            problems.append("an agent item (A) is the agent's (who: agent or both)")
        if kind == "R" and (self.who != "human" or self.verify != "review"):
            problems.append("the review step <stage>.R is the human's, verify review")
        if self.verify == "run" and not self.recipes:
            problems.append("verify run needs recipes")
        if set(self.optional) - set(self.recipes) or len(set(self.recipes)) != len(self.recipes):
            problems.append("optional must be a subset of recipes; recipes are listed once")
        if (self.outcomes or self.params or self.pin_map) and self.verify not in ("run", "capture"):
            problems.append("outcomes, params and pin_map belong to verify run or capture")
        if (self.outcomes_required or self.reuse) and self.verify != "run":
            problems.append("outcomes_required and reuse belong to verify run")
        accepted = set(self.outcomes or DEFAULT_STEP_OUTCOMES)
        if any(set(group) - accepted for group in self.outcomes_required):
            problems.append("outcomes_required names an outcome the step does not accept (outcomes)")
        if self.verify == "observation" and not self.keys:
            problems.append("verify observation needs keys")
        if (self.verify in ("config", "proposal")) != bool(self.config):
            problems.append("config names the items of verify config or proposal (and only those)")
        if self.must_pass and self.verify != "doctor":
            problems.append("must_pass belongs to verify doctor")
        if problems:
            raise ValueError("; ".join(problems))
        return self


class StepsFile(StrictModel):
    """``steps.yaml``: the whole bring-up in execution order; ``stages`` lists, per stage in stage order, every
    numbered item of its stage file once plus the review step ``<stage>.R``."""

    version: Annotated[int, Field(ge=1)]
    deployment: list[StepSpec]
    session_start: list[StepSpec]
    session_end: list[StepSpec]
    stages: dict[StageId, list[StepSpec]]

    @model_validator(mode="after")
    def _consistent(self) -> StepsFile:
        problems = []
        for group, prefix in GROUPS.items():
            stray = [s.id for s in getattr(self, group) if step_group(s.id) != prefix]
            if stray:
                problems.append(f"{group} holds {prefix}<n> steps only, not {stray}")
        for stage, steps in self.stages.items():
            stray = [s.id for s in steps if step_group(s.id) != stage]
            if stray:
                problems.append(f"stage {stage} holds {stage}.<item> steps only, not {stray}")
            if [s.id for s in steps].count(f"{stage}.R") != 1:
                problems.append(f"stage {stage} has exactly one review step {stage}.R")
        if list(self.stages) != [s for s in STAGE_ORDER if s in self.stages]:
            problems.append(f"stages are listed in stage order ({', '.join(STAGE_ORDER)})")
        ids = [s.id for s in self.all()]
        twice = sorted({i for i in ids if ids.count(i) > 1})
        if twice:
            problems.append(f"step ids listed twice: {twice}")
        if problems:
            raise ValueError("; ".join(problems))
        return self

    def all(self) -> list[StepSpec]:
        """Every step: deployment, the stages in order, session start, session end."""
        return [*self.deployment, *(s for steps in self.stages.values() for s in steps), *self.session_start,
                *self.session_end]

    def get(self, step_id: str) -> StepSpec | None:
        return next((s for s in self.all() if s.id == step_id), None)


class EvidenceItem(StrictModel):
    """One piece of evidence (run id, repository-relative path, config item) and its sha256 then."""

    ref: NonEmptyStr
    sha256: Sha256Hex | None = None


class HumanWords(StrictModel):
    """The human's own words in chat, quoted, and their name (``--human "QUOTE" --by NAME``)."""

    quote: NonEmptyStr
    by: NonEmptyStr


class StepEvidence(StrictModel):
    """What one ``done`` call verified: runs (manifest digest), the probe record, files under ``work/`` (``drafts``),
    fixture folders, adopted configuration, observations, reference values of stage checks, the human's words and
    the machine facts read (doctor lines, station state)."""

    runs: list[EvidenceItem] = Field(default_factory=list)
    probe: EvidenceItem | None = None
    drafts: list[EvidenceItem] = Field(default_factory=list)
    fixtures: list[EvidenceItem] = Field(default_factory=list)
    config: list[EvidenceItem] = Field(default_factory=list)
    observe: dict[Identifier, NonEmptyStr] = Field(default_factory=dict)
    references: dict[Identifier, float] = Field(default_factory=dict)
    human: HumanWords | None = None
    facts: list[str] = Field(default_factory=list)

    def summary(self) -> str:
        """One line for records and ``done`` output."""
        parts = [f"runs {', '.join(r.ref for r in self.runs)}" if self.runs else "",
                 f"probe {self.probe.ref}" if self.probe else "",
                 f"files {', '.join(d.ref for d in self.drafts)}" if self.drafts else "",
                 f"fixtures {', '.join(f.ref for f in self.fixtures)}" if self.fixtures else "",
                 f"config {', '.join(c.ref for c in self.config)}" if self.config else "",
                 ", ".join(f"{k}={v}" for k, v in self.observe.items()),
                 ", ".join(f"{k}={v:g}" for k, v in self.references.items()),
                 f'"{self.human.quote}" ({self.human.by})' if self.human else "", *self.facts]
        return "; ".join(p for p in parts if p)


class LedgerEntry(StrictModel):
    """One line of the step ledger: the step, when, on which backend and station profile (``station`` = sha256 of
    the station file), who, how it was verified (the effective kind), the evidence and the verdict with its reason."""

    seq: Annotated[int, Field(ge=1)]
    step: StepId
    ts: AwareDatetime
    backend: Backend
    station: Sha256Hex | None = None
    actor: LedgerActor
    verify: EffectiveKind
    evidence: StepEvidence = Field(default_factory=StepEvidence)
    verdict: StepVerdict
    reason: str = ""

    @property
    def sha256(self) -> str:
        """sha256 of the entry's JSON (not stored): its identity in the acceptance runner's turn marks."""
        return hashlib.sha256(self.model_dump_json().encode("utf-8")).hexdigest()


class RecordStep(StrictModel):
    """A ledger entry as a record embeds it: step, kind, verdict, time, actor and the evidence in one line."""

    step: StepId
    verify: EffectiveKind
    verdict: StepVerdict
    ts: AwareDatetime
    actor: LedgerActor
    evidence: str = ""


# == Validation records ===============================================================================================


class RecordStation(StrictModel):
    """The station of the runs. Records are committed, so the ``*IDN?`` serial is kept only as ``serial_sha256``
    (sha256 of the stripped UTF-8 serial); ``idn`` has it replaced by ``0`` (the manual's own example, PG PDF 440)."""

    name: str = ""
    idn: str = ""
    model: str = ""
    firmware: str = ""
    serial_sha256: Sha256Hex | None = None


class RecordDut(StrictModel):
    """The DUT: profile, instance (die, lot, standard label) and the reference used (meter, certificate, file)."""

    profile: str = ""
    instance: str = ""
    reference: str = ""


class RecordRun(StrictModel):
    """Facts of one hardware run copied from its manifest."""

    run_id: RunId
    recipe_id: RecipeId
    recipe_file_sha256: Sha256Hex
    plan_hash: Sha256Hex
    pin_map: str
    dut_profile: str | None = None
    started_at: AwareDatetime
    outcome: str
    cleanup: str
    quality_verdict: str | None = None
    status_counts: dict[str, int] = Field(default_factory=dict)
    software_version: str | None = None
    """The kernel version the run was made with (its manifest's ``software_version``)."""


class RecordMeasurement(StrictModel):
    """One recorded quantity: ``check`` links it to a stage check (``None``: recorded for completeness); ``value`` is
    copied from the run, never edited; ``observed`` holds non-numeric findings."""

    check: Identifier | None = None
    quantity: QuantityName
    value: float | None = None
    unit: str = ""
    observed: str = ""
    run_id: RunId | None = None
    method: str = ""
    reference: float | None = None
    reference_source: str = ""
    tolerance: str = ""
    passed: bool | None = None


class ValidationRecord(StrictModel):
    """A hardware validation record (``recipe_id`` ``None``: a stage record). Drafts have ``reviewer: ""``; only a
    human fills ``reviewer``/``reviewed_on``. ``steps``: the stage's ledger entries when it was drafted."""

    schema_version: Literal[2] = 2
    stage: StageId
    recipe_id: RecipeId | None = None
    recipe_version: Annotated[int, Field(ge=1)] | None = None
    recipe_sha256: Sha256Hex | None = None
    backend: Literal["visa"] = "visa"
    station: RecordStation = Field(default_factory=RecordStation)
    dut: RecordDut = Field(default_factory=RecordDut)
    runs: list[RunId] = Field(default_factory=list)
    evidence: list[RecordRun] = Field(default_factory=list)
    probe: str | None = None
    measurements: list[RecordMeasurement] = Field(default_factory=list)
    result: Literal["", "pass", "fail"] = ""
    operator: str = ""
    date: str = ""
    reviewer: str = ""
    reviewed_on: dt.date | None = None
    notes: list[str] = Field(default_factory=list)
    steps: list[RecordStep] = Field(default_factory=list)

    @model_validator(mode="after")
    def _consistent(self) -> ValidationRecord:
        foreign = sorted({s.step for s in self.steps if step_group(s.step) != self.stage})
        if foreign:
            raise ValueError(f"steps of a stage {self.stage} record are {self.stage}.<item> steps, not {foreign}")
        if len({s.step for s in self.steps}) != len(self.steps):
            raise ValueError("steps lists each step once (its latest ledger entry)")
        simulated = [r for r in self.runs if not r.startswith("H")]
        if simulated:
            raise ValueError(f"runs must be hardware runs (H...); simulator runs are never recorded: {simulated}")
        if (self.recipe_id is None) != (self.recipe_sha256 is None) or \
                (self.recipe_id is None) != (self.recipe_version is None):
            raise ValueError("a recipe record gives recipe_id, recipe_version and recipe_sha256; a stage record none")
        if self.evidence and sorted(e.run_id for e in self.evidence) != sorted(self.runs):
            raise ValueError("evidence must describe exactly the runs listed in runs")
        if self.recipe_id is not None and any(e.recipe_id != self.recipe_id for e in self.evidence):
            raise ValueError("every run of a recipe record must be a run of that recipe")
        if self.reviewer.strip() and self.reviewed_on is None:
            raise ValueError("a reviewed record gives reviewed_on (the date of the review)")
        return self

    @property
    def reviewed(self) -> bool:
        return bool(self.reviewer.strip())

    @property
    def key(self) -> str:
        """``<recipe_id>`` or ``stage-<stage>`` (the reviewed record's file stem)."""
        return self.recipe_id if self.recipe_id is not None else f"{STAGE_RECORD_PREFIX}{self.stage.lower()}"

    def file_name(self) -> str:
        return f"{self.key}.yaml"


RECORD_KEYS: Final[tuple[str, ...]] = tuple(ValidationRecord.model_fields)
"""Top-level keys of a record (and of ``b1500-bringup/records/_TEMPLATE.yaml``), in order."""


def recipe_definition_sha256(definition: Mapping[str, Any]) -> str:
    """sha256 of the canonical JSON (keys sorted, no whitespace, non-ASCII kept, finite numbers only) of a recipe
    file's parsed mapping without ``DEFINITION_EXCLUDED``. Raises ``TypeError`` for anything but a
    mapping (a ``Recipe`` dump would follow the schema, not the file)."""
    if not isinstance(definition, Mapping):
        raise TypeError(f"recipe_definition_sha256 takes the recipe file's parsed mapping (RecipeEntry.definition), "
                        f"not {type(definition).__name__}")
    body = {key: value for key, value in definition.items() if key not in DEFINITION_EXCLUDED}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class HwRecordEvidence(StrictModel):
    """What backs a recipe's ``hw_validated`` status (rule R-REC-01): the record ``validation/hw/<recipe_id>.yaml``
    and why it does not count (``problem`` ``None``: a reviewed, passing record with hardware runs that pins the
    recipe's current definition digest)."""

    path: str
    problem: str | None = None

    @property
    def valid(self) -> bool:
        return self.problem is None


def reviewed_record_problems(record: ValidationRecord, file_name: str) -> list[str]:
    """Why ``record`` (file ``file_name`` under ``validation/hw/``) is not a valid reviewed record."""
    problems = []
    if file_name != record.file_name():
        problems.append(f"a {'recipe' if record.recipe_id else 'stage'} record of {record.key} is named "
                        f"{record.file_name()}, not {file_name}")
    if not record.reviewed:
        problems.append("reviewer is empty: validation/hw/ holds reviewed records only (drafts stay in "
                        "work/bringup/records/)")
    if record.result != "pass":
        problems.append(f"result is {record.result or 'empty'}: validation/hw/ holds passing records only")
    if record.recipe_id is not None and not record.runs:
        problems.append("a recipe record lists its hardware runs (H...)")
    return problems


# == Service evidence (input of capture and record) ===================================================================


FixtureKind = Literal["fmt1", "fmt5", "idn", "unt", "errx", "lop", "stb", "tst", "lrn", "lrn0", "ermod", "erssp",
                      "spst", "corrst", "adj", "lrn62", "lrn63", "lrn81", "lrn90", "corrl", "dcorr", "corrdt",
                      "wgfmu_error", "wgfmu_warnings", "wgfmu_version"]
"""Kinds of the golden fixture format (``tests/support/flex_fixtures.py``); ``lrn`` is the type 31 settings answer,
``lrn0`` the type 0 output switch answer (``CN[chnum[,chnum ...]]`` or ``CL``, PG p447 (4-129))."""


class CapturedExchange(StrictModel):
    """One instrument answer as the driver parsers read it: fixture ``kind``, ``command``, ``response`` (no CR/LF;
    with ``terminator: comma`` the trailing comma stays), the parsed ``expect`` or one ``points`` entry per data
    element (``<status> <channel> <type> <12 digits>``); ``problem`` when the parser rejected the answer."""

    kind: FixtureKind
    command: str
    response: str
    terminator: Literal["crlf", "comma"] | None = None
    expect: JsonValue = None
    points: list[str] = Field(default_factory=list)
    problem: str | None = None


class RunFacts(StrictModel):
    """What a record or a capture reads from one archived run: the manifest and the sha256 of its file as stored,
    the run folder, the analysis results, the quality report, the instrument answers and timings of its audit
    (record field -> seconds) and the files whose sha256 no longer matches the manifest."""

    manifest: RunManifest
    manifest_sha256: Sha256Hex
    folder: str
    analyses: list[ExtractionResult] = Field(default_factory=list)
    quality: QualityReport | None = None
    exchanges: list[CapturedExchange] = Field(default_factory=list)
    timings: dict[str, float] = Field(default_factory=dict)
    changed_files: list[str] = Field(default_factory=list)


class ProbeFacts(StrictModel):
    """A probe record (``work/bringup/probe-<UTC>.json``), the sha256 of its file and its answers parsed."""

    path: str
    report: ProbeReport
    sha256: Sha256Hex
    exchanges: list[CapturedExchange] = Field(default_factory=list)


class RecipeFacts(StrictModel):
    """The current recipe file: version, raw file digest and definition digest."""

    recipe_id: RecipeId
    version: int
    file_sha256: Sha256Hex
    definition_sha256: Sha256Hex
    status: str


# == Results of b1500 bringup status | capture | record ===============================================================


RecordItemState = Literal["reviewed", "draft", "missing"]
StageStateName = Literal["signed", "signed_with_exceptions", "rehearsed", "review", "in_progress", "open",
                         "no_stage_file"]


class StageRecordItem(StrictModel):
    """One record a stage needs (``recipe_id`` ``None``: the stage record), its state and file."""

    recipe_id: RecipeId | None = None
    state: RecordItemState
    path: str | None = None


class StageProgress(StrictModel):
    """One stage of ``b1500 bringup status``: ``signed`` (every record reviewed and every step passed),
    ``signed_with_exceptions`` (every record reviewed, every step passed but the owner-accepted exceptions named in
    ``exceptions``), ``rehearsed`` (the simulator: every rehearsable step passed or accepted; never signs), ``review``
    (every record drafted), ``in_progress``, ``open`` or ``no_stage_file``; the passed and required steps of the stage
    (an accepted exception is required and never passed)."""

    stage: StageId
    title: str
    file: str | None = None
    state: StageStateName
    records: list[StageRecordItem] = Field(default_factory=list)
    steps_done: int = 0
    steps_total: int = 0
    exceptions: list[StepId] = Field(default_factory=list)


class BringupStatus(ResultEnvelope):
    """Result of ``b1500 bringup status``: every stage in order, the next stage (``None`` when all are signed, signed
    with exceptions or rehearsed), the ledger's next step, the end steps an earlier session owes, records found and
    notes."""

    stages: list[StageProgress] = Field(default_factory=list)
    next_stage: StageId | None = None
    next_step: StepId | None = None
    owed: list[StepId] = Field(default_factory=list)
    ledger: str | None = None
    reviewed: list[str] = Field(default_factory=list)
    drafts: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class CapturedFixture(StrictModel):
    """One fixture file of ``b1500 bringup capture`` (``parsed`` false: rejected, written to ``unparsed/``)."""

    path: str
    kind: FixtureKind
    command: str
    source: str
    parsed: bool = True


class CaptureReport(ResultEnvelope):
    """Result of ``b1500 bringup capture``: the fixture files written and the answers left out."""

    written: list[CapturedFixture] = Field(default_factory=list)
    skipped: list[str] = Field(default_factory=list)
    folder: str | None = None


class RecordDraft(ResultEnvelope):
    """Result of ``b1500 bringup record``: the draft written (``path``), the record and what the reviewer must do."""

    stage: StageId | None = None
    path: str | None = None
    record: ValidationRecord | None = None
    notes: list[str] = Field(default_factory=list)


class AcceptedException(StrictModel):
    """A deferred stage step that can never pass and that the owner accepted (``validation/hw/exceptions/<step>.yaml``,
    written by the human only). It counts only while the file is named after ``step``, the step can be deferred, its
    latest ledger entry is the deferral (or a reviewed record of its stage lists it as deferred) and it has not passed
    since. The step never counts as passed: its stage is ``signed_with_exceptions``, never ``signed``, and its recipes
    keep their status."""

    step: StepId
    reason: NonBlankStr
    accepted_by: NonBlankStr
    accepted_on: dt.date

    def describe(self) -> str:
        """``<step> accepted by <name> on <date> (<reason>)``: how status notes and records name the exception."""
        return (f"{self.step} accepted by {self.accepted_by.strip()} on {self.accepted_on.isoformat()} "
                f"({self.reason.strip()})")


# == Results of b1500 bringup next | done | check ======================================================================


class StepView(StrictModel):
    """One step as ``next`` and ``done`` show it: id, group, who, kind on this backend, state (``failed``: the last
    entry failed; ``reconfirm``: asked again after a break; ``owed``: an end step an earlier session lacks), the
    text, the expected values of the checks it feeds, the pass rule, the exact ``done`` line, the abort route and
    the runbooks of a failure."""

    id: StepId
    group: str
    who: StepWho
    verify: EffectiveKind
    state: Literal["open", "failed", "reconfirm", "owed"]
    text: str
    expected: list[str] = Field(default_factory=list)
    rule: str = ""
    done: str = ""
    abort: list[str] = Field(default_factory=list)
    on_fail: list[RunbookId] = Field(default_factory=list)
    last_reason: str | None = None


class NextStep(ResultEnvelope):
    """Result of ``b1500 bringup next`` (read-only): the next step (``None`` when nothing is open), the steps to
    confirm again, the owed end steps, the review steps still open, the passed steps per group and notes."""

    ledger: str | None = None
    step: StepView | None = None
    reconfirm: list[StepId] = Field(default_factory=list)
    owed: list[StepId] = Field(default_factory=list)
    awaiting_review: list[StepId] = Field(default_factory=list)
    progress: dict[str, str] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)


class StepDone(ResultEnvelope):
    """Result of ``b1500 bringup done STEP``: the entry appended (``recorded``) or why nothing was written
    (``status: refused``), and the next step."""

    ledger: str | None = None
    recorded: bool = False
    entry: LedgerEntry | None = None
    next: StepView | None = None
    notes: list[str] = Field(default_factory=list)

    @property
    def recorded_steps(self) -> list[str]:
        """The step this call recorded (the ``tool_call`` audit event names it)."""
        return [self.entry.step] if self.entry is not None else []

    @property
    def recorded_seqs(self) -> list[int]:
        """The ledger ``seq`` of that entry (the audit event pairs entry and call by it)."""
        return [self.entry.seq] if self.entry is not None else []


class LedgerGap(StrictModel):
    """A gap ``b1500 bringup check`` found: a step without a passing entry, a damaged ledger (``step`` ``-``) or an
    end step an earlier session owes (``owed``)."""

    step: str
    reason: str
    owed: bool = False


class LedgerCheck(ResultEnvelope):
    """Result of ``b1500 bringup check``: the scope (a stage, ``all`` or ``recorded``), the entries read, the gaps
    (``ok`` iff none) and notes."""

    ledger: str | None = None
    scope: str = "recorded"
    entries: int = 0
    gaps: list[LedgerGap] = Field(default_factory=list)
    progress: dict[str, str] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)
