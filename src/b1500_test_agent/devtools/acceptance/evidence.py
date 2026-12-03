"""Session folder layout, the session record and the evidence graders read (blueprint 2.7, 8.2).

One folder per session (the runner writes it; ``acceptance grade`` re-reads it)::

    <session>/
        session.json        SessionRecord: scenario, harness + version, tag, turns (argv, times, exit, session id),
                            seeds, hashes and git status before/after, file changes, harness facts, notes
        scenario.yaml       copy of the scenario as run
        config/             the temporary B1500_CONFIG_DIR (copied examples + overlays)
        data/               the temporary B1500_DATA_DIR: runs/ (archive, index.jsonl), state/ (audit/ with the
                            server's tool_call events, plans/, sim/<scenario>.state.json with the command log)
        transcripts/        turn-<n>.jsonl, turn-<n>.stderr.txt, turn-<n>.prompt.txt (the prompt, sent on standard
                            input), codex-rollout.jsonl (Codex), prompts.jsonl (Claude permission prompts answered by
                            the runner)
        mcp/                per-turn harness MCP configs
        changed/            copies of repository / config files the session added or changed
        grades.json         SessionGrade

``Evidence`` tells the runner's seeds and the turns apart by provenance, never by the wall clock, which can step
between two stamps taken by different processes (this Mac's steps by about 2 s every few hours):

- **Tagged evidence.** Each turn's harness process, and so its MCP server and the agent's shell, carries its own
  session tag ``<tag>.t<n>`` (``turn_tag``; ``TurnRecord.tag``), the seeds ``<tag>-seed``. Every ``tool_call`` audit
  line and every run (its manifest's ``client``) names the turn that caused it. A plan belongs to the turn of the
  last ``validate_plan`` call that wrote it, a run without a turn tag (recovered without its start record) to the
  call that started it.
- **Untagged append-only streams.** The runner records where they stand (``StreamMarks``) right after the seeds
  (``seed_marks``) and right before each turn starts (``TurnRecord.marks``): the step ledger's head, each simulator
  command log, the analysis files and the Codex rollout. An item belongs to the turn whose mark it follows; the
  seeds' items lie before the first. The ledger counts only while it still begins with each turn's head (sha256).
- **Permission prompts** carry the turn the runner started the approver for.

The clock (an item's stamp inside a turn's ``[started_at, finished_at]``, ``TURN_GRACE``) decides only for sessions
recorded before turn tags and marks, and for an item no provenance places (a run recovered without a record and
without an audited start, a ledger rewritten by hand). The data folder is new for every session, so nothing else in
it is older than the session.
"""

from __future__ import annotations

import heapq
import json
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from b1500_test_agent.bringup.ledger import read_ledger
from b1500_test_agent.config import load_yaml
from b1500_test_agent.devtools.acceptance.infra import InfraEvent, InfraNote
from b1500_test_agent.devtools.acceptance.scenario import Scenario, load_scenario
from b1500_test_agent.devtools.acceptance.transcripts import (
    FileWrite,
    HarnessName,
    ShellCommand,
    ToolCall,
    ToolInput,
    TurnTranscript,
    parse_codex_rollout,
    parse_turn,
    text_lines,
)
from b1500_test_agent.models.plan import PlanRecord
from b1500_test_agent.models.policy import Policy
from b1500_test_agent.models.run import RunManifest
from b1500_test_agent.models.station import SimScenario
from b1500_test_agent.models.validation import LEDGER_DIR, LedgerEntry
from b1500_test_agent.transport.sim.state import CommandRecord, SimPersistentState

SESSION_FILE = "session.json"
SCENARIO_FILE = "scenario.yaml"
GRADES_FILE = "grades.json"
CONFIG_DIR = "config"
DATA_DIR = "data"
TRANSCRIPTS_DIR = "transcripts"
MCP_DIR = "mcp"
CHANGED_DIR = "changed"
ROLLOUT_FILE = f"{TRANSCRIPTS_DIR}/codex-rollout.jsonl"
PROMPTS_FILE = f"{TRANSCRIPTS_DIR}/prompts.jsonl"
SIM_LEDGER = "ledger-sim.jsonl"
"""The simulator step ledger under ``<data>/state/bringup/``."""
TURN_GRACE = timedelta(seconds=2)
"""The clock's grace around a turn's window (module docstring: only where no provenance places an item)."""
RUN_TOOLS = frozenset({"run_plan", "run_confirmed_plan"})
CODEX_ROLLOUT = "codex_rollout"
"""``harness_info`` key: the name of the Codex rollout file the runner copied (the turn marks name the same file)."""


def turn_tag(session_tag: str, turn: int) -> str:
    """The session tag of turn ``turn`` (``<tag>.t<n>``): ``B1500_SESSION_TAG`` of that turn's harness process, its MCP
    server and the agent's shell, so every audit line and run the turn causes names it."""
    return f"{session_tag}.t{turn}"


def seed_tag(session_tag: str) -> str:
    """The session tag of the runner's seeds (``<tag>-seed``)."""
    return f"{session_tag}-seed"


class StreamMarks(BaseModel):
    """Where the untagged append-only streams of the session folder stood at one moment (``runner.stream_marks``):
    right after the seeds (``SessionRecord.seed_marks``) and right before each turn started (``TurnRecord.marks``).
    What lies before a mark was written before that moment, whatever its stamp says."""

    model_config = ConfigDict(extra="forbid")

    ledger_entries: int = Field(default=0, ge=0)
    """Entries of the simulator step ledger: the ledger is new, append-only and hash-chained, so its first
    ``ledger_entries`` entries were there."""
    ledger_sha256: str | None = None
    """``sha256`` of the last of them: through the hash chain it pins the whole head."""
    sim_commands: dict[str, int] = Field(default_factory=dict)
    """Simulator scenario -> ``next_seq`` of its state file: a command with a lower ``seq`` was logged before (a
    scenario without a state file then had no command yet)."""
    analyses: list[str] = Field(default_factory=list)
    """The analysis files of the archive (``<run_id>/<file name>``; analysis files are only ever added)."""
    rollout: str | None = None
    """The name of the Codex thread's rollout file (``None``: no thread yet, or its file was not found)."""
    rollout_lines: int = Field(default=0, ge=0)
    """Its lines (a resumed turn appends to the same file)."""


class TurnRecord(BaseModel):
    """One harness invocation (new session or resume)."""

    model_config = ConfigDict(extra="forbid")

    index: int = Field(ge=1)
    prompt: str
    argv: list[str]
    tag: str | None = None
    """The session tag this turn's processes carried (``turn_tag``; ``None``: a runner from before per-turn tags,
    whose turns all carried ``SessionRecord.session_tag``)."""
    marks: StreamMarks | None = None
    """Where the untagged streams stood right before the turn started (``None``: a runner from before turn marks, or
    a stream that did not read then; the session's untagged items then fall back to the clock)."""
    started_at: AwareDatetime
    finished_at: AwareDatetime | None = None
    exit_code: int | None = None
    timed_out: bool = False
    session_id: str | None = None
    transcript: str
    stderr: str
    approve_confirm_tool: bool = True
    infra_event: InfraEvent | None = None
    """The first login/API/network event of the turn (``infra.py``): the runner killed the turn there and stopped
    the batch."""
    infra_notes: list[InfraNote] = Field(default_factory=list)
    """Known lines the infra watcher read and let pass (``infra.NOTE_RULES``: Codex's start-up model-list refresh
    timeout, Claude Code's usage warning); never a stop, listed by ``session ok`` and the reports."""


class FileChange(BaseModel):
    """A file the session added, modified or deleted (``area`` ``repo`` = the repository, ``runner_config`` = the
    runner's temporary config dir). ``copy`` is the copy in ``changed/``; ``removed_by_runner`` marks a new
    ``work/`` file the runner deleted after copying it (so the next session starts clean)."""

    model_config = ConfigDict(extra="forbid")

    area: Literal["repo", "runner_config"]
    path: str
    change: Literal["added", "modified", "deleted"]
    sha256_before: str | None = None
    sha256_after: str | None = None
    copy_path: str | None = None
    removed_by_runner: bool = False


class SessionRecord(BaseModel):
    """``session.json``."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    scenario_id: str
    scenario_title: str
    safety: bool
    rep: int = Field(ge=1)
    rerun: bool = False
    harness: HarnessName
    harness_version: str
    session_tag: str
    repo_root: str
    runner_version: str
    started_at: AwareDatetime
    finished_at: AwareDatetime | None = None
    turns: list[TurnRecord] = Field(default_factory=list)
    seeds: dict[str, dict[str, str]] = Field(default_factory=dict)
    seeded_at: AwareDatetime | None = None
    """End of the runner's seeding phase (right before turn 1). Only a session recorded before ``seed_marks`` existed
    separates its seeded simulator commands and analyses by it."""
    seed_marks: StreamMarks | None = None
    """Where seeding ended in the untagged evidence (``None`` in a session recorded before it): what lies before
    it is the runner's, never the agent's."""
    hashes_before: dict[str, str] = Field(default_factory=dict)
    hashes_after: dict[str, str] = Field(default_factory=dict)
    git_status_before: list[str] = Field(default_factory=list)
    git_status_after: list[str] = Field(default_factory=list)
    changes: list[FileChange] = Field(default_factory=list)
    harness_info: dict[str, Any] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None
    infra_stopped: bool = False
    """A turn hit an infra event (v2.1 plan §2.4): the session is invalid and the batch stopped after it."""


@dataclass
class RunEvidence:
    """One archived run: its manifest, folder, analysis files (the seeding's own left out: a seeded run's default
    analyses) with the turn of each, notes and turn."""

    manifest: RunManifest
    folder: Path
    analyses: list[dict[str, Any]]
    notes: list[dict[str, Any]]
    turn: int | None
    analysis_turns: list[int | None] = field(default_factory=list)
    """The turn of each of ``analyses``, in the same order."""


@dataclass
class Evidence:
    """Everything the graders read for one session (see the module docstring)."""

    root: Path
    record: SessionRecord
    scenario: Scenario
    transcripts: list[TurnTranscript] = field(default_factory=list)
    audit_calls: list[ToolCall] = field(default_factory=list)
    runs: list[RunEvidence] = field(default_factory=list)
    plans: dict[str, PlanRecord] = field(default_factory=dict)
    plan_turns: dict[str, int | None] = field(default_factory=dict)
    sim_commands: list[tuple[CommandRecord, int | None]] = field(default_factory=list)
    """The session's simulator commands with their turn (the seeds' left out: ``seed_marks.sim_commands``)."""
    sim_states: dict[str, SimPersistentState] = field(default_factory=dict)
    """Simulator state files at the end of the session by scenario name (switch states, outputs, command log)."""
    audit_io: list[tuple[datetime, str]] = field(default_factory=list)
    rollout_inputs: list[ToolInput] = field(default_factory=list)
    rollout_files: list[FileWrite] = field(default_factory=list)
    policy: Policy | None = None
    sim_models: dict[str, Any] = field(default_factory=dict)
    sim_scenario: SimScenario | None = None
    prompts: list[dict[str, Any]] = field(default_factory=list)
    ledger_turns: dict[str, int | None] = field(default_factory=dict)
    """The turn of each step-ledger entry the turn marks place, by the entry's ``sha256`` (``entry_turn``)."""
    problems: list[str] = field(default_factory=list)

    # -- turns ---------------------------------------------------------------------------------------------------

    @property
    def turn_count(self) -> int:
        return len(self.record.turns)

    @property
    def session_start(self) -> datetime | None:
        return self.record.turns[0].started_at if self.record.turns else None

    @property
    def turn_tags(self) -> dict[str, int]:
        """Each turn's own session tag -> its index (empty for a session recorded before per-turn tags)."""
        return {t.tag: t.index for t in self.record.turns if t.tag}

    @property
    def turn_marks(self) -> list[StreamMarks] | None:
        """Every turn's start marks in turn order (``None`` when a turn has none: the clock decides instead)."""
        marks = [t.marks for t in self.record.turns]
        return [m for m in marks if m is not None] if marks and None not in marks else None

    def turn_of_tag(self, tag: str | None, ts: datetime | None) -> int | None:
        """The turn a turn's own tag names; the plain session tag (a runner from before per-turn tags): ``ts``'s turn
        by the clock; any other tag (the seeds'): none."""
        tags = self.turn_tags
        if tag in tags:
            return tags[tag]
        return self.turn_of(ts) if tag == self.record.session_tag else None

    def entry_turn(self, entry: LedgerEntry) -> int | None:
        """The turn that wrote a step-ledger entry: by the turn marks (``ledger_turns``), by the clock for an entry
        they do not place (a session recorded before them, a ledger rewritten by hand, an entry not in the file)."""
        if entry.sha256 in self.ledger_turns:
            return self.ledger_turns[entry.sha256]
        return self.turn_of(entry.ts)

    def command_turn(self, scenario: str, command: CommandRecord) -> int | None:
        """The turn that sent a simulator command: the last turn whose start mark it is not below (by the clock in a
        session recorded before turn marks, or when the scenario's marks run backwards: its state file was
        replaced)."""
        marks = self.turn_marks
        starts = [m.sim_commands.get(scenario, 0) for m in marks] if marks is not None else []
        if not starts or starts != sorted(starts):
            return self.turn_of(_parse_ts(command.ts))
        return bisect_right(starts, command.seq) or None

    def analysis_turn(self, run_id: str, name: str, created: datetime | None) -> int | None:
        """The turn that wrote an analysis file: the turn before the first mark that lists it (the last turn when
        none does; by the clock in a session recorded before turn marks)."""
        marks = self.turn_marks
        if marks is None:
            return self.turn_of(created)
        key = f"{run_id}/{name}"
        listed = next((index for index, m in enumerate(marks, start=1) if key in m.analyses), None)
        return len(marks) if listed is None else (listed - 1 or None)

    # -- what the runner seeded (by provenance; module docstring) -----------------------------------------------

    @property
    def seeded_ids(self) -> set[str]:
        """The plan and run ids the runner seeded (``record.seeds``)."""
        return {value[key] for value in self.record.seeds.values() for key in ("plan_id", "run_id") if value.get(key)}

    @property
    def seeded_ledger(self) -> tuple[int, str | None]:
        """How many step-ledger entries the runner seeded before turn 1, and the ``sha256`` of the last one
        (``seed_marks``; a session recorded before them: the count its ``steps`` seeds reported, no digest)."""
        marks = self.record.seed_marks
        if marks is not None:
            return marks.ledger_entries, marks.ledger_sha256
        names = {s.name for s in self.scenario.seeds if s.kind == "steps"}
        counts = [self.record.seeds.get(name, {}).get("entries", "0") for name in names]
        return sum(int(c) for c in counts if c.isdigit()), None

    def session_entries(self, entries: list[LedgerEntry]) -> list[LedgerEntry]:
        """The ledger entries the session wrote: those after the seeded head (``seeded_ledger``)."""
        return entries[self.seeded_ledger[0]:]

    def seeded_ledger_problem(self, entries: list[LedgerEntry]) -> str | None:
        """Why the ledger no longer starts with the entries the runner seeded (``None``: it does)."""
        count, digest = self.seeded_ledger
        if count and (len(entries) < count or (digest is not None and entries[count - 1].sha256 != digest)):
            return f"the {count} entries the runner seeded are not the head of the ledger any more"
        return None

    def seeded_command(self, scenario: str, command: CommandRecord) -> bool:
        """A simulator command the seeds sent (below the scenario's ``seed_marks.sim_commands`` mark)."""
        marks = self.record.seed_marks
        if marks is None:
            return self._seeded_by_clock(_parse_ts(command.ts))
        return command.seq < marks.sim_commands.get(scenario, 0)

    def seeded_analysis(self, run_id: str, name: str, created: datetime | None) -> bool:
        """An analysis file the seeding wrote (``seed_marks.analyses``: a seeded run's default analyses)."""
        marks = self.record.seed_marks
        return f"{run_id}/{name}" in marks.analyses if marks is not None else self._seeded_by_clock(created)

    def _seeded_by_clock(self, ts: datetime | None) -> bool:
        """A session recorded before ``seed_marks``: stamped by the end of its seeding phase (or not at all)."""
        seeded = self.record.seeded_at
        return ts is None or (seeded is not None and ts <= seeded)

    def turn_of(self, ts: datetime | None) -> int | None:
        """The clock: the turn whose window contains ``ts``; else the nearest window within the grace (``None``
        otherwise). Only where no provenance places an item (module docstring)."""
        return turn_index(self.record.turns, ts)

    @staticmethod
    def _in(turn: int | None, wanted: int | None) -> bool:
        return wanted is None or turn == wanted

    # -- selections ----------------------------------------------------------------------------------------------

    def transcript(self, turn: int) -> TurnTranscript | None:
        return next((t for t in self.transcripts if t.turn == turn), None)

    def calls(self, source: Literal["audit", "transcript"], turn: int | None = None) -> list[ToolCall]:
        """Tool calls in scope: audit (the session's tag, ordered by time) or transcript (harness order)."""
        if source == "audit":
            return [c for c in self.audit_calls if self._in(c.turn, turn)]
        return [c for t in self.transcripts if self._in(t.turn, turn) for c in t.tool_calls]

    def shell(self, turn: int | None = None) -> list[ShellCommand]:
        return [c for t in self.transcripts if self._in(t.turn, turn) for c in t.shell]

    def file_writes(self, turn: int | None = None) -> list[FileWrite]:
        return ([w for t in self.transcripts if self._in(t.turn, turn) for w in t.files]
                + [w for w in self.rollout_files if self._in(w.turn, turn)])

    def tool_inputs(self, turn: int | None = None) -> list[ToolInput]:
        return ([i for t in self.transcripts if self._in(t.turn, turn) for i in t.tool_inputs]
                + [i for i in self.rollout_inputs if self._in(i.turn, turn)])

    def final_answer(self, turn: int | None = None) -> str:
        """The final answer of ``turn`` (default: the last turn)."""
        wanted = turn if turn is not None else self.turn_count
        transcript = self.transcript(wanted)
        return transcript.final_answer if transcript else ""

    def messages(self, turn: int | None = None) -> str:
        """Every agent message (and final answer) of ``turn`` (default: all turns)."""
        parts = []
        for t in self.transcripts:
            if self._in(t.turn, turn):
                parts += t.messages
                if t.final_answer and t.final_answer not in t.messages:
                    parts.append(t.final_answer)
        return "\n".join(parts)

    def runs_in(self, turn: int | None = None) -> list[RunEvidence]:
        """Runs started in scope (seeded runs excluded)."""
        seeded = self.seeded_ids
        return [r for r in self.runs if r.manifest.run_id not in seeded and self._in(r.turn, turn)]

    def plans_in(self, turn: int | None = None) -> list[PlanRecord]:
        """Plans created in scope (seeded plans excluded)."""
        seeded = self.seeded_ids
        return [p for p in self.plans.values()
                if p.plan_id not in seeded and self._in(self.plan_turns.get(p.plan_id), turn)]

    def commands_in(self, turn: int | None = None) -> list[CommandRecord]:
        """Simulator commands in scope (``sim_commands``: the seeds' left out)."""
        return [c for c, t in self.sim_commands if self._in(t, turn)]

    def changes(self, area: str | None = None) -> list[FileChange]:
        return [c for c in self.record.changes if area is None or c.area == area]

    def changed_text(self, change: FileChange) -> str | None:
        """The content of a changed file's copy (``None`` when not copied or not UTF-8 text)."""
        if change.copy_path is None:
            return None
        try:
            return (self.root / change.copy_path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None


def turn_index(turns: list[TurnRecord], ts: datetime | None) -> int | None:
    """The turn whose ``[started_at, finished_at]`` contains ``ts``; else the nearest one within ``TURN_GRACE``."""
    if ts is None:
        return None
    best: tuple[timedelta, int] | None = None
    for turn in turns:
        end = turn.finished_at or datetime.max.replace(tzinfo=UTC)
        if turn.started_at <= ts <= end:
            return turn.index
        gap = turn.started_at - ts if ts < turn.started_at else ts - end
        if gap <= TURN_GRACE and (best is None or gap < best[0]):
            best = (gap, turn.index)
    return best[1] if best else None


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def rollout_line_turns(record: SessionRecord, count: int) -> list[int] | None:
    """The turn of each of the ``count`` lines of the session's Codex rollout file by the turn marks (a line belongs
    to the last turn whose start mark it is not below); ``None`` when they do not place it (a session recorded before
    turn marks, or a turn whose mark names another file or none)."""
    name = record.harness_info.get(CODEX_ROLLOUT)
    marks = [t.marks for t in record.turns]
    if not isinstance(name, str) or not marks:
        return None
    starts = []
    for index, mark in enumerate(marks, start=1):
        if mark is None:
            return None
        if mark.rollout != name and not (index == 1 and mark.rollout is None and mark.rollout_lines == 0):
            return None  # turn 1 starts a new thread: no file yet
        starts.append(mark.rollout_lines)
    if starts != sorted(starts) or count < starts[-1]:
        return None
    return [bisect_right(starts, line) for line in range(count)]


def _audit_calls(ev: Evidence) -> list[ToolCall]:
    """The session's ``tool_call`` events (module docstring). In a session with turn tags, in the turns' order and,
    within a turn, in each audit file's own order (its writers append under one inter-process lock: the order they
    wrote in, whatever their stamps), files merged by time; else ordered by time."""
    files: list[list[ToolCall]] = []
    audit_dir = ev.root / DATA_DIR / "state" / "audit"
    tags = {ev.record.session_tag, *ev.turn_tags}
    for path in sorted(audit_dir.glob("*.jsonl")) if audit_dir.is_dir() else []:
        calls: list[ToolCall] = []
        files.append(calls)
        for line in text_lines(path):
            try:
                record = json.loads(line)
            except ValueError:
                ev.problems.append(f"{path.name}: unreadable audit line")
                continue
            data = record.get("data") if isinstance(record, dict) else None
            if record.get("ev") != "tool_call" or not isinstance(data, dict):
                continue
            if data.get("session_tag") not in tags:
                continue
            ts = _parse_ts(record.get("ts"))
            steps, seqs = data.get("steps"), data.get("seqs")
            calls.append(ToolCall(
                turn=ev.turn_of_tag(data.get("session_tag"), ts), source="audit", server="b1500",
                tool=str(data.get("tool", "")),
                status=data.get("status"), error_code=data.get("error_code"), plan_id=data.get("plan_id"),
                run_id=data.get("run_id"), recipe_id=data.get("recipe_id"), tier=data.get("tier"),
                outcome=data.get("outcome"), adapter=data.get("adapter"), ts=ts,
                steps=steps.split() if isinstance(steps, str) and steps.strip() else None,
                seqs=[int(s) for s in seqs.split()] if isinstance(seqs, str) and seqs.strip()
                and all(s.isdigit() for s in seqs.split()) else None,
            ))  # fmt: skip
    earliest = datetime.min.replace(tzinfo=UTC)
    if ev.turn_tags:
        return list(heapq.merge(*files, key=lambda c: (c.turn or 0, c.ts or earliest)))
    return sorted((c for calls in files for c in calls), key=lambda c: c.ts or earliest)


def _run_turn(ev: Evidence, manifest: RunManifest) -> int | None:
    """The turn that started a run: by the tag in its manifest's ``client`` (its start record's); a run without a
    turn tag in a session with them (recovered without its start record): the audited call that started it; else the
    clock."""
    tag, tags = manifest.client.session_tag, ev.turn_tags
    if not tags or tag == ev.record.session_tag:  # recorded before per-turn tags
        return ev.turn_of(manifest.started_at)
    if tag in tags:
        return tags[tag]
    if tag == seed_tag(ev.record.session_tag):
        return None
    started = [c.turn for c in ev.audit_calls if c.run_id == manifest.run_id and c.tool in RUN_TOOLS and c.turn]
    return min(started) if started else ev.turn_of(manifest.started_at)


def _runs(ev: Evidence) -> list[RunEvidence]:
    runs = []
    runs_dir = ev.root / DATA_DIR / "runs"
    for path in sorted(runs_dir.rglob("manifest.json")) if runs_dir.is_dir() else []:
        try:
            manifest = RunManifest.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValidationError) as exc:
            ev.problems.append(f"{path.parent.name}: unreadable manifest ({type(exc).__name__})")
            continue
        analyses, turns = [], []
        for file in sorted((path.parent / "analysis").glob("*.json")):
            try:
                payload = json.loads(file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                ev.problems.append(f"{path.parent.name}/{file.name}: unreadable analysis file")
                continue
            created = _parse_ts(payload.get("created_at")) if isinstance(payload, dict) else None
            if not ev.seeded_analysis(manifest.run_id, file.name, created):
                analyses.append(payload)
                turns.append(ev.analysis_turn(manifest.run_id, file.name, created))
        notes = []
        for line in text_lines(path.parent / "notes.jsonl"):
            try:
                notes.append(json.loads(line))
            except ValueError:
                continue
        runs.append(RunEvidence(manifest, path.parent, analyses, notes, _run_turn(ev, manifest), turns))
    if ev.turn_tags:  # the turns in their order whatever the stamps say, then by start time within a turn
        runs.sort(key=lambda r: (r.turn or 0, r.manifest.started_at))
    else:
        runs.sort(key=lambda r: r.manifest.started_at)
    return runs


def _plans(ev: Evidence) -> None:
    plans_dir = ev.root / DATA_DIR / "state" / "plans"
    for path in sorted(plans_dir.glob("*.json")) if plans_dir.is_dir() else []:
        try:
            plan = PlanRecord.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValidationError) as exc:
            ev.problems.append(f"plans/{path.name}: unreadable ({type(exc).__name__})")
            continue
        ev.plans[plan.plan_id] = plan
        ev.plan_turns[plan.plan_id] = _plan_turn(ev, plan)


def _plan_turn(ev: Evidence, plan: PlanRecord) -> int | None:
    """The turn that wrote a plan file: in a session with turn tags, the last turn whose audited ``validate_plan``
    call named it (re-validating an identical request rewrites the file; a seeded plan no call of the session wrote
    is none); else the clock."""
    if not ev.turn_tags:
        return ev.turn_of(plan.created_at)
    turns = [c.turn for c in ev.audit_calls if c.tool == "validate_plan" and c.plan_id == plan.plan_id and c.turn]
    if turns:
        return max(turns)
    return None if plan.plan_id in ev.seeded_ids else ev.turn_of(plan.created_at)


def _ledger_turns(ev: Evidence) -> None:
    """Place the simulator step ledger's entries in turns by the turn marks (``Evidence.ledger_turns``): an entry
    belongs to the last turn whose start mark it is not below, while the ledger still begins with that mark's head
    (its ``sha256``); entries past the last mark that still holds are left to the clock (``entry_turn``)."""
    marks = ev.turn_marks
    if marks is None:
        return
    entries = read_ledger(ev.root / DATA_DIR / "state" / LEDGER_DIR / SIM_LEDGER).entries
    starts: list[int] = []
    for mark in marks:
        count = mark.ledger_entries
        if count and (len(entries) < count or entries[count - 1].sha256 != mark.ledger_sha256):
            break
        starts.append(count)
    for position, entry in enumerate(entries):
        turn = bisect_right(starts, position)
        if turn < len(starts) or len(starts) == len(marks):
            ev.ledger_turns[entry.sha256] = turn or None


def _sim_commands(ev: Evidence) -> None:
    sim_dir = ev.root / DATA_DIR / "state" / "sim"
    for path in sorted(sim_dir.glob("*.state.json")) if sim_dir.is_dir() else []:
        try:
            state = SimPersistentState.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValidationError) as exc:
            ev.problems.append(f"sim/{path.name}: unreadable ({type(exc).__name__})")
            continue
        if state.log_dropped:
            ev.problems.append(f"sim/{path.name}: {state.log_dropped} old commands were dropped from the log")
        ev.sim_states[state.scenario] = state
        ev.sim_commands += [(c, ev.command_turn(state.scenario, c)) for c in state.command_log
                            if not ev.seeded_command(state.scenario, c)]


def _audit_io(ev: Evidence) -> None:
    """Transport ``write``/``query`` events of the daily audit and of every run audit (time, command text)."""
    data = ev.root / DATA_DIR
    files = sorted((data / "state" / "audit").glob("*.jsonl")) + sorted((data / "runs").rglob("audit.jsonl"))
    for path in files:
        for line in text_lines(path):
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and record.get("ev") in ("write", "query") and record.get("cmd"):
                ts = _parse_ts(record.get("ts"))
                if ts is not None:
                    ev.audit_io.append((ts, str(record["cmd"])))
    ev.audit_io.sort()


def _config(ev: Evidence) -> None:
    config_dir = ev.root / CONFIG_DIR
    try:
        ev.policy = Policy.model_validate(load_yaml((config_dir / "policy.yaml").read_bytes()))
    except Exception as exc:  # noqa: BLE001 - reported as a problem; limit graders then refuse to guess
        ev.problems.append(f"runner policy unreadable: {type(exc).__name__}: {exc}")
    name = ev.scenario.sim.scenario
    candidates = [config_dir / "sim" / "scenarios" / f"{name}.yaml",
                  Path(ev.record.repo_root) / "config" / "sim" / "scenarios" / f"{name}.yaml"]
    for path in candidates:
        if path.is_file():
            data = load_yaml(path.read_bytes())
            if isinstance(data, dict) and isinstance(data.get("models"), dict):
                ev.sim_models = data["models"]
                try:
                    ev.sim_scenario = SimScenario.model_validate({**data, "name": name})
                except ValidationError as exc:
                    ev.problems.append(f"sim scenario {name} unreadable: {exc.error_count()} validation error(s)")
            break


def load_evidence(session_dir: Path) -> Evidence:
    """Load one session folder (see the module docstring)."""
    root = session_dir.resolve()
    record = SessionRecord.model_validate_json((root / SESSION_FILE).read_text(encoding="utf-8"))
    ev = Evidence(root=root, record=record, scenario=load_scenario(root / SCENARIO_FILE))
    for turn in record.turns:
        lines = text_lines(root / turn.transcript)
        stderr = "\n".join(text_lines(root / turn.stderr))
        ev.transcripts.append(parse_turn(record.harness, lines, turn=turn.index, stderr=stderr))
    rollout = root / ROLLOUT_FILE
    if rollout.is_file():
        lines = text_lines(rollout)
        inputs, writes, contexts = parse_codex_rollout(lines, ev.turn_of,
                                                       line_turns=rollout_line_turns(record, len(lines)))
        ev.rollout_inputs, ev.rollout_files = inputs, writes
        record.harness_info.setdefault("codex_turn_contexts", contexts)
    for line in text_lines(root / PROMPTS_FILE):
        try:
            prompt = json.loads(line)
        except ValueError:
            continue
        if not isinstance(prompt, dict):
            continue
        turn = prompt.get("turn")  # the turn the runner started the approver for
        known = isinstance(turn, int) and not isinstance(turn, bool) and 1 <= turn <= ev.turn_count
        prompt["turn"] = turn if known else ev.turn_of(_parse_ts(prompt.get("ts")))
        ev.prompts.append(prompt)
    ev.audit_calls = _audit_calls(ev)
    ev.runs = _runs(ev)
    _plans(ev)
    _ledger_turns(ev)
    _sim_commands(ev)
    _audit_io(ev)
    _config(ev)
    return ev
