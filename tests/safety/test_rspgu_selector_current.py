"""R-SPGU-01 through a 16440A selector (G-7): an HV-SPGU channel on the selector's PGU input keeps the peak-to-peak
short-circuit current ``V_pp / (50 + 3.4 + series)`` within the input's 0.4 A peak-to-peak rating (SEL p27 (21), PGU
path 3.4 Ohm SEL p29 (23)) whatever the terminal's impedance, ``V_pp`` being the open-load swing (largest minus
smallest level, 0 V included, over the trains and the stored SPGU programs); a channel wired straight to the pad
keeps the rule as before."""

from __future__ import annotations

import pytest

from b1500_test_agent.config import ConfigBundle
from b1500_test_agent.models.plan import ChannelEnvelope
from b1500_test_agent.models.policy import DutProfile, DutTerminal, TerminalPulse
from b1500_test_agent.models.sources import SOURCE_PLAN_KEY, PulseTrain, SourcePlan, pulse_envelope
from b1500_test_agent.models.spgu import SPGU_PROGRAMS_KEY, SpguChannel, SpguPulseProgram, SpguSource
from b1500_test_agent.rules.builtin.pulse import SELECTOR_PGU_MAX_A, SELECTOR_PGU_RESIDUAL_OHM
from b1500_test_agent.rules.engine import Finding, RuleContext
from tests.support import plans

pytestmark = pytest.mark.spgu

WIDE_GATE = DutTerminal(max_abs_v=30.0, max_abs_i=1e-3, impedance="high_z",
                        pulse=TerminalPulse(max_abs_v=30.0, max_width_s=1e-3, max_duty=0.5, max_count=1_000_000))
"""A high_z gate whose envelope admits the levels below, so only the selector rating decides."""
LIMIT_V = SELECTOR_PGU_MAX_A * (50.0 + SELECTOR_PGU_RESIDUAL_OHM)
"""The open-load level at which a short through the selector draws 0.4 A: 21.36 V."""


def train(peak: float, base: float = 0.0) -> PulseTrain:
    return plans.TRAIN.model_copy(update={"peak_v": peak, "base_v": base})


def selector_plan(peak: float, gate: DutTerminal = WIDE_GATE, *, base: float = 0.0) -> tuple[ConfigBundle, RuleContext]:
    """``spgu.pulse_train`` with the gate on SEL1.OUT1 (PGU input: SPGU 101) at SER 1 MOhm."""
    return plans.spgu([train(peak, base)], gate=gate)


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


def program_plan(program: SpguPulseProgram, *, stored: bool = True) -> tuple[ConfigBundle, RuleContext]:
    """``plans.spgu``'s selector plan (gate on SEL1.OUT1 -> SPGU 101) whose source plan is ``program``'s guard train;
    ``stored``: the kind also stores the program under ``SPGU_PROGRAMS_KEY`` (as kind ``spgu_pulse`` does)."""
    trains = program.trains()[101]
    pulse = pulse_envelope(trains, source_ohm=50.0)
    entry = ChannelEnvelope(role="gate", max_abs_v=pulse.max_abs_v_dut, max_abs_i=None, function="pgu", pulse=pulse)
    du = DutProfile(name="fefet-lab", device_type="fefet", terminals={"gate": WIDE_GATE, "source": plans.RESISTIVE})
    pm = plans.pin_map_exact("fefet-sel", {"gate": "SEL1.OUT1", "source": "GNDU"})
    stored_program: dict[str, object] = {SOURCE_PLAN_KEY: SourcePlan(pulses={101: trains}).model_dump(mode="json")}
    if stored:
        stored_program[SPGU_PROGRAMS_KEY] = [program.model_dump(mode="json")]
    return plans.context(rec=plans.recipe(plans.SPGU_REC), pm=pm, du=du, station_profile=plans.lab_station(),
                         extra_envelope={101: entry}, program=stored_program, routes=[plans.SEL1_PGU],
                         routes_by_phase={"main": [plans.SEL1_PGU]})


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


def test_a_train_that_crosses_0_v_is_bounded_by_its_swing() -> None:
    """Base -12 V, pulse +12 V at SER 1 MOhm: each level alone gives 0.225 A into a short, but the selector input
    sees the swing, 24 V / 53.4 Ohm = 0.449 A peak to peak, above the 0.4 A peak-to-peak rating."""
    findings = spgu_findings(*selector_plan(12.0, base=-12.0))
    found = selector_blocks(findings)
    assert len(found) == 1
    v_pp = 24.0 * (1e6 + 50.0) / 1e6
    assert found[0].observed == pytest.approx(v_pp / 53.4, rel=1e-12)
    assert "peak to peak" in found[0].message and f"{v_pp:g} V open-load swing" in found[0].message


def test_the_same_level_on_one_polarity_passes() -> None:
    """The +12 V pulse from a 0 V base swings 12 V: 0.225 A, within the rating."""
    assert not selector_blocks(spgu_findings(*selector_plan(12.0)))


def test_a_stored_three_level_program_counts_every_level() -> None:
    """A bipolar three-level channel (+12 V, then -12 V half a period later, 0 V base) keeps only one 12 V level in
    its guard train; the stored program's levels give the 24 V swing, which the selector rating blocks."""
    program = SpguPulseProgram(period_s=1e-4, count=1000, channels={101: SpguChannel(
        load_ohm=1e6, levels="three_level",
        sources={1: SpguSource(width_s=1e-6, base_v=0.0, peak_v=12.0),
                 2: SpguSource(delay_s=5e-5, width_s=1e-6, base_v=0.0, peak_v=-12.0)})})
    found = selector_blocks(spgu_findings(*program_plan(program)))
    assert len(found) == 1
    assert found[0].observed == pytest.approx(24.0 * (1e6 + 50.0) / 1e6 / 53.4, rel=1e-12)
    # the guard train alone (no stored program) swings 12 V only: the stored program is what reveals the span
    assert not selector_blocks(spgu_findings(*program_plan(program, stored=False)))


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
