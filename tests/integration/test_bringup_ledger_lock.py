"""The step ledger's lock (``bringup/ledger.py``): an inter-process ``filelock`` that the operating system releases
when its holder dies.

A ``done`` killed while it holds the lock (a closed terminal, a power cut, Ctrl-Break) leaves at most the lock file
behind; the next ``done`` takes the lock at once instead of waiting until that file counts as stale. A lock a live
process holds still keeps every other writer out: the writer waits ``LOCK_TIMEOUT_S`` and then refuses with nothing
written. Writers in several processes keep one hash chain.
"""

from __future__ import annotations

import multiprocessing
import os
import time
from pathlib import Path

import pytest

from b1500_test_agent.bringup import ledger as bringup_ledger
from b1500_test_agent.bringup.ledger import append_entry, read_ledger
from b1500_test_agent.models.validation import LedgerEntry
from tests.unit.test_stored_digests import sample_entry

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
    """Child (spawn): start an append and die while it holds the ledger lock (``os._exit``: no clean-up of any kind
    runs, as for a killed process)."""

    def build(_seq: int, _prev: str) -> LedgerEntry:
        os._exit(KILLED)

    append_entry(Path(ledger), build)
    os._exit(3)


def _hold_the_lock(ledger: str, holding: str, release: str) -> None:
    """Child (spawn): append one entry, holding the lock until the file ``release`` exists (``holding`` says it has
    the lock)."""

    def build(seq: int, prev: str) -> LedgerEntry:
        Path(holding).write_text("held", encoding="utf-8")
        _wait_for(Path(release))
        return sample_entry(seq, prev)

    append_entry(Path(ledger), build)


def _append_many(ledger: str, count: int) -> None:
    """Child (spawn): ``count`` appends, each taking the lock on its own."""
    for _ in range(count):
        append_entry(Path(ledger), lambda seq, prev: sample_entry(seq, prev))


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
    assert read.problems == [] and [e.sha256 for e in read.entries] == [entry.sha256]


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
    append_entry(ledger, lambda seq, prev: sample_entry(seq, prev))
    read = read_ledger(ledger)
    assert read.problems == [] and [e.seq for e in read.entries] == [1, 2]


def test_writers_in_several_processes_keep_one_hash_chain(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    children = [SPAWN.Process(target=_append_many, args=(str(ledger), 15)) for _ in range(3)]
    for child in children:
        child.start()
    for child in children:
        child.join(WAIT_S * 2)
    assert [child.exitcode for child in children] == [0, 0, 0]
    read = read_ledger(ledger)
    assert read.problems == [] and [e.seq for e in read.entries] == list(range(1, 46))
