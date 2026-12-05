"""R-SPGU-01 through a 16440A selector (G-7): an HV-SPGU channel on the selector's PGU input keeps the short-circuit
current ``V_open / (50 + 3.4 + series)`` within the input's 0.4 A peak-to-peak rating (SEL p27 (21), PGU path 3.4 Ohm
SEL p29 (23)) whatever the terminal's impedance; a channel wired straight to the pad keeps the rule as before."""

from __future__ import annotations

import pytest

from b1500_test_agent.config import ConfigBundle
from b1500_test_agent.models.plan import ChannelEnvelope
from b1500_test_agent.models.policy import DutProfile, DutTerminal, TerminalPulse
from b1500_test_agent.models.sources import SOURCE_PLAN_KEY, PulseTrain, SourcePlan, pulse_envelope
from b1500_test_agent.rules.builtin.pulse import SELECTOR_PGU_MAX_A, SELECTOR_PGU_RESIDUAL_OHM
from b1500_test_agent.rules.engine import Finding, RuleContext
from tests.support import plans

pytestmark = pytest.mark.spgu

WIDE_GATE = DutTerminal(max_abs_v=30.0, max_abs_i=1e-3, impedance="high_z",
                        pulse=TerminalPulse(max_abs_v=30.0, max_width_s=1e-3, max_duty=0.5, max_count=1_000_000))
"""A high_z gate whose envelope admits the levels below, so only the selector rating decides."""
LIMIT_V = SELECTOR_PGU_MAX_A * (50.0 + SELECTOR_PGU_RESIDUAL_OHM)
"""The open-load level at which a short through the selector draws 0.4 A: 21.36 V."""


def train(peak: float) -> PulseTrain:
    return plans.TRAIN.model_copy(update={"peak_v": peak})


def selector_plan(peak: float, gate: DutTerminal = WIDE_GATE) -> tuple[ConfigBundle, RuleContext]:
    """``spgu.pulse_train`` with the gate on SEL1.OUT1 (PGU input: SPGU 101) at SER 1 MOhm."""
    return plans.spgu([train(peak)], gate=gate)


def direct_plan(peak: float) -> tuple[ConfigBundle, RuleContext]:
    """The same train with the gate wired straight to SPGU 101; SEL1 keeps only its SMU inputs."""
    trains = [train(peak)]
    pulse = pulse_envelope(trains, source_ohm=50.0)
    entry = ChannelEnvelope(role="gate", max_abs_v=pulse.max_abs_v_dut, max_abs_i=None, function="pgu", pulse=pulse)
    station = plans.lab_station(sel1={"ports": {"OUT1": {"index": 0, "inputs": {"smu": 5}},
                                                "OUT2": {"index": 1, "inputs": {"smu": 6}}}})
    pm = plans.pin_map_exact("fefet-direct", {"gate": 101, "source": "GNDU"})
    du = DutProfile(name="fefet-lab", device_type="fefet", terminals={"gate": WIDE_GATE, "source": plans.RESISTIVE})
    program = {SOURCE_PLAN_KEY: SourcePlan(pulses={101: trains}).model_dump(mode="json")}
    return plans.context(rec=plans.recipe(plans.SPGU_REC), pm=pm, du=du, station_profile=station,
                         extra_envelope={101: entry}, program=program, routes=[], routes_by_phase={"main": []})


def spgu_findings(cfg: ConfigBundle, ctx: RuleContext) -> list[Finding]:
    return [f for f in plans.engine(cfg).evaluate(ctx, "plan").findings if f.rule_id == "R-SPGU-01"]


def selector_blocks(findings: list[Finding]) -> list[Finding]:
    return [f for f in findings if f.severity == "block" and f.limit == SELECTOR_PGU_MAX_A]


def test_a_selector_plan_above_the_pgu_input_rating_is_blocked() -> None:
    cfg, ctx = selector_plan(25.0)
    report = plans.engine(cfg).evaluate(ctx, "plan")
    assert report.tier == "blocked"
    found = selector_blocks([f for f in report.findings if f.rule_id == "R-SPGU-01"])
    assert len(found) == 1
    finding = found[0]
    v_open = 25.0 * (1e6 + 50.0) / 1e6
    assert finding.observed == pytest.approx(v_open / 53.4, rel=1e-12)  # 0.468 A
    assert finding.source.endswith("SELECTOR_PGU_MAX_A (SEL p27 (21))")
    assert "selector SEL1" in finding.message and "SEL p29 (23)" in finding.message
    # the high_z residual against the hard limit stays an accepted info; only the selector rating blocks
    assert {f.rule_id for f in report.findings if f.severity == "block"} == {"R-SPGU-01"}


def test_a_selector_plan_below_the_rating_passes() -> None:
    cfg, ctx = selector_plan(20.0)  # 20 V / 53.4 Ohm = 0.375 A
    report = plans.engine(cfg).evaluate(ctx, "plan")
    assert not selector_blocks([f for f in report.findings if f.rule_id == "R-SPGU-01"])
    assert not [f for f in report.findings if f.severity == "block"]


@pytest.mark.parametrize(("peak", "blocked"), [(LIMIT_V * 0.999, False), (LIMIT_V * 1.001, True)])
def test_the_bound_sits_at_0_4_a_through_53_4_ohm(peak: float, blocked: bool) -> None:
    assert bool(selector_blocks(spgu_findings(*selector_plan(peak)))) is blocked


def test_a_series_resistance_counts_into_the_path() -> None:
    """A resistive pad's min_series_ohm adds to the 50 + 3.4 Ohm: 25 V behind 1 kOhm stays far below 0.4 A."""
    gate = WIDE_GATE.model_copy(update={"impedance": "resistive", "min_series_ohm": 1000.0})
    assert not selector_blocks(spgu_findings(*selector_plan(25.0, gate)))


def test_a_direct_plan_is_unchanged() -> None:
    """Without the selector the same 25 V on a high_z gate is the accepted residual it was before (info only)."""
    findings = spgu_findings(*direct_plan(25.0))
    assert not [f for f in findings if f.severity == "block"]
    residual = [f for f in findings if f.severity == "info" and f.limit is None]
    assert len(residual) == 1 and "accepted residual" in residual[0].message
