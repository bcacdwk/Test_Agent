"""The ``OutputGuard`` holds every command to the 42 V / 100 mA code ceiling whatever the envelope says
(``driver/guard.py``, module docstring "Code ceiling"; ``models.policy.HARD_CEILING_V``/``HARD_CEILING_A``).

R-LIM-02 blocks every plan envelope above the ceiling at validation and again at run start, so in production the
envelope is always the tighter bound. This is the defence in depth below it: should a kind, config or envelope bug
hand the guard a wider envelope, the limit per command is still ``min(envelope, ceiling)`` for the quantities R-LIM-02
bounds (|V|: an SMU's forced voltage or voltage compliance, a pulse's open-load level at the DUT, an MFCMU DC bias,
every WGFMU level; |I|: an SMU's compliance or forced current). A value the envelope refuses keeps the envelope's
reason; a value only the ceiling refuses is ``ceiling_exceeded``; at the ceiling itself is allowed, as R-LIM-02
allows it. Nothing refused reaches the instrument, and the transaction audits and cleans up as for any violation.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from b1500_test_agent.driver.guard import EnvelopeViolation, OutputGuard
from b1500_test_agent.models.plan import AcEnvelope, ChannelEnvelope, CompiledEnvelope, PulseEnvelope, WaveformLimits
from b1500_test_agent.models.policy import HARD_CEILING_A, HARD_CEILING_V
from tests.support.safety_harness import DRAIN, GATE, assert_global_invariant, make_harness, source_request

WIDE_PULSE = PulseEnvelope(max_abs_v_dut=100.0, min_width_s=1e-6, max_width_s=1e-3, max_duty=0.5, max_count=1000,
                           max_on_time_s=1.0, max_short_circuit_a=1.0)
WIDE = CompiledEnvelope(
    channels={
        4: ChannelEnvelope(role="gate", max_abs_v=100.0, max_abs_i=0.5),
        5: ChannelEnvelope(role="drain", max_abs_v=100.0, max_abs_i=0.5, function="pulse_v", pulse=WIDE_PULSE),
        101: ChannelEnvelope(role="pg", max_abs_v=100.0, max_abs_i=None, function="pgu", pulse=WIDE_PULSE),
        7: ChannelEnvelope(role="cmu", max_abs_v=100.0, max_abs_i=1e-3, function="cmu_high",
                           ac=AcEnvelope(max_vrms=0.25, max_dc_v=100.0, f_min_hz=1e3, f_max_hz=1e6)),
        201: ChannelEnvelope(role="top", max_abs_v=100.0, max_abs_i=None, function="wgfmu"),
    },
    waveform={201: WaveformLimits(max_vectors=8, max_points=1000, total_time_s=1e-3)},
)
"""Hand-made envelopes R-LIM-02 would block: 100 V and 0.5 A on every family the guard checks."""

Check = Callable[[OutputGuard], None]


def refusal(check: Check, guard: OutputGuard | None = None) -> EnvelopeViolation:
    with pytest.raises(EnvelopeViolation) as caught:
        check(guard or OutputGuard(WIDE))
    return caught.value


# -- The repro -------------------------------------------------------------------------------------------------------


def test_r6_the_guard_refuses_100_v_and_half_an_amp_on_a_hand_made_envelope() -> None:
    guard = OutputGuard(CompiledEnvelope(channels={4: ChannelEnvelope(role="gate", max_abs_v=100.0, max_abs_i=0.5)}))
    volts = refusal(lambda g: g.check(4, "V", 100.0, 0.5), guard)
    assert (volts.reason, volts.limit, volts.channel, volts.level, volts.compliance) == (
        "ceiling_exceeded", HARD_CEILING_V, 4, 100.0, 0.5)
    assert "code ceiling 42 V" in str(volts)
    amps = refusal(lambda g: g.check(4, "V", 1.0, 0.5), guard)
    assert (amps.reason, amps.limit) == ("ceiling_exceeded", HARD_CEILING_A) and "code ceiling 0.1 A" in str(amps)


# -- Every family, both polarities -----------------------------------------------------------------------------------

ABOVE: dict[str, tuple[Check, float]] = {
    "smu V level": (lambda g: g.check(4, "V", 42.5, 1e-3), HARD_CEILING_V),
    "smu V level negative": (lambda g: g.check(4, "V", -50.0, 1e-3), HARD_CEILING_V),
    "smu V compliance": (lambda g: g.check(4, "V", 1.0, 0.15), HARD_CEILING_A),
    "smu V compliance negative": (lambda g: g.check(4, "V", 1.0, -0.15), HARD_CEILING_A),
    "smu I level": (lambda g: g.check(4, "I", 0.2, 1.0), HARD_CEILING_A),
    "smu I level negative": (lambda g: g.check(4, "I", -0.2, 1.0), HARD_CEILING_A),
    "smu I voltage compliance": (lambda g: g.check(4, "I", 1e-3, 50.0), HARD_CEILING_V),
    "smu pulse peak": (lambda g: g.check_pulse(5, 0.0, 45.0, 1e-4, 1e-3, 10, None), HARD_CEILING_V),
    "smu pulse base negative": (lambda g: g.check_pulse(5, -45.0, 0.0, 1e-4, 1e-3, 10, None), HARD_CEILING_V),
    "spgu open-load level": (lambda g: g.check_pulse(101, 0.0, 30.0, 1e-4, 1e-3, 10, 50.0), HARD_CEILING_V),
    "mfcmu dc bias": (lambda g: g.check_ac(7, 0.03, 50.0, 1e5), HARD_CEILING_V),
    "mfcmu dc bias negative": (lambda g: g.check_ac(7, 0.03, -50.0, 1e5), HARD_CEILING_V),
    "wgfmu level": (lambda g: g.check_waveform(201, [1e-6, 1e-6], [1.0, 43.0]), HARD_CEILING_V),
    "wgfmu initial level": (lambda g: g.check_waveform(201, [1e-6], [1.0], v0=-43.0), HARD_CEILING_V),
    "wgfmu dc level": (lambda g: g.check_waveform(201, (), (), v0=50.0), HARD_CEILING_V),
}


@pytest.mark.parametrize("name", ABOVE)
def test_every_family_refuses_above_the_ceiling(name: str) -> None:
    check, ceiling = ABOVE[name]
    violation = refusal(check)
    assert (violation.reason, violation.limit) == ("ceiling_exceeded", ceiling), str(violation)


AT: dict[str, Check] = {
    "smu V": lambda g: g.check(4, "V", -HARD_CEILING_V, HARD_CEILING_A),
    "smu I": lambda g: g.check(4, "I", -HARD_CEILING_A, HARD_CEILING_V),
    "smu pulse": lambda g: g.check_pulse(5, 0.0, HARD_CEILING_V, 1e-4, 1e-3, 10, None),
    "spgu open-load": lambda g: g.check_pulse(101, 0.0, HARD_CEILING_V / 2, 1e-4, 1e-3, 10, 50.0),
    "mfcmu dc bias": lambda g: g.check_ac(7, 0.03, -HARD_CEILING_V, 1e5),
    "wgfmu level": lambda g: g.check_waveform(201, [1e-6], [HARD_CEILING_V], v0=-HARD_CEILING_V),
}


@pytest.mark.parametrize("name", AT)
def test_at_the_ceiling_is_allowed_as_r_lim_02_allows_it(name: str) -> None:
    AT[name](OutputGuard(WIDE))


@pytest.mark.parametrize("envelope_v", [2.0, HARD_CEILING_V, 100.0])
@pytest.mark.parametrize("level", [1.9, 2.0, 2.1, 41.9, 42.0, 42.1, 99.0])
def test_the_limit_is_the_lower_of_envelope_and_ceiling(envelope_v: float, level: float) -> None:
    """Allowed exactly up to ``min(envelope, ceiling)``; above it the envelope's own reason when the envelope is the
    lower bound (unchanged), ``ceiling_exceeded`` only where the envelope alone would have allowed it."""
    guard = OutputGuard(CompiledEnvelope(channels={4: ChannelEnvelope(role="gate", max_abs_v=envelope_v,
                                                                      max_abs_i=1e-3)}))
    if level <= min(envelope_v, HARD_CEILING_V):
        guard.check(4, "V", level, 1e-3)
        return
    violation = refusal(lambda g: g.check(4, "V", level, 1e-3), guard)
    expected = "level_exceeds_envelope" if level > envelope_v else "ceiling_exceeded"
    assert (violation.reason, violation.limit) == (expected, min(envelope_v, HARD_CEILING_V))


# -- In a transaction: nothing reaches the instrument ----------------------------------------------------------------

SMU_WIDE = CompiledEnvelope(channels={
    GATE: ChannelEnvelope(role="gate", max_abs_v=100.0, max_abs_i=0.5),
    DRAIN: ChannelEnvelope(role="drain", max_abs_v=0.5, max_abs_i=1e-3),
})


@pytest.mark.parametrize(("level", "icomp", "ceiling"), [(50.0, 1e-6, HARD_CEILING_V), (1.0, 0.2, HARD_CEILING_A)])
def test_a_body_above_the_ceiling_never_reaches_the_simulator(tmp_path: Path, level: float, icomp: float,
                                                               ceiling: float) -> None:
    """A wide envelope on the gate (an HRSMU, which could source it): the request is refused before ``DV``, audited
    as an envelope violation, and the cleanup runs and verifies as for any other violation."""
    h = make_harness(tmp_path)
    with pytest.raises(EnvelopeViolation) as caught, h.transaction(envelope=SMU_WIDE) as tx:
        tx.driver.enable([GATE, DRAIN])
        tx.driver.force_v(DRAIN, 0.1, icomp=1e-3)
        tx.driver.force_v(GATE, level, icomp=icomp)
    assert (caught.value.reason, caught.value.limit) == ("ceiling_exceeded", ceiling)
    assert_global_invariant(h, envelope=SMU_WIDE)
    sources = [source_request(r) for r in h.log if r.source]
    assert sources == [(DRAIN, "V", [0.1], 1e-3)]
    violation = next(e for e in h.events() if e.ev == "envelope_violation")
    assert violation.data == {"reason": "ceiling_exceeded", "channel": GATE, "quantity": "V", "level": level,
                              "compliance": icomp, "limit": ceiling}
    assert tx.cleanup is not None and tx.cleanup.verified == "sim_state"
