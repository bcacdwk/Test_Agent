"""Stage-file readers, ``steps.yaml``, the step ledger and ``State`` (the ledger read against the sequence).

Imports only ``models`` and ``fsio`` (the end of the package's chain). The ledger
``<data>/state/bringup/ledger-<backend>.jsonl`` holds one ``LedgerEntry`` per ``done`` call, appended under an
inter-process file lock and flushed to the disk before ``done`` reports it; a line that does not parse is reported
and nothing more is recorded until the human fixes the file. Sessions: session 0 is the deployment group ``D``; every
later session starts with ``R1``… and ends with ``E1``… (or after ``BREAK`` without an entry, then it owes the end
steps it lacks until they pass or the human waives them). On the hardware ledger the steps of a stage whose records are
all reviewed in ``validation/hw/`` count as passed (``signed_steps``): a lost ledger does not unsign it. A stage step of
L2..L9 the human deferred (latest entry ``deferred``) is cleared for the order but never passed: its stage stays
unsigned unless the owner accepted it as an exception (``accepted_exceptions``: a file ``validation/hw/exceptions/
<step>.yaml`` only the human writes); an accepted step closes its stage's review and stays never passed. A recipe that
has no run and that every step of its stage running it has optional or is accepted needs no record
(``needed_record_keys``).
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import filelock
import yaml
from pydantic import ValidationError

from b1500_test_agent.fsio import read_bytes
from b1500_test_agent.models.common import Backend
from b1500_test_agent.models.validation import (
    EXCEPTIONS_DIR,
    LEDGER_DIR,
    STAGE_FILES_DIR,
    STAGE_RECORD_PREFIX,
    STEPS_FILE,
    VALIDATION_DIR,
    AcceptedException,
    EffectiveKind,
    LedgerEntry,
    StageFrontmatter,
    StepsFile,
    StepSpec,
    ValidationRecord,
    reviewed_record_problems,
    stage_file_name,
    step_group,
)

NEVER_DEFERRED: frozenset[str] = frozenset({"S0", "L0", "L1", "L10"})
"""Stages whose steps are never deferred (interlock, probe, zero and cleanup, stop drill; the handoff)."""
DRILL_OUTCOMES: frozenset[str] = frozenset({"cancelled", "aborted"})
"""A step whose ``outcomes`` or ``outcomes_required`` name one of these is a cancel or kill drill: never deferred."""
BREAK = timedelta(hours=12)
"""A session ends after this long without a ledger entry (a night; a long run during the day does not end it)."""
LOCK_TIMEOUT_S = 10.0

# == stage files and records ==========================================================================================


def frontmatter(text: str) -> Any:
    """The YAML frontmatter of a Markdown file (``None`` when it has none)."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    return None if end is None else yaml.safe_load("\n".join(lines[1:end]))


def load_stage(repo_root: Path, stage: str) -> tuple[Path, StageFrontmatter | None, str | None]:
    """``(path, frontmatter, problem)`` of the stage file (frontmatter ``None``: missing, or invalid with
    ``problem``)."""
    path = Path(repo_root).joinpath(*STAGE_FILES_DIR, stage_file_name(stage))
    if not path.is_file():
        return path, None, None
    try:
        return path, StageFrontmatter.model_validate(frontmatter(path.read_text(encoding="utf-8"))), None
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError) as exc:
        return path, None, f"{path.name}: unreadable stage frontmatter ({type(exc).__name__})"


def load_record(path: Path) -> ValidationRecord:
    """A record file (raises ``ValueError`` with the reason when it is not one)."""
    try:
        return ValidationRecord.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError) as exc:
        reason = exc.errors()[0]["msg"] if isinstance(exc, ValidationError) else type(exc).__name__
        raise ValueError(f"{path.name} is not a validation record: {reason}") from None


def stage_sections(text: str) -> dict[int, list[str]]:
    """The lines of each ``## N. Title`` section of a stage file."""
    sections: dict[int, list[str]] = {}
    current: list[str] | None = None
    for line in text.splitlines():
        match = re.match(r"^## (\d+)\. ", line)
        if match:
            current = sections.setdefault(int(match[1]), [])
        elif line.startswith("## "):
            current = None
        elif current is not None:
            current.append(line)
    return sections


def stage_items(text: str) -> dict[str, str]:
    """The numbered items of a stage file: ``P<n>`` (section 2) and ``A<n>`` (section 3) -> the item's text on one
    line (continuation lines are indented)."""
    items: dict[str, list[str]] = {}
    sections = stage_sections(text)
    for number, prefix in ((2, "P"), (3, "A")):
        current: str | None = None
        for line in sections.get(number, []):
            match = re.match(r"^(\d+)\.\s+(.*)$", line)
            if match:
                current = f"{prefix}{match[1]}"
                items[current] = [match[2].strip()]
            elif current is not None and line[:1].isspace() and line.strip():
                items[current].append(line.strip())
            else:
                current = None
    return {key: " ".join(parts) for key, parts in items.items()}


def load_steps(repo_root: Path) -> StepsFile:
    """``steps.yaml`` of the repository (raises ``ValueError`` with the reason)."""
    path = Path(repo_root).joinpath(*STEPS_FILE)
    name = "/".join(STEPS_FILE)
    try:
        return StepsFile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        raise ValueError(f"{name} is missing (it is committed with the repository)") from None
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ValueError(f"{name} is not readable YAML ({type(exc).__name__})") from None
    except ValidationError as exc:
        first = exc.errors()[0]
        raise ValueError(f"{name} does not validate: {'.'.join(map(str, first['loc']))}: {first['msg']} "
                         "(uv run b1500 dev lint-skills)") from None


# == the ledger =======================================================================================================


@dataclass
class Ledger:
    """The entries read in order up to the first line that is no entry ``seq`` = its line number (``problems``)."""

    path: Path
    entries: list[LedgerEntry]
    problems: list[str]


def ledger_path(bundle: Any) -> Path:
    return Path(bundle.paths.state_dir) / LEDGER_DIR / f"ledger-{bundle.backend}.jsonl"


def read_ledger(path: Path) -> Ledger:
    """The ledger at ``path``, split at ``\\n`` only: a quoted message may hold U+2028 or U+0085, which
    ``str.splitlines`` would cut a line at."""
    entries: list[LedgerEntry] = []
    if not path.is_file():
        return Ledger(path, entries, [])
    raw_lines = read_bytes(path).split(b"\n")
    if raw_lines and raw_lines[-1] == b"":
        raw_lines.pop()
    for number, raw in enumerate(raw_lines, 1):
        try:
            entry = LedgerEntry.model_validate(json.loads(raw.decode("utf-8")))
        except (ValueError, ValidationError) as exc:
            return Ledger(path, entries, [f"line {number} is not a ledger entry ({type(exc).__name__})"])
        if entry.seq != number:
            moved = f"line {number} ({entry.step}) holds entry #{entry.seq} (a line was removed or inserted before it)"
            return Ledger(path, entries, [moved])
        entries.append(entry)
    return Ledger(path, entries, [])


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """The ledger's inter-process lock ``<ledger>.lock`` (the operating system releases it when its holder dies);
    ``TimeoutError`` after ``LOCK_TIMEOUT_S`` when a live process holds it."""
    lock = filelock.FileLock(path.with_name(path.name + ".lock"), timeout=LOCK_TIMEOUT_S, fallback_to_soft=False)
    try:
        lock.acquire()
    except filelock.Timeout:
        raise TimeoutError(f"the ledger lock {path.name}.lock is held by another process") from None
    try:
        yield
    finally:
        lock.release()


def append_entry(path: Path, build: Callable[[int], LedgerEntry]) -> LedgerEntry:
    """Append the entry ``build(seq)`` returns, under the lock, flushed to the disk; ``ValueError`` (nothing
    written) on a damaged ledger."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _locked(path):
        ledger = read_ledger(path)
        if ledger.problems:
            raise ValueError(f"the ledger is damaged: {ledger.problems[0]}")
        entry = build(len(ledger.entries) + 1)
        line = json.dumps(entry.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))
        data = (line + "\n").encode("utf-8")
        if path.is_file() and path.stat().st_size:
            with path.open("rb") as existing:  # a complete last entry whose \n was cut off: close it first
                existing.seek(-1, os.SEEK_END)
                if existing.read(1) != b"\n":
                    data = b"\n" + data
        with path.open("ab") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    return entry


def unneeded_in_stage(recipe_id: str, specs: Sequence[StepSpec], excepted: Collection[str] = frozenset()) -> bool:
    """No step of the stage needs ``recipe_id``: every step that runs it (at least one) has it optional or is an
    owner-accepted exception (``excepted``: step ids)."""
    running = [s for s in specs if recipe_id in s.recipes]
    return bool(running) and all(recipe_id in s.optional or s.id in excepted for s in running)


def needed_record_keys(front: StageFrontmatter, specs: Sequence[StepSpec], ran: Callable[[str], bool],
                       excepted: Collection[str] = frozenset()) -> list[str | None]:
    """``front.record_keys()`` without a recipe that has no run (``ran``: the recipe has a run on this backend) and that
    no step of its stage (``specs``) needs (``unneeded_in_stage``; ``excepted``: the accepted exceptions): such a
    recipe needs no record to sign the stage. A recipe with a run always needs its record."""
    return [key for key in front.record_keys()
            if key is None or ran(key) or not unneeded_in_stage(key, specs, excepted)]


def record_needs(front: StageFrontmatter, specs: Sequence[StepSpec], ran: Callable[[str], bool],
                 excepted: Collection[str] = frozenset()) -> tuple[list[str | None], list[str], list[str]]:
    """``(needed, optional, accepted)``: the records the stage needs (``needed_record_keys`` with the accepted
    exceptions ``excepted``), the recipes that need none because every step running them has them optional (no run),
    and the recipes that need none only because the steps needing them are accepted exceptions (no run)."""
    needed = needed_record_keys(front, specs, ran, excepted)
    plain = needed_record_keys(front, specs, ran)
    return (needed, [k for k in front.record_keys() if k is not None and k not in plain],
            [k for k in plain if k is not None and k not in needed])


def defer_problem(spec: StepSpec, steps: StepsFile) -> str | None:
    """Why the human cannot defer ``spec`` (``None``: they can): only a stage step of L2..L9 that is neither the
    review step nor a cancel or kill drill."""
    if spec.group not in steps.stages or spec.group in NEVER_DEFERRED:
        return (f"only a stage step of L2..L9 can be deferred ({spec.id} is a step of "
                f"{spec.group if spec.group in steps.stages else 'group ' + spec.group}; S0, L0, L1, L10, D, R and E "
                "are never deferred)")
    if spec.is_review:
        return f"{spec.id} is the review step of {spec.group}: it is never deferred"
    if DRILL_OUTCOMES & {*spec.outcomes, *(o for group in spec.outcomes_required for o in group)}:
        return f"{spec.id} is a cancel or kill drill (a cancelled or aborted run): drills are never deferred"
    return None


def signed_steps(repo_root: Path, steps: StepsFile, ran: Callable[[str], bool],
                 excepted: Collection[str] = frozenset()) -> frozenset[str]:
    """The stage steps reviewed records stand for: for every stage whose every needed record (``needed_record_keys``
    with the accepted exceptions ``excepted``) is a valid reviewed record in ``validation/hw/``, the steps its records
    list as passed and the steps that come with or after the drafting."""
    folder = Path(repo_root).joinpath(*VALIDATION_DIR)
    found: set[str] = set()
    for stage, specs in steps.stages.items():
        front = load_stage(repo_root, stage)[1]
        if front is None:
            continue
        listed: set[str] = set()
        for key in needed_record_keys(front, specs, ran, excepted):
            name = f"{key or STAGE_RECORD_PREFIX + stage.lower()}.yaml"
            try:
                record = load_record(folder / name)
            except ValueError:
                break
            if reviewed_record_problems(record, name) or record.stage != stage:
                break
            listed |= {s.step for s in record.steps if s.verdict == "pass"}
        else:
            found |= listed | {s.id for s in specs if s.after_drafting}
    return frozenset(found)


def _reviewed_verdicts(repo_root: Path) -> dict[str, set[str]]:
    """Step id -> the verdicts the valid reviewed records in ``validation/hw/`` list for it."""
    folder = Path(repo_root).joinpath(*VALIDATION_DIR)
    verdicts: dict[str, set[str]] = {}
    for path in sorted(folder.glob("*.yaml")) if folder.is_dir() else []:
        try:
            record = load_record(path)
        except ValueError:
            continue
        if not reviewed_record_problems(record, path.name):
            for step in record.steps:
                verdicts.setdefault(step.step, set()).add(step.verdict)
    return verdicts


def read_exception(path: Path) -> AcceptedException | str:
    """One file of ``validation/hw/exceptions/``: the ``AcceptedException`` it holds when it is ``<step>.yaml`` named
    after its ``step``, else the problem (without the path)."""
    if path.suffix != ".yaml":
        return "an exception file is <step>.yaml"
    try:
        accepted = AcceptedException.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError) as exc:
        reason = exc.errors()[0]["msg"] if isinstance(exc, ValidationError) else type(exc).__name__
        return f"not an accepted exception (step, reason, accepted_by, accepted_on): {reason}"
    if path.name != f"{accepted.step}.yaml":
        return f"the exception of {accepted.step} is named {accepted.step}.yaml"
    return accepted


def accepted_exceptions(repo_root: Path, steps: StepsFile, entries: Iterable[LedgerEntry],
                        notes: list[str] | None = None) -> dict[str, AcceptedException]:
    """The owner-accepted exceptions that count (step id -> exception), from ``validation/hw/exceptions/*.yaml``
    against the ledger ``entries`` (the latest per step counts) and the reviewed records. A file counts when it is an
    ``AcceptedException`` named ``<step>.yaml`` (``read_exception``), the step can be deferred (``defer_problem``), its
    latest entry is the deferral or a reviewed record of its stage lists it as deferred, and it has not passed since.
    Every other file is added to ``notes`` with "(not counted)". Read only: nothing here writes an exception (the
    human does)."""
    folder = Path(repo_root).joinpath(*EXCEPTIONS_DIR)
    shown = "/".join(EXCEPTIONS_DIR)
    out: dict[str, AcceptedException] = {}
    if not folder.is_dir():
        return out
    sink = notes if notes is not None else []
    latest = {e.step: e for e in entries}
    recorded = _reviewed_verdicts(repo_root)
    for path in sorted(p for p in folder.iterdir() if p.is_file() and not p.name.startswith(".")):
        accepted = read_exception(path)
        if isinstance(accepted, str):
            sink.append(f"{shown}/{path.name}: {accepted} (not counted)")
            continue
        step = accepted.step
        spec = steps.get(step)
        entry = latest.get(step)
        verdicts = recorded.get(step, set())
        if spec is None:
            problem = f"{step} is not a step of steps.yaml"
        elif (why := defer_problem(spec, steps)) is not None:
            problem = why
        elif (entry is not None and entry.verdict == "pass") or (
                "pass" in verdicts and (entry is None or entry.verdict != "deferred")):
            problem = f"{step} has passed since: the exception is moot"
        elif not ((entry is not None and entry.verdict == "deferred") or "deferred" in verdicts):
            problem = (f"{step} is not deferred (its latest ledger entry is "
                       f"{entry.verdict if entry is not None else 'missing'} and no reviewed record lists it as "
                       "deferred): only a deferred step can be accepted")
        else:
            out[step] = accepted
            continue
        sink.append(f"{shown}/{path.name}: {problem} (not counted)")
    return out


# == the sequence =====================================================================================================


def effective_kind(spec: StepSpec, backend: Backend) -> EffectiveKind | None:
    """How ``done`` verifies ``spec`` on ``backend`` (``None``: not rehearsed on the simulator)."""
    if backend != "sim":
        return spec.verify
    return {"run_sim": spec.verify, "refusal": "refusal", "human_done": "confirm", "skip": None}[spec.rehearsal]


@dataclass
class State:
    """The ledger read against the sequence: latest entry per step overall and in the current session, the end steps
    owed by earlier sessions (step id -> UTC date of that session) and the steps reviewed records stand for."""

    steps: StepsFile
    backend: Backend
    entries: list[LedgerEntry]
    now: datetime
    signed: frozenset[str] = frozenset()
    excepted: frozenset[str] = frozenset()
    """Steps whose owner-accepted exception counts (``accepted_exceptions``): closed for the order and the review, never
    passed."""
    session_start: int = 0
    latest: dict[str, LedgerEntry] = field(default_factory=dict)
    session: dict[str, LedgerEntry] = field(default_factory=dict)
    owed: dict[str, str] = field(default_factory=dict)
    settling: frozenset[int] = frozenset()
    """Entries that settled an owed end step before their session had an entry of its own (they only close the
    earlier session)."""

    def __post_init__(self) -> None:
        ends = [s.id for s in self.steps.session_end if self.required(s)]
        need = set(ends)
        entries = self.entries
        owed: dict[str, str] = {}
        settling: set[int] = set()

        def close(begin: int, stop: int) -> None:  # entries[begin:stop] ended with a break: what end steps it lacks
            own = [entries[i] for i in range(begin, stop) if i not in settling]
            if not need or not any(step_group(e.step) != "D" for e in own):
                return
            passed = {e.step for e in own if e.verdict == "pass"}
            day = own[-1].ts.astimezone(UTC).date().isoformat()
            for step in ends:
                if step not in passed:
                    owed.setdefault(step, day)

        start = own = 0  # own: entries of the current session that are its own (no settling entry)
        for index, entry in enumerate(entries):
            if index and entry.ts - entries[index - 1].ts > BREAK:
                if start < index:
                    close(start, index)
                start, own = index, 0
            if entry.verdict == "pass" and entry.step in owed:
                del owed[entry.step]
                if not own:  # before the session's own entries: it closes the earlier session only
                    settling.add(index)
                    continue
            own += 1
            if need and entry.step in need and need <= {entries[i].step for i in range(start, index + 1)
                                                        if i not in settling and entries[i].verdict == "pass"}:
                start, own = index + 1, 0
        if entries and self.now - entries[-1].ts > BREAK:
            if start < len(entries):
                close(start, len(entries))
            start = len(entries)
        self.session_start = start
        self.owed = {step: owed[step] for step in ends if step in owed}
        self.settling = frozenset(settling)
        self.latest = {e.step: e for e in entries}
        self.session = {e.step: e for i, e in enumerate(entries[start:], start) if i not in settling}

    def required(self, spec: StepSpec) -> bool:
        return effective_kind(spec, self.backend) is not None

    def session_began(self) -> datetime:
        """When the current session began: its first entry, or ``now`` when the next entry opens it."""
        return self.entries[self.session_start].ts if self.session_start < len(self.entries) else self.now

    def passed(self, spec: StepSpec) -> bool:
        """The latest entry of ``spec`` passed, or reviewed records stand for it."""
        entry = self.latest.get(spec.id)
        return (entry is not None and entry.verdict == "pass") or spec.id in self.signed

    def deferred(self, spec: StepSpec) -> bool:
        """The latest entry of ``spec`` is the human's deferral (a later pass or fail replaces it)."""
        entry = self.latest.get(spec.id)
        return entry is not None and entry.verdict == "deferred" and spec.id not in self.signed

    def accepted(self, spec: StepSpec) -> bool:
        """Not passed and the owner accepted it as an exception (``excepted``)."""
        return spec.id in self.excepted and not self.passed(spec)

    def closed(self, spec: StepSpec) -> bool:
        """Passed or accepted: its stage's review can begin."""
        return self.passed(spec) or self.accepted(spec)

    def cleared(self, spec: StepSpec) -> bool:
        """Passed, deferred or accepted: the order walks past it."""
        return self.closed(spec) or self.deferred(spec)

    def deferred_steps(self) -> dict[str, list[str]]:
        """Stage -> its required steps whose latest entry is a deferral."""
        out: dict[str, list[str]] = {}
        for stage, specs in self.steps.stages.items():
            found = [s.id for s in specs if self.required(s) and self.deferred(s)]
            if found:
                out[stage] = found
        return out

    def passed_in_session(self, spec: StepSpec) -> bool:
        entry = self.session.get(spec.id)
        return entry is not None and entry.verdict == "pass"

    def open_deployment(self) -> list[StepSpec]:
        return [s for s in self.steps.deployment if self.required(s) and not self.passed(s)]

    def stage_open(self, stage: str, *, strict: bool = False) -> list[StepSpec]:
        """Required steps of ``stage`` not cleared (``strict``: neither passed nor accepted; a deferred step the owner
        has not accepted stays open), review step left out."""
        done = self.closed if strict else self.cleared
        return [s for s in self.steps.stages.get(stage, []) if self.required(s) and not s.is_review and not done(s)]

    def position(self) -> StepSpec | None:
        """The first stage step (review steps left out) whose latest entry neither passed nor is a deferral."""
        return next((opened[0] for stage in self.steps.stages if (opened := self.stage_open(stage))), None)

    def awaiting_review(self) -> list[str]:
        """Review steps of the stages whose other steps all passed or are accepted exceptions (a deferred step the
        owner has not accepted keeps the review closed)."""
        return [s.id for stage, specs in self.steps.stages.items() if not self.stage_open(stage, strict=True)
                for s in specs if s.is_review and self.required(s) and not self.passed(s)]

    def reconfirm(self, position: StepSpec | None) -> list[StepSpec]:
        """Steps of the current stage with ``reconfirm`` passed before this session and not in it."""
        if position is None:
            return []
        specs = self.steps.stages[position.group]
        before = specs[:specs.index(position)]
        return [s for s in before if s.reconfirm and self.required(s) and self.passed(s)
                and not self.passed_in_session(s)]

    def next(self) -> tuple[StepSpec | None, Literal["open", "failed", "reconfirm", "owed"]]:
        """The next step and why: open deployment steps, owed end steps (before the session's own entries), the end
        steps once one is recorded, the start steps, the steps to confirm again, then the first open stage step."""
        opened = self.open_deployment()
        if opened:
            return opened[0], self.state_of(opened[0])
        if self.owed and not self.session:
            return next(s for s in self.steps.session_end if s.id in self.owed), "owed"
        ending = any(step_group(step) == "E" for step in self.session)
        groups = (self.steps.session_end, self.steps.session_start) if ending else (self.steps.session_start,)
        for group in groups:
            for spec in group:
                if self.required(spec) and not self.passed_in_session(spec):
                    return spec, self.state_of(spec, session=True)
        position = self.position()
        again = self.reconfirm(position)
        if again:
            return again[0], "reconfirm"
        return position, self.state_of(position) if position is not None else "open"

    def state_of(self, spec: StepSpec, *, session: bool = False) -> Literal["open", "failed"]:
        entry = (self.session if session else self.latest).get(spec.id)
        return "failed" if entry is not None and entry.verdict == "fail" else "open"

    def progress(self) -> dict[str, str]:
        """Passed / required steps: ``D``, every stage (review step included), ``R`` and ``E`` of this session."""
        out = {"D": self._count(self.steps.deployment, self.passed)}
        out.update({stage: self._count(specs, self.passed) for stage, specs in self.steps.stages.items()})
        out["R"] = self._count(self.steps.session_start, self.passed_in_session)
        out["E"] = self._count(self.steps.session_end, self.passed_in_session)
        return out

    def _count(self, specs: Sequence[StepSpec], passed: Callable[[StepSpec], bool]) -> str:
        required = [s for s in specs if self.required(s)]
        return f"{sum(passed(s) for s in required)}/{len(required)}"

    def order_index(self, spec: StepSpec) -> tuple[int, int]:
        """Where a stage step stands in the sequence: (stage position, position in its stage)."""
        order = list(self.steps.stages)
        return order.index(spec.group), self.steps.stages[spec.group].index(spec)

    def order_problem(self, spec: StepSpec) -> str | None:
        """Why ``spec`` cannot be recorded yet (``None``: it can): the deployment, the earlier stages (each step passed
        or deferred) and the session start come first, and nothing after a step still to be confirmed again."""
        if spec.group == "D":
            return None
        opened = self.open_deployment()
        if opened:
            return (f"session 0 (deployment) is not complete: {', '.join(s.id for s in opened[:4])} first "
                    "(`uv run b1500 bringup next`)")
        if spec.group in ("R", "E") or spec.is_review:
            return None
        for stage in self.steps.stages:
            if stage == spec.group:
                break
            opened = self.stage_open(stage)
            if opened:
                return (f"stage {stage} is not complete ({', '.join(s.id for s in opened[:4])}"
                        f"{' ...' if len(opened) > 4 else ''}): its steps come first")
        start = [s.id for s in self.steps.session_start if self.required(s) and not self.passed_in_session(s)]
        if start:
            return f"this session starts with {', '.join(start)} (`uv run b1500 bringup next`)"
        again = self.reconfirm(self.position())
        if again and spec not in again and self.order_index(spec) > self.order_index(again[0]):
            return (f"{', '.join(s.id for s in again)} must be confirmed again after the break first (the human checks "
                    "the landing; `uv run b1500 bringup next`)")
        return None
