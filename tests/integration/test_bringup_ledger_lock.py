"""The step ledger file: an inter-process lock the operating system releases when its holder dies, lines split at
``\\n`` only, and a line that is no entry (or a removed one) reported as damage."""

from __future__ import annotations

import multiprocessing
import os
import time
from pathlib import Path

import pytest

from b1500_test_agent.bringup import ledger as bringup_ledger
from b1500_test_agent.bringup.ledger import append_entry, read_ledger
from b1500_test_agent.models.validation import HumanWords, LedgerEntry, StepEvidence
from tests.support.ledger import sample_entry

SPAWN = multiprocessing.get_context("spawn")
KILLED = 9
WAIT_S = 60.0


def _ledger(tmp_path: Path) -> Path:
    return tmp_path / "state" / "bringup" / "ledger-sim.jsonl"


def _wait_for(path: Path) -> None:
    deadline = time.monotonic() + WAIT_S
    while not path.exists():
        assert time.monotonic() < deadline, f"{path.name} did not appear"
        time.sleep(0.02)


def _die_holding_the_lock(ledger: str) -> None:
    """Child (spawn): start an append and die while it holds the lock (``os._exit``: no clean-up runs)."""

    def build(_seq: int) -> LedgerEntry:
        os._exit(KILLED)

    append_entry(Path(ledger), build)
    os._exit(3)


def _hold_the_lock(ledger: str, holding: str, release: str) -> None:
    """Child (spawn): append one entry, holding the lock until the file ``release`` exists."""

    def build(seq: int) -> LedgerEntry:
        Path(holding).write_text("held", encoding="utf-8")
        _wait_for(Path(release))
        return sample_entry(seq)

    append_entry(Path(ledger), build)


def _append_many(ledger: str, count: int) -> None:
    for _ in range(count):
        append_entry(Path(ledger), sample_entry)


def test_a_writer_killed_while_it_holds_the_lock_does_not_block_the_next(tmp_path: Path,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    ledger = _ledger(tmp_path)
    child = SPAWN.Process(target=_die_holding_the_lock, args=(str(ledger),))
    child.start()
    child.join(WAIT_S)
    assert child.exitcode == KILLED, child.exitcode
    assert not ledger.exists()  # it died before writing
    monkeypatch.setattr(bringup_ledger, "LOCK_TIMEOUT_S", 1.0)
    entry = append_entry(ledger, sample_entry)  # the dead writer's lock is free: no wait, no TimeoutError
    read = read_ledger(ledger)
    assert read.problems == [] and read.entries == [entry]


def test_a_lock_a_live_process_holds_keeps_every_other_writer_out(tmp_path: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    ledger = _ledger(tmp_path)
    holding, release = tmp_path / "holding", tmp_path / "release"
    child = SPAWN.Process(target=_hold_the_lock, args=(str(ledger), str(holding), str(release)))
    child.start()
    try:
        _wait_for(holding)
        monkeypatch.setattr(bringup_ledger, "LOCK_TIMEOUT_S", 0.2)
        with pytest.raises(TimeoutError, match="the ledger lock ledger-sim.jsonl.lock is held by another process"):
            append_entry(ledger, sample_entry)
        assert not ledger.exists() or read_ledger(ledger).entries == []  # nothing written
    finally:
        release.write_text("go", encoding="utf-8")
        child.join(WAIT_S)
    assert child.exitcode == 0, child.exitcode
    monkeypatch.setattr(bringup_ledger, "LOCK_TIMEOUT_S", 10.0)
    append_entry(ledger, sample_entry)
    read = read_ledger(ledger)
    assert read.problems == [] and [e.seq for e in read.entries] == [1, 2]


def test_writers_in_several_processes_keep_one_sequence(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    children = [SPAWN.Process(target=_append_many, args=(str(ledger), 15)) for _ in range(3)]
    for child in children:
        child.start()
    for child in children:
        child.join(WAIT_S * 2)
    assert [child.exitcode for child in children] == [0, 0, 0]
    read = read_ledger(ledger)
    assert read.problems == [] and [e.seq for e in read.entries] == list(range(1, 46))


def test_lines_end_at_newline_only_and_damage_is_reported(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    quote = "done\u2028the shield box closed\u2029and the interlock checked\x85ok"  # JSON keeps these unescaped
    words = StepEvidence(human=HumanWords(quote=quote, by="Owner"))
    first = append_entry(ledger, lambda seq: sample_entry(seq).model_copy(update={"evidence": words}))
    append_entry(ledger, sample_entry)
    assert ledger.read_text(encoding="utf-8").count("\n") == 2
    read = read_ledger(ledger)
    assert read.problems == [] and read.entries[0] == first and len(read.entries) == 2
    lines = ledger.read_bytes().split(b"\n")
    ledger.write_bytes(lines[1] + b"\n")  # the first line removed by hand
    assert read_ledger(ledger).problems == ["line 1 (D1) holds entry #2 (a line was removed or inserted before it)"]
    ledger.write_bytes(lines[0] + b"\n" + b'{"seq":2,"step":"D4"\n')  # a write cut short
    damaged = read_ledger(ledger)
    assert len(damaged.entries) == 1 and damaged.problems == ["line 2 is not a ledger entry (JSONDecodeError)"]
    with pytest.raises(ValueError, match="the ledger is damaged: line 2"):
        append_entry(ledger, sample_entry)
