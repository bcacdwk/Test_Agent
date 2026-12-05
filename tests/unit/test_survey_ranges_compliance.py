"""A range survey (setting ``ranges``, kind ``smu_spot``) never asks for a fixed range above the role's compliance
range: "If the fixed range greater than the compliance value is specified, the channel uses the compliance range"
(PG p337 (4-19) Table 4-3 note b), so such a row would carry the label of a range the SMU never used."""

from __future__ import annotations

from typing import Any

import pytest

from b1500_test_agent.catalog.kinds.ranging import survey_ranges
from b1500_test_agent.catalog.kinds.smu_spot import SpotProgram
from b1500_test_agent.catalog.planner import Planner
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.catalog.schema import CompileError
from b1500_test_agent.errors import InvalidInputError
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.plan import BoundChannel, PlanRecord, PlanRequest
from b1500_test_agent.models.recipe import RoleSpec
from tests.support.plans import T0, bundle, dut, engine, example_station, pin_map_exact
from tests.support.repo import REPO_ROOT

pytestmark = pytest.mark.smu

REGISTRY = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)
OPEN = pin_map_exact("open-smus", {"smu3": 3, "smu4": 4, "smu5": 5, "smu6": 6})
OPEN_DUT = dut("open-circuit", "open", **{f"smu{n}": (0.1, 1e-3) for n in range(1, 11)})
SURVEY = RoleSpec(function="measure_only", measure=["I"], settings={"ranges": "$ranges"})
HRSMU = BoundChannel(role="smu3", terminal="smu3", channel=3, slot=3, module_type="HRSMU", module_model="B1517A")


def zero_check(**params: Any) -> PlanRecord:
    cfg = bundle(pin_maps=[OPEN], duts=[OPEN_DUT])
    req = PlanRequest.model_validate({"recipe_id": "system.zero_check", "pin_map": OPEN.name,
                                      "dut_profile": OPEN_DUT.name, "params": params})
    return Planner(REGISTRY, clock=lambda: T0).plan(req, cfg, engine(cfg))


def survey(ranges: list[float], icomp: float | None) -> list[str]:
    params = {"ranges": Quantity(value=ranges, unit="A")}
    found = survey_ranges("smu3", SURVEY, params, HRSMU, example_station(), icomp=icomp)
    assert found is not None
    return [r.label for r in found]


def test_the_default_survey_stays_inside_the_default_compliance_range() -> None:
    plan = zero_check()
    assert plan.tier == "ok", plan.rules.findings
    labels = {r.label for group in SpotProgram.model_validate(plan.program).groups for r in group}
    assert labels <= {"10pA", "1nA", "100nA", "10uA"}  # icomp 100 uA: compliance range 100 uA, 1 mA never asked


def test_a_survey_range_above_the_compliance_range_is_refused_at_compile() -> None:
    with pytest.raises(InvalidInputError, match=r"needs the 1mA range, above the 100uA compliance range.*note b"):
        zero_check(ranges=[1e-11, 1e-3])
    with pytest.raises(InvalidInputError, match=r"ranges\[1\] needs the 10uA range, above the 1uA compliance range"):
        zero_check(ranges=[1e-9, 1e-5], icomp=1e-6)


@pytest.mark.parametrize(("ranges", "icomp", "labels"), [
    ([1e-4], 1e-4, ["100uA"]),  # the compliance range itself is used as asked
    ([1e-5], 5e-5, ["10uA"]),  # a compliance between two ranges: its range is 100 uA
    ([1e-4], 5e-5, ["100uA"]),
    ([1e-3], -1e-3, ["1mA"]),  # the sign of the compliance does not matter
    ([1e-3], None, ["1mA"]),  # a current-forcing role measures on its output range (note a): no check
])
def test_ranges_at_or_below_the_compliance_range_pass(ranges: list[float], icomp: float | None,
                                                      labels: list[str]) -> None:
    assert survey(ranges, icomp) == labels


@pytest.mark.parametrize(("ranges", "icomp"), [([1e-3], 1e-4), ([1e-4], 1e-5), ([1e-9, 1e-2], 5e-4)])
def test_ranges_above_the_compliance_range_raise(ranges: list[float], icomp: float) -> None:
    with pytest.raises(CompileError, match=r"PG p337 \(4-19\) Table 4-3 note b"):
        survey(ranges, icomp)
