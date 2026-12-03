"""Bring-up step sequence and step ledger, the base of ``b1500 bringup next | done | check`` (v2.1 plan §4.1).

Imports only ``models`` and ``fsio``, the end of the package's chain (layering test). Holds the stage-file readers
(``frontmatter``, ``load_stage``, ``load_record``, the numbered items of a stage file), the loader of
``.agents/skills/b1500-bringup/steps.yaml`` (``StepsFile``), the ledger file and ``State``, the ledger read against
the sequence. The verbs are ``steps.py``, the verifiers ``verify.py``.

**Ledger.** ``<data>/state/bringup/ledger-<backend>.jsonl``, one ``LedgerEntry`` per ``done`` call, appended under an
inter-process file lock (``filelock`` on ``<ledger>.lock``; the operating system releases it when the holder dies,
so a writer killed mid-append leaves no lock that blocks the next one) and flushed to the disk (``fsync``) before
``done`` reports it: each entry's
``sha256`` covers the entry and ``prev_sha256`` names the previous one (the first names ``GENESIS_SHA256``), so a
hand edit, a removed or an inserted line shows (``read_ledger`` stops at the first such line). The hash covers the
line's JSON object as stored, not the ``LedgerEntry`` schema (``models/validation.py``, ledger hashes):
``append_entry`` writes only a line that verifies as written (after closing a complete last line that lost its
``\\n``), and ``read_ledger`` splits the file's bytes at ``\\n`` only and decodes each line on its own
(``ledger_lines``). A final line that does not parse (a power cut during an append) is a ``torn`` tail: only the
human drops it, with ``b1500 bringup check --repair-tail`` in their own terminal (``drop_torn_tail``: the line is
shown first and kept in a side file; every earlier line and the chain stay as they are). The simulator ledger is a
different file: it never signs a hardware stage.

**Sequence** (``State``). Session 0 is the deployment group ``D``; afterwards every session starts with ``R1``… and
ends with ``E1``… (a session ends when its end steps passed, or after ``BREAK`` without an entry). A session that
ended with a break (and holds more than deployment steps) **owes** the end steps it lacks (``State.owed``): a later
passing entry of that end step, or the human's waiver (``verify: waiver``), settles it; recorded before the current
session has an entry of its own it only closes the earlier session (it starts no end of the current one), recorded
later it also counts for the current session's end. Until then ``bringup check`` reports a gap. The next step is the
first deployment step without a pass; then, before the current session has an entry of its own, the owed end steps;
then the end steps once one is recorded in the session; then the start steps the session lacks; then the
``reconfirm`` steps of the current stage passed in an earlier session; then the first stage step without a passing
latest entry (it stays there after a ``fail``). Review steps ``<stage>.R`` never block: they are awaiting review. A
stage step can be recorded only after the deployment, the earlier stages and the session start are complete, and not
after a ``reconfirm`` step that is still to be confirmed again (``State.order_problem``). On the hardware ledger a
stage whose every record is reviewed in ``validation/hw/`` counts the steps its records list (``signed_steps``): a
lost ledger does not unsign it.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import filelock
import yaml
from pydantic import ValidationError

from b1500_test_agent.fsio import atomic_write, read_bytes
from b1500_test_agent.models.common import Backend
from b1500_test_agent.models.validation import (
    GENESIS_SHA256,
    LEDGER_DIR,
    STAGE_FILES_DIR,
    STAGE_RECORD_PREFIX,
    STEPS_FILE,
    VALIDATION_DIR,
    EffectiveKind,
    LedgerEntry,
    StageFrontmatter,
    StepsFile,
    StepSpec,
    ValidationRecord,
    ledger_entry_sha256,
    reviewed_record_problems,
    stage_file_name,
    step_group,
)

BREAK = timedelta(hours=12)
"""A session ends after this long without a ledger entry (a night; a long run during the day does not end it)."""
LOCK_TIMEOUT_S = 10.0
"""How long an append or a repair waits for the ledger lock (``TimeoutError`` after that; nothing written)."""

# == stage files and records ==========================================================================================


def frontmatter(text: str) -> Any:
    """The YAML frontmatter of a Markdown file (``None`` when it has none)."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    return None if end is None else yaml.safe_load("\n".join(lines[1:end]))


def load_stage(repo_root: Path, stage: str) -> tuple[Path, StageFrontmatter | None, str | None]:
    """``(path, frontmatter, problem)`` of the stage file of ``stage`` (frontmatter ``None`` when the file is missing
    or does not validate; ``problem`` says why in the latter case)."""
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
    """The numbered items of a stage file: ``P<n>`` (section 2, physical steps) and ``A<n>`` (section 3, agent
    steps) -> the item's text on one line (continuation lines are indented)."""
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


def steps_path(repo_root: Path) -> Path:
    return Path(repo_root).joinpath(*STEPS_FILE)


def load_steps(repo_root: Path) -> StepsFile:
    """``steps.yaml`` of the repository (raises ``ValueError`` with the reason)."""
    path = steps_path(repo_root)
    try:
        return StepsFile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        raise ValueError(f"{'/'.join(STEPS_FILE)} is missing (it is committed with the repository)") from None
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ValueError(f"{'/'.join(STEPS_FILE)} is not readable YAML ({type(exc).__name__})") from None
    except ValidationError as exc:
        first = exc.errors()[0]
        raise ValueError(f"{'/'.join(STEPS_FILE)} does not validate: {'.'.join(map(str, first['loc']))}: "
                         f"{first['msg']} (uv run b1500 dev lint-skills)") from None


# == the ledger =======================================================================================================


@dataclass
class Ledger:
    """The entries read in order up to the first problem (a line that does not parse, whose ``sha256`` does not
    match its content or that breaks the chain). ``torn``: the problem is the file's final line, which does not parse
    (``(line number, its text as read)``; ``drop_torn_tail`` removes exactly that line)."""

    path: Path
    entries: list[LedgerEntry]
    problems: list[str]
    torn: tuple[int, str] | None = None


def ledger_path(bundle: Any) -> Path:
    return Path(bundle.paths.state_dir) / LEDGER_DIR / f"ledger-{bundle.backend}.jsonl"


def ledger_lines(text: str) -> list[str]:
    """The lines of a ledger file's text as the writer ends them: at ``\\n`` only. ``str.splitlines`` would also cut
    a line at a character that JSON keeps unescaped inside a string (U+0085, U+2028, U+2029, e.g. in a quoted human
    message) and so report a well-formed entry as damaged."""
    lines = text.split("\n")
    return lines[:-1] if lines and lines[-1] == "" else lines


def read_ledger(path: Path) -> Ledger:
    """The ledger at ``path`` (module docstring). Each line's hash is checked against the JSON object of the line as
    stored (``ledger_entry_sha256``), not against a dump of the ``LedgerEntry`` model: an entry written before a
    field was added to the model with a default still verifies, while any changed, removed or added value fails. The
    lines are split at ``\\n`` in the file's bytes and each decoded on its own, so a final line torn inside a
    multi-byte character is reported as that line, not as an unreadable file."""
    entries: list[LedgerEntry] = []
    if not path.is_file():
        return Ledger(path, entries, [])
    previous = GENESIS_SHA256
    raw_lines = read_bytes(path).split(b"\n")  # on Windows a sharing violation (a repair publishing) is retried
    if raw_lines and raw_lines[-1] == b"":
        raw_lines.pop()
    for number, raw in enumerate(raw_lines, 1):
        try:
            line = raw.decode("utf-8")
            stored = json.loads(line)
            entry = LedgerEntry.model_validate(stored)
        except (ValueError, ValidationError) as exc:
            torn = (number, raw.decode("utf-8", errors="replace")) if number == len(raw_lines) else None
            return Ledger(path, entries, [f"line {number} is not a ledger entry ({type(exc).__name__})"], torn)
        if entry.sha256 != ledger_entry_sha256(stored):
            return Ledger(path, entries, [(f"line {number} ({entry.step}): its content does not match its sha256 "
                                          "(edited by hand?)")])
        if entry.prev_sha256 != previous or entry.seq != number:
            return Ledger(path, entries, [(f"line {number} ({entry.step}): the hash chain breaks here (a line was "
                                          "edited, removed or inserted before it)")])
        entries.append(entry)
        previous = entry.sha256
    return Ledger(path, entries, [])


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """The ledger's inter-process lock ``<ledger>.lock`` (``filelock``: ``fcntl.flock`` on POSIX, ``msvcrt.locking``
    on Windows), held for the block. A lock file left by a killed writer is free (the operating system released its
    lock), so it never blocks; a lock held by a live process for ``LOCK_TIMEOUT_S`` raises ``TimeoutError``."""
    lock = filelock.FileLock(path.with_name(path.name + ".lock"), timeout=LOCK_TIMEOUT_S, fallback_to_soft=False)
    try:
        lock.acquire()
    except filelock.Timeout:
        raise TimeoutError(f"the ledger lock {path.name}.lock is held by another process") from None
    try:
        yield
    finally:
        lock.release()


def append_entry(path: Path, build: Callable[[int, str], LedgerEntry]) -> LedgerEntry:
    """Append the entry ``build(seq, prev_sha256)`` returns, under the lock. Raises ``ValueError`` on a damaged
    ledger, or when the line would not verify as stored (an entry whose ``sha256`` does not cover its content, i.e.
    not built by ``make_entry``): nothing is written then."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _locked(path):
        ledger = read_ledger(path)
        if ledger.problems:
            raise ValueError(f"the ledger is damaged: {ledger.problems[0]}")
        entry = build(len(ledger.entries) + 1, ledger.entries[-1].sha256 if ledger.entries else GENESIS_SHA256)
        line = json.dumps(entry.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))
        if ledger_entry_sha256(json.loads(line)) != entry.sha256:
            raise ValueError(f"the entry of {entry.step} does not verify as written (its sha256 does not cover its "
                             "content); nothing recorded")
        data = (line + "\n").encode("utf-8")
        if path.is_file() and path.stat().st_size:
            with path.open("rb") as existing:  # a complete last entry whose \n was cut off: close it first
                existing.seek(-1, os.SEEK_END)
                if existing.read(1) != b"\n":
                    data = b"\n" + data
        with path.open("ab") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())  # on the disk before `done` reports it (a power cut keeps what was reported)
    return entry


def drop_torn_tail(path: Path, expected: tuple[int, str], *, now: datetime | None = None) -> Path:
    """Drop the torn final line ``expected`` (``Ledger.torn``: its number and text) of the ledger at ``path``, under
    the ledger lock, after reading the file again: raises ``ValueError`` (nothing changed) unless that exact line is
    still the file's only problem. Every line before it is written back byte for byte (the chain unchanged) and the
    dropped bytes are kept beside the ledger in ``<ledger>.torn-<UTC>`` (returned). Called only by the human-only
    ``b1500 bringup check --repair-tail``."""
    with _locked(path):
        ledger = read_ledger(path)
        if ledger.torn != expected:
            raise ValueError("the ledger changed since its torn last line was shown: nothing was dropped (run the "
                             "repair again)")
        raw = path.read_bytes()
        cut = raw.rstrip(b"\n").rfind(b"\n") + 1
        stamp = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        kept = path.with_name(f"{path.name}.torn-{stamp}")
        atomic_write(kept, raw[cut:])
        atomic_write(path, raw[:cut])
        if read_ledger(path).problems:  # cannot happen: every line before the torn one verified above
            atomic_write(path, raw)
            raise ValueError("the ledger does not verify without its last line: restored as it was")
    return kept


def signed_steps(repo_root: Path, steps: StepsFile) -> frozenset[str]:
    """The stage steps that reviewed records stand for: for every stage whose every record (``record_keys``) is a
    valid reviewed record in ``validation/hw/``, the steps its records list as passed (schema version 2) and the
    steps that come with or after the drafting (``StepSpec.after_drafting``, the review step included). The hardware
    ledger counts them as passed (``State.signed``), so a lost or re-created ledger does not unsign a stage."""
    folder = Path(repo_root).joinpath(*VALIDATION_DIR)
    found: set[str] = set()
    for stage, specs in steps.stages.items():
        front = load_stage(repo_root, stage)[1]
        if front is None:
            continue
        listed: set[str] = set()
        for key in front.record_keys():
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


def preceding_landing(steps: StepsFile, spec: StepSpec, backend: Backend) -> StepSpec | None:
    """The landing a run step's runs start after: the human's physical step (``<stage>.P<n>``) nearest before ``spec``
    in its stage that ``backend`` requires and that sets the device up, a configuration adoption (verify ``config``)
    or a step confirmed again after a break (``reconfirm``: the landing the ledger expects). A physical step that acts
    on the step's own runs (a drill: Ctrl-C, ``b1500 shutdown``, a kill, a closed session) is neither. ``None``: no
    landing before it in its stage."""
    specs = steps.stages.get(spec.group, [])
    if spec not in specs:
        return None
    before = specs[:specs.index(spec)]
    return next((s for s in reversed(before) if is_landing(s) and effective_kind(s, backend) is not None), None)


def is_landing(spec: StepSpec) -> bool:
    """``spec`` can be a landing (``preceding_landing``): a physical step that is a configuration adoption or is
    confirmed again after a break. Its passing entry keeps the run archive's mark (``StepEvidence.archive``)."""
    return ".P" in spec.id and (spec.verify == "config" or spec.reconfirm)


def make_entry(seq: int, prev: str, **fields: Any) -> LedgerEntry:
    """A ledger entry with its ``sha256`` (``fields``: everything but ``seq``, ``prev_sha256`` and ``sha256``): the
    hash of the mapping ``append_entry`` writes (the model's JSON dump at writing time, which is the stored form)."""
    data = LedgerEntry(seq=seq, prev_sha256=prev, sha256=GENESIS_SHA256, **fields).model_dump(mode="json")
    data["sha256"] = ledger_entry_sha256(data)
    return LedgerEntry.model_validate(data)


# == the sequence =====================================================================================================


def effective_kind(spec: StepSpec, backend: Backend) -> EffectiveKind | None:
    """How ``done`` verifies ``spec`` on ``backend`` (``None``: not rehearsed on the simulator)."""
    if backend != "sim":
        return spec.verify
    return {"run_sim": spec.verify, "refusal": "refusal", "human_done": "confirm", "skip": None}[spec.rehearsal]


@dataclass
class State:
    """The ledger read against the sequence: latest entry per step overall and in the current session, the end steps
    owed by earlier sessions (``owed``: step id -> UTC date of the session that owes it) and the steps reviewed
    records stand for (``signed``, hardware ledger only: ``signed_steps``)."""

    steps: StepsFile
    backend: Backend
    entries: list[LedgerEntry]
    now: datetime
    signed: frozenset[str] = frozenset()
    session_start: int = 0
    latest: dict[str, LedgerEntry] = field(default_factory=dict)
    session: dict[str, LedgerEntry] = field(default_factory=dict)
    owed: dict[str, str] = field(default_factory=dict)
    settling: frozenset[int] = frozenset()
    """Indexes of the entries that settled an owed end step before their session had an entry of its own (they only
    close the earlier session)."""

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

    def passed(self, spec: StepSpec) -> bool:
        """The latest entry of ``spec`` passed, or reviewed records stand for it (``signed``)."""
        entry = self.latest.get(spec.id)
        return (entry is not None and entry.verdict == "pass") or spec.id in self.signed

    def passed_in_session(self, spec: StepSpec) -> bool:
        entry = self.session.get(spec.id)
        return entry is not None and entry.verdict == "pass"

    def open_deployment(self) -> list[StepSpec]:
        return [s for s in self.steps.deployment if self.required(s) and not self.passed(s)]

    def stage_open(self, stage: str) -> list[StepSpec]:
        """Required steps of ``stage`` without a pass, review step left out."""
        return [s for s in self.steps.stages.get(stage, []) if self.required(s) and not s.is_review
                and not self.passed(s)]

    def position(self) -> StepSpec | None:
        """The first stage step (review steps left out) without a passing latest entry."""
        return next((opened[0] for stage in self.steps.stages if (opened := self.stage_open(stage))), None)

    def awaiting_review(self) -> list[str]:
        """Review steps of the stages whose other steps all passed."""
        return [s.id for stage, specs in self.steps.stages.items() if not self.stage_open(stage)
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
        """The next step and why (module docstring)."""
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
        """Why ``spec`` cannot be recorded yet (``None``: it can)."""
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
