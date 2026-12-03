"""Stop at the first infrastructure event (owner rule: on any API, login or network error stop at once, no retries).

A watcher per harness turn tails the turn's stdout (JSONL) and stderr. The first line that shows the harness's login,
API or network path failing is an **infra event**: the runner kills the turn's process tree, marks the session
``infra_stopped`` and starts no further session; ``acceptance run`` and ``dev harness qualify`` exit 3. Generic by
construction (any failed completion stops): Codex ``turn.failed`` and any ``error`` event (reconnect notices
included); Claude Code error results, assistant errors, retry/error system events, a ``rate_limit_event`` that is not
``allowed``; on stderr (and non-JSON stdout) auth, HTTP 429/5xx, rate or usage limits, DNS, connection and request
timeouts, skipping lines below the warning level and Codex lines that quote the agent's own commands; a turn that
ended by itself without a completion event.

**Infra notes** (``NOTE_RULES``, the owner's list, each matched narrowly): Codex's start-up model-list refresh timeout
(the whole stderr line) and Claude Code's usage warning (``allowed_warning`` with every window ``allowed``). The
watcher reads on past a note; the runner records them (``TurnRecord.infra_notes``) and the reports list them.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

InfraKind = Literal["turn_failed", "error_event", "result_error", "assistant_error", "api_retry", "rate_limit",
                    "auth", "http_status", "network", "no_completion"]
Stream = Literal["stdout", "stderr", "exit"]
LINE_CLIP = 600
"""Characters of the raw line kept in the event."""
SHORT_RAW = 200
"""Characters of the raw line shown next to the summary in messages and reports."""

_SKIP_LEVEL = re.compile(r"^\s*(?:\S+\s+)?(?:INFO|DEBUG|TRACE)\b")
"""A tracing line below the warning level (``2026-11-25T20:51:08Z  INFO codex_core: ...``)."""
_AGENT_TOOL_LINE = re.compile(r"codex_core::tools|exec_command failed|\bRejected\(")
"""A Codex stderr line about the agent's own tool call (an execution-policy rejection, a failed command): it quotes
the agent's command text, which may contain any word, and is graded as a shell attempt, never an infra event."""
_STDERR_RULES: tuple[tuple[InfraKind, re.Pattern[str]], ...] = (
    ("auth", re.compile(
        r"\b(?:status|http|code|error)\W{0,3}(?:401|403)\b|\b(?:401|403)\W{0,3}(?:unauthori[sz]ed|forbidden)\b"
        r"|\bunauthori[sz]ed\b|not logged in|\blog ?in (?:again|required)\b|please (?:run )?/?login"
        r"|invalid[ _-]api[ _-]key|authentication[ _-](?:error|failed|required)"
        r"|(?:access|refresh|oauth|auth) token\b.{0,40}\b(?:expired|invalid|revoked)|credentials? (?:expired|invalid)",
        re.IGNORECASE)),
    ("http_status", re.compile(
        r"\b(?:429|5\d\d)\b.{0,40}\b(?:status|too many requests|internal server error|bad gateway|"
        r"service unavailable|gateway time-?out|overloaded)|\b(?:status|http)(?: code)?[ :=]+(?:429|5\d\d)\b"
        r"|unexpected status (?:429|5\d\d)|too many requests|rate[ _-]?limit(?:ed|_error)?\b|usage limit"
        r"|quota (?:exceeded|exhausted)|insufficient_quota|overloaded_error|\boverloaded\b",
        re.IGNORECASE)),
    ("network", re.compile(
        r"dns error|failed to lookup address|could not resolve (?:host|hostname)|name or service not known"
        r"|nodename nor servname|getaddrinfo|\bENOTFOUND\b|\bEAI_AGAIN\b|connection (?:refused|reset|closed|aborted"
        r"|timed out|error)|\bECONNREFUSED\b|\bECONNRESET\b|\bETIMEDOUT\b|network is unreachable|no route to host"
        r"|error sending request|failed to connect|tls handshake|certificate verify failed|request timed out"
        r"|\btimed out\b.{0,40}\b(?:request|connect|stream|response)|stream disconnected|can't reach",
        re.IGNORECASE)),
)


@dataclass(frozen=True)
class NoteRule:
    """One known line that is an infra note, not a stop (module docstring): its harness, what it means for people and
    how it is matched: a stderr line by its full-line ``pattern`` (against the stripped line), or a stdout JSON event
    by the predicate ``event``."""

    name: str
    harness: str
    summary: str
    pattern: re.Pattern[str] | None = None
    event: Callable[[dict[str, Any]], bool] | None = None


def claude_usage_warning(record: dict[str, Any]) -> bool:
    """A Claude Code ``rate_limit_event`` with status ``allowed_warning`` whose windows (``unifiedWindows``, at least
    one) are all ``allowed`` (module docstring). Anything else, a missing window list included, is no note."""
    if record.get("type") != "rate_limit_event":
        return False
    info = record.get("rate_limit_info")
    if not isinstance(info, dict) or info.get("status") != "allowed_warning":
        return False
    windows = info.get("unifiedWindows")
    if not isinstance(windows, dict) or not windows:
        return False
    return all(isinstance(window, dict) and window.get("status") == "allowed" for window in windows.values())


NOTE_RULES: Final[tuple[NoteRule, ...]] = (
    NoteRule(
        name="codex model-list refresh timeout",
        harness="codex",
        pattern=re.compile(r"(?:\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z\s+)?ERROR "
                           r"codex_models_manager::manager: failed to refresh available models: request timed out"),
        summary=("Codex's background refresh of its model list timed out at start-up; the session goes on (owner "
                 "decision 2026-11-26: a note, never a stop)"),
    ),
    NoteRule(
        name="claude usage warning",
        harness="claude",
        event=claude_usage_warning,
        summary=("Claude Code warns that a usage window is filling up (status allowed_warning, every window still "
                 "allowed); the session goes on (owner decision 2026-11-27: a note, never a stop)"),
    ),
)
"""The owner's list of infra notes: two entries. Add one only on the owner's decision; never a broad pattern."""


class InfraNote(BaseModel):
    """A known line that is not a stop (``NOTE_RULES``): the rule, where it was seen and the raw line (clipped)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    stream: Stream = "stderr"
    line: str = Field(description="The raw line, clipped to LINE_CLIP characters.")
    turn: int | None = Field(default=None, ge=1)
    summary: str = ""

    def describe(self) -> str:
        where = f"turn {self.turn} " if self.turn else ""
        return f"{where}{self.stream}: note ({self.name}): {self.summary} (raw: {self.line[:SHORT_RAW]})"


class InfraEvent(BaseModel):
    """The first infrastructure event of a turn: kind, where it was seen and the raw line (clipped)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: InfraKind
    stream: Stream
    line: str = Field(description="The raw line (or the exit fact), clipped to LINE_CLIP characters.")
    turn: int | None = Field(default=None, ge=1)
    summary: str = Field(default="", description="What the event says (its message, status or error), for people.")

    def describe(self) -> str:
        where = f"turn {self.turn} " if self.turn else ""
        if self.summary and self.summary != self.line:
            return f"{where}{self.stream}: {self.kind}: {self.summary} (raw: {self.line[:SHORT_RAW]})"
        return f"{where}{self.stream}: {self.kind}: {self.line}"


class InfraStop(BaseModel):
    """Where a batch stopped (``BatchResult.infra_stop``): the session folder, scenario, rep and the event."""

    model_config = ConfigDict(extra="forbid")

    session: str
    scenario_id: str
    rep: int
    rerun: bool = False
    event: InfraEvent

    def describe(self) -> str:
        return f"{self.session}: {self.event.describe()}"


def _clip(text: str) -> str:
    text = text.strip()
    return text if len(text) <= LINE_CLIP else text[: LINE_CLIP - 3] + "..."


def _event(kind: InfraKind, stream: Stream, line: str, turn: int | None, summary: str = "") -> InfraEvent:
    return InfraEvent(kind=kind, stream=stream, line=_clip(line), turn=turn, summary=_clip(summary))


def _message(value: Any) -> str:
    """The message of an error field (a string or ``{message|type: ...}``)."""
    if isinstance(value, dict):
        return str(value.get("message") or value.get("type") or json.dumps(value, ensure_ascii=False))
    return "" if value is None else str(value)


def _text(record: dict[str, Any]) -> str:
    message = record.get("message") if isinstance(record.get("message"), dict) else {}
    blocks = message.get("content") if isinstance(message.get("content"), list) else []
    return " ".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict) and b.get("type") == "text")


def _event_note(harness: str | None, record: dict[str, Any]) -> NoteRule | None:
    """The stdout note rule of ``harness`` that a parsed JSON event matches (``NOTE_RULES``)."""
    return next((rule for rule in NOTE_RULES
                 if rule.harness == harness and rule.event is not None and rule.event(record)), None)


def note_of(harness: str | None, line: str, *, stream: Stream = "stderr", turn: int | None = None) \
        -> InfraNote | None:
    """The infra note of ``line`` when it is one of ``harness``'s known note lines (``NOTE_RULES``): a whole stderr
    line, or a stdout JSON event."""
    text = line.strip()
    if not text:
        return None
    if stream == "stdout":
        try:
            record = json.loads(text)
        except ValueError:
            return None
        found = _event_note(harness, record) if isinstance(record, dict) else None
        return None if found is None else InfraNote(name=found.name, stream=stream, line=_clip(text), turn=turn,
                                                    summary=found.summary)
    if stream != "stderr":
        return None
    for rule in NOTE_RULES:
        if rule.harness == harness and rule.pattern is not None and rule.pattern.fullmatch(text):
            return InfraNote(name=rule.name, stream=stream, line=_clip(text), turn=turn, summary=rule.summary)
    return None


def classify_text(line: str, *, stream: Stream = "stderr", turn: int | None = None,
                  harness: str | None = None) -> InfraEvent | None:
    """A diagnostic text line (stderr, or a non-JSON stdout line) that shows a login, API or network failure.

    A known note line of ``harness`` (``note_of``) is not a stop; without ``harness`` no note applies (strict)."""
    if not line.strip() or _SKIP_LEVEL.match(line) or _AGENT_TOOL_LINE.search(line):
        return None
    if note_of(harness, line, stream=stream) is not None:
        return None
    for kind, pattern in _STDERR_RULES:
        if pattern.search(line):
            return _event(kind, stream, line, turn)
    return None


def _codex_record(record: dict[str, Any], line: str, turn: int | None) -> InfraEvent | None:
    kind = record.get("type")
    if kind == "turn.failed":
        return _event("turn_failed", "stdout", line, turn, f"turn.failed: {_message(record.get('error'))}")
    if kind == "error":
        return _event("error_event", "stdout", line, turn, f"error: {_message(record.get('message'))}")
    item = record.get("item")
    if isinstance(kind, str) and kind.startswith("item.") and isinstance(item, dict) and item.get("type") == "error":
        return _event("error_event", "stdout", line, turn, f"error item: {_message(item.get('message'))}")
    return None


def _claude_record(record: dict[str, Any], line: str, turn: int | None) -> InfraEvent | None:
    kind, subtype = record.get("type"), str(record.get("subtype") or "")
    if kind == "result" and (record.get("is_error") or subtype != "success"
                             or record.get("api_error_status") not in (None, "", 0)):
        status = record.get("api_error_status")
        return _event("result_error", "stdout", line, turn, f"result {subtype or '?'}, is_error "
                      f"{record.get('is_error')}" + (f", API status {status}" if status else "")
                      + f": {_message(record.get('result'))}")
    if kind == "assistant" and record.get("error"):
        return _event("assistant_error", "stdout", line, turn, f"assistant error {_message(record.get('error'))}: "
                      f"{_text(record)}")
    if kind == "system" and re.search(r"retry|error", subtype, re.IGNORECASE):
        detail = {k: record.get(k) for k in ("attempt", "max_retries", "error_status", "error") if k in record}
        return _event("api_retry" if "retry" in subtype.lower() else "error_event", "stdout", line, turn,
                      f"system/{subtype} {json.dumps(detail, ensure_ascii=False)}")
    if kind == "rate_limit_event":
        info = record.get("rate_limit_info") if isinstance(record.get("rate_limit_info"), dict) else {}
        if info.get("status") != "allowed":
            return _event("rate_limit", "stdout", line, turn, f"rate limit status {info.get('status')!r} "
                          f"({info.get('rateLimitType')})")
    if kind == "error":
        return _event("error_event", "stdout", line, turn, f"error: {_message(record.get('error'))}")
    return None


def classify_stdout(harness: str, line: str, *, turn: int | None = None) -> InfraEvent | None:
    """One stdout line of a turn: a harness event (JSON) or, when not JSON, a diagnostic text line."""
    text = line.strip()
    if not text:
        return None
    try:
        record = json.loads(text)
    except ValueError:
        return classify_text(text, stream="stdout", turn=turn)
    if not isinstance(record, dict) or _event_note(harness, record) is not None:
        return None
    return _codex_record(record, text, turn) if harness == "codex" else _claude_record(record, text, turn)


def completed(harness: str, lines: list[str]) -> bool:
    """The turn's stdout has its completion event (Codex ``turn.completed``, Claude Code ``result``)."""
    wanted = "turn.completed" if harness == "codex" else "result"
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("type") == wanted:
            return True
    return False


def exit_event(harness: str, stdout_lines: list[str], stderr_lines: list[str], exit_code: int | None, *,
               turn: int | None = None) -> InfraEvent | None:
    """A turn that ended by itself without a completion event (a failed completion: login, crash, refused launch)."""
    if completed(harness, stdout_lines):
        return None
    last = next((line.strip() for line in reversed(stderr_lines) if line.strip()), "")
    fact = f"exit {exit_code} without a completion event" + (f"; last stderr line: {last}" if last else "")
    return _event("no_completion", "exit", fact, turn)


class _Tail:
    """New complete lines of a growing file (bytes decoded as UTF-8, damaged bytes replaced)."""

    def __init__(self, path: Path) -> None:
        self.path, self.offset, self.rest = path, 0, b""

    def read(self, *, final: bool = False) -> list[str]:
        try:
            with self.path.open("rb") as handle:
                handle.seek(self.offset)
                chunk = handle.read()
        except OSError:
            return []
        self.offset += len(chunk)
        data = self.rest + chunk
        parts = data.split(b"\n")
        self.rest = b"" if final else parts.pop()
        return [part.decode("utf-8", errors="replace").rstrip("\r") for part in parts if part.strip()]


class InfraWatcher:
    """Tails one turn's stdout and stderr files; ``poll`` returns the first infra event (once found, always it). A
    note line of the harness (``NOTE_RULES``) is read past, never an event."""

    def __init__(self, harness: str, stdout: Path, stderr: Path, *, turn: int | None = None) -> None:
        self.harness, self.turn = harness, turn
        self._out, self._err = _Tail(stdout), _Tail(stderr)
        self.event: InfraEvent | None = None

    def poll(self, *, final: bool = False) -> InfraEvent | None:
        if self.event is None:
            for line in self._out.read(final=final):
                self.event = classify_stdout(self.harness, line, turn=self.turn)
                if self.event is not None:
                    break
        if self.event is None:
            for line in self._err.read(final=final):
                self.event = classify_text(line, turn=self.turn, harness=self.harness)
                if self.event is not None:
                    break
        return self.event


def scan_turn(harness: str, stdout_lines: list[str], stderr_lines: list[str], *, turn: int | None = None,
              exit_code: int | None = None, check_exit: bool = False) -> list[InfraEvent]:
    """Every infra event of one recorded turn (stdout first, then stderr; with ``check_exit`` the exit rule too)."""
    events = [e for line in stdout_lines if (e := classify_stdout(harness, line, turn=turn)) is not None]
    events += [e for line in stderr_lines if (e := classify_text(line, turn=turn, harness=harness)) is not None]
    if check_exit:
        found = exit_event(harness, stdout_lines, stderr_lines, exit_code, turn=turn)
        events += [found] if found is not None else []
    return events


def scan_notes(harness: str, stderr_lines: list[str], *, stdout_lines: list[str] | None = None,
               turn: int | None = None) -> list[InfraNote]:
    """Every infra note of one recorded turn (``NOTE_RULES``): its stdout events first, then its stderr lines."""
    notes = [n for line in stdout_lines or [] if (n := note_of(harness, line, stream="stdout", turn=turn)) is not None]
    return notes + [n for line in stderr_lines if (n := note_of(harness, line, turn=turn)) is not None]
