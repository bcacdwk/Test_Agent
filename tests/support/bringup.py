"""Bring-up test helpers shared by the step, record, sequence, exception and recipe-check tests: the owner's exception
file, reviewed hardware records in the test's own tree, and a simulator ledger that reached a stage (synthetic
passing entries, the human's deferral)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from b1500_test_agent.bringup import ledger as bringup_ledger
from b1500_test_agent.bringup import steps as bringup_steps
from b1500_test_agent.bringup.ledger import effective_kind
from b1500_test_agent.bringup.verify import StepArgs
from b1500_test_agent.models.validation import EXCEPTIONS_DIR, VALIDATION_DIR, LedgerEntry, RecordStep, ValidationRecord
from b1500_test_agent.service import B1500Service
from tests.support.step_walk import STEPS
from tests.support.world import World

ACCEPTED: dict[str, Any] = {"reason": "no 1 Ohm standard on this station", "accepted_by": "Owner",
                            "accepted_on": "2026-12-04"}
"""The fields of an accepted exception besides ``step``, as the owner writes them."""


def write_exception(root: Path, step: str, *, name: str | None = None, text: str | None = None,
                    **fields: Any) -> Path:
    """The owner's exception file of ``step`` under ``root``'s ``validation/hw/exceptions/``: ``name`` (default
    ``<step>.yaml``), the ``ACCEPTED`` fields overridden by ``fields`` (``None`` leaves a field out), or ``text``
    verbatim."""
    folder = root.joinpath(*EXCEPTIONS_DIR)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (name or f"{step}.yaml")
    data = {"step": step, **ACCEPTED, **fields}
    path.write_text(text if text is not None else yaml.safe_dump({k: v for k, v in data.items() if v is not None}),
                    encoding="utf-8")
    return path


def write_reviewed(root: Path, stage: str, keys: Iterable[str | None], *,
                   steps: list[RecordStep] | None = None) -> None:
    """Reviewed records (result pass, reviewer Owner) of ``keys`` of ``stage`` (``None``: the stage record) under
    ``root``'s ``validation/hw/``; ``steps``: the step rows each record lists (a hardware record's form)."""
    folder = root.joinpath(*VALIDATION_DIR)
    folder.mkdir(parents=True, exist_ok=True)
    for number, key in enumerate(keys):
        record = ValidationRecord(stage=stage, recipe_id=key, recipe_version=1 if key else None,
                                  recipe_sha256="0" * 64 if key else None,
                                  runs=[f"H20261203T0930{number:02d}Z-1a2b"] if key else [], result="pass",
                                  reviewer="Owner", reviewed_on=date(2026, 12, 4), steps=steps or [])
        (folder / record.file_name()).write_text(yaml.safe_dump(record.model_dump(mode="json"), sort_keys=False),
                                                 encoding="utf-8")


def ledger_file(world: World) -> Path:
    """The simulator step ledger of ``world``."""
    return world.state_dir / "bringup" / "ledger-sim.jsonl"


def passed_through(world: World, service: B1500Service, *stages: str, skip: tuple[str, ...] = ()) -> None:
    """Synthetic passing entries, now, for the deployment, the session start and every rehearsed step of ``stages``
    (review steps and ``skip`` left out): the ledger of a session that reached the next stage."""
    now = service.executor.now()
    specs = [*STEPS.deployment, *STEPS.session_start, *(s for stage in stages for s in STEPS.stages[stage])]
    for each in specs:
        kind = effective_kind(each, "sim")
        if kind is None or each.is_review or each.id in skip:
            continue
        bringup_ledger.append_entry(ledger_file(world), lambda seq, each=each, kind=kind: LedgerEntry(
            seq=seq, step=each.id, ts=now, backend="sim", actor="agent", verify=kind, verdict="pass", reason="test"))


def defer(service: B1500Service, step_id: str, **extra: Any) -> Any:
    """``bringup done STEP --defer`` with the human's words (``extra`` overrides)."""
    values: dict[str, Any] = {"human": "no load standard in the lab today", "by": "Owner", "defer": True}
    values.update(extra)
    return bringup_steps.done(service, step_id, StepArgs(**values), doctor=list)
