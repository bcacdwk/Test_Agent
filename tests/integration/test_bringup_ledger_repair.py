"""A torn last line of the step ledger and its human-only repair; appends reach the disk.

A power cut during an append can leave the ledger's final line cut short (inside a multi-byte character too). The
ledger then reads as damaged up to that line: ``next`` and ``done`` refuse and name the repair, ``check`` reports it.
``b1500 bringup check --repair-tail`` is the human's: without an interactive terminal, or with a harness marker, it is
refused before it reads anything (the test seam is ``core.is_interactive``, as for the other human-only commands);
in the human's terminal it shows the torn line, asks, and drops only that line: every earlier line stays byte for
byte, the hash chain intact, the dropped bytes kept beside the ledger, and the next ``done`` continues the chain.
Damage that is not a torn final line (an edited line, a line whose hash does not match) is never repaired here.
Every append is flushed with ``fsync``, and a complete last entry whose line end was lost is closed before the next.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from b1500_test_agent.adapters.cli import app
from b1500_test_agent.adapters.cli import core as cli_core
from b1500_test_agent.bringup import ledger as bringup_ledger
from b1500_test_agent.bringup import steps as bringup_steps
from b1500_test_agent.bringup.ledger import append_entry, drop_torn_tail, read_ledger
from b1500_test_agent.models.validation import STAGE_FILES_DIR, STEPS_FILE, LedgerRepair
from tests.integration.helpers import REPO_ROOT, World
from tests.integration.test_bringup_steps import record
from tests.unit.test_stored_digests import sample_entry

TORN = b'{"seq":4,"step":"D7","ts":"2026-12-03T09:00:00Z","reason":"gr\xc3'
"""The start of a fourth entry cut off inside the UTF-8 bytes of a character (no line end)."""
MARKERS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "AI_AGENT", "CODEX_SANDBOX", "CODEX_MANAGED_BY_NPM")


@pytest.fixture
def ledger(world: World, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A simulator ledger of three entries plus a torn fourth line; the CLI's environment, no harness marker."""
    shutil.copytree(REPO_ROOT.joinpath(*STAGE_FILES_DIR), world.root.joinpath(*STAGE_FILES_DIR))
    shutil.copy2(REPO_ROOT.joinpath(*STEPS_FILE), world.root.joinpath(*STEPS_FILE))
    for key, value in world.env().items():
        monkeypatch.setenv(key, value)
    for name in MARKERS:
        monkeypatch.delenv(name, raising=False)
    service = world.service()
    for step in ("D1", "D4", "D6"):
        record(service, step)
    path = world.state_dir / "bringup" / "ledger-sim.jsonl"
    with path.open("ab") as handle:
        handle.write(TORN)
    return path


def _repair(*args: str, input: str | None = None) -> tuple[int, str]:
    result = CliRunner().invoke(app, ["bringup", "check", "--repair-tail", *args], input=input)
    return result.exit_code, result.output


def test_a_torn_last_line_stops_the_ledger_and_names_the_human_repair(ledger: Path, world: World) -> None:
    read = read_ledger(ledger)
    assert [e.step for e in read.entries] == ["D1", "D4", "D6"]
    assert read.problems == ["line 4 is not a ledger entry (UnicodeDecodeError)"]
    assert read.torn == (4, TORN.decode("utf-8", errors="replace"))
    service = world.service()
    shown = bringup_steps.next_step(service)
    assert not shown.ok and "bringup check --repair-tail" in shown.next_steps[0]
    refused = bringup_steps.done(service, "D7", bringup_steps.StepArgs())
    assert refused.status == "refused" and "bringup check --repair-tail" in refused.next_steps[0]
    checked = bringup_steps.check(service)
    assert not checked.ok and "its last line is torn" in checked.gaps[0].reason


def test_the_repair_is_refused_without_the_humans_terminal(ledger: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before = ledger.read_bytes()
    code, output = _repair()  # standard input is no terminal
    assert code == 1 and "bringup check --repair-tail is the human's command" in output
    assert "no interactive terminal" in output
    monkeypatch.setattr(cli_core, "is_interactive", lambda: True)
    monkeypatch.setenv("CLAUDECODE", "1")
    code, output = _repair("--json")
    assert code == 1 and "agent session marker CLAUDECODE" in output
    assert ledger.read_bytes() == before and not list(ledger.parent.glob("*.torn-*"))


def test_the_human_sees_the_line_and_only_it_is_dropped(ledger: Path, world: World,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    before = ledger.read_bytes()
    kept_lines = before[:before.rindex(b"\n") + 1]
    chain = [e.sha256 for e in read_ledger(ledger).entries]
    monkeypatch.setattr(cli_core, "is_interactive", lambda: True)  # the human's own terminal (the test seam)
    code, output = _repair(input="n\n")
    assert code == 1 and "line 4 as read: '" in output and "nothing was changed" in output
    assert ledger.read_bytes() == before
    code, output = _repair(input="y\n")
    assert code == 0, output
    assert "torn line 4 dropped" in output and "3 entries, the chain intact" in output
    assert ledger.read_bytes() == kept_lines
    after = read_ledger(ledger)
    assert after.problems == [] and after.torn is None and [e.sha256 for e in after.entries] == chain
    [kept] = ledger.parent.glob("ledger-sim.jsonl.torn-*")
    assert kept.read_bytes() == TORN
    service = world.service()
    assert bringup_steps.next_step(service).ok
    again = bringup_steps.done(service, "D7", bringup_steps.StepArgs(), doctor=lambda: [("python", "PASS", "")])
    assert again.entry is not None and again.entry.seq == 4 and again.entry.prev_sha256 == chain[-1]
    assert read_ledger(ledger).problems == []
    code, output = _repair()
    assert code == 0 and "no torn line, nothing to repair" in output


def test_only_a_torn_final_line_is_repaired(ledger: Path, world: World) -> None:
    lines = ledger.read_bytes().split(b"\n")
    edited = b"\n".join([lines[0], lines[1].replace(b'"quote":"done"', b'"quote":"done twice"'), lines[2], b""])
    ledger.write_bytes(edited)  # a hand edit in the middle, no torn line
    service = world.service()
    shown = bringup_steps.repair_preview(service)
    assert not shown.ok and shown.status == "refused" and "only a torn final line is repaired here" in shown.message
    assert "its content does not match its sha256" in shown.message
    assert ledger.read_bytes() == edited
    ledger.write_bytes(b"\n".join([*lines[:3], b'{"seq":4,"step":"D7"}', b""]))  # parses, is no entry: torn
    assert read_ledger(ledger).torn == (4, '{"seq":4,"step":"D7"}')
    complete = b"\n".join([*lines[:2], lines[2].replace(b'"quote":"done"', b'"quote":"done!"'), b""])
    ledger.write_bytes(complete)  # the last line parses but its hash does not match: an edit, not a torn write
    assert read_ledger(ledger).torn is None
    assert bringup_steps.repair_preview(service).status == "refused"


def test_a_repair_against_a_changed_ledger_drops_nothing(ledger: Path, world: World) -> None:
    torn = read_ledger(ledger).torn
    assert torn is not None
    before = ledger.read_bytes()
    with pytest.raises(ValueError, match="the ledger changed since its torn last line was shown"):
        drop_torn_tail(ledger, (torn[0], torn[1] + "x"))
    assert ledger.read_bytes() == before
    result = bringup_steps.repair_tail(world.service(), (torn[0], "another line"))
    assert isinstance(result, LedgerRepair) and result.status == "refused" and not result.dropped
    assert ledger.read_bytes() == before


def test_appends_are_flushed_to_the_disk_and_close_a_lost_line_end(world: World,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    path = world.state_dir / "bringup" / "ledger-sim.jsonl"
    synced: list[int] = []
    real = os.fsync
    monkeypatch.setattr(bringup_ledger.os, "fsync", lambda fd: (synced.append(fd), real(fd))[1])
    append_entry(path, sample_entry)
    assert len(synced) == 1
    path.write_bytes(path.read_bytes().rstrip(b"\n"))  # the line end of the last, complete entry was lost
    assert len(read_ledger(path).entries) == 1
    append_entry(path, lambda seq, prev: sample_entry(seq, prev))
    read = read_ledger(path)
    assert read.problems == [] and [e.seq for e in read.entries] == [1, 2] and len(synced) == 2
    assert path.read_bytes().count(b"\n") == 2
