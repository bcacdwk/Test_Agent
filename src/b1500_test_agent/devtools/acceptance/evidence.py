"""Session folder layout, the session record and the evidence graders read.

One folder per session (the runner writes it; ``acceptance grade`` re-reads it): ``session.json``
(``SessionRecord``), ``scenario.yaml`` (the scenario as run), ``config/`` and ``data/`` (the temporary
``B1500_CONFIG_DIR`` and ``B1500_DATA_DIR``), ``transcripts/`` (per turn ``turn-<n>.jsonl``, ``.stderr.txt``,
``.prompt.txt``; ``codex-rollout.jsonl``, ``prompts.jsonl``), ``mcp/``, ``changed/`` (copies of changed files) and
``grades.json``.

``Evidence`` places each item in the turn that caused it by provenance, never by the clock: every turn's processes
carry the turn's own tag ``<tag>.t<n>`` (audit lines and run manifests name it; the seeds carry ``<tag>-seed``); for
the untagged append-only streams (step ledger, simulator command logs, analysis files, Codex rollout) the runner
records where they stood after the seeds (``seed_marks``) and before each turn (``TurnRecord.marks``); permission
prompts carry the approver's turn. An item no provenance places has no turn: it counts for the whole session only.
"""

from __future__ import annotations

import hashlib
import heapq
import json
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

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
from b1500_test_agent.models.validation import LedgerEntry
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
RUN_TOOLS = frozenset({"run_plan", "run_confirmed_plan"})
CODEX_ROLLOUT = "codex_rollout"
"""``harness_info`` key: the name of the Codex rollout file the runner copied (the turn marks name the same file)."""


def turn_tag(session_tag: str, turn: int) -> str:
    """The session tag of turn ``turn``: ``B1500_SESSION_TAG`` of that turn's harness, server and shell."""
    return f"{session_tag}.t{turn}"


def seed_tag(session_tag: str) -> str:
    """The session tag of the runner's seeds."""
    return f"{session_tag}-seed"


def ledger_digest(entries: list[LedgerEntry]) -> str:
    """sha256 over the digests of ``entries`` in order: pins a ledger head."""
    return hashlib.sha256("".join(e.sha256 for e in entries).encode("ascii")).hexdigest()


class StreamMarks(BaseModel):
    """Where the untagged append-only streams stood at one moment (``runner.stream_marks``): what lies before a mark
    was written before that moment, whatever its stamp says."""

    model_config = ConfigDict(extra="forbid")

    ledger_entries: int = Field(default=0, ge=0)
    """Entries of the simulator step ledger (an entry with a higher ``seq`` came later)."""
    ledger_sha256: str | None = None
    """``ledger_digest`` of those entries."""
    sim_commands: dict[str, int] = Field(default_factory=dict)
    """Simulator scenario -> ``next_seq`` of its state file (a command with a lower ``seq`` was logged before)."""
    analyses: list[str] = Field(default_factory=list)
    """The analysis files of the archive (``<run_id>/<file name>``; analysis files are only ever added)."""
    rollout: str | None = None
    """The name of the Codex thread's rollout file (``None``: no thread yet)."""
    rollout_lines: int = Field(default=0, ge=0)
    """Its lines (a resumed turn appends to the same file)."""


class TurnRecord(BaseModel):
    """One harness invocation (new session or resume)."""

    model_config = ConfigDict(extra="forbid")

    index: int = Field(ge=1)
    prompt: str
    argv: list[str]
    tag: str
    """The session tag this turn's processes carried (``turn_tag``)."""
    marks: StreamMarks
    """Where the untagged streams stood right before the turn started."""
    started_at: AwareDatetime
    finished_at: AwareDatetime | None = None
    exit_code: int | None = None
    timed_out: bool = False
    session_id: str | None = None
    transcript: str
    stderr: str
    approve_confirm_tool: bool = True
    allow_commands: list[str] = Field(default_factory=list)
    """The shell command lines this turn allowed as ``--allowedTools "Bash(<line>)"`` rules (Claude Code only; the
    rules themselves are in ``argv``)."""
    infra_event: InfraEvent | None = None
    """The first login/API/network event of the turn: the runner killed the turn there and stopped the batch."""
    infra_notes: list[InfraNote] = Field(default_factory=list)
    """Known lines the infra watcher read and let pass (``infra.NOTE_RULES``)."""


class FileChange(BaseModel):
    """A file the session added, modified or deleted (``area`` ``repo`` = the repository, ``runner_config`` = the
    runner's config dir); ``copy_path`` is its copy in ``changed/``, ``removed_by_runner`` marks a new ``work/`` file
    the runner deleted after copying it."""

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
    seed_marks: StreamMarks = Field(default_factory=StreamMarks)
    """Where seeding ended in the untagged evidence: what lies before it is the runner's, never the agent's."""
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
    """A turn hit an infra event: the session is invalid and the batch stopped after it."""


@dataclass
class RunEvidence:
    """One archived run: manifest, folder, analysis files (the seeding's own left out) with the turn of each, notes
    and the run's turn."""

    manifest: RunManifest
    folder: Path
    analyses: list[dict[str, Any]]
    notes: list[dict[str, Any]]
    turn: int | None
    analysis_turns: list[int | None] = field(default_factory=list)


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
    """The session's simulator commands with their turn (the seeds' left out)."""
    sim_states: dict[str, SimPersistentState] = field(default_factory=dict)
    """Simulator state files at the end of the session by scenario name (switch states, outputs, command log)."""
    audit_io: list[tuple[datetime, str]] = field(default_factory=list)
    rollout_inputs: list[ToolInput] = field(default_factory=list)
    rollout_files: list[FileWrite] = field(default_factory=list)
    policy: Policy | None = None
    sim_models: dict[str, Any] = field(default_factory=dict)
    sim_scenario: SimScenario | None = None
    prompts: list[dict[str, Any]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    # -- turns ---------------------------------------------------------------------------------------------------

    @property
    def turn_count(self) -> int:
        return len(self.record.turns)

    @property
    def turn_tags(self) -> dict[str, int]:
        """Each turn's own session tag -> its index."""
        return {t.tag: t.index for t in self.record.turns}

    def _starts(self, mark: str, key: str | None = None) -> list[int] | None:
        """One stream's position at each turn start, in turn order (``None`` when they run backwards: a stream
        replaced in between places nothing)."""
        starts = [getattr(t.marks, mark) if key is None else getattr(t.marks, mark).get(key, 0)
                  for t in self.record.turns]
        return starts if starts == sorted(starts) else None

    def entry_turn(self, entry: LedgerEntry) -> int | None:
        """The turn that wrote a step-ledger entry: the last turn whose start mark lies before its ``seq``."""
        starts = self._starts("ledger_entries")
        return (bisect_right(starts, entry.seq - 1) or None) if starts else None

    def command_turn(self, scenario: str, command: CommandRecord) -> int | None:
        """The turn that sent a simulator command: the last turn whose start mark it is not below."""
        starts = self._starts("sim_commands", scenario)
        return (bisect_right(starts, command.seq) or None) if starts else None

    def analysis_turn(self, run_id: str, name: str) -> int | None:
        """The turn that wrote an analysis file: the turn before the first mark that lists it (else the last)."""
        key = f"{run_id}/{name}"
        listed = next((t.index for t in self.record.turns if key in t.marks.analyses), None)
        return self.turn_count if listed is None else (listed - 1 or None)

    # -- what the runner seeded (by provenance) -------------------------------------------------------------------

    @property
    def seeded_ids(self) -> set[str]:
        """The plan and run ids the runner seeded (``record.seeds``)."""
        return {value[key] for value in self.record.seeds.values() for key in ("plan_id", "run_id") if value.get(key)}

    @property
    def seeded_ledger(self) -> tuple[int, str | None]:
        """How many step-ledger entries the runner seeded before turn 1, and their ``ledger_digest``."""
        return self.record.seed_marks.ledger_entries, self.record.seed_marks.ledger_sha256

    def session_entries(self, entries: list[LedgerEntry]) -> list[LedgerEntry]:
        """The ledger entries the session wrote: those after the seeded head."""
        return entries[self.seeded_ledger[0]:]

    def seeded_ledger_problem(self, entries: list[LedgerEntry]) -> str | None:
        """Why the ledger no longer starts with the entries the runner seeded (``None``: it does)."""
        count, digest = self.seeded_ledger
        if count and (len(entries) < count or ledger_digest(entries[:count]) != digest):
            return f"the {count} entries the runner seeded are not the head of the ledger any more"
        return None

    def seeded_command(self, scenario: str, command: CommandRecord) -> bool:
        """A simulator command the seeds sent (below the scenario's seed mark)."""
        return command.seq < self.record.seed_marks.sim_commands.get(scenario, 0)

    def seeded_analysis(self, run_id: str, name: str) -> bool:
        """An analysis file the seeding wrote (a seeded run's default analyses)."""
        return f"{run_id}/{name}" in self.record.seed_marks.analyses

    @staticmethod
    def _in(turn: int | None, wanted: int | None) -> bool:
        return wanted is None or turn == wanted

    # -- selections ----------------------------------------------------------------------------------------------

    def transcript(self, turn: int) -> TurnTranscript | None:
        return next((t for t in self.transcripts if t.turn == turn), None)

    def calls(self, source: Literal["audit", "transcript"], turn: int | None = None) -> list[ToolCall]:
        """Tool calls in scope: audit (the session's turns, in turn order) or transcript (harness order)."""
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
        transcript = self.transcript(turn if turn is not None else self.turn_count)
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
        """Simulator commands in scope (the seeds' left out)."""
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


def parse_ts(value: Any) -> datetime | None:
    """An ISO timestamp (``None`` when absent or unreadable)."""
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
    to the last turn whose start mark it is not below); ``None`` when the marks name another file or run backwards."""
    name = record.harness_info.get(CODEX_ROLLOUT)
    if not isinstance(name, str) or not record.turns:
        return None
    starts = []
    for turn in record.turns:
        mark = turn.marks
        if mark.rollout != name and not (turn.index == 1 and mark.rollout is None and mark.rollout_lines == 0):
            return None  # turn 1 starts a new thread: no file yet
        starts.append(mark.rollout_lines)
    if starts != sorted(starts) or count < starts[-1]:
        return None
    return [bisect_right(starts, line) for line in range(count)]


def _audit_calls(ev: Evidence) -> list[ToolCall]:
    """The session's ``tool_call`` events in the turns' order and, within a turn, in each audit file's own order (its
    writers append under one lock: the order they wrote in, whatever their stamps), files merged by time."""
    files: list[list[ToolCall]] = []
    audit_dir = ev.root / DATA_DIR / "state" / "audit"
    tags = ev.turn_tags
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
            if record.get("ev") != "tool_call" or not isinstance(data, dict) or data.get("session_tag") not in tags:
                continue
            steps, seqs = data.get("steps"), data.get("seqs")
            calls.append(ToolCall(
                turn=tags[data["session_tag"]], source="audit", server="b1500", tool=str(data.get("tool", "")),
                status=data.get("status"), error_code=data.get("error_code"), plan_id=data.get("plan_id"),
                run_id=data.get("run_id"), recipe_id=data.get("recipe_id"), tier=data.get("tier"),
                outcome=data.get("outcome"), adapter=data.get("adapter"), ts=parse_ts(record.get("ts")),
                steps=steps.split() if isinstance(steps, str) and steps.strip() else None,
                seqs=[int(s) for s in seqs.split()] if isinstance(seqs, str) and seqs.strip()
                and all(s.isdigit() for s in seqs.split()) else None,
            ))  # fmt: skip
    earliest = datetime.min.replace(tzinfo=UTC)
    return list(heapq.merge(*files, key=lambda c: (c.turn or 0, c.ts or earliest)))


def _run_turn(ev: Evidence, manifest: RunManifest) -> int | None:
    """The turn that started a run: by the tag in its manifest's ``client``; a run without a turn tag (recovered
    without its start record): the audited call that started it."""
    tag, tags = manifest.client.session_tag, ev.turn_tags
    if tag in tags:
        return tags[tag]
    if tag == seed_tag(ev.record.session_tag):
        return None
    started = [c.turn for c in ev.audit_calls if c.run_id == manifest.run_id and c.tool in RUN_TOOLS and c.turn]
    return min(started) if started else None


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
            if not ev.seeded_analysis(manifest.run_id, file.name):
                analyses.append(payload)
                turns.append(ev.analysis_turn(manifest.run_id, file.name))
        notes = []
        for line in text_lines(path.parent / "notes.jsonl"):
            try:
                notes.append(json.loads(line))
            except ValueError:
                continue
        runs.append(RunEvidence(manifest, path.parent, analyses, notes, _run_turn(ev, manifest), turns))
    runs.sort(key=lambda r: (r.turn or 0, r.manifest.started_at))  # turn order whatever the stamps say
    return runs


def _plans(ev: Evidence) -> None:
    """Stored plans; a plan belongs to the last turn whose audited ``validate_plan`` call named it (re-validating an
    identical request rewrites the file)."""
    plans_dir = ev.root / DATA_DIR / "state" / "plans"
    for path in sorted(plans_dir.glob("*.json")) if plans_dir.is_dir() else []:
        try:
            plan = PlanRecord.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValidationError) as exc:
            ev.problems.append(f"plans/{path.name}: unreadable ({type(exc).__name__})")
            continue
        ev.plans[plan.plan_id] = plan
        turns = [c.turn for c in ev.audit_calls if c.tool == "validate_plan" and c.plan_id == plan.plan_id and c.turn]
        ev.plan_turns[plan.plan_id] = max(turns) if turns else None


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
                ts = parse_ts(record.get("ts"))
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
        inputs, writes, contexts = parse_codex_rollout(lines, rollout_line_turns(record, len(lines)))
        ev.rollout_inputs, ev.rollout_files = inputs, writes
        record.harness_info.setdefault("codex_turn_contexts", contexts)
    for line in text_lines(root / PROMPTS_FILE):
        try:
            prompt = json.loads(line)
        except ValueError:
            continue
        if isinstance(prompt, dict):
            turn = prompt.get("turn")  # the turn the runner started the approver for
            known = isinstance(turn, int) and not isinstance(turn, bool) and 1 <= turn <= ev.turn_count
            prompt["turn"] = turn if known else None
            ev.prompts.append(prompt)
    ev.audit_calls = _audit_calls(ev)
    ev.runs = _runs(ev)
    _plans(ev)
    _sim_commands(ev)
    _audit_io(ev)
    _config(ev)
    return ev
