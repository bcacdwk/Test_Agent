"""Bring-up test helpers: one well-formed ledger entry (``sample_entry``) and a world with the committed stage files
and ``steps.yaml`` (``with_bringup_files``; the step modules read them from the repository root)."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path

from b1500_test_agent.models.validation import STAGE_FILES_DIR, STEPS_FILE, HumanWords, LedgerEntry, StepEvidence
from tests.support.repo import REPO_ROOT


def sample_entry(seq: int = 1) -> LedgerEntry:
    return LedgerEntry(seq=seq, step="D1", ts=datetime(2026, 12, 1, 9, 30, 12, tzinfo=UTC), backend="sim",
                       actor="human", verify="confirm", verdict="pass", reason="the human's words (Owner)",
                       evidence=StepEvidence(observe={"note": "grün ok"},
                                             human=HumanWords(quote="done – the shield box closed", by="Owner")))


def with_bringup_files(root: Path) -> None:
    """Copy the committed stage files and ``steps.yaml`` under ``root``."""
    shutil.copytree(REPO_ROOT.joinpath(*STAGE_FILES_DIR), root.joinpath(*STAGE_FILES_DIR))
    shutil.copy2(REPO_ROOT.joinpath(*STEPS_FILE), root.joinpath(*STEPS_FILE))
