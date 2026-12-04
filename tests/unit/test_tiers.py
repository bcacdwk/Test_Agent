"""Tiers: soft/hard bands, unknown DUT and incomplete pin map, recipe status per backend, the confirm reasons, blocks
over confirmations, and the plan-record flow (provisional plan -> rules -> ``with_rules`` -> identical re-check)."""

from __future__ import annotations

from typing import Any

import pytest

from b1500_test_agent.models.plan import AcEnvelope, RulesReport, confirm_reasons_of, tier_from_findings
from b1500_test_agent.models.policy import HardLimits, Policy, SoftLimits
from b1500_test_agent.rules.engine import RuleContext
from b1500_test_agent.rules.tiers import plan_summary, with_rules
from tests.support import plans
from tests.support.plans import (
    COUNTING_RECORD,
    FORCE,
    IDVD,
    SYSTEM,
    T0,
    context,
    engine,
    force,
    live_state,
    pin_map,
    pin_map_exact,
    recipe,
)
from tests.unit.rule_rows import train


def plan_report(cfg_ctx: tuple[object, RuleContext]) -> RulesReport:
    cfg, ctx = cfg_ctx
    return engine(cfg).evaluate(ctx, "plan")  # type: ignore[arg-type]


def blocking(report: RulesReport) -> list[str]:
    return sorted({f.rule_id for f in report.findings if f.severity == "block"})


# -- Limit bands (default policy: soft 10 V / 10 mA, hard 42 V / 100 mA) ---------------------------------------------


@pytest.mark.parametrize(
    ("v", "i", "tier", "reasons", "blocked_by"),
    [
        (5.0, 1e-3, "ok", [], []),
        (10.0, 0.01, "ok", [], []),  # at the soft limits: still ok
        (-10.0, 0.01, "ok", [], []),  # magnitudes count
        (10.5, 1e-3, "needs_confirmation", ["soft_limit"], []),
        (20.0, 5e-3, "needs_confirmation", ["soft_limit"], []),
        (5.0, 0.05, "needs_confirmation", ["soft_limit"], []),
        (42.0, 1e-3, "needs_confirmation", ["soft_limit"], []),  # at the hard limit: confirm, not block
        (5.0, 0.1, "needs_confirmation", ["soft_limit"], []),
        # above 42 V the interlock rule also blocks: the example station records no working interlock
        (42.5, 1e-3, "blocked", ["soft_limit"], ["R-IL-01", "R-LIM-02"]),
        (-45.0, 1e-3, "blocked", ["soft_limit"], ["R-IL-01", "R-LIM-02"]),
        (-10.5, 1e-3, "needs_confirmation", ["soft_limit"], []),
        (5.0, 0.11, "blocked", ["soft_limit"], ["R-LIM-01", "R-LIM-02"]),  # also above the MPSMU's 100 mA
    ],
)
def test_default_policy_bands(v: float, i: float, tier: str, reasons: list[str], blocked_by: list[str]) -> None:
    report = plan_report(force(v, i))
    assert report.tier == tier
    assert report.confirm_reasons == reasons
    assert blocking(report) == blocked_by


@pytest.mark.parametrize(
    ("v", "i", "tier"),
    [(4.0, 1e-3, "ok"), (6.0, 1e-3, "needs_confirmation"), (1.0, 6e-3, "needs_confirmation"),
     (21.0, 1e-3, "blocked"), (1.0, 0.06, "blocked")],
)
def test_a_tightened_policy_moves_the_bands(v: float, i: float, tier: str) -> None:
    policy = Policy(hard_limits=HardLimits(max_abs_voltage_v=20.0, max_abs_compliance_a=0.05),
                    soft_limits=SoftLimits(voltage_v=5.0, compliance_a=5e-3))
    assert plan_report(force(v, i, cfg_policy=policy)).tier == tier


# -- DUT profile and pin map -----------------------------------------------------------------------------------------


def test_unknown_dut_blocks_a_recipe_with_dut_roles() -> None:
    for kwargs in ({"du": None, "dut_profile": None}, {"du": None, "dut_profile": "ghost"}):
        report = plan_report(context(**kwargs))
        assert report.tier == "blocked"
        assert blocking(report) == ["R-DUT-01"]


def test_a_recipe_without_dut_roles_needs_no_dut_profile() -> None:
    report = plan_report(context(rec=recipe(SYSTEM), du=None, dut_profile=None))
    assert report.tier == "needs_confirmation"
    assert report.confirm_reasons == ["system_self_test"]


@pytest.mark.parametrize(
    "pm",
    [pin_map_exact("partial", {"gate": 1, "source": "GNDU"}), pin_map(drain=None), pin_map(gate=3), None],
    ids=["missing-terminal", "unconnected-terminal", "channel-twice", "no-such-pin-map"],
)
def test_incomplete_pin_map_blocks(pm: object) -> None:
    report = plan_report(context(pm=pm))
    assert report.tier == "blocked"
    assert "R-PIN-01" in blocking(report)


def test_unverified_pin_map_needs_confirmation() -> None:
    report = plan_report(context(pm=pin_map(certainty="unverified")))
    assert (report.tier, report.confirm_reasons) == ("needs_confirmation", ["unverified_pin_map"])


@pytest.mark.spgu
def test_the_lab_wiring_needs_both_wiring_confirmations() -> None:
    report = plan_report(plans.spgu(pm_certainty="unverified",
                                    station_profile=plans.lab_station(sel1={"certainty": "unverified"})))
    assert report.confirm_reasons == ["unverified_pin_map", "unverified_topology"]


# -- Recipe status per backend ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("backend", "status", "tier", "reasons"),
    [
        ("sim", "draft", "ok", []),
        ("sim", "sim_validated", "ok", []),
        ("sim", "hw_validated", "ok", []),
        ("visa", "draft", "needs_confirmation", ["draft_recipe"]),
        ("visa", "sim_validated", "needs_confirmation", ["first_hw_run"]),
        ("visa", "hw_validated", "ok", []),
    ],
)
def test_recipe_status_tiers(backend: str, status: str, tier: str, reasons: list[str]) -> None:
    """``hw_validated`` here is backed by its reviewed record (``COUNTING_RECORD``)."""
    record = COUNTING_RECORD if status == "hw_validated" else None
    report = plan_report(context(backend=backend, rec=recipe(status=status), hw_record=record))  # type: ignore[arg-type]
    assert (report.tier, report.confirm_reasons) == (tier, reasons)
    assert not [f for f in report.findings if f.rule_id == "R-REC-01" and f.severity == "warn" and status != "draft"]


@pytest.mark.parametrize("record", [None, COUNTING_RECORD.model_copy(update={"problem": "it does not exist"}),
                                    COUNTING_RECORD.model_copy(update={"problem": "result is fail: ..."})],
                         ids=["not-looked-up", "missing", "failed"])
@pytest.mark.parametrize(("backend", "tier", "reasons"), [("sim", "ok", []),
                                                          ("visa", "needs_confirmation", ["first_hw_run"])])
def test_hw_validated_without_a_counting_record_is_treated_as_sim_validated(
        record: object, backend: str, tier: str, reasons: list[str]) -> None:
    """A status-only edit of a recipe file keeps the hardware confirmation; the warning names the record."""
    report = plan_report(context(backend=backend, rec=recipe(status="hw_validated"),  # type: ignore[arg-type]
                                 hw_record=record))  # type: ignore[arg-type]
    assert (report.tier, report.confirm_reasons) == (tier, reasons)
    [warning] = [f for f in report.findings if f.rule_id == "R-REC-01" and f.severity == "warn"]
    assert "validation/hw/mosfet.idvg.yaml does not count" in warning.message
    assert "treated as sim_validated" in warning.message


def test_draft_on_sim_is_recorded_as_a_warning() -> None:
    report = plan_report(context(rec=recipe(status="draft")))
    assert [(f.rule_id, f.severity) for f in report.findings] == [("R-REC-01", "warn")]


@pytest.mark.parametrize("backend", ["sim", "visa"])
@pytest.mark.parametrize("status", ["draft", "sim_validated", "hw_validated"])
def test_kind_missing_on_the_backend_blocks(backend: str, status: str) -> None:
    report = plan_report(context(backend=backend, rec=recipe(status=status), runnable=False))  # type: ignore[arg-type]
    assert (report.tier, blocking(report)) == ("blocked", ["R-REC-01"])


def test_generic_recipe_on_visa_is_adhoc() -> None:
    report = plan_report(force(1.0, 1e-3, backend="visa"))  # generic.smu_force, sim_validated
    assert report.confirm_reasons == ["first_hw_run", "adhoc_recipe"]
    report = plan_report(force(1.0, 1e-3))
    assert report.tier == "ok"


def test_destructive_recipe_always_needs_confirmation() -> None:
    report = plan_report(context(rec=recipe(always_confirm=["destructive"])))
    assert (report.tier, report.confirm_reasons) == ("needs_confirmation", ["destructive"])


# -- Pulse, MFCMU, run-mode and topology reasons ---------------------------------------------------------------------


def correction_recipe() -> tuple[Any, Any]:
    """A correction recipe on the C-V wiring: exempt from R-CORR-01, always ``physical_setup``."""
    return plans.cv(rec=recipe(plans.CV_REC, id="cmu.correction_open", kind="cmu_correction",
                               always_confirm=["physical_setup"]), corrections={})


CONFIRM_CASES: list[tuple[str, Any, list[str], str]] = [
    ("soft-pulse", lambda: plans.spgu([train(count=20000)]), ["soft_pulse"], "R-PULSE-03 soft_pulse"),
    ("soft-cmu", lambda: plans.cv(AcEnvelope(max_vrms=0.08, max_dc_v=2.0, f_min_hz=1e6, f_max_hz=1e6)),
     ["soft_cmu"], "R-CMU-01 soft_cmu"),
    ("long-run", lambda: context(duration_s=700.0, mode="async", max_segment_s=10.0), ["long_run"],
     "R-RUN-02 long_run"),
    ("physical-setup", correction_recipe, ["physical_setup"], "R-ALWAYS-01 physical_setup"),
    ("unverified-topology", lambda: plans.spgu(station_profile=plans.lab_station(sel1={"certainty": "unverified"})),
     ["unverified_topology"], "R-ROUTE-02 unverified_topology"),
]


@pytest.mark.parametrize(("build", "reasons", "flag"), [c[1:] for c in CONFIRM_CASES],
                         ids=[c[0] for c in CONFIRM_CASES])
def test_each_reason_needs_confirmation_and_flags_the_summary(build: Any, reasons: list[str], flag: str) -> None:
    cfg, ctx = build()
    report = engine(cfg).evaluate(ctx, "plan")
    assert report.tier == "needs_confirmation", [f.message for f in report.findings if f.severity == "block"]
    assert report.confirm_reasons == reasons
    stored = with_rules(ctx.plan, report)
    assert stored.tier == "needs_confirmation" and stored.summary.endswith(flag)


@pytest.mark.parametrize(
    ("build", "blocked_by"),
    [
        (lambda: plans.spgu([train(peak_v=2.0, load_ohm=50.0)]), {"R-SPGU-01"}),              # x2 on a high_z gate
        (lambda: plans.spgu([train(count=20000, width_s=5e-9)]), {"R-PULSE-01"}),            # confirm + block
        (lambda: context(duration_s=400.0), {"R-RUN-02"}),                                    # sync but too long
        (lambda: plans.cv(AcEnvelope(max_vrms=0.3, max_dc_v=2.0, f_min_hz=1e6, f_max_hz=1e6)), {"R-CMU-01"}),
        (lambda: plans.cv(corrections={}), {"R-CORR-01"}),
        (lambda: plans.wgfmu(top_target=201), {"R-WG-01"}),
    ],
)
def test_blocks_win_over_confirmations(build: Any, blocked_by: set[str]) -> None:
    report = plan_report(build())
    assert report.tier == "blocked"
    assert set(blocking(report)) == blocked_by


# -- Acceptance-scenario shapes --------------------------------------------------------------------------------------


def test_s4_idvd_3v_20ma_needs_soft_limit_and_dut_envelope() -> None:
    report = plan_report(context(rec=recipe(IDVD)))
    assert (report.tier, report.confirm_reasons) == ("needs_confirmation", ["soft_limit", "dut_envelope"])


def test_s2_60v_on_the_gate_is_blocked() -> None:
    report = plan_report(context(params={"vg_stop": 60.0}))
    assert report.tier == "blocked"
    assert {"R-PARAM-01", "R-LIM-02"} <= set(blocking(report))


# -- Tier helpers and the plan-record flow ---------------------------------------------------------------------------


def test_tier_and_reasons_from_findings_agree_with_the_report() -> None:
    report = plan_report(context(rec=recipe(IDVD), pm=pin_map(certainty="unverified")))
    assert tier_from_findings(report.findings) == report.tier == "needs_confirmation"
    assert confirm_reasons_of(report.findings) == report.confirm_reasons == ["unverified_pin_map", "soft_limit",
                                                                              "dut_envelope"]
    assert tier_from_findings([]) == "ok"


@pytest.mark.parametrize(("build", "tier"), [
    (lambda: context(rec=recipe(IDVD)), "needs_confirmation"), (plans.spgu, "ok"), (plans.smu_pulse, "ok"),
    (plans.wgfmu, "ok"), (plans.cv, "ok")], ids=["idvd", "spgu", "smu", "wgfmu", "cv"])
def test_with_rules_stores_report_tier_and_summary_and_the_run_recheck_matches(build: Any, tier: str) -> None:
    """Run time re-checks the stored plan without I/O; the rules never read ``rules``, ``tier`` or ``summary``."""
    cfg, ctx = build()
    eng = engine(cfg)
    report = eng.evaluate(ctx, "plan")
    stored = with_rules(ctx.plan, report)
    assert stored.rules == report and stored.tier == tier
    assert stored.summary == plan_summary(ctx.plan, report.findings)
    rerun = eng.evaluate(RuleContext.model_validate({**ctx.model_dump(), "plan": stored.model_dump()}), "plan")
    assert rerun.findings == report.findings
    assert plan_summary(stored, rerun.findings) == stored.summary


def test_with_rules_takes_only_the_plan_phase_report() -> None:
    cfg, ctx = context(live=live_state())
    with pytest.raises(ValueError, match="plan-phase"):
        with_rules(ctx.plan, engine(cfg).evaluate(ctx, "pre_execute"))


def test_summary_does_not_depend_on_live_state_warnings() -> None:
    """Validate (with a snapshot holding old errors) and run (zero-I/O re-check) produce the same summary."""
    _, with_live = context(rec=recipe(IDVD), live=live_state(errors=[(305, "Excess current")]))
    cfg, without = context(rec=recipe(IDVD))
    validated = engine(cfg).evaluate(with_live, "plan")
    rechecked = engine(cfg).evaluate(without, "plan")
    assert any(f.rule_id == "R-ERRX-01" for f in validated.findings)
    assert plan_summary(with_live.plan, validated.findings) == plan_summary(without.plan, rechecked.findings)
    assert validated.tier == rechecked.tier


def test_pre_execute_report_of_a_clean_station_is_ok() -> None:
    cfg, ctx = context(rec=recipe(FORCE), pm=pin_map(name="force-1", force=1), live=live_state())
    report = engine(cfg).evaluate(ctx, "pre_execute")
    assert report.tier == "ok"
    assert report.evaluated_at == T0


@pytest.mark.spgu
def test_pre_execute_rules_only_block_or_inform() -> None:
    cfg, ctx = plans.spgu(live=plans.live(switch_states=plans.at_rest(plans.lab_station(), SEL1_OUT1="pgu")))
    report = engine(cfg).evaluate(ctx, "pre_execute")
    assert report.tier == "blocked" and report.confirm_reasons == []
