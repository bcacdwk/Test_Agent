"""Every in-scope measurement mode is reached: the named recipe, compiled on the simulator from the committed example
config, has the mode's kind and shows the mode in its plan; every kind has a recipe and runs on both backends."""

from __future__ import annotations

import re
from typing import Any, NamedTuple

import pytest

from b1500_test_agent.catalog.kinds import default_kinds
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.models.plan import PlanRecord, PlanRequest
from tests.support.world import REPO_ROOT, World


class Mode(NamedTuple):
    """A mode, the kind that implements it, a recipe that reaches it, the request that compiles it (scenario, pin
    map, DUT profile, parameters) and what the plan shows: ``flex:<regex>`` (a FLEX preview line), ``wgfmu:<mode>``
    (a waveform channel's operation mode) or ``route:<switch kind>:<state>`` (a route of the plan)."""

    mode: str
    kind: str
    recipe: str
    request: tuple[str, str, str | None, dict[str, Any]]
    marker: str


RES = ("resistor_100k", "resistor-2t", "resistor-generic", {})
NMOS = ("nmos_basic", "mosfet-4t", "nmos-generic", {})
MOSCAP = ("moscap_basic", "moscap-cmu", "moscap-generic", {})
DIT = ("moscap_dit", "moscap-scuu", "moscap-generic", {})
FEFET = ("fefet_lab", "fefet-sel", "fefet-lab", {})
WGFMU = ("nmos_wgfmu", "mosfet-wgfmu", "nmos-wgfmu", {})
MODES: tuple[Mode, ...] = (
    Mode("spot (MM 1)", "smu_spot", "generic.smu_spot", RES, r"flex:^MM 1(,|$)"),
    Mode("staircase sweep (MM 2)", "smu_staircase", "mosfet.idvg", NMOS, r"flex:^MM 2(,|$)"),
    Mode("multi-channel sweep (MM 16)", "smu_staircase", "generic.smu_multi_sweep", RES, r"flex:^MM 16(,|$)"),
    Mode("pulsed spot (MM 3)", "smu_pulsed", "basic.pulsed_spot", RES, r"flex:^MM 3(,|$)"),
    Mode("pulsed sweep (MM 4)", "smu_pulsed", "mosfet.idvg_pulsed",
         ("nmos_selfheat", "mosfet-4t", "nmos-pulsed", {"vd": 3.0}), r"flex:^MM 4(,|$)"),
    Mode("staircase with pulsed bias (MM 5)", "smu_pulsed", "mosfet.idvd_pulsed",
         ("nmos_selfheat", "mosfet-4t", "nmos-pulsed", {}), r"flex:^MM 5(,|$)"),
    Mode("multi-channel pulsed spot (MM 27)", "smu_pulsed", "generic.smu_multi_pulsed",
         ("resistor_100k", "resistor-2t", "resistor-generic", {"points": 1}), r"flex:^MM 27(,|$)"),
    Mode("multi-channel pulsed sweep (MM 28)", "smu_pulsed", "generic.smu_multi_pulsed", RES, r"flex:^MM 28(,|$)"),
    Mode("sampling (MM 10)", "smu_sampling", "mosfet.id_t_sampling",
         ("igzo_transient", "mosfet-4t", "nmos-generic", {"vd": 0.1}), r"flex:^MM 10(,|$)"),
    Mode("quasi-pulsed spot (MM 9)", "smu_search", "dielectric.bdv",
         ("dielectric_tddb", "mosfet-4t", "dielectric-generic", {"v_stop": 20.0}), r"flex:^MM 9(,|$)"),
    Mode("linear search (MM 14)", "smu_search", "basic.breakdown_search",
         ("diode_basic", "diode-2t", "diode-generic", {"v_stop": -5.0}), r"flex:^MM 14(,|$)"),
    Mode("binary search (MM 15)", "smu_search", "mosfet.vth_search", NMOS, r"flex:^MM 15(,|$)"),
    Mode("quasi-static C-V (MM 13)", "smu_qscv", "moscap.qscv", DIT, r"flex:^MM 13(,|$)"),
    Mode("spot C (MM 17)", "cmu_measure", "cmu.spot", ("capacitor_100p", "capacitor-cmu", "capacitor-100p", {}),
         r"flex:^MM 17(,|$)"),
    Mode("C-V (MM 18)", "cmu_measure", "moscap.cv", MOSCAP, r"flex:^MM 18(,|$)"),
    Mode("pulsed spot C (MM 19)", "cmu_measure", "moscap.pulsed_cv",
         ("moscap_basic", "moscap-cmu", "moscap-generic", {"points": 1, "v_stop": -2.5}), r"flex:^MM 19(,|$)"),
    Mode("pulsed C-V (MM 20)", "cmu_measure", "moscap.pulsed_cv", MOSCAP, r"flex:^MM 20(,|$)"),
    Mode("C-f sweep (MM 22)", "cmu_measure", "moscap.cf", DIT, r"flex:^MM 22(,|$)"),
    Mode("C-V AC level sweep (MM 23)", "cmu_measure", "moscap.cv_ac_level", MOSCAP, r"flex:^MM 23(,|$)"),
    Mode("C-t sampling (MM 26)", "cmu_measure", "moscap.ct", MOSCAP, r"flex:^MM 26(,|$)"),
    Mode("phase compensation (ADJ)", "cmu_correction", "cmu.phase_compensation",
         ("capacitor_100p", "capacitor-cmu", None, {}), r"flex:^ADJ \d"),
    Mode("correction data (CORR?)", "cmu_correction", "cmu.correction_open",
         ("capacitor_100p", "capacitor-cmu", None, {}), r"flex:^CORR\? "),
    Mode("PG two-level (SPM mode 1)", "spgu_pulse", "spgu.pulse_train", FEFET, r"flex:^SPM \d+,1$"),
    Mode("PG three-level (SPM 3)", "spgu_pulse", "spgu.pulse_train", ("fefet_lab", "fefet-sel", "fefet-lab",
                                                                      {"three_level": True}), r"flex:^SPM \d+,3$"),
    Mode("ALWG (SIM 1)", "spgu_pulse", "spgu.alwg_sequence", FEFET, r"flex:^SIM 1$"),
    Mode("selector states (ERSSP)", "spgu_pulse", "system.selector_check", ("lab_station", "fefet-sel", None, {}),
         "route:selector_16440a:pgu_open"),
    Mode("WGFMU DC", "wgfmu_waveform", "wgfmu.dc_spot", ("resistor_100k", "resistor-wgfmu", "resistor-generic", {}),
         "wgfmu:dc"),
    Mode("WGFMU Fast IV", "wgfmu_waveform", "wgfmu.pulsed_iv", WGFMU, "wgfmu:fastiv"),
    Mode("WGFMU PG (`gate_mode: pg`)", "wgfmu_waveform", "wgfmu.pulse_train",
         ("nmos_wgfmu", "mosfet-wgfmu", "nmos-wgfmu", {"gate_mode": "pg"}), "wgfmu:pg"),
    Mode("RSU WGFMU path", "wgfmu_waveform", "wgfmu.pulsed_iv", WGFMU, "route:rsu:wgfmu"),
)
"""The in-scope modes. The RSU SMU path, wiring the plan does not show, is
``test_recipes_fast_bti.py::test_the_rsu_smu_path_reaches_the_same_transistor``."""


def _shows(world: World, plan: PlanRecord, marker: str) -> bool:
    kind, _, value = marker.partition(":")
    if kind == "flex":
        return any(re.search(value, line) for line in plan.flex_preview)
    if kind == "wgfmu":
        channels = plan.program.get("sources", {}).get("waveform", {}).get("channels", {})
        return any(setup.get("mode") == value for setup in channels.values())
    switch_kind, _, state = value.partition(":")
    kinds = {switch.id: switch.kind for switch in world.executor().config.get().station.switches}
    return any(kinds.get(route.switch) == switch_kind and route.state == state for route in plan.envelope.routes)


@pytest.mark.parametrize("mode", MODES, ids=lambda m: m.mode)
def test_every_mode_is_reached_by_its_recipe(mode: Mode, world: World) -> None:
    """The tier does not matter here: CMU plans wait for corrections, a pulse needs a DUT envelope."""
    scenario, pin_map, dut, params = mode.request
    world.use_scenario(scenario)
    plan = world.executor().plan(PlanRequest(recipe_id=mode.recipe, pin_map=pin_map, dut_profile=dut, params=params))
    assert plan.kind == mode.kind and plan.program, (plan.tier, plan.rules.findings)
    assert _shows(world, plan, mode.marker), (mode.marker, plan.flex_preview[:20])


def test_every_kind_has_a_recipe_and_runs_on_both_backends() -> None:
    registry = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)
    assert {registry.get(r).kind for r in registry.ids()} == set(default_kinds())
    assert all(kind.implemented_on == {"sim", "visa"} for kind in default_kinds().values())
