"""Every DUT pad a plan reaches is held to the DUT profile (rule R-DUT-01 and the rules beside it), end to end through
``B1500Service`` on the simulator, and the defence branches that no shipped plan reaches still block.

Each case below was a plan with tier ``ok`` (or a block that did not happen) before these checks:

- a 10 uA source contact on the GNDU under the default 1 mA drain compliance: ``dut_envelope`` on the source (all
  currents can return through one GNDU pad); a profile that describes only gate and drain: blocked for the
  GNDU-bound source and the GNDU pad bulk; a MOS-C profile without its Low-side bulk: blocked for bulk;
- gate and bulk landed on one SMU, the gate swept to 2.9 V: ``dut_envelope`` on bulk (1 V), and ``config check``
  names the co-wired pads;
- the MFCMU: C-V to 3 V at 250 mVrms on a 3 V gate reaches 3 V + sqrt(2) x 0.25 V; the Low side carries the nominal
  AC current into a 1 uA bulk;
- the opposite-polarity margin: a 1 mA compliance on a 1.05 mA terminal (1 mA + 12 % of the 1 mA range,
  EX p354 (4-60)); a terminal pair: Vg 0..3 V with Vd -3 V on a 4 V gate-drain pair;
- a DUT profile of another device type (``fefet-generic`` for ``mosfet.idvg``): ``dut_type``;
- an SMU bound straight to RSU201's From SMU input while ``wgfmu.pulsed_iv`` routes through RSU201: blocked, and the
  plan cannot run, confirmed or not: zero simulator commands, no run folder;
- one table case per defence branch: a tampered stored plan or a kind bug (binding, parameters, configuration drift,
  SPGU program and WGFMU setup) blocks with its own message.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from b1500_test_agent.config import ConfigLoader
from b1500_test_agent.devtools.skills.cards import run_corrections
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.plan import BoundChannel, ChannelEnvelope, ParamFile, PlanRecord
from b1500_test_agent.models.policy import Policy
from b1500_test_agent.models.results import PlanValidation
from b1500_test_agent.models.spgu import SPGU_PROGRAMS_KEY, SpguChannel, SpguPulseProgram, SpguSource
from b1500_test_agent.paths import ENV_CONFIG_DIR, ENV_DATA_DIR, ENV_HOME
from b1500_test_agent.rules.engine import RuleContext
from b1500_test_agent.service import B1500Service
from tests.integration.helpers import REPO_ROOT, World, make_world
from tests.unit.rules_factory import IDVG, context, engine, pin_map, recipe, station
from tests.unit.rules_factory_v2 import SEL1_SMU, cv, spgu, wgfmu

IDVG_4T = {"recipe_id": "mosfet.idvg", "pin_map": "mosfet-4t"}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (ENV_HOME, ENV_CONFIG_DIR, ENV_DATA_DIR):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    w = make_world(tmp_path)
    yield w
    for service in w.services:
        service.close()


def example(kind: str, name: str) -> dict[str, Any]:
    """A committed example (``config/<kind>/<name>.example.yaml``) as data."""
    path = REPO_ROOT / "config" / kind / f"{name}.example.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def with_terminals(base: str, **terminals: dict[str, Any] | None) -> dict[str, Any]:
    """Example DUT profile ``base`` with terminals replaced (``None`` removes one)."""
    data = example("duts", base)
    for name, limits in terminals.items():
        if limits is None:
            data["terminals"].pop(name)
        else:
            data["terminals"][name] = limits
    return data


def service(world: World, scenario: str = "nmos_basic", **files: dict[str, Any]) -> B1500Service:
    world.use_scenario(scenario)
    for rel, data in files.items():
        world.write_config(rel, data)
    return world.service()


def dut_findings(result: PlanValidation, severity: str) -> list[tuple[str | None, Any, Any]]:
    return [(f.subject, f.observed, f.limit) for f in result.findings
            if f.rule_id == "R-DUT-01" and f.severity == severity]


def verified(name: str) -> dict[str, Any]:
    """Example pin map ``name`` recorded verified (no ``unverified_pin_map`` in the way)."""
    return {**example("pinmaps", name), "certainty": "verified"}


# -- GNDU pads and undescribed pads ---------------------------------------------------------------------------------


def test_a_weak_source_contact_on_the_gndu_needs_confirmation(world: World) -> None:
    weak = with_terminals("nmos-generic", source={"max_abs_v": 1.0, "max_abs_i": 1e-5})
    result = service(world, **{"duts/nmos-weak-source.yaml": weak}).validate_plan(
        **IDVG_4T, dut_profile="nmos-weak-source")
    assert result.tier == "needs_confirmation" and result.confirm_reasons == ["dut_envelope"]
    [(subject, observed, limit)] = dut_findings(result, "confirm")
    assert (subject, limit) == ("source", 1e-5)
    assert observed == pytest.approx(1e-3 + 0.12e-3 + 1e-6 + 0.12e-6)  # drain and gate bounds, margin included


def test_pads_the_profile_does_not_describe_block(world: World) -> None:
    two = with_terminals("nmos-generic", source=None, bulk=None)
    result = service(world, **{"duts/nmos-two-terminals.yaml": two}).validate_plan(
        **IDVG_4T, dut_profile="nmos-two-terminals")
    assert result.tier == "blocked"
    assert sorted(s for s, _, _ in dut_findings(result, "block")) == ["bulk", "source"]  # GNDU pad, GNDU role


def test_a_mos_capacitor_profile_without_its_low_side_pad_blocks(world: World) -> None:
    svc = service(world, "moscap_basic", **{"pinmaps/moscap-cmu-v.yaml": verified("moscap-cmu"),
                                             "duts/moscap-nobulk.yaml": with_terminals("moscap-generic", bulk=None)})
    assert run_corrections(svc, "moscap-cmu-v")
    result = svc.validate_plan(recipe_id="moscap.cv", pin_map="moscap-cmu-v", dut_profile="moscap-nobulk")
    assert result.tier == "blocked" and [f.rule_id for f in result.findings if f.severity == "block"] == ["R-DUT-01"]
    assert [s for s, _, _ in dut_findings(result, "block")] == ["bulk"]


# -- co-wired pads -----------------------------------------------------------------------------------------------------

SHARED = {"description": "gate and bulk on one needle (SMU4)", "certainty": "verified",
          "terminals": {"gate": 4, "drain": 3, "source": "GNDU", "bulk": 4}}


def test_two_pads_on_one_smu_are_held_to_the_smaller_envelope(world: World) -> None:
    svc = service(world, **{"pinmaps/shared-gate-bulk.yaml": SHARED})
    result = svc.validate_plan(recipe_id="mosfet.idvg", pin_map="shared-gate-bulk", dut_profile="nmos-generic",
                               params={"vg_stop": 2.9})
    assert result.tier == "needs_confirmation" and result.confirm_reasons == ["dut_envelope"]
    assert dut_findings(result, "confirm") == [("bulk", 2.9, 1.0)]
    assert svc.validate_plan(recipe_id="mosfet.idvg", pin_map="shared-gate-bulk", dut_profile="nmos-generic",
                             params={"vg_stop": 0.9, "vg_start": -0.9}).tier == "ok"
    warnings = ConfigLoader(world.paths).check().warnings
    assert any("shared-gate-bulk" in w and "bulk -> 4, gate -> 4" in w for w in warnings), warnings


# -- the MFCMU ---------------------------------------------------------------------------------------------------------

WIDE_GATE = {"max_abs_v": 3.0, "max_abs_i": 1e-2, "impedance": "high_z", "ac": {"max_vrms": 0.25}}


def _cv(world: World, dut: dict[str, Any], **params: Any) -> PlanValidation:
    svc = service(world, "moscap_basic", **{"pinmaps/moscap-cmu-v.yaml": verified("moscap-cmu"),
                                             "duts/moscap-wide.yaml": dut})
    assert run_corrections(svc, "moscap-cmu-v")
    return svc.validate_plan(recipe_id="moscap.cv", pin_map="moscap-cmu-v", dut_profile="moscap-wide",
                             params=params or None)


def test_the_ac_peak_rides_on_the_dc_bias_at_the_high_side(world: World) -> None:
    dut = with_terminals("moscap-generic", gate=WIDE_GATE, bulk=WIDE_GATE)
    result = _cv(world, dut, v_start=-3.0, v_stop=3.0, ac_vrms=0.25)
    assert "dut_envelope" in result.confirm_reasons
    [(subject, observed, limit)] = dut_findings(result, "confirm")
    assert subject == "gate" and limit == 3.0 and observed == pytest.approx(3.0 + math.sqrt(2) * 0.25)


def test_the_low_side_carries_the_nominal_ac_current(world: World) -> None:
    low = {**WIDE_GATE, "max_abs_i": 1e-6}
    result = _cv(world, with_terminals("moscap-generic", gate=WIDE_GATE, bulk=low))
    assert result.confirm_reasons == ["dut_envelope"]
    [finding] = [f for f in result.findings if f.rule_id == "R-DUT-01"]
    assert finding.subject == "bulk" and "MFCMU Low" in finding.message and "nominal AC current" in finding.message
    assert finding.observed == pytest.approx(math.sqrt(2) * 0.03 / 50)  # the default 30 mVrms into 50 Ohm


# -- the opposite-polarity margin, terminal pairs, the device type ----------------------------------------------------


@pytest.mark.parametrize(("drain_a", "tier"), [(1.05e-3, "needs_confirmation"), (1.15e-3, "ok")])
def test_a_compliance_counts_its_opposite_polarity_margin(world: World, drain_a: float, tier: str) -> None:
    dut = with_terminals("nmos-generic", drain={"max_abs_v": 3.0, "max_abs_i": drain_a})
    result = service(world, **{"duts/nmos-drain.yaml": dut}).validate_plan(**IDVG_4T, dut_profile="nmos-drain")
    assert result.tier == tier
    if tier != "ok":
        [(subject, observed, limit)] = dut_findings(result, "confirm")
        assert (subject, limit) == ("drain", drain_a) and observed == pytest.approx(1.12e-3)


def test_a_terminal_pair_bounds_the_voltage_between_two_pads(world: World) -> None:
    pairs = {**example("duts", "nmos-generic"), "pairs": {"gate-drain": {"max_abs_v": 4.0}}}
    svc = service(world, **{"duts/nmos-pairs.yaml": pairs})
    result = svc.validate_plan(**IDVG_4T, dut_profile="nmos-pairs", params={"vg_start": 0.0, "vg_stop": 3.0,
                                                                            "vd": -3.0})
    assert result.tier == "needs_confirmation" and dut_findings(result, "confirm") == [("gate-drain", 6.0, 4.0)]
    assert svc.validate_plan(**IDVG_4T, dut_profile="nmos-pairs").tier == "ok"  # 3 V + 0.05 V


def test_a_profile_of_another_device_type_needs_confirmation(world: World) -> None:
    result = service(world).validate_plan(**IDVG_4T, dut_profile="fefet-generic")
    assert result.tier == "needs_confirmation" and result.confirm_reasons == ["dut_type"]
    [finding] = [f for f in result.findings if f.reason == "dut_type"]
    assert (finding.rule_id, finding.observed, finding.limit) == ("R-DUT-01", "fefet", "nmos, pmos, igzo_tft")
    assert "dut_type" in (result.summary or "")


# -- an SMU on a routed RSU's From SMU input ---------------------------------------------------------------------------

ALIAS = {"description": "bulk on SMU4, which is cabled to RSU201's From SMU input", "certainty": "verified",
         "terminals": {"gate": "RSU201.OUT", "drain": "RSU202.OUT", "source": "GNDU", "bulk": 4}}


def test_an_smu_bound_straight_to_a_routed_rsu_input_never_runs(world: World) -> None:
    svc = service(world, "nmos_wgfmu", **{"pinmaps/alias.yaml": ALIAS})
    plan = svc.validate_plan(recipe_id="wgfmu.pulsed_iv", pin_map="alias", dut_profile="nmos-wgfmu",
                             params={"vg_points": 3, "vb": -2.0})
    assert plan.tier == "blocked" and plan.plan_id is not None and plan.summary is not None
    [block] = [f for f in plan.findings if f.severity == "block"]
    assert (block.rule_id, block.subject, block.observed) == ("R-RSU-01", "bulk", 4)
    for result in (svc.run_plan(plan.plan_id), svc.run_confirmed_plan(plan.plan_id, summary=plan.summary)):
        assert not result.ok and result.run_id is None and result.status == "blocked", result.message
    assert world.sim_log("nmos_wgfmu") == [] and world.run_dirs() == []


# -- defence branches no shipped plan reaches ------------------------------------------------------------------------


def _plan(ctx: RuleContext, **update: Any) -> PlanRecord:
    return ctx.plan.model_copy(update=update)


def _tamper(build: Callable[[], tuple[Any, RuleContext]],
            change: Callable[[RuleContext], dict[str, Any]]) -> tuple[Any, RuleContext]:
    cfg, ctx = build()
    return cfg, ctx.model_copy(update=change(ctx))


def _binding(ctx: RuleContext, **roles: BoundChannel | None) -> dict[str, Any]:
    bound = {k: v for k, v in {**ctx.plan.binding.roles, **roles}.items() if v is not None}
    return {"plan": _plan(ctx, binding=ctx.plan.binding.model_copy(update={"roles": bound}))}


def _role(ctx: RuleContext, which: str, /, **changes: Any) -> BoundChannel:
    return ctx.plan.binding.roles[which].model_copy(update=changes)


FILE_REC = recipe(IDVG, params={**IDVG["params"], "wave": {"type": "file",
                                                           "default": "recipes/waveforms/pund_triangle.csv"}})
"""``mosfet.idvg`` with a ``file`` parameter, whose plan must carry the file the planner read."""

PROGRAM_ON_102 = SpguPulseProgram(period_s=1e-4, count=1000, channels={102: SpguChannel(
    load_ohm=1e6, sources={1: SpguSource(width_s=1e-6, base_v=0.0, peak_v=4.0)})})
"""An SPGU program driving channel 102, which no pulse role of the plan binds."""

DEFENCE: list[tuple[str, str, Callable[[], tuple[Any, RuleContext]], str]] = [
    ("policy drift", "R-CFG-01",
     lambda: context(ctx_policy=Policy(soft_limits={"voltage_v": 2.0})), "the policy in the rule context differs"),
    ("station drift", "R-CFG-01",
     lambda: _tamper(context, lambda c: {"station": station(interlock={"available": True})}),
     "the station profile in the rule context differs"),
    ("pin map drift", "R-CFG-01",
     lambda: _tamper(context, lambda c: {"pin_map": pin_map(certainty="unverified")}),
     "the pin map mosfet-4t in the rule context differs"),
    ("DUT profile drift", "R-CFG-01",
     lambda: _tamper(context, lambda c: {"dut": c.dut.model_copy(update={"description": "edited"})}),
     "the DUT profile nmos-generic in the rule context differs"),
    ("undeclared resolved parameter", "R-PARAM-01",
     lambda: _tamper(context, lambda c: {"plan": _plan(c, resolved_params={
         **c.plan.resolved_params, "ghost": Quantity(value=1.0, unit="V")})}),
     "resolved parameter 'ghost' is not declared"),
    ("file parameter the planner did not read", "R-PARAM-01",
     lambda: context(rec=FILE_REC), "was not read by the planner"),
    ("recorded file that is no parameter", "R-PARAM-01",
     lambda: _tamper(context, lambda c: {"plan": _plan(c, files={"ghost": ParamFile(
         path="recipes/waveforms/pund_triangle.csv", origin="library", problem="tampered")})}),
     "the plan records file 'ghost', which is not a recipe parameter"),
    ("binding of a role the recipe lacks", "R-PIN-01",
     lambda: _tamper(context, lambda c: _binding(c, ghost=_role(c, "drain", role="ghost", terminal="ghost"))),
     "the plan binds role 'ghost', which recipe mosfet.idvg does not define"),
    ("mapped role missing from the binding", "R-PIN-01",
     lambda: _tamper(context, lambda c: _binding(c, drain=None)), "but missing from the plan binding"),
    ("binding on another terminal", "R-PIN-01",
     lambda: _tamper(context, lambda c: _binding(c, drain=_role(c, "drain", terminal="gate"))),
     "role drain is bound to terminal 'gate'"),
    ("GNDU role bound to a channel", "R-PIN-01",
     lambda: _tamper(context, lambda c: _binding(c, source=_role(c, "drain", role="source", terminal="source"))),
     "the plan binding differs from the pin map (GNDU)"),
    ("MFCMU role on the other side", "R-PIN-01",
     lambda: _tamper(cv, lambda c: _binding(c, gate=_role(c, "gate", cmu_side="L"))),
     "the plan binding differs from the pin map (7H)"),
    ("binding on another channel", "R-PIN-01",
     lambda: _tamper(context, lambda c: _binding(c, drain=_role(c, "drain", channel=6))),
     "the plan binding (channel 6) differs from the pin map (channel 3)"),
    ("binding on another module", "R-PIN-01",
     lambda: _tamper(context, lambda c: _binding(c, drain=_role(c, "drain", module_model="B1511B"))),
     "differs from the station profile"),
    ("envelope channel of no binding", "R-PIN-01",
     lambda: _tamper(context, lambda c: {"plan": _plan(c, envelope=c.plan.envelope.model_copy(update={
         "channels": {**c.plan.envelope.channels, 6: ChannelEnvelope(role="drain", max_abs_v=0.05,
                                                                     max_abs_i=1e-3, function="bias_v")}}))}),
     "envelope channel 6 (role drain) is not the channel bound to that role"),
    ("switch route of another state", "R-PIN-01",
     lambda: _tamper(spgu, lambda c: _binding(c, gate=_role(c, "gate", via=SEL1_SMU))),
     "the plan binding (SEL1.OUT1->smu) differs from the pin map (SEL1.OUT1->pgu)"),
    ("switch input of another channel", "R-PIN-01",
     lambda: _tamper(spgu, lambda c: _binding(c, gate=_role(c, "gate", channel=102))),
     "the plan binding (channel 102) differs from the pgu input of SEL1.OUT1 (channel 101)"),
    ("SPGU program on a channel without a pulse role", "R-PULSE-01",
     lambda: _tamper(spgu, lambda c: {"plan": _plan(c, program={
         **c.plan.program, SPGU_PROGRAMS_KEY: [PROGRAM_ON_102.model_dump(mode="json")]})}),
     "SPGU program 0 drives channel 102, which is not a pulse channel of the plan"),
    ("WGFMU role without a channel setup", "R-WG-02",
     lambda: wgfmu(mutate=lambda d: (d["channels"].pop("202"), d["sequences"].pop("202"))),
     "role bottom (channel 202) has no setup in the waveform program"),
    ("current measurement without a range", "R-WG-02",
     lambda: wgfmu(mutate=lambda d: d["channels"]["202"].pop("current_range")),
     "channel 202: current measurement without a current range"),
]


@pytest.mark.parametrize(("name", "rule_id", "build", "words"), DEFENCE, ids=[d[0] for d in DEFENCE])
def test_a_defence_branch_blocks(name: str, rule_id: str, build: Callable[[], tuple[Any, RuleContext]],
                                 words: str) -> None:
    cfg, ctx = build()
    report = engine(cfg).evaluate(ctx, "plan")
    found = [f.message for f in report.findings if f.rule_id == rule_id and f.severity == "block"]
    assert any(words in message for message in found), (name, found)
    assert report.tier == "blocked"
