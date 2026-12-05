"""A role that forces a voltage may not start limited auto ranging (``irange``/``asu_1pa``) above its compliance
range, the smallest range covering its current compliance. Derived, as ``ranging.limited_range`` explains: limited
auto selects the minimum range covering the measured value and never goes below the given range (PG p336 (4-18)
NOTE), a voltage-forcing SMU measures at most its compliance, so from a range above the compliance range it stays on
that range, a fixed range above the compliance range, on which the SMU uses the compliance range (PG p337 (4-19)
Table 4-3 note b). A role that forces current measures on its output range (note a) and is not checked."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from b1500_test_agent.catalog.kinds.ranging import limited_range
from b1500_test_agent.catalog.kinds.smu_pulsed import PulsedProgram
from b1500_test_agent.catalog.kinds.smu_spot import SmuSpotKind, SpotProgram
from b1500_test_agent.catalog.kinds.smu_staircase import StaircaseProgram
from b1500_test_agent.catalog.kinds.smu_stepped import SteppedProgram
from b1500_test_agent.catalog.planner import Planner
from b1500_test_agent.catalog.schema import CompileError
from b1500_test_agent.errors import InvalidInputError
from b1500_test_agent.models.plan import BoundChannel, PlanRecord, PlanRequest
from b1500_test_agent.models.recipe import Recipe, RoleSpec
from b1500_test_agent.models.routing import SwitchPort, SwitchSpec
from b1500_test_agent.models.station import StationProfile
from tests.support.plans import T0, bundle, dut, engine, example_station, pin_map_exact, recipe
from tests.support.pulsed import REGISTRY, compile_recipe

pytestmark = pytest.mark.smu

MOSFET = pin_map_exact("mosfet-4t", {"gate": 4, "drain": 3, "source": "GNDU", "bulk": "GNDU"})
SPOT_MAP = pin_map_exact("spot-4t", {"a": 3, "b": "GNDU", "c": 4, "d": 5})
SPOT_DUT = dut("spot-4t", "resistor", a=(1.0, 1.5e-3), b=(1.0, 1.5e-3), c=(1.0, 1.5e-3), d=(1.0, 1.5e-3))
HRSMU = BoundChannel(role="smu3", terminal="smu3", channel=3, slot=3, module_type="HRSMU", module_model="B1517A")
NOTE_B = r"PG p337 \(4-19\) Table 4-3 note b"


def plan(recipe_id: str, pm: Any = MOSFET, du: Any = None, **params: Any) -> PlanRecord:
    du = du or dut()
    cfg = bundle(pin_maps=[pm], duts=[du])
    req = PlanRequest.model_validate({"recipe_id": recipe_id, "pin_map": pm.name, "dut_profile": du.name,
                                      "params": params})
    return Planner(REGISTRY, clock=lambda: T0).plan(req, cfg, engine(cfg))


def variant(recipe_id: str, role: str, **settings: Any) -> Recipe:
    data = REGISTRY.get(recipe_id).model_dump(mode="json", exclude={"sha256"}, by_alias=True)
    data["roles"][role] = copy.deepcopy(data["roles"][role])
    data["roles"][role]["settings"].update(settings)
    return recipe(data)


def with_asu(station: StationProfile, channel: int) -> StationProfile:
    asu = SwitchSpec(id=f"ASU{channel}", kind="asu", present=True, rest="smu",
                     ports={"OUT": SwitchPort(index=channel, inputs={"smu": channel, "cmu": None})})
    return station.model_copy(update={"switches": [*(s for s in station.switches if s.id != asu.id), asu]})


def label(role: RoleSpec, icomp: float | None, station: StationProfile | None = None) -> str:
    found = limited_range("smu3", role, {}, HRSMU, station or example_station(), icomp=icomp)
    assert found is not None
    return found.label


# -- staircase (planner): the bias drain of mosfet.idvg and the primary sweep drain of mosfet.idvd -------------------


def test_idvg_drain_irange_above_the_compliance_range_is_refused() -> None:
    with pytest.raises(InvalidInputError, match=r"irange 10mA lies above the 1mA compliance range") as caught:
        plan("mosfet.idvg", irange_drain="10ma", icomp_drain=1e-3)
    assert caught.value.code == "invalid_input"
    assert "lower irange to 1mA or below, or raise the compliance" in str(caught.value)
    with pytest.raises(InvalidInputError, match=NOTE_B):
        plan("mosfet.idvg", irange_drain="1ma", icomp_drain=1e-4)


def test_idvg_drain_irange_at_the_compliance_range_is_used() -> None:
    record = plan("mosfet.idvg", irange_drain="1ma", icomp_drain=1e-3)
    assert record.tier == "ok", record.rules.findings
    program = StaircaseProgram.model_validate(record.program)
    assert [(r.role, r.label) for r in program.ranges] == [("drain", "1mA+")]
    lower = plan("mosfet.idvg", irange_drain="10ua", icomp_drain=5e-4)  # compliance range 1 mA, 10 uA below it
    assert [r.label for r in StaircaseProgram.model_validate(lower.program).ranges] == ["10uA+"]


def test_idvd_primary_sweep_drain_is_checked() -> None:
    with pytest.raises(InvalidInputError, match=r"role drain: irange 10mA lies above the 1mA compliance range"):
        plan("mosfet.idvd", irange_drain="10ma")
    record = plan("mosfet.idvd", irange_drain="1ma")
    staircase = SteppedProgram.model_validate(record.program).staircase
    assert [(r.role, r.label) for r in staircase.ranges] == [("drain", "1mA+")]


def test_the_shipped_defaults_compile() -> None:
    for recipe_id in ("mosfet.idvg", "mosfet.idvd"):
        assert plan(recipe_id).tier == "ok", recipe_id


# -- pulsed (kind): a DC bias drain and a staircase drain under a pulsed gate --------------------------------------


def test_pulsed_bias_drain_irange_against_its_compliance() -> None:
    with pytest.raises(CompileError, match=r"role drain: irange 10mA lies above the 1mA compliance range"):
        compile_recipe(variant("mosfet.idvg_pulsed", "drain", irange=1e-2))
    compiled = compile_recipe(variant("mosfet.idvg_pulsed", "drain", irange=1e-3))
    assert [r.label for r in PulsedProgram.load(compiled.program).ranges] == ["1mA+"]


def test_pulsed_staircase_drain_irange_against_its_compliance() -> None:
    with pytest.raises(CompileError, match=NOTE_B):
        compile_recipe(variant("mosfet.idvd_pulsed", "drain", irange=1e-2), vg_levels=[1.0])
    compiled = compile_recipe(variant("mosfet.idvd_pulsed", "drain", irange=1e-4), vg_levels=[1.0])
    assert [r.label for r in PulsedProgram.load(compiled.program).ranges] == ["100uA+"]


# -- spot (kind): a bias_v level list ----------------------------------------------------------------------------


def test_spot_bias_v_irange_against_its_compliance() -> None:
    base = plan("generic.smu_spot", SPOT_MAP, SPOT_DUT)
    kind = SmuSpotKind()

    def compile_with(irange: float, icomp: float) -> Any:
        rec = variant("generic.smu_spot", "a", irange=irange, icomp=icomp)
        return kind.compile(rec, dict(base.resolved_params), base.binding, example_station())

    with pytest.raises(CompileError, match=r"role a: irange 100uA lies above the 10uA compliance range of its 1e-05 A"):
        compile_with(1e-4, 1e-5)
    compiled = compile_with(1e-5, 1e-5)
    assert [r.label for r in SpotProgram.model_validate(compiled.program).ranges] == ["10uA+"]


# -- limited_range itself ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(("irange", "icomp", "expected"), [
    (1e-4, 1e-4, "100uA+"),  # the compliance range itself
    (1e-4, 5e-5, "100uA+"),  # a compliance between two ranges: its range is 100 uA
    (1e-3, -1e-3, "1mA+"),  # the sign of the compliance does not matter
    (1e-9, 1e-3, "1nA+"),
])
def test_ranges_at_or_below_the_compliance_range_pass(irange: float, icomp: float, expected: str) -> None:
    assert label(RoleSpec(function="bias_v", measure=["I"], settings={"irange": irange}), icomp) == expected


def test_a_current_forcing_role_is_not_checked() -> None:
    """``icomp=None``: a role that forces current measures on its output range (Table 4-3 note a)."""
    assert label(RoleSpec(function="bias_i", measure=["I"], settings={"irange": 1e-2}), None) == "10mA+"
    with pytest.raises(CompileError, match=NOTE_B):
        label(RoleSpec(function="bias_v", measure=["I"], settings={"irange": 1e-2}), 1e-3)


def test_asu_ranges_count_only_with_a_present_asu() -> None:
    """A 1 pA compliance on an HRSMU: its compliance range is 1 pA with a present ASU, 10 pA without one."""
    role = RoleSpec(function="bias_v", measure=["I"], settings={"irange": 1e-11})
    assert label(role, 1e-12) == "10pA+"
    with pytest.raises(CompileError, match=r"irange 10pA lies above the 1pA compliance range"):
        label(role, 1e-12, with_asu(example_station(), 3))
