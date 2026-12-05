"""Rule table (every finding's severity, reason, observed, limit and source per row, here and in ``rule_rows.py``),
its coverage, and the rules' helpers: SER arithmetic, correction-record source, R-QUAL-* status letters."""

from __future__ import annotations

import copy
from functools import partial
from typing import Any, get_args
from unittest.mock import ANY

import pytest

from b1500_test_agent.config import ConfigBundle
from b1500_test_agent.driver.modules import SPGU_SPEC
from b1500_test_agent.driver.parser import CmuStatus
from b1500_test_agent.models.analysis import Quantity, TrustPolicy
from b1500_test_agent.models.common import ConfirmReason
from b1500_test_agent.models.plan import ChannelEnvelope, ParamFile
from b1500_test_agent.models.policy import (
    HARD_CEILING_A,
    HARD_CEILING_V,
    DutProfile,
    DutTerminal,
    HardLimits,
    InterlockPolicy,
    Policy,
    SoftLimits,
)
from b1500_test_agent.models.routing import Route
from b1500_test_agent.models.run import FaultRecord
from b1500_test_agent.models.sources import open_load_voltage, short_circuit_current
from b1500_test_agent.models.station import CorrectionRecord, InstrumentError
from b1500_test_agent.paths import Paths
from b1500_test_agent.rules import correction_records
from b1500_test_agent.rules.builtin import cmu_status_letter, interlock_errors, quality_findings, wgfmu_status_letter
from b1500_test_agent.rules.builtin.common import plan_routes
from b1500_test_agent.rules.engine import CorrectionRecordSource, RuleContext, registered_rules
from tests.support import plans
from tests.support.cmu_correction import cmu, corr
from tests.support.plans import (
    CALIBRATED,
    CMU,
    COUNTING_RECORD,
    FORCE,
    IDVG,
    SYSTEM,
    T0,
    context,
    dut,
    engine,
    example_station,
    force,
    live_state,
    pin_map,
    pin_map_exact,
    recipe,
    recipe_with_role,
    station,
    wide_dut,
)
from tests.support.repo import REPO_ROOT
from tests.unit.rule_rows import CASES as MODULE_ROWS
from tests.unit.rule_rows import Case, F, train

POL = "config/local/policy.yaml#"
STA = "config/local/station.yaml#"
PM = "config/local/pinmaps/mosfet-4t.yaml#"
DUT = "config/local/duts/nmos-generic.yaml#"
REC = "recipe:mosfet.idvg@1#"
NO_TARGET = "a channel, GNDU or switch output"
MPSMU_SPEC = "code:b1500_test_agent.driver.modules.MODULE_SPECS[MPSMU] (PG Tables 4-6/4-7, PDF 341-342)"


def above_ceiling_policy() -> Policy:
    """A policy object whose hard limit bypassed validation (the loader can never produce it)."""
    return Policy.model_construct(hard_limits=HardLimits.model_construct(max_abs_voltage_v=60.0,
                                                                         max_abs_compliance_a=0.1))


def with_override_dir() -> tuple[ConfigBundle, RuleContext]:
    cfg, ctx = context(backend="visa")
    paths = Paths.from_env({"B1500_CONFIG_DIR": str(REPO_ROOT / "tmp-override")}, repo_root=REPO_ROOT)
    return cfg.model_copy(update={"paths": paths}), ctx


def gndu_overload() -> tuple[ConfigBundle, RuleContext]:
    """Five 1 A HCSMU channels returning through the GNDU (5 A > 4.2 A)."""
    slots = (1, 3, 5, 7, 9)
    profile = station(
        modules=[{"slot": s, "model": "B1512A", "type": "HCSMU", "channels": [s], "alias": f"HC{s}"} for s in slots],
        topology={}, switches=[], corrections={},
    )
    bias = {"function": "bias_v", "measure": ["I"], "settings": {"v": "$v", "icomp": "$icomp"}}
    roles: dict[str, Any] = {f"r{s}": bias for s in slots}
    roles["source"] = {"function": "ground", "allow_gndu": True}
    rec = recipe(FORCE, roles=roles, params={"v": {"unit": "V", "default": 1.0, "range": [-10, 10]},
                                             "icomp": {"unit": "A", "default": 1.0, "range": [1e-12, 10.0]}})
    pm = pin_map_exact("hc-5", {**{f"r{s}": s for s in slots}, "source": "GNDU"})
    return context(rec=rec, pm=pm, du=wide_dut(terminals=[f"r{s}" for s in slots]), station_profile=profile)


GATE_ONLY_DUT = DutProfile(name="gate-only", device_type="nmos",
                           terminals={"gate": DutTerminal(max_abs_v=3.0, max_abs_i=1e-3)})
AVAILABLE = station(interlock={"available": True})
IL_POLICY = Policy(interlock=InterlockPolicy(required_above_v=5.0))
CORR_FILE = "data/state/corrections/CMU1.json"
PGU_ENVELOPE = ChannelEnvelope(role="pulse", max_abs_v=4.0, max_abs_i=None, function="pgu")
"""An SPGU output (no compliance): the DC current checks skip it, the pulse rules (R-PULSE-*, R-SPGU-01) bound it."""


CORRECTED = {"CMU1": [corr("phase"), corr("open"), corr("short")]}


SEL1_WIRED = station(switches=[{**example_station().switches[0].model_dump(mode="json"),
                                "ports": {"OUT1": {"index": 0, "inputs": {"smu": 5, "pgu": 101}},
                                          "OUT2": {"index": 1, "inputs": {"smu": 6, "pgu": 102}}}}])
SEL1_SMU = Route(switch="SEL1", output="OUT1", state="smu")
WAVE = {"wave": {"type": "file", "doc": "waveform table"}}
WORK_FILE = ParamFile(path="work/waveforms/a.csv", origin="work", sha256="b" * 64, size_bytes=120)
LIB_FILE = ParamFile(path="recipes/waveforms/a.csv", origin="library", sha256="c" * 64, size_bytes=120)


def wave(path: str, record: ParamFile | None, **kw: Any) -> tuple[ConfigBundle, RuleContext]:
    """``mosfet.idvg`` plus a ``file`` parameter ``wave`` = ``path`` and the planner's record of it."""
    return context(rec=recipe(params={**IDVG["params"], **WAVE}), params={"wave": path},
                   files={"wave": record} if record is not None else {}, **kw)


CASES: list[Case] = [
    # R-CFG-01
    Case("cfg-ok", "R-CFG-01", context),
    Case("cfg-hard-above-ceiling", "R-CFG-01", partial(context, cfg_policy=above_ceiling_policy()),
         (F("block", 60.0, HARD_CEILING_V, POL + "hard_limits.max_abs_voltage_v"),)),
    Case("cfg-visa-from-examples", "R-CFG-01", partial(context, backend="visa", source="example"),
         (F("block", "example", "local", "config/settings.example.yaml"),
          F("block", "example", "local", "config/station.example.yaml"),
          F("block", "example", "local", "config/policy.example.yaml"))),
    Case("cfg-visa-with-override-dir", "R-CFG-01", with_override_dir,
         (F("block", ANY, None, "config/local/settings.yaml#backend"),)),
    Case("cfg-plan-backend-stale", "R-CFG-01", partial(context, backend="sim", cfg_backend="visa"),
         (F("block", "sim", "visa", "config/local/settings.yaml#backend"),
          F("block", "sim", "visa", "config/local/settings.yaml#backend"))),
    Case("cfg-context-policy-differs", "R-CFG-01",
         partial(context, ctx_policy=Policy(soft_limits=SoftLimits(voltage_v=20.0))),
         (F("block", None, None, "config/local/policy.yaml"),)),
    # R-FAULT-01
    Case("fault-ok", "R-FAULT-01", context),
    Case("fault-latched", "R-FAULT-01",
         partial(context, fault=FaultRecord(reason="cleanup_unverified", set_at=T0, wgfmu_unconfirmed=False)),
         (F("block", "cleanup_unverified", "no latched fault", "data/state/fault.json"),)),
    Case("fault-inflight", "R-FAULT-01", partial(context, inflight_unrecovered=True),
         (F("block", True, False, "data/state/inflight-*.json"),)),
    # R-REC-01
    Case("rec-ok-sim", "R-REC-01", context),
    Case("rec-ok-visa-hw-validated", "R-REC-01", partial(context, backend="visa", rec=recipe(status="hw_validated"),
                                                         hw_record=COUNTING_RECORD)),
    Case("rec-hw-validated-without-record-visa", "R-REC-01",
         partial(context, backend="visa", rec=recipe(status="hw_validated")),
         (F("warn", "hw_validated", "a reviewed passing validation/hw/mosfet.idvg.yaml", REC + "status"),
          F("confirm", "sim_validated", "hw_validated", REC + "status", "first_hw_run"))),
    Case("rec-hw-validated-stale-record-sim", "R-REC-01",
         partial(context, rec=recipe(status="hw_validated"),
                 hw_record=COUNTING_RECORD.model_copy(update={"problem": "it pins another recipe definition"})),
         (F("warn", "hw_validated", "a reviewed passing validation/hw/mosfet.idvg.yaml", REC + "status"),)),
    Case("rec-kind-missing-on-backend", "R-REC-01", partial(context, runnable=False),
         (F("block", "smu_staircase", "a kind implemented on sim", REC + "kind"),)),
    Case("rec-kind-missing-on-visa", "R-REC-01", partial(context, backend="visa", runnable=False),
         (F("block", "smu_staircase", "a kind implemented on visa", REC + "kind"),)),
    Case("rec-source-is-recipe-file", "R-REC-01",
         partial(context, runnable=False, recipe_source="recipes/mosfet/idvg.yaml"),
         (F("block", "smu_staircase", "a kind implemented on sim", "recipes/mosfet/idvg.yaml#kind"),)),
    Case("rec-draft-visa", "R-REC-01", partial(context, backend="visa", rec=recipe(status="draft")),
         (F("confirm", "draft", "hw_validated", REC + "status", "draft_recipe"),)),
    Case("rec-first-hw-run", "R-REC-01", partial(context, backend="visa"),
         (F("confirm", "sim_validated", "hw_validated", REC + "status", "first_hw_run"),)),
    Case("rec-generic-visa", "R-REC-01", partial(context, backend="visa", rec=recipe(FORCE, status="hw_validated"),
                                                 hw_record=COUNTING_RECORD.model_copy(
                                                     update={"path": "validation/hw/generic.smu_force.yaml"})),
         (F("confirm", "generic.smu_force", "device-specific recipe", "recipe:generic.smu_force@1#id",
            "adhoc_recipe"),)),
    Case("rec-draft-sim-warns", "R-REC-01", partial(context, rec=recipe(status="draft")),
         (F("warn", "draft", "sim_validated", REC + "status"),)),
    # R-PARAM-01
    Case("param-ok", "R-PARAM-01", context),
    Case("param-out-of-range", "R-PARAM-01", partial(context, params={"vg_stop": 12.0}),
         (F("block", 12.0, "-10..10", REC + "params.vg_stop.range"),)),
    Case("param-not-int", "R-PARAM-01", partial(context, params={"vg_points": 10.5}),
         (F("block", "10.5", "int", REC + "params.vg_points.type"),)),
    Case("param-bad-choice", "R-PARAM-01", partial(context, params={"integration": "fast"}),
         (F("block", "'fast'", "short, medium, long", REC + "params.integration.choices"),)),
    Case("param-unknown", "R-PARAM-01", partial(context, params={"foo": 1.0}),
         (F("block", "foo", "icomp_drain, icomp_gate, integration, vd, vg_points, vg_start, vg_stop",
            REC + "params"),)),
    Case("param-missing-required", "R-PARAM-01",
         partial(context, rec=recipe(params={**IDVG["params"], "vd": {"unit": "V", "range": [-5, 5]}})),
         (F("block", None, "a value", REC + "params.vd"),)),
    Case("param-resolved-differs", "R-PARAM-01",
         partial(context, params={"vg_stop": 3.0}, resolved_override={"vg_stop": Quantity(value=2.0, unit="V")}),
         (F("block", 2.0, 3.0, "plan:resolved_params.vg_stop"),)),
    Case("param-unit-mismatch", "R-PARAM-01",
         partial(context, resolved_override={"vd": Quantity(value=0.05, unit="A")}),
         (F("block", "A", "V", REC + "params.vd.unit"),)),
    Case("param-file-ok", "R-PARAM-01", partial(wave, WORK_FILE.path, WORK_FILE)),
    Case("param-file-not-a-csv-path", "R-PARAM-01", partial(wave, "/etc/passwd.csv", None),
         (F("block", "'/etc/passwd.csv'", "recipes/waveforms/<name>.csv or work/waveforms/<name>.csv",
            REC + "params.wave.type"),)),
    Case("param-file-not-read", "R-PARAM-01", partial(wave, WORK_FILE.path, None),
         (F("block", "work/waveforms/a.csv", "a read file", "plan:files.wave"),)),
    Case("param-file-unusable", "R-PARAM-01",
         partial(wave, WORK_FILE.path, ParamFile(path=WORK_FILE.path, origin="work",
                                                 problem="work/waveforms/a.csv does not exist")),
         (F("block", "work/waveforms/a.csv", "an existing CSV of at most 1 MiB in its folder", "plan:files.wave"),)),
    # R-PIN-01
    Case("pin-ok", "R-PIN-01", context),
    Case("pin-map-missing", "R-PIN-01", partial(context, pm=None),
         (F("block", "ghost-map", "an existing pin map", "config:pinmaps/ghost-map"),)),
    Case("pin-role-without-terminal", "R-PIN-01",
         partial(context, pm=pin_map_exact("partial", {"gate": 5, "source": "GNDU"})),
         (F("block", None, NO_TARGET, "config/local/pinmaps/partial.yaml#terminals.drain"),)),
    Case("pin-terminal-unconnected", "R-PIN-01", partial(context, pm=pin_map(drain=None)),
         (F("block", None, NO_TARGET, PM + "terminals.drain"),)),
    Case("pin-channel-twice", "R-PIN-01", partial(context, pm=pin_map(gate=3)),
         (F("block", 3, "one role per channel", PM + "terminals.gate"),)),
    Case("pin-channel-without-module", "R-PIN-01", partial(context, pm=pin_map(gate=8)),
         (F("block", 8, "101, 102, 201, 202, 3, 4, 5, 6, 7", STA + "modules"),)),
    Case("pin-module-type-not-allowed", "R-PIN-01", partial(context, pm=pin_map(gate=201)),
         (F("block", "WGFMU", "MPSMU, HRSMU, HPSMU", REC + "roles.gate.module_types"),)),
    Case("pin-spgu-is-not-an-smu", "R-PIN-01", partial(context, pm=pin_map(gate=1)),
         (F("block", "HVSPGU", "MPSMU, HRSMU, HPSMU", REC + "roles.gate.module_types"),)),
    Case("pin-low-current-needs-hrsmu", "R-PIN-01",
         partial(context, rec=recipe_with_role(IDVG, "drain", low_current=True), pm=pin_map(drain=6)),
         (F("block", "MPSMU", "HRSMU", REC + "roles.drain.low_current"),)),
    Case("pin-gndu-not-allowed", "R-PIN-01", partial(context, pm=pin_map(gate="GNDU")),
         (F("block", "GNDU", "an SMU channel", REC + "roles.gate.allow_gndu"),)),
    Case("pin-gndu-cannot-source", "R-PIN-01",
         partial(context, rec=recipe_with_role(IDVG, "drain", allow_gndu=True), pm=pin_map(drain="GNDU")),
         (F("block", "GNDU", "an SMU channel", REC + "roles.drain.function"),)),
    Case("pin-binding-differs", "R-PIN-01", partial(context, plan_pin_map=pin_map(gate=6)),
         (F("block", 6, 5, PM + "terminals.gate"), F("block", "B1511B", "B1511B", STA + "modules[4]"))),
    Case("pin-envelope-channel-unbound", "R-PIN-01",
         partial(context, extra_envelope={4: ChannelEnvelope(role="drain", max_abs_v=1.0, max_abs_i=1e-3)}),
         (F("block", 4, None, "plan:envelope.channels.4"),)),
    # R-PIN-01, switch outputs and MFCMU sides as targets
    Case("pin-switch-ok-routed", "R-PIN-01",
         partial(context, pm=pin_map(gate="SEL1.OUT1"), station_profile=SEL1_WIRED, routes=[SEL1_SMU])),
    Case("pin-switch-wiring-unknown", "R-PIN-01", partial(context, pm=pin_map(gate="SEL1.OUT1")),
         (F("block", None, "a channel", STA + "switches[0].ports.OUT1.inputs.smu"),)),
    Case("pin-switch-kind-not-routing", "R-PIN-01",
         partial(context, pm=pin_map(gate="SEL1.OUT1"), station_profile=SEL1_WIRED),
         (F("block", None, "SEL1.OUT1->smu", "plan:envelope.routes"),)),
    Case("pin-switch-undeclared", "R-PIN-01", partial(context, pm=pin_map(gate="SEL9.OUT1")),
         (F("block", "SEL9.OUT1", "a declared switch output", STA + "switches"),)),
    Case("pin-switch-declared-absent", "R-PIN-01",
         partial(context, pm=pin_map(gate="SEL1.OUT1"), routes=[SEL1_SMU], station_profile=station(
             switches=[{**SEL1_WIRED.switches[0].model_dump(mode="json"), "present": False}])),
         (F("block", False, True, STA + "switches[0].present"),)),
    Case("pin-switch-cannot-connect-resource", "R-PIN-01",
         partial(context, rec=recipe(CMU), pm=pin_map(name="cmu-1", gate="SEL1.OUT1"), station_profile=SEL1_WIRED),
         (F("block", "selector_16440a", "open, pgu, pgu_open, smu", STA + "switches[0].kind"),)),
    Case("pin-cmu-ok", "R-PIN-01", cmu),
    Case("pin-cmu-needs-side", "R-PIN-01", partial(cmu, pm=pin_map(name="cmu-1", gate=7)),
         (F("block", 7, "7H", "config/local/pinmaps/cmu-1.yaml#terminals.gate"),)),
    Case("pin-cmu-wrong-side", "R-PIN-01", partial(cmu, pm=pin_map(name="cmu-1", gate="7L")),
         (F("block", "7L", "7H", "config/local/pinmaps/cmu-1.yaml#terminals.gate"),)),
    Case("pin-cmu-side-for-smu-role", "R-PIN-01", partial(context, pm=pin_map(gate="7H")),
         (F("block", "7H", NO_TARGET, PM + "terminals.gate"),
          F("block", "MFCMU", "MPSMU, HRSMU, HPSMU", REC + "roles.gate.module_types"))),
    # R-PIN-02
    Case("pin2-ok", "R-PIN-02", context),
    Case("pin2-unverified", "R-PIN-02", partial(context, pm=pin_map(certainty="unverified")),
         (F("confirm", "unverified", "verified", PM + "certainty", "unverified_pin_map"),)),
    # R-INV-01
    Case("inv-ok", "R-INV-01", partial(context, live=live_state()), phase="pre_execute"),
    Case("inv-plan-without-live", "R-INV-01", context),
    Case("inv-pre-without-live", "R-INV-01", context, (F("block", None, "a live snapshot", "live:snapshot"),),
         "pre_execute"),
    Case("inv-slot-model-differs", "R-INV-01", partial(context, live=live_state(slots={3: "B1511B"})),
         (F("block", "B1511B", "B1517A", STA + "modules[2].model"),), "pre_execute"),
    Case("inv-slot-empty", "R-INV-01", partial(context, live=live_state(slots={5: None})),
         (F("block", None, "B1511B", STA + "modules[4].model"),), "pre_execute"),
    Case("inv-identity-differs", "R-INV-01", partial(context, live=live_state(model="B1505A")),
         (F("block", "B1505A", "B1500A", STA + "mainframe.model"),), "pre_execute"),
    Case("inv-identity-missing", "R-INV-01", partial(context, live=live_state(model=None)),
         (F("block", None, "B1500A", "live:identity"),), "pre_execute"),
    Case("inv-inventory-missing", "R-INV-01", partial(context, live=live_state(inventory=False)),
         (F("block", None, "inventory", "live:inventory"),), "pre_execute"),
    Case("inv-backend-differs", "R-INV-01", partial(context, live=live_state(backend="visa")),
         (F("block", "visa", "sim", "live:backend"),), "pre_execute"),
    Case("inv-plan-with-live-snapshot", "R-INV-01", partial(context, live=live_state(slots={3: "B1511B"})),
         (F("block", "B1511B", "B1517A", STA + "modules[2].model"),)),
    # R-LIM-01
    Case("lim1-ok", "R-LIM-01", partial(force, 5.0, 1e-3)),
    Case("lim1-current-above-module", "R-LIM-01", partial(force, 5.0, 0.15), (F("block", 0.15, 0.1, MPSMU_SPEC),)),
    Case("lim1-voltage-above-module", "R-LIM-01", partial(force, 150.0, 1e-3), (F("block", 150.0, 100.0, MPSMU_SPEC),)),
    Case("lim1-outside-envelope-corner", "R-LIM-01", partial(force, 30.0, 0.08),
         (F("block", "30 V @ 0.08 A", "20 V @ 0.1 A, 40 V @ 0.05 A, 100 V @ 0.02 A", MPSMU_SPEC),)),
    Case("lim1-not-a-dc-source", "R-LIM-01", partial(force, 1.0, 1e-3, channel=7),
         (F("block", "bias_v", "cmu_high, cmu_low",
            "code:b1500_test_agent.driver.modules.CMU_SPEC.max_dc_v (UG p73 (2-33))"),)),
    Case("lim1-ok-spgu-in-spec", "R-LIM-01", partial(context, extra_envelope={101: PGU_ENVELOPE})),
    Case("lim1-spgu-above-open-load-max", "R-LIM-01",
         partial(context, extra_envelope={101: PGU_ENVELOPE.model_copy(update={"max_abs_v": 45.0})}),
         (F("block", 45.0, 40.0, "code:b1500_test_agent.driver.modules.SPGU_SPEC.max_open_v (UG p76 (2-36))"),)),
    Case("lim1-gndu-overload", "R-LIM-01", gndu_overload,
         (F("block", 5.0, 4.2, "code:b1500_test_agent.driver.modules.MODULE_SPECS[GNDU] (UG GNDU, PDF 58)"),)),
    # R-LIM-02
    Case("lim2-ok-at-hard-limit", "R-LIM-02", partial(force, 42.0, 0.1)),
    Case("lim2-voltage", "R-LIM-02", partial(force, 45.0, 1e-3),
         (F("block", 45.0, 42.0, POL + "hard_limits.max_abs_voltage_v"),)),
    Case("lim2-compliance", "R-LIM-02", partial(force, 5.0, 0.15),
         (F("block", 0.15, 0.1, POL + "hard_limits.max_abs_compliance_a"),)),
    Case("lim2-tightened-policy", "R-LIM-02",
         partial(force, 25.0, 1e-3, cfg_policy=Policy(hard_limits=HardLimits(max_abs_voltage_v=20.0),
                                                      soft_limits=SoftLimits(voltage_v=5.0))),
         (F("block", 25.0, 20.0, POL + "hard_limits.max_abs_voltage_v"),)),
    Case("lim2-code-ceiling-holds", "R-LIM-02", partial(force, 45.0, 1e-3, cfg_policy=above_ceiling_policy()),
         (F("block", 45.0, HARD_CEILING_V, "code:b1500_test_agent.models.policy.HARD_CEILING_V"),)),
    Case("lim2-non-finite-fails-closed", "R-LIM-02",
         partial(context, extra_envelope={3: ChannelEnvelope.model_construct(
             role="drain", max_abs_v=float("nan"), max_abs_i=1e-3, function=None, v_start=None, v_stop=None)}),
         (F("block", "nan", 42.0, POL + "hard_limits.max_abs_voltage_v"),)),
    Case("lim2-ok-compliance-free-channel", "R-LIM-02", partial(context, extra_envelope={101: PGU_ENVELOPE})),
    # R-LIM-03
    Case("lim3-ok-at-soft-limit", "R-LIM-03", partial(force, 10.0, 0.01)),
    Case("lim3-ok-compliance-free-channel", "R-LIM-03", partial(context, extra_envelope={101: PGU_ENVELOPE})),
    Case("lim3-voltage", "R-LIM-03", partial(force, 15.0, 1e-3),
         (F("confirm", 15.0, 10.0, POL + "soft_limits.voltage_v", "soft_limit"),)),
    Case("lim3-compliance", "R-LIM-03", partial(force, 5.0, 0.02),
         (F("confirm", 0.02, 0.01, POL + "soft_limits.compliance_a", "soft_limit"),)),
    # R-DUT-01
    Case("dut-ok", "R-DUT-01", context),
    Case("dut-ok-no-dut-roles", "R-DUT-01", partial(context, rec=recipe(SYSTEM), du=None, dut_profile=None)),
    Case("dut-missing", "R-DUT-01", partial(context, du=None, dut_profile=None),
         (F("block", None, "a DUT profile", "plan:request.dut_profile"),)),
    Case("dut-not-found", "R-DUT-01", partial(context, du=None, dut_profile="ghost"),
         (F("block", "ghost", "an existing DUT profile", "config:duts/ghost"),)),
    Case("dut-terminal-not-described", "R-DUT-01", partial(context, du=GATE_ONLY_DUT),  # every pad the plan reaches:
         (F("block", "bulk", "gate", "config/local/duts/gate-only.yaml#terminals"),  # the GNDU pad of mosfet-4t,
          F("block", "drain", "gate", "config/local/duts/gate-only.yaml#terminals"),
          F("block", "source", "gate", "config/local/duts/gate-only.yaml#terminals"))),  # the GNDU-bound role
    Case("dut-voltage-outside", "R-DUT-01", partial(context, params={"vg_stop": 5.0}),
         (F("confirm", 5.0, 3.0, DUT + "terminals.gate.max_abs_v", "dut_envelope"),)),
    Case("dut-compliance-outside", "R-DUT-01", partial(context, params={"icomp_drain": 5e-3}),  # 5 mA + 12 % of
         (F("confirm", 6.2e-3, 1.2e-3, DUT + "terminals.drain.max_abs_i", "dut_envelope"),  # the 10 mA range, and
          F("confirm", 6.20112e-3, 1.5e-3, DUT + "terminals.bulk.max_abs_i", "dut_envelope"),  # with the gate's
          F("confirm", 6.20112e-3, 1.5e-3, DUT + "terminals.source.max_abs_i", "dut_envelope"))),  # 1.12 uA on GNDU
    Case("dut-device-type-confirms", "R-DUT-01", partial(context, du=dut(device_type="diode")),
         (F("confirm", "diode", "nmos, pmos, igzo_tft", DUT + "device_type", "dut_type"),)),
    # R-COMP-01
    Case("comp-ok", "R-COMP-01", context),
    Case("comp-no-explicit-compliance", "R-COMP-01",
         partial(context, rec=recipe_with_role(IDVG, "drain", settings={"v": "$vd"})),
         (F("block", None, "non-zero compliance", REC + "roles.drain.settings.icomp"),
          F("block", 0.0, "> 0", "plan:envelope.channels.3.max_abs_i"))),
    Case("comp-zero-compliance", "R-COMP-01",
         partial(context, rec=recipe_with_role(IDVG, "drain", settings={"v": "$vd", "icomp": 0.0})),
         (F("block", 0.0, "non-zero compliance", REC + "roles.drain.settings.icomp"),
          F("block", 0.0, "> 0", "plan:envelope.channels.3.max_abs_i"))),
    Case("comp-connected-without-envelope", "R-COMP-01", partial(context, drop_envelope=[3]),
         (F("block", None, "non-zero compliance", "plan:envelope.channels"),)),
    # R-IL-01
    Case("il-ok-below-threshold", "R-IL-01", context),
    Case("il-ok-below-threshold-bit3-set", "R-IL-01",
         partial(force, 4.0, 1e-3, cfg_policy=IL_POLICY, live=live_state(stb=8)), phase="pre_execute"),
    Case("il-ok-closed", "R-IL-01",
         partial(force, 8.0, 1e-3, cfg_policy=IL_POLICY, station_profile=AVAILABLE, live=live_state()),
         phase="pre_execute"),
    Case("il-station-has-no-interlock", "R-IL-01", partial(force, 8.0, 1e-3, cfg_policy=IL_POLICY),
         (F("block", None, True, STA + "interlock.available"),)),
    Case("il-bit3-set", "R-IL-01",
         partial(force, 8.0, 1e-3, cfg_policy=IL_POLICY, station_profile=AVAILABLE, live=live_state(stb=8)),
         (F("block", 8, "bit 3 clear", "live:status_byte.bit3"),), "pre_execute"),
    Case("il-errx-202-fallback", "R-IL-01",
         partial(force, 8.0, 1e-3, cfg_policy=IL_POLICY, station_profile=AVAILABLE,
                 live=live_state(errors=[(202, "Interlock circuit must be closed.")])),
         (F("block", 202, "no error 202/203", "live:errors"),), "pre_execute"),
    Case("il-status-byte-missing", "R-IL-01",
         partial(force, 8.0, 1e-3, cfg_policy=IL_POLICY, station_profile=AVAILABLE, live=live_state(stb=None)),
         (F("block", None, "bit 3 clear", "live:status_byte"),), "pre_execute"),
    Case("il-pre-without-live", "R-IL-01",
         partial(force, 8.0, 1e-3, cfg_policy=IL_POLICY, station_profile=AVAILABLE),
         (F("block", None, "bit 3 clear", "live:status_byte"),), "pre_execute"),
    # R-RUN-01
    Case("run-ok", "R-RUN-01", context),
    Case("run-too-many-points", "R-RUN-01", partial(context, points=20000),
         (F("block", 20000, 10001, POL + "run_limits.max_points.smu"),)),
    Case("run-family-limit-cmu", "R-RUN-01",
         partial(cmu, points=200, cfg_policy=Policy(run_limits={"max_points": {"cmu": 100}})),
         (F("block", 200, 100, POL + "run_limits.max_points.cmu"),)),
    Case("run-family-limit-smu", "R-RUN-01",
         partial(context, points=600, cfg_policy=Policy(run_limits={"max_points": {"smu": 500}})),
         (F("block", 600, 500, POL + "run_limits.max_points.smu"),)),
    Case("run-duration-is-r-run-02s", "R-RUN-01", partial(context, duration_s=400.0)),
    # R-ALWAYS-01
    Case("always-ok", "R-ALWAYS-01", context),
    Case("always-destructive", "R-ALWAYS-01", partial(context, rec=recipe(always_confirm=["destructive"])),
         (F("confirm", "destructive", None, REC + "always_confirm", "destructive"),)),
    Case("always-system-self-test", "R-ALWAYS-01", partial(context, rec=recipe(SYSTEM), du=None, dut_profile=None),
         (F("confirm", "system_self_test", None, "recipe:system.self_test@1#always_confirm", "system_self_test"),)),
    Case("always-system-self-cal", "R-ALWAYS-01",
         partial(context, rec=recipe(SYSTEM, always_confirm=["system_self_cal"]), du=None, dut_profile=None),
         (F("confirm", "system_self_cal", None, "recipe:system.self_test@1#always_confirm", "system_self_cal"),)),
    Case("always-library-file-ok", "R-ALWAYS-01", partial(wave, LIB_FILE.path, LIB_FILE)),
    Case("always-adhoc-work-file", "R-ALWAYS-01", partial(wave, WORK_FILE.path, WORK_FILE),
         (F("confirm", "work/waveforms/a.csv", "recipes/waveforms/", "plan:files.wave", "adhoc_recipe"),)),
    # R-ERRX-01
    Case("errx-ok", "R-ERRX-01", partial(context, live=live_state()), phase="pre_execute"),
    Case("errx-plan-without-live", "R-ERRX-01", context),
    Case("errx-preexisting", "R-ERRX-01", partial(context, live=live_state(errors=[(305, "Excess current")])),
         (F("warn", 305, 0, "live:errors"),), "pre_execute"),
    Case("errx-plan-with-live-snapshot", "R-ERRX-01",
         partial(context, live=live_state(errors=[(305, "Excess current")])), (F("warn", 305, 0, "live:errors"),)),
    # R-CAL-01
    Case("cal-plan-phase-not-run", "R-CAL-01", context),
    Case("cal-recorded", "R-CAL-01", partial(context, live=live_state(), calibration=CALIBRATED),
         (F("info", True, None, "live:auto_calibration"),
          F("info", "2026-11-16T06:30:12+00:00", None, "data/runs/index.jsonl")), "pre_execute"),
    Case("cal-unknown", "R-CAL-01", partial(context, live=live_state()),
         (F("warn", None, "recorded", "live:auto_calibration"), F("warn", None, "recorded", "data/runs/index.jsonl")),
         "pre_execute"),
    # R-CORR-01
    Case("corr-ok-not-cmu", "R-CORR-01", context),
    Case("corr-ok-records", "R-CORR-01", partial(cmu, corrections=CORRECTED),
         (F("info", 1.0, 8.0, CORR_FILE),)),
    Case("corr-ok-correction-recipe-exempt", "R-CORR-01", partial(cmu, rec=recipe(CMU, kind="cmu_correction"))),
    Case("corr-no-records", "R-CORR-01", cmu,
         (F("block", None, "phase", POL + "corrections.require"),
          F("block", None, "open", POL + "corrections.require"),
          F("block", None, "short", POL + "corrections.require"))),
    Case("corr-policy-adds-load", "R-CORR-01",
         partial(cmu, corrections=CORRECTED, cfg_policy=Policy(corrections={"require": ["phase", "open", "short",
                                                                                        "load"]})),
         (F("block", None, "load", POL + "corrections.require"),)),
    Case("corr-frequency-not-covered", "R-CORR-01",
         partial(cmu, corrections={"CMU1": [corr("phase"), corr("open", (1e3, 1e5)), corr("short", (1e3, 1e5))]}),
         (F("block", 1e6, "1000, 100000", CORR_FILE), F("block", 1e6, "1000, 100000", CORR_FILE))),
    Case("corr-stale", "R-CORR-01",
         partial(cmu, corrections={"CMU1": [corr("phase"), corr("open", age_h=9.0), corr("short")]}),
         (F("block", 9.0, 8.0, POL + "corrections.max_age_h"),)),
    Case("corr-other-landing", "R-CORR-01",
         partial(cmu, corrections={"CMU1": [corr("phase"), corr("open"), corr("short", station_sha="d" * 64)]}),
         (F("block", "S20261117T053012Z-00cd", "this station profile and pin map", CORR_FILE),)),
]


ROWS = [*CASES, *MODULE_ROWS]
NEVER_BLOCK = frozenset({"R-PIN-02", "R-LIM-03", "R-READ-01", "R-PULSE-03", "R-ALWAYS-01", "R-ERRX-01", "R-CAL-01",
                         "R-CAL-02", "R-ROUTE-02"})
"""The rules that only confirm, warn or inform; every other rule has a block row."""


def _family_marks(case: Case) -> list[pytest.MarkDecorator]:
    marks = [pytest.mark.spgu] if case.id.startswith(("pulse", "spgu-", "route")) else []
    if case.rule_id.startswith("R-WG-") or "wgfmu" in case.id or "rsu" in case.id:
        marks.append(pytest.mark.wgfmu)
    return marks


@pytest.mark.parametrize("case", [pytest.param(c, id=c.id, marks=_family_marks(c)) for c in ROWS])
def test_rule_table(case: Case) -> None:
    cfg, ctx = case.build()
    report = engine(cfg).evaluate(ctx, case.phase)  # type: ignore[arg-type]
    mine = [f for f in report.findings if f.rule_id == case.rule_id]
    assert [F(f.severity, f.observed, f.limit, f.source, f.reason) for f in mine] == list(case.expect)
    for finding in mine:
        assert finding.message and finding.message.isascii()
    assert not [f for f in report.findings if "failed (" in f.message], "a rule crashed (fail closed)"


def test_every_rule_has_ok_and_non_ok_cases() -> None:
    """Every rule has an ok row, a non-ok row in each of its phases and a block row unless it never blocks; every
    confirm reason has a row."""
    ok = {c.rule_id for c in ROWS if not c.expect}
    flagged = {(c.rule_id, c.phase) for c in ROWS if c.expect}
    blocks = {c.rule_id for c in ROWS for f in c.expect if f.severity == "block"}
    for spec in registered_rules():
        assert spec.rule_id in ok, spec.rule_id
        assert {(spec.rule_id, phase) for phase in spec.phases} <= flagged, spec.rule_id
        assert (spec.rule_id in blocks) != (spec.rule_id in NEVER_BLOCK), spec.rule_id
    reasons = {f.reason for c in ROWS for f in c.expect if f.severity == "confirm"}
    assert reasons == set(get_args(ConfirmReason))


@pytest.mark.parametrize("build", [pytest.param(plans.spgu, id="spgu", marks=pytest.mark.spgu), plans.smu_pulse,
                                   pytest.param(plans.wgfmu, id="wgfmu", marks=pytest.mark.wgfmu), plans.cv],
                         ids=[None, "smu", None, "cv"])
def test_default_module_plans_are_ok(build: Any) -> None:
    """Each builder's default plan is in spec and inside every band."""
    cfg, ctx = build()
    report = engine(cfg).evaluate(ctx, "plan")
    assert report.tier == "ok", [(f.rule_id, f.message) for f in report.findings if f.severity != "info"]


def test_hard_ceiling_constants() -> None:
    assert (HARD_CEILING_V, HARD_CEILING_A) == (42.0, 0.1)
    assert HardLimits() == HardLimits(max_abs_voltage_v=HARD_CEILING_V, max_abs_compliance_a=HARD_CEILING_A)


def test_interlock_errors_selects_202_and_203() -> None:
    errors = [InstrumentError(code=c) for c in (305, 203, 202, 203)]
    assert [e.code for e in interlock_errors(errors)] == [202, 203]


# -- R-QUAL-* --------------------------------------------------------------------------------------------------------


def test_quality_classification_counts_and_flags() -> None:
    findings = quality_findings({"N": 90, "C": 5, "T": 3, "V": 2}, TrustPolicy(), source="p#quality")
    assert [(f.rule_id, f.severity, f.observed, f.limit) for f in findings] == [
        ("R-QUAL-01", "info", 100, None),
        ("R-QUAL-02", "warn", 8, 0),
        ("R-QUAL-03", "warn", 2, 0),
    ]
    assert "C 5, T 3" in findings[1].message
    assert all(f.source == "p#quality" for f in findings)


def test_quality_all_normal_is_only_recorded() -> None:
    findings = quality_findings({"N": 101}, TrustPolicy(), source="s")
    assert [(f.rule_id, f.severity) for f in findings] == [("R-QUAL-01", "info")]


def test_quality_unknown_letter_is_untrusted_and_recipe_classes_apply() -> None:
    findings = quality_findings({"N": 1, "Z": 1}, TrustPolicy(), source="s")
    assert findings[-1].rule_id == "R-QUAL-03" and "Z 1" in findings[-1].message
    strict = TrustPolicy(limited=["T"], untrusted=["C", "V", "X", "F", "D", "G", "S", "U"])
    assert [f.rule_id for f in quality_findings({"C": 1}, strict, source="s")] == ["R-QUAL-01", "R-QUAL-03"]


def test_engine_quality_uses_recipe_or_policy_classes() -> None:
    cfg, ctx = context()
    eng = engine(cfg)
    assert {f.source for f in eng.quality({"N": 3, "C": 1}, recipe=ctx.recipe)} == {REC + "quality"}
    assert {f.source for f in eng.quality({"N": 3})} == {POL + "quality"}


@pytest.mark.parametrize(
    ("eee", "letter"),
    [(0, "N"), (128, "N"), (1, "V"), (2, "U"), (4, "D"), (64, "V"), (2 | 4, "D"), (1 | 2, "V"), (4 | 128, "D")],
)
def test_cmu_status_letters(eee: int, letter: str) -> None:
    assert cmu_status_letter(eee) == letter
    assert cmu_status_letter(int(CmuStatus(eee))) == letter


@pytest.mark.parametrize("eee", [8, 16, 32, 256, -1])
def test_cmu_status_letters_refuse_unassigned_bits(eee: int) -> None:
    with pytest.raises(ValueError):
        cmu_status_letter(eee)


@pytest.mark.wgfmu
def test_wgfmu_flags_map_to_v_and_x() -> None:
    assert wgfmu_status_letter(range_overflow=False, error=False) == "N"
    assert wgfmu_status_letter(range_overflow=True, error=False) == "V"
    assert wgfmu_status_letter(range_overflow=True, error=True) == "X"
    assert wgfmu_status_letter(range_overflow=False, error=True) == "X"


def test_quality_names_cmu_and_wgfmu_meanings() -> None:
    findings = quality_findings({"N": 10, "U": 2, "D": 1, "V": 3, "X": 1}, TrustPolicy(), source="s")
    assert [(f.rule_id, f.observed) for f in findings] == [("R-QUAL-01", 17), ("R-QUAL-03", 7)]
    text = findings[-1].message
    assert "CMU NULL loop unbalance" in text and "CMU IV amplifier saturation" in text
    assert "over range or aborted" in text and "oscillation or error" in text


# -- SER arithmetic (R-SPGU-01) --------------------------------------------------------------------------------------


@pytest.mark.spgu
@pytest.mark.parametrize(
    ("v_set", "ser", "open_v"),
    [(4.0, 50.0, 8.0), (2.0, 50.0, 4.0), (20.0, 50.0, 40.0), (-3.0, 50.0, 6.0), (4.0, 1e6, 4.0002),
     (2.0, 1000.0, 2.1), (1.0, 0.1, 501.0), (4.0, None, 8.0)],
)
def test_ser_open_load_voltage(v_set: float, ser: float | None, open_v: float) -> None:
    """``|V| (SER + 50) / SER``; without a SER the initial 50 Ohm applies (the 2x worst case)."""
    assert SPGU_SPEC.open_load_v(abs(v_set), ser) == pytest.approx(open_v, rel=1e-12)
    assert open_load_voltage(v_set, load_ohm=ser, source_ohm=50.0) == pytest.approx(open_v, rel=1e-12)
    assert open_load_voltage(v_set, load_ohm=ser, source_ohm=None) == abs(v_set)  # SMU pulse / WGFMU: set level


@pytest.mark.spgu
@pytest.mark.parametrize(
    ("open_v", "series", "isc"),
    [(8.0, 0.0, 0.16), (4.0002, 0.0, 0.080004), (4.0002, 1000.0, 4.0002 / 1050), (40.0, 0.0, 0.8),
     (5.0, 0.0, 0.1)],
)
def test_short_circuit_current_table(open_v: float, series: float, isc: float) -> None:
    assert short_circuit_current(open_v, source_ohm=50.0, series_ohm=series) == pytest.approx(isc, rel=1e-12)


@pytest.mark.spgu
@pytest.mark.parametrize(
    ("peak", "ser", "impedance", "series", "tier", "blocked"),
    [
        (2.0, 50.0, "high_z", None, "blocked", {"R-SPGU-01"}),            # 50 Ohm on high_z: x2 -> blocked
        (2.0, 1e6, "high_z", None, "ok", set()),                          # residual Isc 0.04 A, shown in the summary
        (4.0, 1e6, "resistive", 1000.0, "ok", set()),                     # 3.8 mA into the series resistance
        (6.0, 1e6, "resistive", 0.0, "blocked", {"R-SPGU-01"}),           # 0.12 A into a short
        (4.0, 1e6, "unknown", None, "ok", set()),                         # 0.08 A <= 0.1 A
        (6.0, 1e6, "unknown", None, "blocked", {"R-SPGU-01"}),            # unknown = a short: 0.12 A
        (3.0, 1000.0, "high_z", None, "ok", set()),                       # 3.15 V open load inside 5 V
        (2.5, 50.0, "unknown", None, "ok", set()),                        # 5 V open, 0.1 A: at the limit
    ],
)
def test_spgu_outcome_table(peak: float, ser: float, impedance: str, series: float | None, tier: str,
                            blocked: set[str]) -> None:
    gate = plans.terminal(impedance=impedance, min_series_ohm=series)
    cfg, ctx = plans.spgu([train(peak_v=peak, load_ohm=ser)], gate=gate)
    report = engine(cfg).evaluate(ctx, "plan")
    assert report.tier == tier
    assert {f.rule_id for f in report.findings if f.severity == "block"} == blocked


@pytest.mark.spgu
def test_plan_routes_are_read_from_every_place() -> None:
    _, ctx = plans.spgu(routes_by_phase={"main": [plans.SEL1_PGU, plans.SEL1_OPEN]})
    where = [(str(r.route), r.where) for r in plan_routes(ctx)]
    assert where == [("SEL1.OUT1->pgu", "envelope.routes"), ("SEL1.OUT1->pgu", "routes_by_phase.main[0]"),
                     ("SEL1.OUT1->open", "routes_by_phase.main[1]"), ("SEL1.OUT1->pgu", "binding.roles.gate.via")]


def test_factory_programs_are_valid_models() -> None:
    program = plans.program_model()
    assert program.points(201) == 4000 and program.points(202) == 4000
    assert program.sequence_time_s(201) == pytest.approx(4e-5)
    data = copy.deepcopy(plans.wave())
    assert data["builder"] == "pund"


# -- Correction-record source ----------------------------------------------------------------------------------------


def test_correction_records_reads_every_mfcmu_from_the_source() -> None:
    calls: list[str] = []

    def records_for(cmu_alias: str) -> list[CorrectionRecord]:
        calls.append(cmu_alias)
        return plans.CORRECTED.get(cmu_alias, [])

    source: CorrectionRecordSource = records_for
    records = correction_records(plans.lab_station(), source)
    assert calls == ["CMU1"] and records == {"CMU1": plans.CORRECTED["CMU1"]}
    assert correction_records(plans.lab_station(), None) == {}


def test_store_backed_context_lets_r_corr_01_pass() -> None:
    cfg, ctx = plans.cv(corrections={})
    blocked = engine(cfg).evaluate(ctx, "plan")
    assert {f.rule_id for f in blocked.findings if f.severity == "block"} == {"R-CORR-01"}
    stored = ctx.model_copy(update={"corrections": correction_records(ctx.station, plans.CORRECTED.__getitem__)})
    assert engine(cfg).evaluate(stored, "plan").tier == "ok"
