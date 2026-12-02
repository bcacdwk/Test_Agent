"""Plausibility warnings of ``b1500 config check``: values that validate but are most likely a slip, and the settings
that loosen a protection on the real instrument. Each is a warning in the configuration report (``config check``,
``doctor``, ``station_status``), never a problem: the configuration stays valid and nothing is blocked by it.

- **An envelope that can never limit a plan** (``envelope_warnings``): a DUT terminal's ``max_abs_v``,
  ``max_abs_i`` or pulse ``max_abs_v`` above the policy's hard limit (the hard limit blocks first, so the DUT
  envelope never asks for confirmation; e.g. ``max_abs_i: 10`` written for 10 mA); a pair limit above twice the hard
  voltage (the largest |Va - Vb| two pads can see); an AC envelope above the MFCMU's largest AC level; a pulse
  envelope wider than the longest SMU pulse (``PULSE_WIDTH_PLAUSIBLE_S``; e.g. ``max_width_s: 10`` written for
  10 us).
- **A policy soft band that can never ask** (``policy_warnings``): ``pulse.soft_abs_v`` above the hard voltage,
  ``cmu.soft_dc_bias_v`` above the hard voltage or the MFCMU's DC bias range, ``cmu.soft_ac_vrms`` above the
  MFCMU's largest AC level. The DC soft limits are already refused above the hard limits (``Policy``). An
  ``interlock.required_above_v`` above the hard voltage widens nothing (no output can exceed the hard limit), so it
  is not flagged.
- **Loosening knobs on backend visa** (``visa_warnings``): ``visa.exclusive_lock: false`` (another VISA client on
  this PC can send commands while a run holds the instrument) and ``policy.confirmation.
  claude_require_user_interaction: false`` (``run_confirmed_plan`` loses the flag that makes Claude Code ask the human
  before every call).

The module facts below restate driver specifications that ``config`` may not import (layering); a test compares them
with ``driver/modules.py``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from b1500_test_agent.models.policy import DutProfile, Policy
from b1500_test_agent.models.station import Settings

MFCMU_MAX_AC_VRMS: Final = 0.25
"""Largest MFCMU AC level, Vrms (UG p73 (2-33); ``driver.modules.CMU_SPEC.ac_vrms``)."""

MFCMU_MAX_DC_V: Final = 25.0
"""Largest MFCMU DC bias, V (UG p73 (2-33); ``driver.modules.CMU_SPEC.max_dc_v``)."""

PULSE_WIDTH_PLAUSIBLE_S: Final = 2.0
"""The longest SMU pulse width, s (PG p486 (4-168) ``PT``; ``driver.modules.SMU_PULSE_SPECS``): a DUT pulse envelope
wider than this is flagged as a likely unit slip. The HV-SPGU can make longer pulses (period up to 10 s), so it stays
a warning."""


def _never_limits(where: str, value: float, unit: str, limit: float, what: str) -> str:
    return (f"{where} {value:g} {unit} is above {what} {limit:g} {unit}, so it never limits a plan (check the unit; "
            "a human edits the file)")


def envelope_warnings(policy: Policy, duts: Mapping[str, DutProfile]) -> list[str]:
    """The DUT-profile envelopes that can never limit a plan (module docstring), in name and terminal order."""
    hard_v = policy.hard_limits.max_abs_voltage_v
    hard_i = policy.hard_limits.max_abs_compliance_a
    hard = "the hard limit (policy.yaml#hard_limits)"
    found: list[str] = []
    for name, dut in sorted(duts.items()):
        for terminal, limits in dut.terminals.items():
            where = f"DUT profile {name}: terminals.{terminal}"
            if limits.max_abs_v > hard_v:
                found.append(_never_limits(f"{where}.max_abs_v", limits.max_abs_v, "V", hard_v, hard))
            if limits.max_abs_i > hard_i:
                found.append(_never_limits(f"{where}.max_abs_i", limits.max_abs_i, "A", hard_i, hard))
            if limits.pulse is not None:
                if limits.pulse.max_abs_v > hard_v:
                    found.append(_never_limits(f"{where}.pulse.max_abs_v", limits.pulse.max_abs_v, "V", hard_v,
                                               hard))
                if limits.pulse.max_width_s > PULSE_WIDTH_PLAUSIBLE_S:
                    found.append(f"{where}.pulse.max_width_s {limits.pulse.max_width_s:g} s is wider than the "
                                 f"longest SMU pulse ({PULSE_WIDTH_PLAUSIBLE_S:g} s, PG p486 (4-168)); check the "
                                 "unit (seconds; a human edits the file)")
            if limits.ac is not None and limits.ac.max_vrms > MFCMU_MAX_AC_VRMS:
                found.append(_never_limits(f"{where}.ac.max_vrms", limits.ac.max_vrms, "Vrms", MFCMU_MAX_AC_VRMS,
                                           "the MFCMU's largest AC level"))
        for a, b, pair in dut.pair_terminals():
            if pair.max_abs_v > 2 * hard_v:
                found.append(_never_limits(f"DUT profile {name}: pairs.{a}-{b}.max_abs_v", pair.max_abs_v, "V",
                                           2 * hard_v, "twice the hard voltage limit"))
    return found


def policy_warnings(policy: Policy) -> list[str]:
    """The policy soft bands that can never ask for confirmation (module docstring)."""
    hard_v = policy.hard_limits.max_abs_voltage_v
    found: list[str] = []
    for field, value, unit, limit, what in (
        ("pulse.soft_abs_v", policy.pulse.soft_abs_v, "V", hard_v, "the hard voltage limit"),
        ("cmu.soft_dc_bias_v", policy.cmu.soft_dc_bias_v, "V", min(hard_v, MFCMU_MAX_DC_V),
         "the hard voltage limit" if hard_v < MFCMU_MAX_DC_V else "the MFCMU's largest DC bias"),
        ("cmu.soft_ac_vrms", policy.cmu.soft_ac_vrms, "Vrms", MFCMU_MAX_AC_VRMS, "the MFCMU's largest AC level"),
    ):
        if value > limit:
            found.append(f"policy {field} {value:g} {unit} is above {what} {limit:g} {unit}, so this soft band never "
                         "asks for confirmation (check the unit; a human edits the file)")
    return found


def visa_warnings(settings: Settings, policy: Policy | None) -> list[str]:
    """The loosening knobs set on backend visa (module docstring); none on the simulator."""
    if settings.backend != "visa":
        return []
    found: list[str] = []
    if not settings.visa.exclusive_lock:
        found.append("settings visa.exclusive_lock is false: another VISA client on this PC can send commands while a "
                     "run holds the instrument; keep it true unless a diagnosed lock problem needs otherwise")
    if policy is not None and not policy.confirmation.claude_require_user_interaction:
        found.append("policy confirmation.claude_require_user_interaction is false: run_confirmed_plan no longer asks "
                     "Claude Code to show the human an approval prompt before each call")
    return found
