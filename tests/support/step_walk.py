"""Recording bring-up steps the way the rehearsal does, for the step and ledger tests: the evidence options of a step
(``args_for``), one ``bringup done`` call (``done``, ``record``) and the walks through deployment and session start, S0
and L0 (``walk_deployment_and_start``, ``walk_s0``, ``walk_l0``)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from b1500_test_agent.bringup import station as bringup_station
from b1500_test_agent.bringup import steps as bringup_steps
from b1500_test_agent.bringup.ledger import effective_kind, load_steps
from b1500_test_agent.bringup.verify import StepArgs
from b1500_test_agent.models.validation import StepDone, StepSpec
from b1500_test_agent.service import B1500Admin, B1500Service
from tests.support.world import REPO_ROOT

STEPS = load_steps(REPO_ROOT)

DOCTOR_OK = [("python", "PASS", "3.12"), ("harness files", "PASS", "wired"),
             ("harness versions", "PASS", "= validated")]

HUMAN = {"human": "done", "by": "Owner"}


def args_for(step_id: str, **extra: Any) -> StepArgs:
    """The evidence options a rehearsal gives ``step_id`` (the human's "done", observation keys), plus ``extra``."""
    spec = STEPS.get(step_id)
    if spec is None:
        return StepArgs(**extra)
    kind = effective_kind(spec, "sim")
    values: dict[str, Any] = {}
    if spec.who == "human" or kind == "confirm":
        values.update(HUMAN)
    if kind == spec.verify:
        values["observe"] = tuple(f"{key}=seen" for key in spec.keys)
    values.update(extra)
    return StepArgs(**values)


def done(service: B1500Service, step_id: str, *, doctor: list[tuple[str, str, str]] | None = None,
         now: datetime | None = None, **extra: Any) -> StepDone:
    lines = DOCTOR_OK if doctor is None else doctor
    return bringup_steps.done(service, step_id, args_for(step_id, **extra), doctor=lambda: lines, now=now)


def record(service: B1500Service, step_id: str, **extra: Any) -> StepDone:
    result = done(service, step_id, **extra)
    assert result.ok and result.recorded and result.entry is not None, result.message
    assert result.entry.verdict == "pass" and result.entry.step == step_id
    return result


def rehearsable(specs: list[StepSpec]) -> list[str]:
    return [s.id for s in specs if effective_kind(s, "sim") is not None]


def walk_deployment_and_start(service: B1500Service) -> None:
    for step_id in [*rehearsable(STEPS.deployment), *rehearsable(STEPS.session_start)]:
        record(service, step_id)


def walk_s0(service: B1500Service) -> None:
    for step_id in rehearsable(STEPS.stages["S0"]):
        record(service, step_id)


def walk_l0(service: B1500Service) -> None:
    admin = B1500Admin(service)
    for step_id in rehearsable(STEPS.stages["L0"]):
        extra: dict[str, Any] = {}
        spec = STEPS.get(step_id)
        assert spec is not None
        if spec.verify == "probe":
            report = admin.probe()
            assert report.ok and report.simulated, report.message
            extra["probe"] = "latest"
        elif spec.verify == "proposal" and effective_kind(spec, "sim") == "proposal":
            proposal = bringup_station.propose_station(service)
            assert proposal.ok and proposal.path is not None, proposal.message
            extra["drafts"] = (proposal.path,)
        record(service, step_id, **extra)
