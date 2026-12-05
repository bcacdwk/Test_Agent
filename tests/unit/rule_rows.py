"""Rule-table row types (``F``, ``Case``) and the rows of the pulse, waveform, switch, MFCMU, run-mode, retention-read,
GNDU, ASU and RSU rules (``CASES``); ``test_rules_builtin.py`` holds the other rows and runs both."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any
from unittest.mock import ANY

from b1500_test_agent.config import ConfigBundle
from b1500_test_agent.models.plan import AcEnvelope, ChannelEnvelope, PulseEnvelope
from b1500_test_agent.models.policy import HardLimits, Policy, SoftLimits, TerminalPulse
from b1500_test_agent.models.routing import Route
from b1500_test_agent.models.sources import PulseTrain
from b1500_test_agent.models.station import CmuCorrectionLive, CorrectionRecord
from b1500_test_agent.rules.engine import RuleContext
from tests.support import plans
from tests.support.plans import CALIBRATED, CMU, FORCE, context, force, live_state, pin_map, recipe, wide_dut


@dataclass(frozen=True)
class F:
    """Expected finding: severity, observed, limit, source and (for confirm) reason."""

    severity: str
    observed: Any
    limit: Any
    source: str
    reason: str | None = None


@dataclass(frozen=True)
class Case:
    id: str
    rule_id: str
    build: Callable[[], tuple[ConfigBundle, RuleContext]]
    expect: tuple[F, ...] = ()
    phase: str = "plan"


POL = "config/local/policy.yaml#"
STA = "config/local/station.yaml#"
DUTF = "config/local/duts/fefet-lab.yaml#"
DUTN = "config/local/duts/nmos-pulse.yaml#"
DUTM = "config/local/duts/moscap-generic.yaml#"
SPEC = "code:b1500_test_agent.driver.modules"
SPGU_SRC = f"{SPEC}.SPGU_SPEC"
WG = f"{SPEC}.WGFMU_SPEC"
WG_MIN_WIDTH = f"{WG}.min_pulse_width_s (WG p16 (1-4))"
CMU_SRC = f"{SPEC}.CMU_SPEC (UG p73 (2-33))"
WAVE = "plan:program.sources.waveform"
CORR_FILE = "data/state/corrections/CMU1.json"
HARD_A = POL + "hard_limits.max_abs_compliance_a"
V_TRAIN = plans.TRAIN.open_load_v(source_ohm=50.0)
"""Open-load voltage of the example train (4 V at SER 1 MOhm: 4.0002 V)."""


def train(**changes: Any) -> PulseTrain:
    return plans.TRAIN.model_copy(update=changes)


def smu_train(**changes: Any) -> PulseTrain:
    return plans.SMU_TRAIN.model_copy(update=changes)


WG_TRAIN = PulseTrain(base_v=0.0, peak_v=3.0, width_s=1e-7, period_s=1e-6, count=10)
GATE_TALL = plans.terminal(max_abs_v=10.0, pulse=TerminalPulse(max_abs_v=10.0, max_width_s=1e-3, max_duty=0.5,
                                                            max_count=1_000_000))


def big_pulse(isc: float = 2.5) -> PulseEnvelope:
    return PulseEnvelope(max_abs_v_dut=40.0, min_width_s=1e-6, max_width_s=1e-6, max_duty=0.1, max_count=1,
                         max_on_time_s=1e-6, max_short_circuit_a=isc)


def pgu_entry(role: str, isc: float = 2.5) -> ChannelEnvelope:
    return ChannelEnvelope(role=role, max_abs_v=40.0, max_abs_i=None, function="pgu", pulse=big_pulse(isc))


def _set(path: tuple[Any, ...], value: Any) -> Any:
    def edit(data: dict[str, Any]) -> None:
        target = data
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
    return edit


def _event(index: int, **changes: Any) -> Any:
    def edit(data: dict[str, Any]) -> None:
        data["events"][index].update(changes)
    return edit


def _add_event(**event: Any) -> Any:
    def edit(data: dict[str, Any]) -> None:
        data["events"].append(event)
    return edit


def _chain(*edits: Any) -> Any:
    def edit(data: dict[str, Any]) -> None:
        for fn in edits:
            fn(data)
    return edit


def _dc_top(levels: list[float], force_range: str = "3v") -> Any:
    """Channel 201 in DC mode forcing ``levels`` (builder ``dc_spot``) instead of its sequence."""
    def edit(data: dict[str, Any]) -> None:
        data["channels"]["201"] = {"mode": "dc", "force_range": force_range, "measure": "current",
                                   "current_range": "1ma"}
        data["sequences"].pop("201")
        data["events"] = [e for e in data["events"] if e["pattern"] != "drive"]
        data["dc"] = {"201": levels}
    return edit


ONCE_202 = _set(("sequences", "202"), [["sense", 1]])
"""Channel 202 outputs its pattern once: R-WG-02 refuses range events on a pattern a sequence repeats."""
SEL1_PGU_OPEN_CH2 = Route(switch="SEL1", output="OUT2", state="pgu_open")
SEL9 = Route(switch="SEL9", output="OUT1", state="smu")
CURRENT_FORCE = {"force": {"function": "bias_i", "measure": ["V"], "settings": {"i": "$icomp", "vcomp": "$v"}},
                 "source": {"function": "ground", "allow_gndu": True}}
CURRENT_ENTRY = ChannelEnvelope(role="force", max_abs_v=5.0, max_abs_i=1e-3, function="bias_i")
KELVIN = {"force": {**FORCE["roles"]["force"], "kelvin": True}, "source": FORCE["roles"]["source"]}
RSU_SMU3 = plans.lab_station(rsu_smu={202: 3})
"""SMU3's Force on RSU202's "From SMU" input (the lab layout of scenario nmos_wgfmu: SMU3 -> RSU202, drain)."""
RSU_UNKNOWN = plans.lab_station(rsu_smu={201: None})
"""RSU201's "From SMU" input recorded unknown (``inputs.smu: null``)."""
RSU_V = f"{WG}.smu_mode_max_v (WG p20 (1-8))"
RSU_A = f"{WG}.smu_mode_max_a (WG p16 (1-4))"
RSU201_SMU = Route(switch="RSU201", output="OUT", state="smu")
RSU202_SMU = Route(switch="RSU202", output="OUT", state="smu")
READ_REC = recipe(kind="pulse_read")
"""A ``pulse_read`` recipe for R-READ-01, which reads only the plan's kind and program."""
READ_EST = "plan:program.read_estimate_s"


def retention(times: list[float], estimate: float | None = 2.08, schedule: str = "retention") -> Any:
    """A ``pulse_read`` context whose program plans ``times`` with one read's estimated span ``estimate``."""
    program: dict[str, Any] = {"schedule": schedule, "read_times": times}
    if estimate is not None:
        program["read_estimate_s"] = estimate
    return partial(context, rec=READ_REC, program=program)


TWO_FREQ = recipe(plans.CV_REC, params={**plans.CV_REC["params"], "freq2": {"unit": "Hz", "default": 1e3}})


def corr_split() -> dict[str, list[CorrectionRecord]]:
    """Each plan frequency (1 kHz, 1 MHz) is covered by a fresh open record, none covers both."""
    return {"CMU1": [plans.corr("phase"), plans.corr("open", freqs=(1e3,)),
                     plans.corr("open", freqs=(1e6,), age_h=1.0), plans.corr("short", freqs=(1e3, 1e6))]}


CASES: list[Case] = [
    # R-PULSE-01
    Case("pulse1-ok-spgu", "R-PULSE-01", plans.spgu),
    Case("pulse1-ok-smu", "R-PULSE-01", plans.smu_pulse),
    Case("pulse1-ok-wgfmu-pulses", "R-PULSE-01",
         partial(plans.wgfmu, trains=[WG_TRAIN], top_pulse=plans.pulse_envelope([WG_TRAIN], source_ohm=None))),
    Case("pulse1-ok-no-pulse-roles", "R-PULSE-01", context),
    Case("pulse1-spgu-width-below-leading", "R-PULSE-01", partial(plans.spgu, [train(width_s=1e-8)]),
         (F("block", 1e-8, 2.5e-8, SPGU_SRC),)),
    Case("pulse1-spgu-period-too-long", "R-PULSE-01", partial(plans.spgu, [train(period_s=20.0)]),
         (F("block", 20.0, "2e-08..10", SPGU_SRC),)),
    Case("pulse1-spgu-count-above-module", "R-PULSE-01", partial(plans.spgu, [train(count=2_000_000)]),
         (F("block", 2_000_000, "1..1000000", SPGU_SRC),)),
    Case("pulse1-spgu-slow-edge-resolution", "R-PULSE-01",
         partial(plans.spgu, [train(lead_s=1e-5, trail_s=1e-5, width_s=2.0025e-5)]),
         (F("block", 2.0025e-5, 1e-8, SPGU_SRC),)),
    Case("pulse1-spgu-ser-out-of-range", "R-PULSE-01", partial(plans.spgu, [train(load_ohm=2e6)]),
         (F("block", 2e6, "0.1..1e+06", SPGU_SRC),)),
    Case("pulse1-no-pulse-envelope", "R-PULSE-01", partial(plans.spgu, envelope=None),
         (F("block", None, "a pulse envelope", "plan:envelope.channels.101.pulse"),)),
    Case("pulse1-no-trains", "R-PULSE-01", partial(plans.spgu, sources={"pulses": {}}),
         (F("block", None, "a pulse train", "plan:program.sources.pulses"),)),
    Case("pulse1-trains-on-another-channel", "R-PULSE-01",
         partial(plans.spgu, sources={"pulses": {"101": [plans.TRAIN.model_dump(mode="json")],
                                              "102": [plans.TRAIN.model_dump(mode="json")]}}),
         (F("block", 102, "101", "plan:program.sources.pulses.102"),)),
    Case("pulse1-free-run-cannot-be-expressed", "R-PULSE-01",
         partial(plans.spgu, sources={"pulses": {"101": [{"base_v": 0, "peak_v": 4, "width_s": 1e-6,
                                                       "period_s": 1e-4}]}}),
         (F("block", None, "a valid source plan", "plan:program.sources"),)),
    Case("pulse1-envelope-does-not-admit", "R-PULSE-01",
         partial(plans.spgu, envelope=PulseEnvelope(max_abs_v_dut=4.001, min_width_s=1e-6, max_width_s=1e-6,
                                                 max_duty=0.5, max_count=100, max_on_time_s=1.0,
                                                 max_short_circuit_a=0.08)),
         (F("block", 1000, 100, "plan:envelope.channels.101.pulse.max_count"),)),
    Case("pulse1-smu-width-below-table", "R-PULSE-01", partial(plans.smu_pulse, [smu_train(width_s=1e-4)]),
         (F("block", 1e-4, "0.0005..2", f"{SPEC}.SMU_PULSE_SPECS[MPSMU] (PG p486-487 (4-168))"),)),
    Case("pulse1-smu-period-margin", "R-PULSE-01",
         partial(plans.smu_pulse, [smu_train(width_s=5e-3, period_s=6e-3)]),
         (F("block", 6e-3, ANY, f"{SPEC}.SMU_PULSE_SPECS[MPSMU] (PG p486-487 (4-168))"),)),
    Case("pulse1-wgfmu-off-grid", "R-PULSE-01",
         partial(plans.wgfmu, trains=[WG_TRAIN.model_copy(update={"width_s": 1.5e-8})],
                 top_pulse=plans.pulse_envelope([WG_TRAIN.model_copy(update={"width_s": 1.5e-8})], source_ohm=None)),
         (F("block", 1.5e-8, 1e-8, WG),)),
    # R-PULSE-02
    Case("pulse2-ok", "R-PULSE-02", plans.spgu),
    Case("pulse2-terminal-without-pulse-envelope", "R-PULSE-02", partial(plans.spgu, gate=plans.terminal(pulse=None)),
         (F("block", None, "a pulse envelope", DUTF + "terminals.gate.pulse"),)),
    Case("pulse2-level-above-dut", "R-PULSE-02",
         partial(plans.spgu, gate=plans.terminal(pulse=TerminalPulse(max_abs_v=3.0, max_width_s=1e-3, max_duty=0.5,
                                                               max_count=1_000_000))),
         (F("confirm", V_TRAIN, 3.0, DUTF + "terminals.gate.pulse.max_abs_v", "dut_envelope"),)),
    Case("pulse2-pulses-per-run-above-dut", "R-PULSE-02", partial(plans.spgu, [train(repeat=2000)]),
         (F("confirm", 2_000_000, 1_000_000, DUTF + "terminals.gate.pulse.max_count", "dut_envelope"),)),
    Case("pulse2-width-and-duty-above-dut", "R-PULSE-02",
         partial(plans.smu_pulse, [smu_train(width_s=1.2, period_s=1.5)]),
         (F("confirm", 1.2, 1.0, DUTN + "terminals.gate.pulse.max_width_s", "dut_envelope"),
          F("confirm", ANY, 0.5, DUTN + "terminals.gate.pulse.max_duty", "dut_envelope"))),
    # R-PULSE-03
    Case("pulse3-ok", "R-PULSE-03", plans.spgu),
    Case("pulse3-level", "R-PULSE-03", partial(plans.spgu, [train(peak_v=6.0)], gate=GATE_TALL),
         (F("confirm", ANY, 5.0, POL + "pulse.soft_abs_v", "soft_pulse"),)),
    Case("pulse3-count", "R-PULSE-03", partial(plans.spgu, [train(count=20000)]),
         (F("confirm", 20000, 10000, POL + "pulse.soft_count", "soft_pulse"),)),
    Case("pulse3-on-time", "R-PULSE-03", partial(plans.smu_pulse, [smu_train(width_s=1.0, period_s=2.0, count=100)]),
         (F("confirm", 100.0, 60.0, POL + "pulse.soft_on_time_s", "soft_pulse"),)),
    Case("pulse3-duty", "R-PULSE-03", partial(plans.smu_pulse, [smu_train(width_s=6e-3, period_s=1e-2)]),
         (F("confirm", ANY, 0.5, POL + "pulse.max_duty", "soft_pulse"),)),
    # R-SPGU-01
    Case("spgu-ok-no-spgu", "R-SPGU-01", plans.smu_pulse),
    Case("spgu-ok-high-z-residual", "R-SPGU-01", plans.spgu,
         (F("info", V_TRAIN / 50.0, None, DUTF + "terminals.gate.impedance"),)),
    Case("spgu-ok-resistive-bounded", "R-SPGU-01",
         partial(plans.spgu, gate=plans.terminal(impedance="resistive", min_series_ohm=1000.0)),
         (F("info", V_TRAIN / 1050.0, 0.1, HARD_A),)),
    Case("spgu-no-ser-load", "R-SPGU-01", partial(plans.spgu, [train(load_ohm=None)]),
         (F("block", None, "load_ohm", "plan:program.sources.pulses.101[0].load_ohm"),
          F("block", 8.0, 5.0, DUTF + "terminals.gate.pulse.max_abs_v"),
          F("block", 50.0, 1000.0, f"{SPGU_SRC}.high_z_min_load_ohm"),
          F("info", 0.16, None, DUTF + "terminals.gate.impedance"))),
    Case("spgu-open-load-above-module", "R-SPGU-01",
         partial(plans.spgu, [train(peak_v=21.0, load_ohm=50.0)],
                 gate=plans.terminal(GATE_TALL, impedance="unknown",
                                  pulse=TerminalPulse(max_abs_v=50.0, max_width_s=1e-3, max_duty=0.5,
                                                      max_count=1_000_000))),
         (F("block", 42.0, 40.0, f"{SPGU_SRC}.max_open_v (UG p76 (2-36))"),
          F("block", 0.84, 0.1, HARD_A))),
    Case("spgu-short-circuit-unknown-impedance", "R-SPGU-01",
         partial(plans.spgu, [train(peak_v=6.0)], gate=plans.terminal(GATE_TALL, impedance="unknown")),
         (F("block", ANY, 0.1, HARD_A),)),
    Case("spgu-high-z-with-small-ser", "R-SPGU-01", partial(plans.spgu, [train(peak_v=2.0, load_ohm=999.0)]),
         (F("block", 999.0, 1000.0, f"{SPGU_SRC}.high_z_min_load_ohm"),
          F("info", ANY, None, DUTF + "terminals.gate.impedance"))),
    Case("spgu-open-load-above-hard-limit", "R-SPGU-01",
         partial(plans.spgu, [train(peak_v=12.0, load_ohm=50.0)],
                 gate=plans.terminal(GATE_TALL, impedance="resistive", min_series_ohm=1000.0,
                                  pulse=TerminalPulse(max_abs_v=30.0, max_width_s=1e-3, max_duty=0.5,
                                                      max_count=1_000_000)),
                 cfg_policy=Policy(hard_limits=HardLimits(max_abs_voltage_v=20.0),
                                   soft_limits=SoftLimits(voltage_v=5.0))),
         (F("block", 24.0, 20.0, POL + "hard_limits.max_abs_voltage_v"), F("info", ANY, 0.1, HARD_A))),
    # R-ROUTE-01
    Case("route1-ok", "R-ROUTE-01", plans.spgu),
    Case("route1-ok-no-routes", "R-ROUTE-01", context),
    Case("route1-ok-rest-in-phase", "R-ROUTE-01",
         partial(plans.spgu, routes_by_phase={"main": [plans.SEL1_PGU, plans.SEL1_OPEN]})),
    Case("route1-ok-pre-at-rest", "R-ROUTE-01",
         partial(plans.spgu, live=plans.live(switch_states=plans.at_rest(plans.lab_station()))), phase="pre_execute"),
    Case("route1-pgu-open-on-ch2", "R-ROUTE-01",
         partial(plans.spgu, routes=[plans.SEL1_PGU, SEL1_PGU_OPEN_CH2],
                 routes_by_phase={"main": [plans.SEL1_PGU], "idle": [SEL1_PGU_OPEN_CH2]}),
         (F("block", "pgu_open", "open, pgu, pgu_open, smu", STA + "switches[0].ports.OUT2"),)),
    Case("route1-undeclared-switch", "R-ROUTE-01",
         partial(plans.spgu, routes=[plans.SEL1_PGU, SEL9], routes_by_phase={"main": [plans.SEL1_PGU], "x": [SEL9]}),
         (F("block", "SEL9.OUT1->smu", "SEL1, SEL2, RSU201, RSU202, SCUU1, ASU3, ASU4", STA + "switches"),)),
    Case("route1-visa-presence-unknown", "R-ROUTE-01",
         partial(plans.spgu, backend="visa", station_profile=plans.lab_station(sel1={"present": None})),
         (F("block", None, True, STA + "switches[0].present"),)),
    Case("route1-phase-route-outside-envelope", "R-ROUTE-01",
         partial(plans.spgu, routes_by_phase={"main": [plans.SEL1_PGU], "read": [plans.SEL1_SMU]}),
         (F("block", "SEL1.OUT1->smu", "envelope.routes", "plan:routes_by_phase.read[0]"),)),
    Case("route1-two-sources-in-one-phase", "R-ROUTE-01",
         partial(plans.spgu, routes=[plans.SEL1_PGU, plans.SEL1_SMU],
                 routes_by_phase={"main": [plans.SEL1_PGU, plans.SEL1_SMU]}),
         (F("block", "pgu, smu", "one source", "plan:routes_by_phase.main"),)),
    Case("route1-allowed-route-unused", "R-ROUTE-01",
         partial(plans.spgu, routes=[plans.SEL1_PGU, plans.SEL1_SMU], routes_by_phase={"main": [plans.SEL1_PGU]}),
         (F("block", "SEL1.OUT1->smu", "a phase that applies it", "plan:envelope.routes"),)),
    Case("route1-routes-without-phases", "R-ROUTE-01", partial(plans.spgu, routes_by_phase={}),
         (F("block", None, "routes per phase", "plan:routes_by_phase"),)),
    Case("route1-kelvin-through-selector", "R-ROUTE-01",
         partial(context, rec=recipe(FORCE, roles=KELVIN), pm=pin_map(name="force-1", force="SEL1.OUT1"),
                 du=wide_dut(), station_profile=plans.lab_station(), routes=[plans.SEL1_SMU],
                 routes_by_phase={"main": [plans.SEL1_SMU]}, params={"v": 1.0, "icomp": 1e-3}),
         (F("block", "SEL1.OUT1->smu", "a direct SMU connection", "recipe:generic.smu_force@1#roles.force.kelvin"),)),
    Case("route1-pre-no-snapshot", "R-ROUTE-01", plans.spgu, (F("block", None, "a live snapshot", "live:snapshot"),),
         "pre_execute"),
    Case("route1-pre-states-not-read", "R-ROUTE-01", partial(plans.spgu, live=plans.live()),
         (F("block", None, "every declared output at rest", "live:switch_states"),), "pre_execute"),
    Case("route1-pre-not-at-rest", "R-ROUTE-01",
         partial(plans.spgu, live=plans.live(switch_states=plans.at_rest(plans.lab_station(), SEL2_OUT1="pgu"))),
         (F("block", "pgu", "open", "live:switch_states.SEL2.OUT1"),), "pre_execute"),
    Case("route1-pre-unreadable", "R-ROUTE-01",
         partial(plans.spgu, live=plans.live(switch_states={k: s for k, s in plans.at_rest(plans.lab_station()).items()
                                                      if k != "SEL1.OUT2"})),
         (F("block", None, "open", "live:switch_states.SEL1.OUT2"),), "pre_execute"),
    # R-ROUTE-02
    Case("route2-ok", "R-ROUTE-02", plans.spgu),
    Case("route2-ok-no-routes", "R-ROUTE-02", context),
    Case("route2-unverified-switch", "R-ROUTE-02",
         partial(plans.spgu, station_profile=plans.lab_station(sel1={"certainty": "unverified"})),
         (F("confirm", "unverified", "verified", STA + "switches[0].certainty", "unverified_topology"),)),
    Case("route2-unverified-pin-map", "R-ROUTE-02", partial(plans.spgu, pm_certainty="unverified"),
         (F("confirm", "unverified", "verified", "config/local/pinmaps/fefet-sel.yaml#certainty",
            "unverified_topology"),)),
    # R-CMU-01
    Case("cmu1-ok", "R-CMU-01", plans.cv),
    Case("cmu1-ok-no-cmu", "R-CMU-01", context),
    Case("cmu1-frequency-above-module", "R-CMU-01",
         partial(plans.cv, AcEnvelope(max_vrms=0.03, max_dc_v=2.0, f_min_hz=1e6, f_max_hz=1e7)),
         (F("block", 1e7, "1000..5e+06", CMU_SRC),)),
    Case("cmu1-ac-above-module-and-dut", "R-CMU-01",
         partial(plans.cv, AcEnvelope(max_vrms=0.3, max_dc_v=2.0, f_min_hz=1e6, f_max_hz=1e6)),
         (F("block", 0.3, "0.01..0.25", CMU_SRC), F("block", 0.3, 0.1, DUTM + "terminals.bulk.ac.max_vrms"),
          F("block", 0.3, 0.1, DUTM + "terminals.gate.ac.max_vrms"),
          F("confirm", 0.3, 0.05, POL + "cmu.soft_ac_vrms", "soft_cmu"))),
    Case("cmu1-dc-above-module", "R-CMU-01",
         partial(plans.cv, AcEnvelope(max_vrms=0.03, max_dc_v=30.0, f_min_hz=1e6, f_max_hz=1e6), v=(-30.0, 30.0)),
         (F("block", 30.0, 25.0, CMU_SRC), F("confirm", 30.0, 10.0, POL + "cmu.soft_dc_bias_v", "soft_cmu"))),
    Case("cmu1-terminal-without-ac", "R-CMU-01", partial(plans.cv, bulk=plans.MOSCAP.model_copy(update={"ac": None})),
         (F("block", None, "an ac envelope", DUTM + "terminals.bulk.ac"),)),
    Case("cmu1-no-ac-envelope", "R-CMU-01", partial(plans.cv, None),
         (F("block", None, "an AC envelope", "plan:envelope.channels.7.ac"),)),
    Case("cmu1-soft-dc-bias", "R-CMU-01",
         partial(plans.cv, AcEnvelope(max_vrms=0.03, max_dc_v=12.0, f_min_hz=1e6, f_max_hz=1e6), v=(-12.0, 12.0)),
         (F("confirm", 12.0, 10.0, POL + "cmu.soft_dc_bias_v", "soft_cmu"),)),
    Case("cmu1-soft-ac-level", "R-CMU-01",
         partial(plans.cv, AcEnvelope(max_vrms=0.08, max_dc_v=2.0, f_min_hz=1e6, f_max_hz=1e6)),
         (F("confirm", 0.08, 0.05, POL + "cmu.soft_ac_vrms", "soft_cmu"),)),
    # R-CORR-01: records in use, multi-record coverage, live part
    Case("corr2-ok-in-use", "R-CORR-01", plans.cv, (F("info", 2.5, 8.0, CORR_FILE),)),
    Case("corr2-ok-each-frequency-covered-by-some-record", "R-CORR-01",
         partial(plans.cv, rec=TWO_FREQ, corrections=corr_split()), (F("info", 2.5, 8.0, CORR_FILE),)),
    Case("corr2-frequency-covered-by-no-record", "R-CORR-01",
         partial(plans.cv, rec=TWO_FREQ, corrections={"CMU1": [plans.corr("phase"), plans.corr("open", freqs=(1e6,)),
                                                            plans.corr("short", freqs=(1e3, 1e6))]}),
         (F("block", 1e3, "1e+06", CORR_FILE),)),
    Case("corr2-ok-pre", "R-CORR-01", partial(plans.cv, live=plans.live(cmu_corrections=plans.CORR_ON)),
         phase="pre_execute"),
    Case("corr2-pre-no-snapshot", "R-CORR-01", plans.cv, (F("block", None, "a live snapshot", "live:snapshot"),),
         "pre_execute"),
    Case("corr2-pre-state-not-read", "R-CORR-01", partial(plans.cv, live=plans.live()),
         (F("block", None, "corrections on", "live:cmu_corrections"),), "pre_execute"),
    Case("corr2-pre-open-lost", "R-CORR-01",
         partial(plans.cv, live=plans.live(cmu_corrections={"CMU1": CmuCorrectionLive(
             corr_state={"open": False, "short": True}, phase=True)})),
         (F("block", False, True, "live:cmu_corrections.CMU1.corr_state.open"),), "pre_execute"),
    Case("corr2-pre-phase-lost", "R-CORR-01",
         partial(plans.cv, live=plans.live(cmu_corrections={"CMU1": CmuCorrectionLive(
             corr_state={"open": True, "short": True}, phase=False)})),
         (F("block", False, True, "live:cmu_corrections.CMU1.phase"),), "pre_execute"),
    Case("corr2-pre-other-mainframe", "R-CORR-01",
         partial(plans.cv, live=plans.live(cmu_corrections=plans.CORR_ON),
                 corrections={"CMU1": [plans.corr(k, idn="Keysight Technologies,B1500A,OTHER,A.06")
                                       for k in ("phase", "open", "short")]}),
         tuple(F("block", "Keysight Technologies,B1500A,SIM1,A.06", "Keysight Technologies,B1500A,OTHER,A.06",
                 "live:identity") for _ in range(3)), "pre_execute"),
    Case("corr2-plan-with-live-state", "R-CORR-01",
         partial(plans.cv, live=plans.live(cmu_corrections={"CMU1": CmuCorrectionLive(corr_state={"open": True},
                                                                                phase=True)})),
         (F("info", 2.5, 8.0, CORR_FILE), F("block", None, True, "live:cmu_corrections.CMU1.corr_state.short"))),
    # R-WG-01
    Case("wg1-ok", "R-WG-01", plans.wgfmu),
    Case("wg1-ok-no-wgfmu", "R-WG-01", context),
    Case("wg1-ok-pre", "R-WG-01", partial(plans.wgfmu, live=plans.live(wgfmu_channels=[201, 202])),
         phase="pre_execute"),
    Case("wg1-not-through-rsu", "R-WG-01", partial(plans.wgfmu, top_target=201),
         (F("block", 201, "an RSU route to wgfmu", "config/local/pinmaps/fecap-wgfmu.yaml#terminals.top"),)),
    Case("wg1-pre-no-snapshot", "R-WG-01", plans.wgfmu, (F("block", None, "a live snapshot", "live:snapshot"),),
         "pre_execute"),
    Case("wg1-pre-channels-not-read", "R-WG-01", partial(plans.wgfmu, live=plans.live()),
         (F("block", None, "the bound channels", "live:wgfmu_channels"),), "pre_execute"),
    Case("wg1-pre-channel-missing", "R-WG-01", partial(plans.wgfmu, live=plans.live(wgfmu_channels=[201])),
         (F("block", 202, "201", "live:wgfmu_channels"),), "pre_execute"),
    Case("wg1-visa-32-bit-library", "R-WG-01",
         partial(plans.wgfmu, backend="visa", live=plans.live(backend="visa", wgfmu_channels=[201, 202],
                                                        wgfmu_library=plans.probe(machine="x86", loadable=False))),
         (F("block", "x86", "a loadable x64 library", "live:wgfmu_library"),)),
    Case("wg1-pre-visa-not-probed", "R-WG-01",
         partial(plans.wgfmu, backend="visa", live=plans.live(backend="visa", wgfmu_channels=[201, 202])),
         (F("block", None, "a loadable x64 library", "live:wgfmu_library"),), "pre_execute"),
    Case("wg1-ok-pre-visa", "R-WG-01",
         partial(plans.wgfmu, backend="visa", live=plans.live(backend="visa", wgfmu_channels=[201, 202],
                                                        wgfmu_library=plans.probe())), phase="pre_execute"),
    # R-WG-02
    Case("wg2-ok", "R-WG-02", plans.wgfmu),
    Case("wg2-ok-no-wgfmu", "R-WG-02", context),
    Case("wg2-no-program", "R-WG-02", partial(plans.wgfmu, None),
         (F("block", None, "a waveform program", WAVE),)),
    Case("wg2-no-waveform-envelope", "R-WG-02", partial(plans.wgfmu, limits={201: plans.wg_limits()}),
         (F("block", 202, "waveform limits", "plan:envelope.waveform"),)),
    Case("wg2-program-drives-an-unbound-channel", "R-WG-02",
         partial(plans.wgfmu, mutate=_set(("channels", "101"), {"mode": "fastiv"})),
         (F("block", 101, "201, 202", WAVE + ".channels"),)),
    Case("wg2-pg-mode-range-3302", "R-WG-02",
         partial(plans.wgfmu, mutate=_set(("channels", "201"), {"mode": "pg", "force_range": "10v"})),
         (F("block", "10v", "3v, 5v, auto", WG),)),
    Case("wg2-current-in-pg-mode-3303", "R-WG-02",
         partial(plans.wgfmu, mutate=_set(("channels", "202", "mode"), "pg")),
         (F("block", "pg", "fastiv, dc", WG),)),
    Case("wg2-2049-vectors-3307", "R-WG-02",
         partial(plans.wgfmu, mutate=_set(("patterns", "drive", "vectors"), [[1e-8, 0.0]] * 2049)),
         (F("block", 2049, 2048, WG), F("block", 2049, 2048, "plan:envelope.waveform.201"))),
    Case("wg2-ok-2048-vectors", "R-WG-02",
         partial(plans.wgfmu, mutate=_chain(_set(("patterns", "drive", "vectors"), [[1e-8, 0.0]] * 2048),
                                         _event(0, points=2047)))),
    Case("wg2-off-grid-vector-3311", "R-WG-02",
         partial(plans.wgfmu, mutate=_set(("patterns", "drive", "vectors", 3), [1.0015e-6, 0.0])),
         (F("block", 1.0015e-6, 1e-8, WG),)),
    Case("wg2-level-outside-range-3310", "R-WG-02",
         partial(plans.wgfmu, mutate=_set(("channels", "201", "force_range"), "-10v")),
         (F("block", 3.0, "-10..0", WG),)),
    Case("wg2-level-above-envelope", "R-WG-02", partial(plans.wgfmu, entry_v=2.5),
         (F("block", 3.0, 2.5, "plan:envelope.channels.201.max_abs_v"),)),
    Case("wg2-513-sequences-3305", "R-WG-02",
         partial(plans.wgfmu, mutate=_set(("sequences", "201"), [["drive", 1]] * 513)),
         (F("block", 513, 512, WG),)),
    Case("wg2-ok-512-sequences", "R-WG-02",
         partial(plans.wgfmu, mutate=_set(("sequences", "201"), [["drive", 1]] * 512))),
    Case("wg2-sequence-count-3309", "R-WG-02", partial(plans.wgfmu, mutate=_set(("sequences", "201"), [["drive", 0]])),
         (F("block", 0.0, ANY, WG),)),
    Case("wg2-empty-pattern-3306", "R-WG-02",
         partial(plans.wgfmu, mutate=_chain(_set(("patterns", "idle"), {"v0": 0.0, "vectors": []}),
                                         _set(("sequences", "201"), [["drive", 10], ["idle", 1]]))),
         (F("block", "idle", "at least one vector", WG),)),
    Case("wg2-interval-3312", "R-WG-02", partial(plans.wgfmu, mutate=_event(0, points=1, interval=2.0)),
         (F("block", 2.0, "1e-08..1.34218", WG),)),
    Case("wg2-average-range-3315", "R-WG-02",
         partial(plans.wgfmu, mutate=_chain(_event(1, points=1, interval=0.05, average=0.03),
                                         _set(("patterns", "sense", "vectors"), [[0.04, 0.0]]))),
         (F("block", 0.03, "0 or 1e-08..0.0209715", WG),)),
    Case("wg2-average-above-interval-3316", "R-WG-02",
         partial(plans.wgfmu, mutate=_event(1, points=10, interval=1e-8, average=2e-8)),
         (F("block", 2e-8, 1e-8, WG),)),
    Case("wg2-event-time-off-grid", "R-WG-02", partial(plans.wgfmu, mutate=_event(0, t=5e-9, points=300)),
         (F("block", 5e-9, 1e-8, WG),)),
    Case("wg2-event-after-pattern", "R-WG-02", partial(plans.wgfmu, mutate=_event(0, points=1000)),
         (F("block", ANY, ANY, WG),)),
    Case("wg2-range-event-on-voltage-channel", "R-WG-02",
         partial(plans.wgfmu, mutate=_chain(_set(("sequences", "201"), [["drive", 1]]),
                                         _add_event(kind="range", pattern="drive", event="r", t=1e-6, range="10ma"))),
         (F("block", "fastiv/voltage", "fastiv/current", WG),)),
    Case("wg2-ok-range-event", "R-WG-02",
         partial(plans.wgfmu, mutate=_chain(_event(1, average=0.0), ONCE_202,
                                         _add_event(kind="range", pattern="sense", event="r", t=1e-6,
                                                    range="10ma")))),
    Case("wg2-ok-dc-levels", "R-WG-02", partial(plans.wgfmu, mutate=_dc_top([-1.0, 0.0, 2.5]))),
    Case("wg2-dc-level-outside-range", "R-WG-02", partial(plans.wgfmu, mutate=_dc_top([0.0, 3.5])),
         (F("block", 3.5, "-3..3", WG), F("block", 3.5, 3.0, "plan:envelope.channels.201.max_abs_v"))),
    Case("wg2-dc-level-in-the-negative-range", "R-WG-02", partial(plans.wgfmu, mutate=_dc_top([-0.5, 0.5], "-10v")),
         (F("block", 0.5, "-10..0", WG),)),
    Case("wg2-range-events-too-close", "R-WG-02",
         partial(plans.wgfmu, mutate=_chain(_event(1, average=0.0), ONCE_202, *(
             _add_event(kind="range", pattern="sense", event=f"r{i}", t=i * 1e-6, range="10ma") for i in range(3)))),
         (F("block", 1e-6, 2e-6, WG),)),
    Case("wg2-range-event-inside-averaging", "R-WG-02",
         partial(plans.wgfmu, mutate=_chain(_event(1, points=40, interval=1e-7, average=5e-8), ONCE_202,
                                         _add_event(kind="range", pattern="sense", event="r", t=1.2e-7,
                                                    range="10ma"))),
         (F("block", 1.2e-7, "outside 1e-07..1.5e-07 s", WG),)),
    Case("wg2-points-above-policy", "R-WG-02",
         partial(plans.wgfmu, cfg_policy=Policy(run_limits={"max_points": {"wgfmu": 1000}})),
         (F("block", 4000, 1000, POL + "run_limits.max_points.wgfmu"),
          F("block", 4000, 1000, POL + "run_limits.max_points.wgfmu"))),
    Case("wg2-points-above-module", "R-WG-02",
         partial(plans.wgfmu, mutate=_set(("sequences", "201"), [["drive", 20000]])),
         (F("block", 8_000_000, 4_000_000, POL + "run_limits.max_points.wgfmu"),
          F("block", 8_000_000, 4_000_000, "plan:envelope.waveform.201"))),
    Case("wg2-time-above-envelope", "R-WG-02",
         partial(plans.wgfmu, limits={201: plans.wg_limits(total_time_s=1e-5), 202: plans.wg_limits()}),
         (F("block", ANY, 1e-5, "plan:envelope.waveform.201"),)),
    Case("wg2-envelope-grid", "R-WG-02",
         partial(plans.wgfmu, limits={201: plans.wg_limits(grid_s=2e-8), 202: plans.wg_limits()}),
         (F("block", 2e-8, 1e-8, "plan:envelope.waveform.201"),)),
    # the WGFMU's minimum pulse width per mode (WG p16 (1-4): PG 100 ns, Fast IV 300 ns)
    Case("wg2-fastiv-pulse-below-300-ns", "R-WG-02", partial(plans.wgfmu, trains=[WG_TRAIN]),
         (F("block", 1e-7, 3e-7, WG_MIN_WIDTH),)),
    Case("wg2-ok-fastiv-pulse-300-ns", "R-WG-02",
         partial(plans.wgfmu, trains=[WG_TRAIN.model_copy(update={"width_s": 3e-7})])),
    Case("wg2-pg-pulse-below-100-ns", "R-WG-02",
         partial(plans.wgfmu, trains=[WG_TRAIN.model_copy(update={"width_s": 5e-8})],
                 mutate=_set(("channels", "201", "mode"), "pg")),
         (F("block", 5e-8, 1e-7, WG_MIN_WIDTH),)),
    Case("wg2-ok-pg-pulse-100-ns", "R-WG-02",
         partial(plans.wgfmu, trains=[WG_TRAIN], mutate=_set(("channels", "201", "mode"), "pg"))),
    # R-RUN-02
    Case("run2-ok-sync", "R-RUN-02", partial(context, duration_s=100.0)),
    Case("run2-sync-too-long", "R-RUN-02", partial(context, duration_s=400.0),
         (F("block", 400.0, 300.0, POL + "run_limits.max_sync_run_s"),)),
    Case("run2-async-info", "R-RUN-02", partial(context, duration_s=400.0, mode="async", max_segment_s=10.0),
         (F("info", 400.0, 300.0, POL + "run_limits.max_sync_run_s"),)),
    Case("run2-long-run-confirm", "R-RUN-02", partial(context, duration_s=700.0, mode="async", max_segment_s=10.0),
         (F("info", 700.0, 300.0, POL + "run_limits.max_sync_run_s"),
          F("confirm", 700.0, 600.0, POL + "run_limits.long_run_confirm_s", "long_run"))),
    Case("run2-above-async-limit", "R-RUN-02",
         partial(context, duration_s=90000.0, mode="async", max_segment_s=10.0),
         (F("block", 90000.0, 86400.0, POL + "run_limits.max_async_run_s"),)),
    Case("run2-async-without-checkpoints", "R-RUN-02", partial(context, duration_s=400.0, mode="async"),
         (F("info", 400.0, 300.0, POL + "run_limits.max_sync_run_s"),
          F("block", None, 30.0, "plan:estimate.max_segment_s"))),
    Case("run2-segment-too-long", "R-RUN-02",
         partial(context, duration_s=400.0, mode="async", max_segment_s=60.0),
         (F("info", 400.0, 300.0, POL + "run_limits.max_sync_run_s"),
          F("block", 60.0, 30.0, POL + "run_limits.segment_max_s"))),
    # R-READ-01: retention reads planned closer than one read's estimated span (first gap: the first read's time)
    Case("read-ok-gaps-hold-one-read", "R-READ-01", retention([3.0, 6.46, 13.92, 30.0])),
    Case("read-ok-without-an-estimate", "R-READ-01", retention([1.0, 1.12, 1.26], estimate=None)),
    Case("read-ok-other-schedule", "R-READ-01", retention([1.0, 1.12, 1.26], schedule="cycles")),
    Case("read-gaps-below-one-read", "R-READ-01", retention([1.0, 2.15, 4.64, 10.0]), (F("warn", 2, 0, READ_EST),)),
    Case("read-first-gap-only", "R-READ-01", retention([1.0, 10.0, 100.0]), (F("warn", 1, 0, READ_EST),)),
    # R-CAL-02
    Case("cal2-sync-nothing", "R-CAL-02", partial(context, live=live_state()), phase="pre_execute"),
    Case("cal2-async-recorded", "R-CAL-02",
         partial(context, duration_s=400.0, mode="async", max_segment_s=10.0, live=live_state(),
                 calibration=CALIBRATED),
         (F("info", True, False, "live:auto_calibration"),), "pre_execute"),
    Case("cal2-async-unknown", "R-CAL-02",
         partial(context, duration_s=400.0, mode="async", max_segment_s=10.0, live=live_state()),
         (F("info", None, False, "live:auto_calibration"),), "pre_execute"),
    # R-GNDU-01
    Case("gndu-ok", "R-GNDU-01", context),
    Case("gndu-ok-spgu-into-gndu", "R-GNDU-01", plans.spgu),
    Case("gndu-pulse-currents", "R-GNDU-01",
         partial(context, extra_envelope={101: pgu_entry("p1"), 102: pgu_entry("p2")}),
         (F("block", 5.001001, 4.2, f"{SPEC}.MODULE_SPECS[GNDU] (UG GNDU, PDF 58)"),)),
    Case("gndu-spgu-without-pulse-envelope", "R-GNDU-01",
         partial(context, extra_envelope={ch: ChannelEnvelope(role=f"p{ch}", max_abs_v=40.0, max_abs_i=None,
                                                              function="pgu")
                                          for ch in (101, 102, 301, 401, 501, 601)}),
         (F("block", ANY, 4.2, f"{SPEC}.MODULE_SPECS[GNDU] (UG GNDU, PDF 58)"),)),
    Case("gndu-ok-nothing-on-gndu", "R-GNDU-01",
         partial(context, pm=pin_map(source=6, bulk=None), extra_envelope={101: pgu_entry("p1"),
                                                                            102: pgu_entry("p2")})),
    # a pad landed on the GNDU carries return current even when no role of the recipe names it
    Case("gndu-pad-without-role", "R-GNDU-01",
         partial(context, pm=pin_map(source=6), extra_envelope={101: pgu_entry("p1"), 102: pgu_entry("p2")}),
         (F("block", 5.001001, 4.2, f"{SPEC}.MODULE_SPECS[GNDU] (UG GNDU, PDF 58)"),)),
    # R-ASU-01
    Case("asu-ok-nanoamp-range", "R-ASU-01", partial(context, rec=plans.IRANGE_REC)),
    Case("asu-ok-picoamp-with-asu", "R-ASU-01",
         partial(context, rec=plans.IRANGE_REC, params={"irange": 1e-12},
                 station_profile=plans.lab_station(asu3={"present": True}))),
    Case("asu-picoamp-asu-presence-unknown", "R-ASU-01",
         partial(context, rec=plans.IRANGE_REC, params={"irange": 1e-12}),
         (F("block", None, True, STA + "switches[5].present"),)),
    Case("asu-picoamp-without-asu", "R-ASU-01",
         partial(context, rec=plans.IRANGE_REC, params={"irange": 1e-11}, pm=pin_map(drain=6)),
         (F("block", None, "an asu switch on channel 6", STA + "switches"),)),
    Case("asu-no-such-range", "R-ASU-01", partial(context, rec=plans.IRANGE_REC, params={"irange": 1.0}),
         (F("block", 1.0, ANY, f"{SPEC}.MODULE_SPECS[HRSMU]"),)),
    # R-RSU-01: an SMU on an RSU's "From SMU" input stays within +-25 V / 100 mA (WG p20 (1-8))
    Case("rsu-ok-nothing-on-the-from-smu-input", "R-RSU-01", partial(force, 30.0, 1e-3, channel=3,
                                                                     station_profile=plans.lab_station())),
    Case("rsu-ok-cabled-smu-at-25v", "R-RSU-01", partial(force, 25.0, 1e-3, channel=3, station_profile=RSU_SMU3)),
    Case("rsu-cabled-smu-above-25v", "R-RSU-01", partial(force, 25.5, 1e-3, channel=3, station_profile=RSU_SMU3),
         (F("block", 25.5, 25.0, RSU_V),)),
    Case("rsu-cabled-smu-negative-level", "R-RSU-01", partial(force, -30.0, 1e-3, channel=3, station_profile=RSU_SMU3),
         (F("block", 30.0, 25.0, RSU_V),)),
    Case("rsu-cabled-smu-compliance-above-100ma", "R-RSU-01",
         partial(force, 1.0, 0.2, channel=3, station_profile=RSU_SMU3), (F("block", 0.2, 0.1, RSU_A),)),
    Case("rsu-cabled-current-source-vcomp-above-25v", "R-RSU-01",
         partial(context, rec=recipe(FORCE, roles=CURRENT_FORCE), pm=pin_map(name="force-1", force=3),
                 du=wide_dut(), station_profile=RSU_SMU3,
                 extra_envelope={3: CURRENT_ENTRY.model_copy(update={"max_abs_v": 30.0})}),
         (F("block", 30.0, 25.0, RSU_V),)),
    Case("rsu-ok-other-smu-not-cabled", "R-RSU-01", partial(force, 30.0, 1e-3, channel=5, station_profile=RSU_SMU3)),
    Case("rsu-cabled-subchannel-number", "R-RSU-01",
         partial(force, 30.0, 1e-3, channel=3, station_profile=plans.lab_station(rsu_smu={202: 301})),
         (F("block", 30.0, 25.0, RSU_V),)),
    Case("rsu-role-through-the-rsu-smu-path", "R-RSU-01",
         partial(force, 30.0, 1e-3, channel="RSU202.OUT", station_profile=RSU_SMU3, routes=[RSU202_SMU],
                 routes_by_phase={"main": [RSU202_SMU]}),
         (F("block", 30.0, 25.0, RSU_V),)),
    Case("rsu-ok-rsu-declared-absent", "R-RSU-01",
         partial(force, 30.0, 1e-3, channel=3, station_profile=plans.lab_station(rsu_smu={202: 3},
                                                                              rsu={"present": False}))),
    Case("rsu-smu-route-with-unknown-input", "R-RSU-01",
         partial(context, station_profile=RSU_UNKNOWN, routes=[RSU201_SMU], routes_by_phase={"main": [RSU201_SMU]}),
         (F("block", None, "the SMU channel on the From SMU input", STA + "switches[2].ports.OUT.inputs.smu"),)),
    Case("rsu-unknown-input-blocks-smu-above-25v-on-visa", "R-RSU-01",
         partial(force, 30.0, 1e-3, channel=5, station_profile=RSU_UNKNOWN, backend="visa"),
         (F("block", 30.0, 25.0, STA + "switches[2].ports.OUT.inputs.smu"),)),
    Case("rsu-ok-unknown-input-on-the-simulator", "R-RSU-01",
         partial(force, 30.0, 1e-3, channel=5, station_profile=RSU_UNKNOWN)),
    Case("rsu-ok-unknown-input-smu-within-25v-on-visa", "R-RSU-01",
         partial(force, 20.0, 1e-3, channel=5, station_profile=RSU_UNKNOWN, backend="visa")),
    Case("rsu-unknown-input-other-rsu-records-the-channel", "R-RSU-01",
         partial(force, 30.0, 1e-3, channel=3, station_profile=plans.lab_station(rsu_smu={201: None, 202: 3}),
                 backend="visa"),
         (F("block", 30.0, 25.0, RSU_V),)),
    # R-LIM-01, R-COMP-01, R-ALWAYS-01 and R-PIN-01 on these modules
    Case("lim1-ok-wgfmu-in-spec", "R-LIM-01", plans.wgfmu),
    Case("lim1-ok-cmu-in-spec", "R-LIM-01", plans.cv),
    Case("lim1-wgfmu-above-10v", "R-LIM-01", partial(plans.wgfmu, entry_v=12.0),
         (F("block", 12.0, 10.0, f"{SPEC}.WGFMU_SPEC.max_abs_v (WG p16 (1-4))"),
          F("block", 12.0, 10.0, f"{SPEC}.WGFMU_SPEC.max_abs_v (WG p16 (1-4))"))),
    Case("lim1-current-forcing-uses-i-corners", "R-LIM-01",
         partial(context, rec=recipe(FORCE, roles=CURRENT_FORCE), pm=pin_map(name="force-1", force=5),
                 du=wide_dut(), extra_envelope={5: CURRENT_ENTRY.model_copy(update={"max_abs_v": 30.0,
                                                                                   "max_abs_i": 0.08})}),
         (F("block", "0.08 A @ 30 V", "0.02 A @ 100 V, 0.05 A @ 40 V, 0.1 A @ 20 V",
            f"{SPEC}.MODULE_SPECS[MPSMU] (PG Tables 4-6/4-7, PDF 341-342)"),)),
    Case("comp-ok-current-source-with-vcomp", "R-COMP-01",
         partial(context, rec=recipe(FORCE, roles=CURRENT_FORCE), pm=pin_map(name="force-1", force=5),
                 du=wide_dut(), extra_envelope={5: CURRENT_ENTRY})),
    Case("comp-current-source-without-vcomp", "R-COMP-01",
         partial(context, rec=recipe(FORCE, roles={**CURRENT_FORCE, "force": {**CURRENT_FORCE["force"],
                                                                              "settings": {"i": "$icomp"}}}),
                 pm=pin_map(name="force-1", force=5), du=wide_dut(), extra_envelope={5: CURRENT_ENTRY}),
         (F("block", None, "non-zero compliance", "recipe:generic.smu_force@1#roles.force.settings.vcomp"),)),
    Case("comp-ok-pgu-exempt", "R-COMP-01", plans.spgu),
    Case("comp-ok-wgfmu-exempt", "R-COMP-01", plans.wgfmu),
    Case("always-physical-setup-for-correction-kinds", "R-ALWAYS-01",
         partial(context, rec=recipe(CMU, kind="cmu_correction")),
         (F("confirm", "cmu_correction", None, "code:b1500_test_agent.rules.builtin.run.PHYSICAL_SETUP_KINDS",
            "physical_setup"),)),
    Case("always-physical-setup-declared-once", "R-ALWAYS-01",
         partial(context, rec=recipe(CMU, kind="cmu_correction", always_confirm=["physical_setup"])),
         (F("confirm", "physical_setup", None, "recipe:mosfet.cgg_cv@1#always_confirm", "physical_setup"),)),
    Case("pin-ok-both-mfcmu-sides", "R-PIN-01", plans.cv),
    Case("pin-ok-spgu-through-selector", "R-PIN-01", plans.spgu),
    Case("pin-ok-wgfmu-through-rsu", "R-PIN-01", plans.wgfmu),
]
