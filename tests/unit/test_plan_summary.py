"""``plan_summary``: exact forms per channel kind, unit formatting, determinism (only hashed plan content and
config-derived findings), ASCII, at most 400 characters with every channel named."""

from __future__ import annotations

import random
from datetime import timedelta
from typing import Any

import pytest

from b1500_test_agent.models.plan import (
    BoundChannel,
    ChannelBinding,
    ChannelEnvelope,
    CompiledEnvelope,
    PlanRecord,
    RuleFinding,
)
from b1500_test_agent.models.routing import Route
from b1500_test_agent.rules.tiers import (
    SUMMARY_MAX_CHARS,
    _amps,
    _channels,
    _hertz,
    _ohms,
    _seconds,
    _volts,
    plan_summary,
    with_rules,
)
from tests.support import plans
from tests.support.plans import (
    FORCE,
    IDVD,
    SYSTEM,
    T0,
    compile_plan,
    context,
    dut,
    engine,
    force,
    live_state,
    pin_map,
    pin_map_exact,
    recipe,
    station,
    wide_dut,
)
from tests.unit.rule_rows import train

Ctx = tuple[Any, Any]
BASE = ("mosfet.idvg@1 | drain=SMU3(HRSMU) bias 0.05 V Icomp 1 mA; gate=SMU5(MPSMU) sweep -1..3 V Icomp 1 uA | "
        "DUT nmos-generic | pins mosfet-4t | sim | ~1 s 101 pts")


def summarize(cfg_ctx: Ctx) -> tuple[str, list[RuleFinding]]:
    cfg, ctx = cfg_ctx
    report = engine(cfg).evaluate(ctx, "plan")
    return plan_summary(ctx.plan, report.findings), report.findings


def finding(rule_id: str, severity: str, reason: str | None = None, message: str = "m") -> RuleFinding:
    return RuleFinding(rule_id=rule_id, severity=severity, message=message, source="s", reason=reason)


# -- SMU forms -------------------------------------------------------------------------------------------------------


def test_ok_plan_summary_is_exact() -> None:
    assert summarize(context())[0] == BASE


def test_idvd_example_shape() -> None:
    text, _ = summarize(context(rec=recipe(IDVD)))
    assert text == ("mosfet.idvd@1 | drain=SMU3(HRSMU) sweep 0..3 V Icomp 20 mA; gate=SMU5(MPSMU) step 0..2 V "
                    "Icomp 1 uA | DUT nmos-generic | pins mosfet-4t | sim | ~1 s 61 pts | R-LIM-03 soft_limit, "
                    "R-DUT-01 dut_envelope")


def test_blocked_and_confirm_flags_follow_the_rule_table_order() -> None:
    text, _ = summarize(context(params={"vg_stop": 12.0}, pm=pin_map(certainty="unverified"), backend="visa"))
    assert text.endswith("| visa | ~1 s 101 pts | R-REC-01 first_hw_run, R-PARAM-01 blocked, "
                         "R-PIN-02 unverified_pin_map, R-LIM-03 soft_limit, R-DUT-01 dut_envelope")


def test_module_flags_follow_the_rule_table() -> None:
    text, _ = summarize(plans.spgu([train(count=20000)], pm_certainty="unverified",
                                   station_profile=plans.lab_station(sel1={"certainty": "unverified"})))
    assert text.endswith("| sim | ~1 s 1 pts | R-PIN-02 unverified_pin_map, R-PULSE-03 soft_pulse, "
                         "R-ROUTE-02 unverified_topology")


def test_flags_are_deduplicated_per_rule_and_reason() -> None:
    text, findings = summarize(force(15.0, 0.02))
    assert [f.rule_id for f in findings] == ["R-LIM-03", "R-LIM-03"]
    assert text == ("generic.smu_force@1 | force=SMU5(MPSMU) bias 15 V Icomp 20 mA | DUT wide | pins force-1 | sim "
                    "| ~1 s 1 pts | R-LIM-03 soft_limit")


def test_dut_none_and_no_outputs() -> None:
    text, _ = summarize(context(rec=recipe(SYSTEM), du=None, dut_profile=None))
    assert text == ("system.self_test@1 | no outputs | DUT none | pins mosfet-4t | sim | ~1 s 1 pts | "
                    "R-ALWAYS-01 system_self_test")


def test_levels_without_function_and_narrower_than_the_envelope() -> None:
    _, ctx = context()
    extra = {
        5: ChannelEnvelope(role="gate", max_abs_v=3.0, max_abs_i=1e-6),
        3: ChannelEnvelope(role="drain", max_abs_v=5.0, max_abs_i=1e-3, function="bias_v", v_start=0.05,
                           v_stop=0.05),
    }
    plan = PlanRecord.model_validate({**ctx.plan.model_dump(), "envelope": CompiledEnvelope(channels=extra)})
    assert plan_summary(plan, []).split(" | ")[1] == (
        "drain=SMU3(HRSMU) bias 0.05 V (max 5 V) Icomp 1 mA; gate=SMU5(MPSMU) max 3 V Icomp 1 uA")


def test_a_channel_without_compliance_says_so() -> None:
    """A ``pgu``/``wgfmu`` channel has no current limit: the summary never invents an Icomp for it (a pulse channel
    without a pulse envelope or trains shows its largest level; R-PULSE-01 blocks such a plan)."""
    _, ctx = context()
    pgu = {5: ChannelEnvelope(role="gate", max_abs_v=4.0, max_abs_i=None, function="pgu")}
    plan = PlanRecord.model_validate({**ctx.plan.model_dump(), "envelope": CompiledEnvelope(channels=pgu)})
    assert plan_summary(plan, []).split(" | ")[1] == "gate=SMU5 pulse max 4 V"
    assert _channels(plan, compact=True) == "gate=SMU5 pulse<=4V"
    wg = {5: ChannelEnvelope(role="gate", max_abs_v=2.0, max_abs_i=None, function="wgfmu")}
    plan = PlanRecord.model_validate({**ctx.plan.model_dump(), "envelope": CompiledEnvelope(channels=wg)})
    assert plan_summary(plan, []).split(" | ")[1] == "gate=SMU5 waveform max 2 V"
    assert "Icomp" not in plan_summary(plan, [])


def test_current_forcing_names_current_and_voltage_compliance() -> None:
    roles = {"force": {"function": "bias_i", "measure": ["V"], "settings": {"i": "$icomp", "vcomp": "$v"}},
             "source": {"function": "ground", "allow_gndu": True}}
    entry = ChannelEnvelope(role="force", max_abs_v=5.0, max_abs_i=1e-3, function="bias_i")
    text, _ = summarize(context(rec=recipe(FORCE, roles=roles), pm=pin_map(name="force-1", force=5), du=wide_dut(),
                                extra_envelope={5: entry}))
    assert "force=SMU5(MPSMU) bias I<=1 mA Vcomp 5 V |" in text


def test_async_plans_show_the_estimate() -> None:
    text, _ = summarize(context(duration_s=2520.0, mode="async", max_segment_s=10.0))
    assert "| sim | async ~42 min | R-RUN-02 long_run" in text
    text, _ = summarize(context(duration_s=4 * 3600.0, mode="async", max_segment_s=10.0))
    assert "async ~4.0 h" in text


# -- Pulse, MFCMU, WGFMU and route forms ------------------------------------------------------------------------------


@pytest.mark.spgu
def test_spgu_pulse_through_a_selector_is_exact() -> None:
    text, _ = summarize(plans.spgu())
    assert text == ("spgu.pulse_train@1 | gate=SPGU1:101 via SEL1.OUT1 pulse 0->4 V 1 us x1000 @10 kHz SER 1 MOhm "
                    "Isc<=0.08 A residual | DUT fefet-lab | pins fefet-sel | sim | ~1 s 1 pts")


@pytest.mark.spgu
def test_resistive_terminal_shows_its_bound_without_residual() -> None:
    text, _ = summarize(plans.spgu(gate=plans.terminal(impedance="resistive", min_series_ohm=1000.0)))
    assert "SER 1 MOhm Isc<=0.00381 A |" in text and "residual" not in text


@pytest.mark.spgu
def test_pulse_grid_shows_spans_and_total_pulses() -> None:
    trains = [train(peak_v=p, width_s=w, period_s=1e-4, count=10) for p in (2.0, 3.0, 4.0) for w in (1e-8, 1e-6)]
    text, _ = summarize(plans.spgu(trains))
    assert ("gate=SPGU1:101 via SEL1.OUT1 pulse 0->2..4 V 10 ns..1 us x60 @10 kHz SER 1 MOhm Isc<=0.08 A residual"
            in text)


@pytest.mark.spgu
def test_duration_trains_and_mixed_periods() -> None:
    trains = [train(count=None, duration_s=1e-3), train(period_s=2e-4, count=5)]
    text, _ = summarize(plans.spgu(trains))
    assert "pulse 0->4 V 1 us x15 @5 kHz..10 kHz SER 1 MOhm" in text  # 10 + 5 pulses; two periods: their span


def test_smu_pulse_keeps_module_and_compliance() -> None:
    text, _ = summarize(plans.smu_pulse())
    assert text == ("mosfet.idvg_pulsed@1 | gate=SMU5(MPSMU) pulse 0->2 V 1 ms x10 @100 Hz Icomp 1 mA | DUT nmos-pulse "
                    "| pins gate-5 | sim | ~1 s 1 pts")


def test_mfcmu_sides_frequency_ac_dc_and_correction_age() -> None:
    text, _ = summarize(plans.cv())
    assert text == ("moscap.cv@1 | bulk=CMU1:L low; gate=CMU1:H 1 MHz 30 mVrms DC -2..2 V corr 2h | "
                    "DUT moscap-generic | pins moscap-cmu | sim | ~1 s 1 pts")


def test_fresh_corrections_read_below_one_hour() -> None:
    fresh = {"CMU1": [plans.corr(k, age_h=0.25) for k in ("phase", "open", "short")]}
    assert "corr <1h" in summarize(plans.cv(corrections=fresh))[0]


@pytest.mark.wgfmu
def test_wgfmu_channels_name_builder_levels_points_and_interval() -> None:
    text, _ = summarize(plans.wgfmu())
    assert text == ("fecap.pund@1 | bottom=WGFMU1:202 via RSU202.OUT pund 0 V 4000 pts @10 ns; top=WGFMU1:201 via "
                    "RSU201.OUT pund 0..3 V 4000 pts @10 ns | DUT fecap-generic | pins fecap-wgfmu | sim | ~1 s 1 pts")


@pytest.mark.wgfmu
def test_wgfmu_dc_sample_form() -> None:
    program = plans.wave(builder="dc_sample",
                         patterns={"hold": {"v0": 0.5, "vectors": [[0.0504, 0.5]]},
                                   "sense": {"v0": 0.0, "vectors": [[0.0504, 0.0]]}},
                         events=[{"kind": "measure", "pattern": "hold", "event": "i", "t": 0.0, "points": 504000,
                                  "interval": 1e-7, "average": 0.0},
                                 {"kind": "measure", "pattern": "sense", "event": "i2", "t": 0.0, "points": 504000,
                                  "interval": 1e-7, "average": 0.0}],
                         sequences={"201": [["hold", 1]], "202": [["sense", 1]]})
    cfg, ctx = plans.wgfmu(program)
    report = engine(cfg).evaluate(ctx, "plan")
    assert report.tier == "ok", [f.message for f in report.findings if f.severity == "block"]
    assert "top=WGFMU1:201 via RSU201.OUT dc_sample 0.5 V 504000 pts @100 ns" in plan_summary(ctx.plan,
                                                                                             report.findings)


@pytest.mark.spgu
def test_routes_no_role_uses_are_listed() -> None:
    sel = [Route(switch="SEL1", output="OUT1", state=s) for s in ("smu", "pgu", "pgu_open")]
    _, ctx = context(rec=recipe(FORCE, roles={}, params={}), du=None, dut_profile=None, routes=sel,
                     station_profile=plans.lab_station(), routes_by_phase={f"p{i}": [r] for i, r in enumerate(sel)})
    assert plan_summary(ctx.plan, []).split(" | ")[1:3] == ["no outputs", "routes SEL1.OUT1->pgu,pgu_open,smu"]


def test_compact_forms() -> None:
    _, ctx = plans.spgu()
    _, findings = summarize(plans.spgu())
    assert _channels(ctx.plan, compact=True, findings=findings) == ("gate=SPGU1:101@SEL1.OUT1 0->4V 1us x1000 "
                                                                    "Isc<=0.08A res")
    _, ctx = plans.cv()
    _, findings = summarize(plans.cv())
    assert _channels(ctx.plan, compact=True, findings=findings) == ("bulk=CMU1:L low; gate=CMU1:H 1MHz 30mV "
                                                                    "DC-2..2V corr2h")
    _, ctx = plans.wgfmu()
    assert _channels(ctx.plan, compact=True) == ("bottom=WGFMU1:202@RSU202.OUT pund 0V 4000pts; "
                                                 "top=WGFMU1:201@RSU201.OUT pund 0..3V 4000pts")


# -- Unit formatting --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("amps", "text"),
    [(0.02, "20 mA"), (1e-6, "1 uA"), (1e-12, "1 pA"), (0.1, "100 mA"), (1.0, "1 A"), (2.5e-9, "2.5 nA"),
     (0.0, "0 A"), (1e-16, "0.1 fA"), (1.2345e-3, "1.234 mA")],
)
def test_current_formatting(amps: float, text: str) -> None:
    assert _amps(amps) == text


@pytest.mark.parametrize(("volts", "text"), [(-0.0, "0"), (0.05, "0.05"), (3.0, "3"), (-1.0, "-1"), (42.0, "42")])
def test_voltage_formatting(volts: float, text: str) -> None:
    assert _volts(volts) == text


@pytest.mark.parametrize(
    ("value", "fmt", "text"),
    [(1e-6, _seconds, "1 us"), (5e-7, _seconds, "500 ns"), (2.0, _seconds, "2 s"), (1e-8, _seconds, "10 ns"),
     (1e4, _hertz, "10 kHz"), (1e6, _hertz, "1 MHz"), (100.0, _hertz, "100 Hz"), (1e6, _ohms, "1 MOhm"),
     (50.0, _ohms, "50 Ohm"), (1500.0, _ohms, "1.5 kOhm")],
)
def test_unit_formatting(value: float, fmt: Any, text: str) -> None:
    assert fmt(value) == text


# -- Canonical: only hashed content and plan-phase confirm/block findings --------------------------------------------


def test_deterministic_and_independent_of_finding_order() -> None:
    _, ctx = context(rec=recipe(IDVD), pm=pin_map(certainty="unverified"))
    findings = [finding("R-DUT-01", "confirm", "dut_envelope"), finding("R-LIM-03", "confirm", "soft_limit"),
                finding("R-PIN-02", "confirm", "unverified_pin_map"), finding("R-LIM-02", "block")]
    expected = plan_summary(ctx.plan, findings)
    rng = random.Random(7)
    for _ in range(10):
        shuffled = findings[:]
        rng.shuffle(shuffled)
        assert plan_summary(ctx.plan, shuffled) == expected
    assert expected.endswith("R-PIN-02 unverified_pin_map, R-LIM-02 blocked, R-LIM-03 soft_limit, "
                             "R-DUT-01 dut_envelope")


def test_ignores_info_warn_messages_label_and_timestamps() -> None:
    _, ctx = context(rec=recipe(IDVD))
    confirm = finding("R-LIM-03", "confirm", "soft_limit")
    base = plan_summary(ctx.plan, [confirm])
    noisy = [finding("R-ERRX-01", "warn"), confirm.model_copy(update={"message": "other text", "subject": "x"}),
             finding("R-CAL-01", "info")]
    _, relabeled = context(rec=recipe(IDVD), label="another die", created_at=T0 + timedelta(hours=3))
    assert plan_summary(ctx.plan, noisy) == base
    assert plan_summary(relabeled.plan, [confirm]) == base


def test_live_state_and_labels_never_change_the_summary() -> None:
    base = summarize(plans.spgu())[0]
    assert summarize(plans.spgu(live=live_state(errors=[(305, "x")]), label="other die"))[0] == base


def test_changes_when_the_plan_or_the_confirmations_change() -> None:
    base = summarize(context())[0]
    assert summarize(context(params={"vg_stop": 2.0}))[0] != base
    assert summarize(context(pm=pin_map(certainty="unverified")))[0] != base
    assert summarize(context(backend="visa", rec=recipe(status="hw_validated")))[0] != base


def test_the_summary_changes_with_the_pulses_the_terminal_or_the_corrections() -> None:
    base = summarize(plans.spgu())[0]
    assert summarize(plans.spgu([train(count=999)]))[0] != base
    assert summarize(plans.spgu(gate=plans.terminal(impedance="unknown")))[0] != base  # no longer a residual
    assert summarize(plans.cv())[0] != summarize(plans.cv(corrections={
        "CMU1": [plans.corr(k, age_h=5.5) for k in ("phase", "open", "short")]}))[0]


# -- Size, ASCII, channel coverage -----------------------------------------------------------------------------------


def _ten_channel_context() -> Ctx:
    slots = range(1, 11)
    profile = station(modules=[{"slot": s, "model": "B1511B", "type": "MPSMU", "channels": [s], "alias": f"SMU{s}"}
                               for s in slots], switches=[], corrections={})
    bias = {"function": "bias_v", "measure": ["I"], "settings": {"v": "$v", "icomp": "$icomp"}}
    roles: dict[str, Any] = {f"r{s}": bias for s in slots}
    roles["source"] = {"function": "ground", "allow_gndu": True}
    rec = recipe(FORCE, roles=roles)
    pm = pin_map_exact("ten", {**{f"r{s}": s for s in slots}, "source": "GNDU"}, certainty="unverified")
    du = wide_dut(terminals=[*(f"r{s}" for s in slots), "source"])  # the GNDU-bound source too (R-DUT-01)
    return context(rec=rec, pm=pm, du=du, station_profile=profile, params={"v": 12.5, "icomp": 0.0125},
                   backend="visa")


def test_long_plans_use_the_compact_form_and_still_name_every_channel() -> None:
    text, findings = summarize(_ten_channel_context())
    assert len(text) <= SUMMARY_MAX_CHARS
    assert "Icomp" not in text  # compact channel form
    for s in range(1, 11):
        assert f"r{s}=SMU{s} 12.5V 12.5mA" in text
    assert text.endswith("| visa | ~1 s 1 pts | R-REC-01 adhoc_recipe, R-REC-01 first_hw_run, "
                         "R-PIN-02 unverified_pin_map, R-LIM-03 soft_limit")
    assert all(f.reason in text for f in findings if f.reason)


def test_overlong_content_gives_up_channels_and_keeps_its_flags() -> None:
    """Too long even compact with reasons-only flags: the last channels in role order give way to ``+N ch``, never
    the flags (``test_summary_flags.py``)."""
    _, ctx = context()
    roles = {f"{'x' * 60}{c:02d}": c for c in range(1, 11)}
    envelope = CompiledEnvelope(channels={
        c: ChannelEnvelope(role=r, max_abs_v=1.0, max_abs_i=1e-3, function="bias_v", v_start=1.0, v_stop=1.0)
        for r, c in roles.items()})
    binding = ChannelBinding(pin_map="mosfet-4t", roles={
        r: BoundChannel(role=r, terminal=r, channel=c, slot=c, module_type="MPSMU", alias=f"SMU{c}")
        for r, c in roles.items()})
    plan = PlanRecord.model_validate({**ctx.plan.model_dump(), "envelope": envelope, "binding": binding})
    text = plan_summary(plan, [finding("R-LIM-03", "confirm", "soft_limit")])
    kept = "; ".join(f"{'x' * 60}{c:02d}=SMU{c} 1V 1mA" for c in range(1, 5))
    assert text == (f"mosfet.idvg@1 | {kept}; +6 ch | DUT nmos-generic | pins mosfet-4t | sim | ~1 s 101 pts | "
                    "soft_limit")
    assert len(text) <= SUMMARY_MAX_CHARS and text.isascii()


def test_overlong_pulse_content_is_compacted_then_gives_up_channels() -> None:
    _, ctx = plans.spgu()
    roles = {f"{'p' * 70}{c}": c for c in (101, 102, 201, 202, 301, 401)}
    entries = {c: ChannelEnvelope(role=r, max_abs_v=4.5, max_abs_i=None, function="pgu",
                                  pulse=ctx.plan.envelope.channels[101].pulse) for r, c in roles.items()}
    plan = PlanRecord.model_validate({**ctx.plan.model_dump(), "envelope": CompiledEnvelope(channels=entries)})
    text = plan_summary(plan, [])
    p = "p" * 70
    assert text == (f"spgu.pulse_train@1 | {p}101=ch101 0->4V 1us x1000; {p}102=ch102 pulse<=4V 1us x1000; "
                    f"{p}201=ch201 pulse<=4V 1us x1000; +3 ch | DUT fefet-lab | pins fefet-sel | sim | ~1 s 1 pts")
    assert len(text) <= SUMMARY_MAX_CHARS and text.isascii()


def _contexts() -> list[Ctx]:
    return [
        context(), context(rec=recipe(IDVD)), force(45.0, 0.2), force(-3.3, 1e-9), _ten_channel_context(),
        context(pm=pin_map(gate=201)), context(du=dut(drain=(0.01, 1e-12))), context(pm=None),
    ]


@pytest.mark.parametrize("index", range(8))
def test_ascii_bounded_and_names_every_channel_with_max_v_and_icomp(index: int) -> None:
    cfg, ctx = _contexts()[index]
    report = engine(cfg).evaluate(ctx, "plan")
    text = plan_summary(ctx.plan, report.findings)
    assert len(text) <= SUMMARY_MAX_CHARS
    assert text.isascii() and text.isprintable()
    assert with_rules(ctx.plan, report).summary == text
    for channel, entry in ctx.plan.envelope.channels.items():
        bound = ctx.plan.binding.roles[entry.role]
        assert f"{entry.role}={bound.alias or f'ch{channel}'}" in text
        assert _volts(entry.max_abs_v) in text
        assert _amps(entry.max_abs_i, space=" Icomp " in text) in text


def _crowded() -> Ctx:
    trains = [train(peak_v=p, width_s=w, period_s=1e-4 + i * 1e-8, count=10, load_ohm=1e3 + i)
              for i, (p, w) in enumerate((p, w) for p in (1.0, 2.0, 3.0) for w in (1e-7, 1e-6))]
    return plans.spgu(trains, pm_certainty="unverified", backend="visa",
                      station_profile=plans.lab_station(sel1={"certainty": "unverified", "present": None}))


@pytest.mark.parametrize("build", [plans.spgu, plans.smu_pulse, plans.wgfmu, plans.cv, _crowded],
                         ids=lambda b: b.__name__)
def test_ascii_bounded_and_storable(build: Any) -> None:
    cfg, ctx = build()
    report = engine(cfg).evaluate(ctx, "plan")
    text = plan_summary(ctx.plan, report.findings)
    assert len(text) <= SUMMARY_MAX_CHARS and text.isascii() and text.isprintable()
    assert with_rules(ctx.plan, report).summary == text
    for entry in ctx.plan.envelope.channels.values():
        assert f"{entry.role}=" in text


def test_compile_plan_fixture_matches_the_envelope_contract() -> None:
    """The in-test planner: sweep levels are start..stop, bias levels equal, max |V| covers both."""
    plan = compile_plan(recipe(), pin_map(), station())
    gate, drain = plan.envelope.channels[5], plan.envelope.channels[3]
    assert (gate.function, gate.v_start, gate.v_stop, gate.max_abs_v, gate.max_abs_i) == ("sweep_v", -1.0, 3.0, 3.0,
                                                                                           1e-6)
    assert (drain.function, drain.v_start, drain.v_stop, drain.max_abs_i) == ("bias_v", 0.05, 0.05, 1e-3)
