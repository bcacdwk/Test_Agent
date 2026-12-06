"""The verifiers of ``b1500 bringup done``, one per ``VerifyKind`` plus ``refusal`` (a rehearsed record or capture).

Imports only ``service``, ``models`` and ``ledger``. A verifier returns ``(verdict, reason)`` and fills ``Ctx.ev`` with
the evidence it read (file digests as stored, never a model dump); it raises ``Refused`` when there is nothing to
verify (a missing option, a run that is not archived, a file that does not exist, a run that is already another
step's evidence, a probe record that is not the probe of this session, station and resource): then nothing is
recorded. Evidence that exists but does not hold is a ``fail``.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from xml.etree import ElementTree

import yaml
from pydantic import BaseModel, ValidationError

from b1500_test_agent.bringup.ledger import (
    accepted_exceptions,
    effective_kind,
    load_record,
    load_stage,
    record_needs,
)
from b1500_test_agent.fsio import sha256_file
from b1500_test_agent.models.common import Backend
from b1500_test_agent.models.policy import DutProfile, Policy
from b1500_test_agent.models.station import PinMap, Settings, StationProfile
from b1500_test_agent.models.validation import (
    BRINGUP_WORK_DIR,
    DEFAULT_STEP_OUTCOMES,
    DRAFTS_DIR,
    FIXTURES_DIR,
    VALIDATION_DIR,
    EvidenceItem,
    LedgerEntry,
    LedgerGap,
    ProbeFacts,
    StepsFile,
    StepSpec,
    reviewed_record_problems,
)
from b1500_test_agent.service import B1500Service
from b1500_test_agent.service import evidence as evidence_reader
from b1500_test_agent.service import runs as run_index
from b1500_test_agent.service.common import MAX_RUN_LIMIT

DEFAULT_OUTCOMES = DEFAULT_STEP_OUTCOMES
RUN_ID = re.compile(r"^[SH]\d{8}T\d{6}Z-[0-9a-f]{4}$")
OBSERVE = re.compile(r"^(?P<key>[a-z][a-z0-9_]{0,63})=(?P<value>.+)$", re.DOTALL)
GATE_SKIP = "hardware test:"
"""Prefix of the skip reason of the hardware gate (``tests/hardware/support.py``): such a skip is not a pass."""
CONFIG_MODELS: dict[str, type[BaseModel]] = {"settings": Settings, "station": StationProfile, "policy": Policy,
                                             "pinmap": PinMap, "dut": DutProfile}
CONFIG_KEYS = {"pinmap": "pinmaps", "dut": "duts"}
NAME_SUFFIXES = (".example.yaml", ".yaml", ".yml")
DoctorLines = Sequence[tuple[str, str, str]]
"""``b1500 doctor`` lines (name, PASS/INFO/WARN/FAIL, detail); the CLI runs the doctor (``devtools``)."""
ACTIVE_RUN = "a run is active"
"""Start of a station step's reason when its only cause is a running run (no fault; the lock and the in-flight
marker are the run's): the failure route then waits for the run instead of stopping it."""
ACTIVE_RUN_ROUTE = "a run is active: poll get_run until it ends; never stop a healthy run to close a session"
PROBE_AGAIN = ("probe again now (the step's `uv run b1500 doctor --probe` line), then record the step with --probe "
               "latest")
"""The end of every probe-record refusal: a probe step takes a probe of its own, taken for it."""


@dataclass(frozen=True)
class StepArgs:
    """The evidence options of ``b1500 bringup done``."""

    runs: tuple[str, ...] = ()
    probe: str | None = None
    drafts: tuple[str, ...] = ()
    fixtures: tuple[str, ...] = ()
    """One fixture folder of ``b1500 bringup capture`` per captured run or probe record."""
    observe: tuple[str, ...] = ()
    references: tuple[str, ...] = ()
    human: str | None = None
    by: str | None = None
    waive: bool = False
    """The human waives an end step an earlier session owes (their words; nothing is verified)."""
    defer: bool = False
    """The human defers a stage step of L2..L9 (their words; nothing is verified; the stage stays unsigned)."""


class Refused(Exception):
    """Nothing to verify: the step is not recorded."""


@dataclass
class Ctx:
    """One verification: the step, its effective kind and the evidence gathered so far."""

    service: B1500Service
    bundle: Any
    steps: StepsFile
    spec: StepSpec
    kind: str
    args: StepArgs
    doctor: Callable[[], DoctorLines] | None = None
    gaps: Callable[[], list[LedgerGap]] | None = None
    entries: Sequence[LedgerEntry] = ()
    """The ledger before this step."""
    since: datetime | None = None
    """When the current ledger session began (its first entry; this step's time when it opens the session): a probe
    record taken earlier or without a time is refused (``None``: every probe record is)."""
    ev: dict[str, Any] = field(default_factory=dict)

    @property
    def backend(self) -> Backend:
        return self.bundle.backend

    @property
    def repo(self) -> Path:
        return Path(self.bundle.paths.repo_root)

    def shown(self, path: Path) -> str:
        return self.bundle.paths.display(path)

    def add(self, key: str, item: Any) -> None:
        self.ev.setdefault(key, []).append(item)


Verdict = tuple[Literal["pass", "fail"], str]


def _resolve(ctx: Ctx, ref: str, *, under: Path | None, what: str) -> Path:
    """An existing file or folder named on the command line (relative to the repository root), inside ``under``."""
    path = Path(ref)
    path = (path if path.is_absolute() else ctx.repo / path).resolve()
    if under is not None:
        try:
            path.relative_to(under.resolve())
        except ValueError:
            raise Refused(f"{ref}: a {what} lies under {ctx.shown(under)}/") from None
    if not path.exists():
        raise Refused(f"{ref}: no such {what}")
    return path


def run_lookup(service: B1500Service, bundle: Any) -> Callable[[str], bool]:
    """Whether a recipe has a run (archived or running, any outcome) on this backend: the archive index read once
    per recipe. More matches than one listing holds, none of them of this backend, count as a run (the record is then
    asked for)."""
    known: dict[str, bool] = {}

    def ran(recipe_id: str) -> bool:
        if recipe_id not in known:
            listed = run_index.list_runs(service, bundle, recipe_id=recipe_id, status=None, since=None,
                                         limit=MAX_RUN_LIMIT)
            known[recipe_id] = (any(row.backend == bundle.backend for row in listed.runs)
                                or listed.total > len(listed.runs))
        return known[recipe_id]

    return ran


def _bringup_dir(ctx: Ctx) -> Path:
    return Path(ctx.bundle.paths.work_dir) / BRINGUP_WORK_DIR


def _runs(ctx: Ctx, run_ids: Sequence[str]) -> list[Any]:
    """The run facts (refused when an id is malformed or the run is not archived)."""
    bad = [r for r in run_ids if not RUN_ID.match(r)]
    if bad:
        raise Refused(f"not run ids: {', '.join(bad)} (S or H, UTC stamp, 4 hex)")
    facts = []
    for run_id in run_ids:
        try:
            facts.append(evidence_reader.run_facts(ctx.bundle, run_id))
        except Exception as exc:  # noqa: BLE001 - any unreadable run is refused with the reader's reason
            raise Refused(f"run {run_id}: {exc}") from None
    return facts


def _run_items(facts: Sequence[Any]) -> list[EvidenceItem]:
    """The evidence items of runs: each run id with the digest of its manifest file as stored."""
    return [EvidenceItem(ref=f.manifest.run_id, sha256=f.manifest_sha256) for f in facts]


def _same(have: Any, want: Any) -> bool:
    """A resolved parameter value equals a step's value (numbers to 1e-9 relative, lists item by item)."""
    if isinstance(want, list):
        return isinstance(have, list) and len(have) == len(want) and all(map(_same, have, want))
    numbers = (int, float)
    if isinstance(want, numbers) and not isinstance(want, bool):
        return isinstance(have, numbers) and not isinstance(have, bool) and math.isclose(have, want, rel_tol=1e-9)
    return bool(have == want)


def run_problems(facts: Any, spec: StepSpec, backend: Backend) -> list[str]:
    """Why an archived run is no evidence for ``spec`` on ``backend`` (empty: it is)."""
    manifest = facts.manifest
    run_id = manifest.run_id
    if manifest.backend != backend:
        wanted = "hardware runs (H...)" if backend == "visa" else "simulator runs (S...)"
        return [f"run {run_id} ran on backend {manifest.backend}: the {backend} ledger takes {wanted} only"]
    problems = []
    if manifest.recipe_id not in spec.recipes:
        problems.append(f"run {run_id} is a run of {manifest.recipe_id}; {spec.id} takes {', '.join(spec.recipes)}")
    if spec.pin_map is not None and manifest.plan.request.pin_map != spec.pin_map:
        problems.append(f"run {run_id} ran on pin map {manifest.plan.request.pin_map}; {spec.id} runs on "
                        f"{spec.pin_map}")
    for name, want in spec.params.items():
        resolved = manifest.plan.resolved_params.get(name)
        have = resolved.value if resolved is not None else None
        if not _same(have, want):
            problems.append(f"run {run_id} ran with {name} = {have!r}; {spec.id} needs {name} = {want!r}")
    outcomes = spec.outcomes or DEFAULT_OUTCOMES
    if manifest.outcome not in outcomes:
        problems.append(f"run {run_id} ended {manifest.outcome}; {spec.id} needs {' or '.join(outcomes)}")
    if facts.changed_files:
        problems.append(f"run {run_id}: files changed since the run ({', '.join(facts.changed_files)})")
    cleanup = manifest.cleanup
    if manifest.outcome != "running":
        expected = "lop" if backend == "visa" else "sim_state"
        if cleanup is None:
            problems.append(f"run {run_id}: no cleanup report")
        elif cleanup.verified != expected or cleanup.latched_fault:
            problems.append(f"run {run_id}: cleanup verified {cleanup.verified!r}, fault latched "
                            f"{cleanup.latched_fault} (needs {expected!r}, no fault)")
        elif backend == "visa":
            control = cleanup.positive_control
            if control is not None and not control.ok:
                problems.append(f"run {run_id}: the LOP? positive control failed ({control.detail or control.codes})")
            elif control is None and manifest.status_counts and manifest.outcome != "aborted":
                problems.append(f"run {run_id}: measured values without a LOP? positive control")
    if manifest.quality_verdict == "untrusted":
        problems.append(f"run {run_id}: quality untrusted (skill b1500-debug before it counts)")
    return problems


def _latest_passes(ctx: Ctx) -> dict[str, LedgerEntry]:
    latest: dict[str, LedgerEntry] = {}
    for entry in ctx.entries:
        latest[entry.step] = entry
    return {step: entry for step, entry in latest.items() if entry.verdict == "pass"}


def _reused(ctx: Ctx, run_ids: Sequence[str]) -> None:
    """Refuse a run that is already evidence of another step (its latest passing entry), unless the step declares
    ``reuse``: one run is the evidence of one step."""
    if ctx.spec.reuse:
        return
    for step, entry in _latest_passes(ctx).items():
        taken = sorted({r.ref for r in entry.evidence.runs} & set(run_ids))
        if step != ctx.spec.id and taken:
            raise Refused(f"run {', '.join(taken)} is already the evidence of {step}: {ctx.spec.id} takes runs of its "
                          "own (run the step's plan; one run is the evidence of one step)")


def verify_run(ctx: Ctx) -> Verdict:
    if not ctx.args.runs:
        raise Refused(f"give the runs: --run RUN_ID (repeatable; recipes {', '.join(ctx.spec.recipes)})")
    facts = _runs(ctx, ctx.args.runs)
    _reused(ctx, ctx.args.runs)
    ctx.ev["runs"] = _run_items(facts)
    problems = [p for f in facts for p in run_problems(f, ctx.spec, ctx.backend)]
    found = {f.manifest.recipe_id for f in facts}
    missing = [r for r in ctx.spec.required_recipes if r not in found]
    if missing:
        problems.append(f"no run of {', '.join(missing)} among the runs given")
    for group in ctx.spec.outcomes_required:
        if not any(f.manifest.outcome in group for f in facts):
            problems.append(f"no run ended {' or '.join(group)} among the runs given ({ctx.spec.id} needs one: the "
                            "drill it records)")
    if problems:
        return "fail", "; ".join(problems)
    return "pass", f"{len(facts)} run(s) verified: " + ", ".join(f"{f.manifest.run_id} {f.manifest.recipe_id} "
                                                                 f"{f.manifest.outcome}" for f in facts)


def verify_probe(ctx: Ctx) -> Verdict:
    if not ctx.args.probe:
        raise Refused("give the probe record: --probe latest (or a probe-<UTC>.json name)")
    try:
        facts = evidence_reader.probe_facts(ctx.bundle, ctx.args.probe)
    except Exception as exc:  # noqa: BLE001 - no probe record: refused with the reader's reason
        raise Refused(str(exc)) from None
    report = facts.report
    ctx.ev["probe"] = EvidenceItem(ref=facts.path, sha256=facts.sha256)
    failed = [c.name for c in report.checks if c.status == "FAIL"]
    if report.backend != ctx.backend:
        return "fail", f"{facts.path} is a probe on backend {report.backend}, not {ctx.backend}"
    stale = _probe_refusal(ctx, facts)
    if stale is not None:
        raise Refused(f"{stale}; {PROBE_AGAIN}")
    warned = [c.name for c in report.checks if c.status == "WARN"]
    expected = _before_adoption(ctx) if failed == ["inventory"] else None
    if expected is not None:
        return "pass", (f"{facts.path}: inventory FAIL expected before the station is adopted ({expected}); no other "
                        "FAIL")
    if failed or not report.ok:
        return "fail", f"{facts.path}: FAIL lines {', '.join(failed) or '(probe not ok)'}"
    return "pass", f"{facts.path}: no FAIL ({len(report.checks)} lines" + (
        f"; WARN {', '.join(warned)})" if warned else ")")


def _probe_refusal(ctx: Ctx, facts: ProbeFacts) -> str | None:
    """Why a probe record is not the probe of this step (``None``: it is): another probe step's evidence, taken before
    the current ledger session began (or without a time), with another station file than the one configured now (a
    probe before a station adoption evidences no later step) or, on backend visa, of another VISA resource."""
    for entry in ctx.entries:
        used = entry.evidence.probe
        if (entry.verdict == "pass" and entry.verify == "probe" and entry.step != ctx.spec.id and used is not None
                and (used.ref == facts.path or used.sha256 == facts.sha256)):
            return f"{facts.path} is already the evidence of {entry.step}: {ctx.spec.id} takes a probe of its own"
    report = facts.report
    if report.taken_at is None:
        return f"{facts.path} records no probe time"
    if ctx.since is None or report.taken_at < ctx.since:
        began = _utc(ctx.since) if ctx.since is not None else "unknown"
        return f"{facts.path} was taken {_utc(report.taken_at)}, before this ledger session began ({began})"
    try:
        station: str | None = ctx.bundle.sha256("station")
    except KeyError:
        station = None
    if report.station_sha256 is None:
        return f"{facts.path} records no station file digest"
    if report.station_sha256 != station:
        return (f"{facts.path} probed station file {report.station_sha256[:12]}, the station file is now "
                f"{(station or 'missing')[:12]} (changed or adopted since)")
    configured = ctx.bundle.settings.visa.resource
    if ctx.backend == "visa" and report.resource != configured:
        return f"{facts.path} probed {report.resource}, the configured VISA resource is {configured}"
    return None


def _utc(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _before_adoption(ctx: Ctx) -> str | None:
    """Why an ``inventory`` FAIL is expected for this probe step, or ``None``: the step comes before its stage's
    station adoption (a ``config`` step adopting ``station``) and no step adopting the station has a passing entry
    yet: the committed example the configuration started from may list other modules than the instrument; the
    proposal fits it and the probe after the adoption checks the inventory."""
    specs = ctx.steps.stages.get(ctx.spec.group, [])
    if ctx.spec not in specs:
        return None
    after = specs[specs.index(ctx.spec) + 1:]
    adoption = next((s for s in after if s.verify == "config" and "station" in s.config
                     and effective_kind(s, ctx.backend) is not None), None)
    passes = _latest_passes(ctx)
    if adoption is None or any(s.verify == "config" and "station" in s.config and s.id in passes
                               for s in ctx.steps.all()):
        return None
    proposal = next((s.id for s in specs if s.verify == "proposal" and "station" in s.config), "the proposal")
    check = next((s.id for s in after[after.index(adoption) + 1:] if s.verify == "probe" and "inventory" in s.feeds),
                 "the next probe")
    return f"{proposal} proposes it, {adoption.id} adopts it, {check} checks the inventory"


def _config_kind(ctx: Ctx, path: Path) -> tuple[str, str]:
    """``(kind, config key)`` of a configuration file among the step's ``config`` kinds (``Refused`` when it is not
    YAML, ``ValueError`` with the validation message when it is none of them)."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise Refused(f"{ctx.shown(path)} is not readable YAML ({type(exc).__name__})") from None
    messages = [] if isinstance(data, dict) else ["the top level must be a mapping"]
    for kind in ctx.spec.config if isinstance(data, dict) else []:
        name = data.get("name") if isinstance(data.get("name"), str) and data.get("name") else next(
            (path.name[:-len(s)] for s in NAME_SUFFIXES if path.name.endswith(s)), path.stem)
        candidate = {**data, "name": name} if kind in CONFIG_KEYS else data
        try:
            CONFIG_MODELS[kind].model_validate(candidate)
        except ValidationError as exc:
            messages.append(f"not a {kind}: {exc.errors()[0]['msg']}")
            continue
        return kind, f"{CONFIG_KEYS[kind]}/{name}" if kind in CONFIG_KEYS else kind
    raise ValueError(f"{ctx.shown(path)}: " + "; ".join(messages))


def _normalized(text: str) -> str:
    return text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")


def verify_proposal(ctx: Ctx) -> Verdict:
    if not ctx.args.drafts:
        raise Refused(f"give the proposal files: --draft work/bringup/<FILE>.yaml ({', '.join(ctx.spec.config)})")
    paths = [_resolve(ctx, ref, under=_bringup_dir(ctx), what="proposal file") for ref in ctx.args.drafts]
    problems, kinds = [], set()
    for path in paths:
        ctx.add("drafts", EvidenceItem(ref=ctx.shown(path), sha256=sha256_file(path)))
        try:
            kinds.add(_config_kind(ctx, path)[0])
        except ValueError as exc:
            problems.append(str(exc))
    missing = [k for k in ctx.spec.config if k not in kinds]
    if missing:
        problems.append(f"no {', '.join(missing)} proposal among the files")
    return ("fail", "; ".join(problems)) if problems else ("pass", (f"{len(paths)} schema-valid proposal(s): "
                                                           f"{', '.join(sorted(kinds))}"))


def verify_config(ctx: Ctx) -> Verdict:
    paths = [_resolve(ctx, ref, under=None, what="file") for ref in ctx.args.drafts]
    adopted: list[tuple[Path, str, str]] = []
    problems = []
    for path in paths:
        try:
            kind, key = _config_kind(ctx, path)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        adopted.append((path, kind, key))
    named = {kind for _path, kind, _key in adopted}
    missing = [k for k in ctx.spec.config if k in CONFIG_KEYS and k not in named]
    if missing and not problems:
        raise Refused(f"name the adopted {' and '.join(missing)} file(s): --draft FILE (the proposal or example "
                      "adopted after the human's review)")
    report = ctx.service.config.check()
    if not report.ok:
        problems.append("config check: " + "; ".join(p.message for p in report.problems[:3]))
    files = ctx.bundle.files
    for path, _kind, key in adopted:
        ctx.add("drafts", EvidenceItem(ref=ctx.shown(path), sha256=sha256_file(path)))
        problems += _adopted_problems(ctx, key, files.get(key), path)
    for kind in ctx.spec.config:
        if kind not in CONFIG_KEYS and kind not in named:
            problems += _adopted_problems(ctx, kind, files.get(kind), None)
    if problems:
        return "fail", "; ".join(problems)
    return "pass", "adopted: " + ", ".join(item.ref for item in ctx.ev.get("config", []))


def _adopted_problems(ctx: Ctx, key: str, used: Any, source: Path | None) -> list[str]:
    if used is None:
        return [f"{key} is not in the configuration (not adopted)"]
    ctx.add("config", EvidenceItem(ref=key, sha256=used.sha256))
    if ctx.backend == "visa" and used.source not in ("local", "override"):
        return [(f"{key} comes from {used.source} ({used.path}), not config/local: adopt it after the human's "
                "review (`uv run b1500 config adopt FILE --as KIND`; an agent adds --by NAME)")]
    if source is None:
        return []
    local = Path(used.path) if Path(used.path).is_absolute() else ctx.repo / used.path
    try:
        same = _normalized(local.read_text(encoding="utf-8")) == _normalized(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        same = False
    return [] if same else [f"{used.path} differs from {ctx.shown(source)} (adopt the reviewed file again)"]


def verify_record(ctx: Ctx) -> Verdict:
    if not ctx.args.drafts:
        raise Refused("give the draft records: --draft work/bringup/records/<DRAFT>.yaml (repeatable)")
    folder = _bringup_dir(ctx) / DRAFTS_DIR
    paths = [_resolve(ctx, ref, under=folder, what="draft record") for ref in ctx.args.drafts]
    front = load_stage(ctx.repo, ctx.spec.group)[1]
    keys = {k or f"stage-{ctx.spec.group.lower()}" for k in front.record_keys()} if front else set()
    problems, notes = [], []
    for path in paths:
        ctx.add("drafts", EvidenceItem(ref=ctx.shown(path), sha256=sha256_file(path)))
        try:
            record = load_record(path)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        ctx.add("facts", f"record {record.key}")
        if record.stage != ctx.spec.group or record.key not in keys:
            problems.append(f"{path.name}: a {record.stage} {record.key} record; stage {ctx.spec.group} records "
                            f"{', '.join(sorted(keys))}")
        elif record.result == "fail":
            problems.append(f"{path.name}: result fail (the stage is repeated, the record is not moved)")
        elif not record.result:
            notes.append(f"{record.key} undecided (the reviewer judges)")
    if problems:
        return "fail", "; ".join(problems)
    return "pass", f"{len(paths)} draft record(s)" + (f"; {'; '.join(notes)}" if notes else "")


def verify_capture(ctx: Ctx) -> Verdict:
    """Fixture folders of ``b1500 bringup capture``: one per run or probe record given (``work/bringup/fixtures/<run
    id or probe stem>``), every file written by the capture, the runs valid evidence of the step's recipes and every
    required recipe captured."""
    if not ctx.args.fixtures or not (ctx.args.runs or ctx.args.probe):
        raise Refused("give the capture: --run H... (or --probe latest) and --fixtures work/bringup/fixtures/<name>, "
                      "one --fixtures per captured run or probe record")
    root = _bringup_dir(ctx) / FIXTURES_DIR
    folders = [_resolve(ctx, ref, under=root, what="fixture folder") for ref in ctx.args.fixtures]
    tags: set[str] = set()
    problems: list[str] = []
    if ctx.args.runs:
        facts = _runs(ctx, ctx.args.runs)
        ctx.ev["runs"] = _run_items(facts)
        problems += [p for f in facts for p in run_problems(f, ctx.spec, ctx.backend)]
        tags |= {f.manifest.run_id for f in facts}
        missing = [r for r in ctx.spec.required_recipes if r not in {f.manifest.recipe_id for f in facts}]
        if missing:
            problems.append(f"no run of {', '.join(missing)} among the captured runs")
    if ctx.args.probe:
        try:
            probe = evidence_reader.probe_facts(ctx.bundle, ctx.args.probe)
        except Exception as exc:  # noqa: BLE001 - no probe record: refused with the reader's reason
            raise Refused(str(exc)) from None
        ctx.ev["probe"] = EvidenceItem(ref=probe.path, sha256=probe.sha256)
        tags.add(Path(probe.path).stem)
    ctx.ev["fixtures"] = [EvidenceItem(ref=ctx.shown(f), sha256=_folder_sha(f)) for f in folders]
    names = [folder.name for folder in folders]
    for folder in folders:
        files = sorted(p for p in folder.rglob("*.txt") if p.is_file())
        if folder.name not in tags:
            problems.append(f"{ctx.shown(folder)} is not the fixture folder of {', '.join(sorted(tags))}")
        if not files:
            problems.append(f"{ctx.shown(folder)} holds no fixture file")
        stray = [p.name for p in files if not p.read_text(encoding="utf-8").startswith("# source: hardware capture")]
        if stray:
            problems.append(f"not written by `uv run b1500 bringup capture`: {', '.join(stray[:5])}")
    uncaptured = sorted(tags - set(names))
    if uncaptured:
        problems.append(f"no fixture folder of {', '.join(uncaptured)} (one --fixtures per run or probe record)")
    if problems:
        return "fail", "; ".join(problems)
    count = sum(1 for folder in folders for p in folder.rglob("*.txt") if p.is_file())
    return "pass", f"{count} fixture file(s) in {', '.join(ctx.shown(f) for f in folders)}"


def _folder_sha(folder: Path) -> str:
    lines = [f"{p.relative_to(folder).as_posix()}:{sha256_file(p)}" for p in sorted(folder.rglob("*")) if p.is_file()]
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def verify_observation(ctx: Ctx) -> Verdict:
    return "pass", "observed: " + ", ".join(f"{k}={v}" for k, v in _observed(ctx.args).items())


def _observed(args: StepArgs) -> dict[str, str]:
    return {m["key"]: m["value"].strip() for item in args.observe if (m := OBSERVE.match(item.strip()))}


def verify_hw_suite(ctx: Ctx) -> Verdict:
    if len(ctx.args.drafts) != 1:
        raise Refused("give the JUnit file of the hardware tests: --draft work/bringup/hw-<UTC>.xml")
    path = _resolve(ctx, ctx.args.drafts[0], under=Path(ctx.bundle.paths.work_dir), what="JUnit file")
    ctx.add("drafts", EvidenceItem(ref=ctx.shown(path), sha256=sha256_file(path)))
    try:
        cases = list(ElementTree.parse(path).getroot().iter("testcase"))
    except (OSError, ElementTree.ParseError) as exc:
        return "fail", f"{path.name} is not a JUnit XML file ({type(exc).__name__})"
    failed = [c.get("name", "?") for c in cases if c.find("failure") is not None or c.find("error") is not None]
    gated = [c.get("name", "?") for c in cases if (s := c.find("skipped")) is not None
             and (s.get("message") or "").removeprefix("Skipped: ").startswith(GATE_SKIP)]
    skipped = sum(c.find("skipped") is not None for c in cases)
    problems = []
    if not cases:
        problems.append(f"{path.name} lists no test")
    if failed:
        problems.append(f"{len(failed)} failed: {', '.join(failed[:5])}")
    if gated:
        problems.append(f"{len(gated)} skipped by the gate (B1500_HW=1 and backend visa needed): HARDWARE SUITE NOT "
                        "RUN")
    if problems:
        return "fail", f"{path.name}: " + "; ".join(problems)
    return "pass", f"{path.name}: {len(cases)} test(s), {skipped} skipped (no record yet), none failed"


def verify_confirm(ctx: Ctx) -> Verdict:
    return "pass", f"the human's words ({ctx.args.by})"


def verify_review(ctx: Ctx) -> Verdict:
    front = load_stage(ctx.repo, ctx.spec.group)[1]
    if front is None:
        return "fail", f"stage {ctx.spec.group} has no readable stage file"
    folder = ctx.repo.joinpath(*VALIDATION_DIR)
    problems = []
    specs, ran = ctx.steps.stages.get(ctx.spec.group, []), run_lookup(ctx.service, ctx.bundle)
    excepted = frozenset(accepted_exceptions(ctx.repo, ctx.steps, ctx.entries))
    keys, optional, accepted = record_needs(front, specs, ran, excepted)
    for key in keys:
        name = f"{key or 'stage-' + ctx.spec.group.lower()}.yaml"
        path = folder / name
        if not path.is_file():
            problems.append(f"validation/hw/{name} missing")
            continue
        ctx.add("drafts", EvidenceItem(ref=ctx.shown(path), sha256=sha256_file(path)))
        try:
            record = load_record(path)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        problems += [f"{name}: {p}" for p in reviewed_record_problems(record, name)]
    if problems:
        return "fail", "; ".join(problems)
    return "pass", f"{len(keys)} reviewed record(s) in validation/hw/" + (
        f"; no record needed for {', '.join(optional)} (optional, no run)" if optional else "") + (
        f"; no record needed for {', '.join(accepted)} (only owner-accepted exceptions need it, no run)"
        if accepted else "")


def verify_station(ctx: Ctx) -> Verdict:
    """``station_status`` clean; a running run with nothing else wrong (its lock and in-flight marker are the run's)
    fails with a reason starting ``ACTIVE_RUN``."""
    status = ctx.service.station_status(refresh=False)
    problems = []
    active = status.active_run
    holder = status.lock_holder
    if status.fault is not None:
        problems.append(f"fault latched: {status.fault.reason}")
    if active is not None:
        problems.append(f"run {active.run_id} still running")
    if holder is not None and (active is None or holder.pid != active.pid):
        problems.append(f"lock held by pid {holder.pid} ({holder.adapter})")
    if status.inflight_marker and active is None:
        problems.append("in-flight marker present (the next transaction recovers it)")
    if not problems and not status.ok:
        problems.append(f"station_status {status.status}: {status.message[:200]}")
    ctx.add("facts", "station: " + ("; ".join(problems) or "no fault, no lock holder, no running run"))
    if active is not None and len(problems) == 1:
        return "fail", f"{ACTIVE_RUN}: run {active.run_id} still running (no fault)"
    return ("fail", "; ".join(problems)) if problems else ("pass", "station_status clean")


def verify_doctor(ctx: Ctx) -> Verdict:
    if ctx.doctor is None:
        raise Refused("this step runs `uv run b1500 doctor`: record it with `uv run b1500 bringup done`")
    lines = list(ctx.doctor())
    failed = [name for name, status, _detail in lines if status == "FAIL"]
    warned = [name for name, status, _detail in lines if status == "WARN"]
    ctx.add("facts", f"doctor: {len(lines)} checks, FAIL {', '.join(failed) or 'none'}, WARN "
                     f"{', '.join(warned) or 'none'}")
    statuses = {name: status for name, status, _detail in lines}
    accepted = ("PASS", "INFO") if ctx.backend == "sim" else ("PASS",)
    unmet = [f"{name} {statuses.get(name, 'missing')}" for name in ctx.spec.must_pass
             if statuses.get(name) not in accepted]
    if failed or unmet:
        return "fail", "doctor: " + "; ".join([f"FAIL {', '.join(failed)}" if failed else "",
                                                f"must PASS: {', '.join(unmet)}" if unmet else ""]).strip("; ")
    return "pass", f"doctor without FAIL ({len(lines)} checks)"


def verify_ledger(ctx: Ctx) -> Verdict:
    """``check`` without a gap; an end step an earlier session owes from this one on is no gap here: the end being
    recorded settles it."""
    if ctx.gaps is None:
        raise Refused("this step runs `uv run b1500 bringup check`: record it with `uv run b1500 bringup done`")
    ends = [s.id for s in ctx.steps.session_end]
    ahead = set(ends[ends.index(ctx.spec.id):]) if ctx.spec.id in ends else set()
    gaps = [g for g in ctx.gaps() if not (g.owed and g.step in ahead)]
    if gaps:
        return "fail", f"{len(gaps)} gap(s): " + "; ".join(f"{g.step}: {g.reason}" for g in gaps[:5])
    return "pass", "`uv run b1500 bringup check`: no gap"


def verify_refusal(ctx: Ctx) -> Verdict:
    if ctx.args.runs:
        facts = _runs(ctx, ctx.args.runs)
        ctx.ev["runs"] = _run_items(facts)
        wrong = [f.manifest.run_id for f in facts if f.manifest.backend != ctx.backend]
        if wrong:
            return "fail", f"runs of another backend: {', '.join(wrong)}"
    return "pass", ("rehearsed: on hardware this step drafts records or captures fixtures; the simulator refuses "
                    "both by design")


VERIFIERS: dict[str, Callable[[Ctx], Verdict]] = {
    "run": verify_run, "probe": verify_probe, "config": verify_config, "proposal": verify_proposal,
    "record": verify_record, "capture": verify_capture, "observation": verify_observation,
    "hw_suite": verify_hw_suite, "confirm": verify_confirm, "review": verify_review, "station": verify_station,
    "doctor": verify_doctor, "ledger": verify_ledger, "refusal": verify_refusal,
}

