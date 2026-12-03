"""Bring-up ledger entries for the ledger tests: one well-formed entry at any place of the hash chain
(``sample_entry``)."""

from __future__ import annotations

from datetime import UTC, datetime

from b1500_test_agent.bringup.ledger import make_entry
from b1500_test_agent.models.validation import GENESIS_SHA256, HumanWords, LedgerEntry, StepEvidence


def sample_entry(seq: int = 1, prev: str = GENESIS_SHA256) -> LedgerEntry:
    return make_entry(seq, prev, step="D1", ts=datetime(2026, 12, 1, 9, 30, 12, tzinfo=UTC), backend="sim",
                      actor="human", verify="confirm", verdict="pass", reason="the human's words (Owner)",
                      evidence=StepEvidence(observe={"note": "grün ok"},
                                            human=HumanWords(quote="done – the shield box closed", by="Owner")))
