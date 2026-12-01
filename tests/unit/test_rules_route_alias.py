"""The DUT pads a plan reaches and the rules that hold every one of them (rules R-RSU-01, R-ROUTE-01, R-ASU-01,
R-PULSE-02, R-PULSE-03, R-SPGU-01, R-CMU-01; ``models/pads.py``).

- The pad model: a channel, MFCMU side or GNDU target reaches its own node (``4`` and ``401`` are one); a switch output
  reaches the input of its rest state and of the routes the plan applies (any state in the configuration-only view),
  an RSU output always the SMU on its From SMU input (WG p19 (1-7)); a switch declared absent or an unknown input
  reaches nothing; pads two terminals can share (not on the GNDU) are co-wired.
- R-RSU-01: a role bound straight to the SMU recorded on the From SMU input of an RSU the plan routes through is
  blocked (that SMU's level also lands on the RSU's pad whenever the RSU is off its WGFMU path).
- R-ROUTE-01: a Kelvin role through an RSU is blocked (the From SMU input takes Force only, WG p20 (1-8)), as through
  a selector. R-ASU-01: a pulse-only current range for a DC role is blocked; the ASU port matches the SMU by
  subchannel (``3`` and ``301``).
- Co-wired pads: R-PULSE-02 asks the pulse envelope of every pad on the pulse channel, R-SPGU-01 holds the HV-SPGU to
  the weakest declaration among them, R-CMU-01 asks the AC envelope of every pad on the MFCMU.
- R-PULSE-03: a train whose base level is at least its pulse level holds the larger level between pulses: soft_pulse.
"""

from __future__ import annotations

from typing import Any

import pytest

from b1500_test_agent.models.pads import GNDU, co_wired, node, pad_nodes, pads_by_node
from b1500_test_agent.models.plan import RuleFinding
from b1500_test_agent.models.policy import DutProfile, DutTerminal, TerminalAc, TerminalPair, TerminalPulse
from b1500_test_agent.models.routing import Route
from b1500_test_agent.models.sources import PulseTrain
from tests.unit.rules_factory import (
    IDVG,
    context,
    dut,
    engine,
    example_station,
    pin_map,
    pin_map_exact,
    recipe,
    station,
)
from tests.unit.rules_factory_v2 import (
    IRANGE_REC,
    MOSCAP,
    NMOS_GATE,
    RESISTIVE,
    SEL1_PGU,
    SEL1_SMU,
    TRAIN,
    WG_REC,
    cv,
    lab_station,
    smu_pulse,
    spgu,
    terminal,
    wgfmu,
)

RSU201_WG = Route(switch="RSU201", output="OUT", state="wgfmu")
RSU201_SMU = Route(switch="RSU201", output="OUT", state="smu")
SCUU1_OUT1_CMU = Route(switch="SCUU1", output="OUT1", state="cmu")


def findings(cfg_ctx: tuple[Any, Any], rule_id: str) -> list[RuleFinding]:
    cfg, ctx = cfg_ctx
    return [f for f in engine(cfg).evaluate(ctx, "plan").findings if f.rule_id == rule_id]


def blocks(cfg_ctx: tuple[Any, Any], rule_id: str) -> list[RuleFinding]:
    return [f for f in findings(cfg_ctx, rule_id) if f.severity == "block"]


# -- the pad model ---------------------------------------------------------------------------------------------------


def test_channel_side_and_gndu_targets_reach_their_own_node() -> None:
    pm = pin_map_exact("direct", {"a": 4, "b": 401, "c": "7H", "d": "7L", "e": "GNDU", "f": None})
    nodes = pad_nodes(pm, example_station())
    assert nodes == {"a": {node(4)}, "b": {node(4)}, "c": {node(7, "H")}, "d": {node(7, "L")}, "e": {GNDU},
                     "f": set()}
    assert node(4) == node(401) and node(4) != node(7, "H") != node(7, "L")
    assert pads_by_node(nodes)[node(4)] == ["a", "b"]


def test_a_selector_output_reaches_its_rest_input_and_the_routes_the_plan_applies() -> None:
    pm = pin_map_exact("sel", {"gate": "SEL1.OUT1"})
    profile = lab_station()  # SEL1.OUT1: SMU5 / SPGU 101, rest open
    assert pad_nodes(pm, profile, [])["gate"] == set()
    assert pad_nodes(pm, profile, [SEL1_SMU])["gate"] == {node(5)}
    assert pad_nodes(pm, profile, [SEL1_PGU])["gate"] == {node(101)}
    assert pad_nodes(pm, profile)["gate"] == {node(5), node(101)}  # configuration view: any state
    rest_smu = lab_station(sel1={"rest": "smu"})
    assert pad_nodes(pm, rest_smu, [SEL1_PGU])["gate"] == {node(5), node(101)}


def test_an_rsu_output_always_reaches_the_smu_on_its_from_smu_input() -> None:
    pm = pin_map_exact("rsu", {"gate": "RSU201.OUT"})
    profile = lab_station(rsu_smu={201: 4})  # rest open, as the example station records it
    assert pad_nodes(pm, profile, [])["gate"] == {node(4)}  # the RSU's normal path, WG p19 (1-7)
    assert pad_nodes(pm, profile, [RSU201_WG])["gate"] == {node(4), node(201)}
    assert pad_nodes(pm, lab_station(), [RSU201_WG])["gate"] == {node(201)}  # nothing cabled to From SMU


def test_an_scuu_output_reaches_its_mfcmu_side_and_its_smu() -> None:
    pm = pin_map_exact("scuu", {"gate": "SCUU1.OUT1", "bulk": "SCUU1.OUT2"})
    profile = example_station()  # SCUU1: OUT1 = SMU6 / CMUH, OUT2 = SMU5 / CMUL, rest smu
    assert pad_nodes(pm, profile, []) == {"gate": {node(6)}, "bulk": {node(5)}}
    routes = [SCUU1_OUT1_CMU, Route(switch="SCUU1", output="OUT2", state="cmu")]
    assert pad_nodes(pm, profile, routes) == {"gate": {node(6), node(7, "H")}, "bulk": {node(5), node(7, "L")}}


def test_an_absent_switch_and_an_unknown_input_reach_nothing() -> None:
    pm = pin_map_exact("sel", {"gate": "SEL1.OUT1"})
    assert pad_nodes(pm, example_station())["gate"] == set()  # SEL1 inputs recorded null
    assert pad_nodes(pm, lab_station(sel1={"present": False}))["gate"] == set()
    rsu = pin_map_exact("rsu", {"gate": "RSU201.OUT"})
    assert pad_nodes(rsu, lab_station(rsu_smu={201: None}), [])["gate"] == set()  # From SMU input unknown


def test_pads_two_terminals_can_share_are_co_wired_but_the_gndu_is_not() -> None:
    shared = pin_map_exact("shared-gate-bulk", {"gate": 4, "drain": 3, "source": "GNDU", "bulk": 4})
    assert co_wired(shared, example_station()) == [(node(4), ["bulk", "gate"])]
    four_terminal = pin_map_exact("mosfet-4t", {"gate": 4, "drain": 3, "source": "GNDU", "bulk": "GNDU"})
    assert co_wired(four_terminal, example_station()) == []
    alias = pin_map_exact("alias", {"gate": "RSU201.OUT", "drain": "RSU202.OUT", "source": "GNDU", "bulk": 4})
    assert co_wired(alias, lab_station(rsu_smu={201: 4, 202: 3})) == [(node(4), ["bulk", "gate"])]
    assert co_wired(alias, lab_station()) == []


# -- R-RSU-01: a direct binding on a routed RSU's From SMU input ------------------------------------------------------

ALIAS_REC = recipe(WG_REC, id="wgfmu.pulsed_iv", roles={
    **WG_REC["roles"],
    "bulk": {"function": "bias_v", "measure": ["I"], "module_types": ["MPSMU", "HRSMU"],
             "settings": {"v": "$vb", "icomp": "$icomp_bulk"}},
}, params={**WG_REC["params"], "vb": {"unit": "V", "default": -2.0, "range": [-5, 5]},
           "icomp_bulk": {"unit": "A", "default": 1e-4, "range": [1e-9, 1e-2]}})
"""A WGFMU recipe (top, bottom on RSU201/RSU202) with an SMU bias role ``bulk``, as ``wgfmu.pulsed_iv`` has."""


def alias(bulk: Any = 4, rsu_smu: dict[int, int | None] | None = None) -> tuple[Any, Any]:
    pm = pin_map_exact("alias", {"top": "RSU201.OUT", "bottom": "RSU202.OUT", "bulk": bulk})
    du = DutProfile(name="fecap-generic", device_type="fecap", terminals={
        "top": terminal(NMOS_GATE, max_abs_v=5.0), "bottom": terminal(NMOS_GATE, max_abs_v=5.0),
        "bulk": DutTerminal(max_abs_v=5.0, max_abs_i=1e-3)})
    _cfg, ctx = wgfmu(station_profile=lab_station(rsu_smu=rsu_smu if rsu_smu is not None else {201: 4, 202: 3}))
    return context(rec=ALIAS_REC, pm=pm, du=du, station_profile=ctx.station,
                   extra_envelope=dict(ctx.plan.envelope.channels), waveform=dict(ctx.plan.envelope.waveform),
                   program=dict(ctx.plan.program), routes=sorted(ctx.plan.envelope.routes, key=Route.sort_key),
                   routes_by_phase={k: list(v) for k, v in ctx.plan.routes_by_phase.items()})


def test_a_role_bound_straight_to_a_routed_rsus_from_smu_input_is_blocked() -> None:
    found = [f for f in blocks(alias(), "R-RSU-01") if f.subject == "bulk"]
    assert len(found) == 1 and found[0].observed == 4
    assert "From SMU input of RSU201.OUT" in found[0].message and "WG p19 (1-7)" in found[0].message
    assert found[0].source.endswith("switches[2].ports.OUT.inputs.smu")


def test_a_direct_binding_off_every_routed_rsu_input_is_not_an_alias() -> None:
    assert not [f for f in blocks(alias(bulk=5), "R-RSU-01") if f.subject == "bulk"]  # SMU5 is on no RSU input
    assert not [f for f in blocks(alias(rsu_smu={202: 3}), "R-RSU-01") if f.subject == "bulk"]  # 4 cabled nowhere


def test_the_alias_pad_is_also_held_to_the_rsu_pads_envelope() -> None:
    cfg, ctx = alias()
    tight = ctx.dut.model_copy(update={"terminals": {**ctx.dut.terminals,
                                                     "top": terminal(NMOS_GATE, max_abs_v=1.5)}})
    dut_findings = findings((cfg, ctx.model_copy(update={"dut": tight})), "R-DUT-01")
    assert any(f.subject == "top" and f.reason == "dut_envelope" and f.observed == 2.0 and f.limit == 1.5
               for f in dut_findings)  # SMU4's -2 V reaches the pad on RSU201.OUT


# -- R-ROUTE-01: Kelvin roles; R-ASU-01: ranges and the port ----------------------------------------------------------

KELVIN_REC = recipe(IDVG, id="resistor.kelvin_4w", kind="smu_spot", roles={
    "force": {"function": "bias_v", "measure": ["I"], "kelvin": True,
              "settings": {"v": "$vd", "icomp": "$icomp_drain"}},
}, params={k: v for k, v in IDVG["params"].items() if k in ("vd", "icomp_drain")}, device_types=["resistor"])


def test_a_kelvin_role_through_an_rsu_is_blocked() -> None:
    profile = lab_station(rsu_smu={201: 4})
    pm = pin_map_exact("kelvin-rsu", {"force": "RSU201.OUT"})
    du = DutProfile(name="r", device_type="resistor", terminals={"force": DutTerminal(max_abs_v=1.0,
                                                                                      max_abs_i=1e-2)})
    found = blocks(context(rec=KELVIN_REC, pm=pm, du=du, station_profile=profile, routes=[RSU201_SMU],
                           routes_by_phase={"main": [RSU201_SMU]}), "R-ROUTE-01")
    assert [f.subject for f in found] == ["force"]
    assert "RSU RSU201, whose From SMU input takes the SMU's Force only (WG p20 (1-8))" in found[0].message


def test_a_kelvin_role_on_its_own_smu_needs_no_switch_check() -> None:
    pm = pin_map_exact("kelvin-direct", {"force": 4})
    du = DutProfile(name="r", device_type="resistor", terminals={"force": DutTerminal(max_abs_v=1.0,
                                                                                      max_abs_i=1e-2)})
    assert blocks(context(rec=KELVIN_REC, pm=pm, du=du), "R-ROUTE-01") == []


def _mcsmu_station() -> Any:
    modules = [m.model_dump(mode="json") for m in example_station().modules]
    for module in modules:
        if module["slot"] == 3:
            module.update(model="B1514A", type="MCSMU")
    switches = [s.model_dump(mode="json") for s in example_station().switches if s.kind != "asu"]
    return station(modules=modules, switches=switches)


def test_a_pulse_only_range_for_a_dc_role_is_blocked() -> None:
    rec = recipe(IRANGE_REC.model_dump(mode="json", exclude={"sha256"}),
                 roles={**IRANGE_REC.model_dump(mode="json")["roles"],
                        "drain": {**IRANGE_REC.model_dump(mode="json")["roles"]["drain"],
                                  "module_types": ["MCSMU", "MPSMU", "HRSMU"], "prefer": None}})
    found = blocks(context(rec=rec, station_profile=_mcsmu_station(), pm=pin_map_exact(
        "mc", {"gate": 4, "drain": 3, "source": "GNDU"}), params={"irange": 1.0}), "R-ASU-01")
    assert [f.observed for f in found] == [1.0] and "pulses only" in found[0].message
    assert isinstance(found[0].limit, str) and found[0].limit.split(", ")[-1] == "0.1"  # the DC ranges end at 100 mA
    assert blocks(context(rec=rec, station_profile=_mcsmu_station(), pm=pin_map_exact(
        "mc", {"gate": 4, "drain": 3, "source": "GNDU"}), params={"irange": 0.1}), "R-ASU-01") == []


def test_the_asu_port_matches_its_smu_by_subchannel() -> None:
    switches = [s.model_dump(mode="json") for s in example_station().switches]
    for switch in switches:
        if switch["id"] == "ASU3":
            switch["present"] = True
    profile = station(switches=switches)
    pm = pin_map_exact("sub", {"gate": 4, "drain": 301, "source": "GNDU"})  # SMU3 written as its subchannel
    assert blocks(context(rec=IRANGE_REC, station_profile=profile, pm=pm, params={"irange": 1e-12}),
                  "R-ASU-01") == []
    absent = [dict(s, present=False) if s["id"] == "ASU3" else s for s in switches]
    found = blocks(context(rec=IRANGE_REC, station_profile=station(switches=absent), pm=pm,
                           params={"irange": 1e-12}), "R-ASU-01")
    assert len(found) == 1 and "declared absent" in found[0].message


# -- co-wired pads in the pulse and MFCMU rules ----------------------------------------------------------------------


def _with_pad(cfg_ctx: tuple[Any, Any], terminal_name: str, target: Any, limits: DutTerminal) -> tuple[Any, Any]:
    cfg, ctx = cfg_ctx
    pm = pin_map_exact(ctx.pin_map.name, {**ctx.pin_map.terminals, terminal_name: target})
    du = ctx.dut.model_copy(update={"terminals": {**ctx.dut.terminals, terminal_name: limits}})
    return cfg, ctx.model_copy(update={"pin_map": pm, "dut": du})


def test_r_pulse_02_asks_the_pulse_envelope_of_every_pad_on_the_pulse_channel() -> None:
    plain = smu_pulse()
    assert [f for f in findings(plain, "R-PULSE-02") if f.severity in ("block", "confirm")] == []
    no_pulse = _with_pad(plain, "bulk", 5, DutTerminal(max_abs_v=3.0, max_abs_i=1.2e-3))
    assert [(f.severity, f.subject) for f in blocks(no_pulse, "R-PULSE-02")] == [("block", "bulk")]
    low = TerminalPulse(max_abs_v=1.0, max_width_s=1.0, max_duty=0.5, max_count=1000)
    tight = _with_pad(plain, "bulk", 5, DutTerminal(max_abs_v=3.0, max_abs_i=1.2e-3, pulse=low))
    assert [(f.reason, f.subject, f.limit) for f in findings(tight, "R-PULSE-02")] == [("dut_envelope", "bulk", 1.0)]


def test_r_spgu_01_holds_the_spgu_to_the_weakest_pad_it_reaches() -> None:
    def isc(cfg_ctx: tuple[Any, Any]) -> RuleFinding:
        return next(f for f in findings(cfg_ctx, "R-SPGU-01") if f.severity == "info")

    alone = spgu()
    assert isc(alone).limit is None and "residual" in isc(alone).message  # the high_z gate: accepted residual
    shared = _with_pad(alone, "probe", "SEL1.OUT1", terminal(RESISTIVE, max_abs_v=5.0, min_series_ohm=0.0,
                                                             pulse=TerminalPulse(max_abs_v=5.0, max_width_s=1e-3,
                                                                                 max_duty=0.5, max_count=10**6)))
    found = isc(shared)
    assert found.limit is not None and "probe" in found.message  # a short behind the co-wired pad: no residual
    low = _with_pad(alone, "probe", "SEL1.OUT1", terminal(max_abs_v=5.0, pulse=TerminalPulse(
        max_abs_v=2.0, max_width_s=1e-3, max_duty=0.5, max_count=10**6)))
    assert [f.subject for f in blocks(low, "R-SPGU-01")] == ["probe"]  # open-load above its pulse limit


def test_r_cmu_01_asks_the_ac_envelope_of_every_pad_on_the_mfcmu() -> None:
    assert blocks(cv(), "R-CMU-01") == []
    no_ac = _with_pad(cv(), "well", "7L", terminal(MOSCAP, ac=None))
    assert [f.subject for f in blocks(no_ac, "R-CMU-01")] == ["well"]
    small = _with_pad(cv(), "well", "7H", terminal(MOSCAP, ac=TerminalAc(max_vrms=0.02)))
    assert [(f.subject, f.limit) for f in blocks(small, "R-CMU-01")] == [("well", 0.02)]


# -- R-PULSE-03: a base level at least as large as the pulse level ----------------------------------------------------


@pytest.mark.parametrize(("base", "peak", "holds"), [
    (0.9, 0.05, True), (-1.0, 1.0, True), (2.0, -2.0, True), (0.0, 2.0, False), (0.5, 2.0, False), (0.0, 0.0, False),
])
def test_a_train_holding_its_larger_level_between_pulses(base: float, peak: float, holds: bool) -> None:
    train = PulseTrain(base_v=base, peak_v=peak, width_s=1e-3, period_s=1e-2, count=10)
    assert train.holds_base is holds
    found = [f for f in findings(smu_pulse([train]), "R-PULSE-03") if "base level" in f.message]
    assert [(f.severity, f.reason) for f in found] == ([("confirm", "soft_pulse")] if holds else [])


def test_an_spgu_train_holding_its_base_level_needs_confirmation_too() -> None:
    held = TRAIN.model_copy(update={"base_v": 4.0, "peak_v": 0.5})
    found = [f for f in findings(spgu([held]), "R-PULSE-03") if "base level" in f.message]
    assert [f.reason for f in found] == ["soft_pulse"] and found[0].subject == "gate"


# -- terminal pairs in the DUT profile --------------------------------------------------------------------------------


def test_pairs_name_two_described_terminals_once() -> None:
    base = dut().model_dump(mode="json")
    ok = DutProfile.model_validate({**base, "pairs": {"gate-drain": {"max_abs_v": 4.0}}})
    assert ok.pair_terminals() == [("gate", "drain", TerminalPair(max_abs_v=4.0))]
    for pairs, words in (({"gate-well": {"max_abs_v": 1.0}}, "not described"),
                         ({"gate-gate": {"max_abs_v": 1.0}}, "two different terminals"),
                         ({"gate-drain": {"max_abs_v": 1.0}, "drain-gate": {"max_abs_v": 2.0}}, "listed twice"),
                         ({"gate_drain": {"max_abs_v": 1.0}}, "pattern")):
        with pytest.raises(ValueError, match=words):
            DutProfile.model_validate({**base, "pairs": pairs})


def _paired(**pairs: float) -> DutProfile:
    data = dut().model_dump(mode="json")
    return DutProfile.model_validate({**data, "pairs": {k.replace("__", "-"): {"max_abs_v": v} for k, v in
                                                        pairs.items()}})


def test_a_pair_is_judged_by_both_pads_worst_levels() -> None:
    pair = [f for f in findings(context(du=_paired(gate__source=2.5)), "R-DUT-01") if f.subject == "gate-source"]
    assert [(f.reason, f.observed, f.limit) for f in pair] == [("dut_envelope", 3.0, 2.5)]  # Vg 3 V, source GNDU
    assert not [f for f in findings(context(du=_paired(gate__drain=4.0)), "R-DUT-01") if f.subject == "gate-drain"]
    shorted = context(du=_paired(gate__bulk=0.5), pm=pin_map(bulk=5))  # bulk on the gate's SMU: one node
    assert not [f for f in findings(shorted, "R-DUT-01") if f.subject == "gate-bulk"]
