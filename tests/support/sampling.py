"""Helpers of the sampling recipes (kind ``smu_sampling``): plans compiled by the kind against the example station
(``compile_recipe``, ``program_of``) with the measured elements a run reads back (``element``, ``chain_program``),
runs of a request on the simulator (``run_request``, ``by_quantity``, ``truth_device``) and the test-only pin map and
DUT profile of ``generic.smu_sampling`` (``GENERIC_CONFIG``)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from b1500_test_agent.catalog.kinds.smu_sampling import SamplingProgram, SmuSamplingKind
from b1500_test_agent.catalog.planner import bind_roles, resolve_params
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.config import load_config
from b1500_test_agent.models.analysis import ExtractionResult
from b1500_test_agent.models.run import RunSummary
from b1500_test_agent.service import B1500Service
from b1500_test_agent.transport.sim.devices import Circuit
from b1500_test_agent.transport.sim.format import Element
from tests.support.plans import example_station, pin_map
from tests.support.repo import REPO_ROOT
from tests.support.world import World

# -- compiling the sampling recipes (kind smu_sampling) --------------------------------------------------------------


REGISTRY = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)

STATION = example_station()

KIND = SmuSamplingKind()

GATE, DRAIN = 5, 3  # rules-factory mosfet-4t: gate SMU5 (MPSMU), drain SMU3 (HRSMU), source/bulk GNDU


def compile_recipe(recipe_id: str, *, pm: Any = None, **values: Any):
    rec = REGISTRY.get(recipe_id)
    binding = bind_roles(rec, pm or pin_map(), STATION, "mosfet-4t")
    return KIND.compile(rec, resolve_params(rec, values)[0], binding, STATION)


def program_of(compiled: Any) -> SamplingProgram:
    return SamplingProgram.model_validate(json.loads(json.dumps(compiled.program)))


XE_AT = datetime(2026, 11, 19, 10, 0, 0, tzinfo=UTC)


def chain_program() -> SamplingProgram:
    return program_of(compile_recipe("reliability.tddb_cvs", v_stress=4.5, duration=100.0, interval=2.0))


def element(index: int, t: float | None, value: float, status: str = "N", ch: int = GATE) -> str:
    """One sample of one measured channel as the simulator formats it: index, [time stamp,] value."""
    parts = [Element("N", ch, "X", float(index)).text()]
    if t is not None:
        parts.append(Element("N", ch, "T", t).text())
    parts.append(Element(status, ch, "I", value).text())
    return ",".join(parts)


# -- running the sampling recipes on the simulator -------------------------------------------------------------------


def run_request(service: B1500Service, request: dict[str, Any], **params: Any) -> tuple[Any, RunSummary]:
    """Validate (confirming with the plan's own summary when asked, the test stands in for the human) and run to the
    end (following an asynchronous run)."""
    validation = service.validate_plan(**{**request, "params": params})
    assert validation.ok and validation.plan_id is not None, validation.message
    if validation.tier == "ok":
        result = service.run_plan(validation.plan_id)
    else:
        assert validation.tier == "needs_confirmation" and validation.summary is not None
        result = service.run_confirmed_plan(validation.plan_id, validation.summary)
    if result.outcome == "running":
        final = service.follow_run(result.run_id or "")
        assert final is not None
        result = final
    return validation, result


def by_quantity(results: list[ExtractionResult]) -> dict[str, ExtractionResult]:
    return {r.quantity: r for r in results}


def truth_device(world: World) -> Any:
    return Circuit(load_config(world.paths).sim_scenario).devices["dut"]  # type: ignore[arg-type]


# -- test-only config of generic.smu_sampling ------------------------------------------------------------------------


GENERIC_CONFIG: dict[str, Any] = {
    "pinmaps/generic-sampling-2t.yaml": {"certainty": "verified", "terminals": {"stress": 3, "ground": "GNDU"}},
    "duts/generic-sampling-2t.yaml": {"device_type": "resistor", "terminals": {
        "stress": {"max_abs_v": 2.0, "max_abs_i": 1e-3}, "ground": {"max_abs_v": 0.0, "max_abs_i": 1e-3}}},
}
