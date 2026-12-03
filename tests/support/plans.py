"""In-memory plans for the rules, tier and plan-summary tests (the former ``rules_factory`` and ``rules_factory_v2``).

Builds recipes, pin maps, DUT profiles, config bundles, plan records (with a minimal stand-in for the WP1.7 planner:
bind roles through the pin map, compile a per-channel envelope from ``$param`` role settings) and rule contexts.
Everything is constructed in memory; nothing is written to ``config/local/``. Bundles name their files as
``config/local/<key>.yaml`` (or the committed ``*.example.yaml`` paths) so that finding sources can be asserted.

The second part (section "v2 plans") builds the plans of the v2 rules (pulse, SPGU, routes, MFCMU, WGFMU, run mode,
GNDU, ASU) on the lab-shaped example station: what a v2 kind would compile (channel envelopes with pulse/AC/waveform
sub-envelopes, routes per phase, the ``SourcePlan`` under ``plan.program["sources"]``), built on ``context``. Its
defaults are in spec and inside every band, so each builder's default plan is ``ok`` on the simulator; a test changes
one thing to reach a confirm or block row.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from b1500_test_agent.catalog.planner import bind_roles
from b1500_test_agent.config import ConfigBundle, load_yaml
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.common import Backend, ConfigFile, ConfigSource
from b1500_test_agent.models.plan import (
    AcEnvelope,
    BoundChannel,
    ChannelBinding,
    ChannelEnvelope,
    CompiledEnvelope,
    Estimate,
    ParamFile,
    PlanRecord,
    PlanRequest,
    PulseEnvelope,
    RulesReport,
    WaveformLimits,
)
from b1500_test_agent.models.policy import DutProfile, DutTerminal, Policy, TerminalAc, TerminalPulse
from b1500_test_agent.models.recipe import Recipe
from b1500_test_agent.models.routing import Route
from b1500_test_agent.models.run import FaultRecord
from b1500_test_agent.models.sources import SOURCE_PLAN_KEY, PulseTrain, SourcePlan, WaveformProgram, pulse_envelope
from b1500_test_agent.models.station import (
    CmuCorrectionLive,
    CorrectionRecord,
    DllProbe,
    Identity,
    InstalledModule,
    InstrumentError,
    LiveState,
    ModuleInventory,
    PinMap,
    Settings,
    StationProfile,
    StatusByte,
)
from b1500_test_agent.models.validation import HwRecordEvidence
from b1500_test_agent.paths import Paths
from b1500_test_agent.rules.engine import CalibrationState, RuleContext, RulesEngine
from tests.support.repo import CONFIG_DIR, REPO_ROOT

T0 = datetime(2026, 11, 17, 6, 30, 12, tzinfo=UTC)
ZERO_SHA = "0" * 64


def sha(data: Any) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode("utf-8")).hexdigest()


# -- Config models ---------------------------------------------------------------------------------------------------


def example_station() -> StationProfile:
    """The committed lab-shaped example station: SPGU1 (slot 1, 101/102), WGFMU1 (2, 201/202), SMU3/SMU4 HRSMU (3-4),
    SMU5/SMU6 MPSMU (5-6), CMU1 (7), switches SEL1/SEL2/RSU201/RSU202/SCUU1/ASU3/ASU4."""
    raw = (CONFIG_DIR / "station.example.yaml").read_bytes()
    return StationProfile.model_validate(load_yaml(raw))


def station(**changes: Any) -> StationProfile:
    """The example station with top-level fields replaced (``modules``, ``interlock``, ``corrections`` ...)."""
    data = example_station().model_dump(mode="json")
    data.update(changes)
    return StationProfile.model_validate(data)


def pin_map(name: str = "mosfet-4t", certainty: str = "verified", **terminals: Any) -> PinMap:
    """``mosfet-4t``-like map (gate 5 = SMU5 MPSMU, drain 3 = SMU3 HRSMU, source/bulk GNDU) with terminals replaced
    (``None`` = not connected); use ``pin_map_exact`` to leave a terminal out entirely."""
    mapping: dict[str, Any] = {"gate": 5, "drain": 3, "source": "GNDU", "bulk": "GNDU"}
    mapping.update(terminals)
    return PinMap(name=name, certainty=certainty, terminals=mapping)


def pin_map_exact(name: str, terminals: Mapping[str, Any], certainty: str = "verified") -> PinMap:
    return PinMap(name=name, certainty=certainty, terminals=dict(terminals))


def dut(name: str = "nmos-generic", device_type: str = "nmos", **terminals: tuple[float, float]) -> DutProfile:
    """``nmos-generic`` (gate 3 V 1 mA, drain 3 V 1.2 mA, source/bulk 1 V 1.5 mA: the committed example, whose drain
    and GNDU pads cover the default compliances with their opposite-polarity margin) with terminals replaced by
    ``(max_v, max_i)``."""
    limits = {"gate": (3.0, 1e-3), "drain": (3.0, 1.2e-3), "source": (1.0, 1.5e-3), "bulk": (1.0, 1.5e-3)}
    limits.update(terminals)
    return DutProfile(
        name=name,
        device_type=device_type,
        terminals={t: DutTerminal(max_abs_v=v, max_abs_i=i) for t, (v, i) in limits.items()},
    )


def wide_dut(name: str = "wide", terminals: Iterable[str] = ("gate", "drain", "source", "bulk", "force")) -> DutProfile:
    """A DUT profile whose envelope (100 V, 1 A) never limits, to isolate policy bands."""
    return DutProfile(name=name, device_type="nmos",
                      terminals={t: DutTerminal(max_abs_v=100.0, max_abs_i=1.0) for t in terminals})


# -- Recipes ---------------------------------------------------------------------------------------------------------

IDVG: dict[str, Any] = {
    "id": "mosfet.idvg",
    "version": 1,
    "title": "MOSFET transfer curve",
    "family": "smu",
    "kind": "smu_staircase",
    "status": "sim_validated",
    "card": None,
    "device_types": ["nmos", "pmos", "igzo_tft"],
    "roles": {
        "gate": {"function": "sweep_v", "measure": ["I"], "module_types": ["MPSMU", "HRSMU", "HPSMU"],
                 "settings": {"start": "$vg_start", "stop": "$vg_stop", "points": "$vg_points",
                              "icomp": "$icomp_gate"}},
        "drain": {"function": "bias_v", "measure": ["I"], "module_types": ["MPSMU", "HRSMU", "HPSMU"],
                  "prefer": "HRSMU", "settings": {"v": "$vd", "icomp": "$icomp_drain"}},
        "source": {"function": "ground", "allow_gndu": True},
    },
    "params": {
        "vg_start": {"unit": "V", "default": -1.0, "recommended": [-2, 0], "range": [-10, 10]},
        "vg_stop": {"unit": "V", "default": 3.0, "recommended": [1, 5], "range": [-10, 10]},
        "vg_points": {"type": "int", "default": 101, "range": [11, 1001]},
        "vd": {"unit": "V", "default": 0.05, "recommended": [0.02, 0.1], "range": [-5, 5]},
        "icomp_gate": {"unit": "A", "default": 1.0e-6, "range": [1.0e-12, 1.0e-3]},
        "icomp_drain": {"unit": "A", "default": 1.0e-3, "range": [1.0e-12, 1.0e-2]},
        "integration": {"type": "enum", "choices": ["short", "medium", "long"], "default": "medium"},
    },
    "quality": {"limited": ["C", "T"], "untrusted": ["V", "X", "F", "D", "G", "S", "U"],
                "max_limited_fraction_in_fit": 0.05},
    "analysis_defaults": [{"method": "vth_linear_extrapolation", "options": {"window": "max_gm"}}],
    "provenance": {"sources": ["deck slide 6"], "validation_runs": []},
}
"""The blueprint 2.6 recipe example (``mosfet.idvg``)."""

IDVD: dict[str, Any] = {
    **copy.deepcopy(IDVG),
    "id": "mosfet.idvd",
    "title": "MOSFET output curve",
    "family": "smu",
    "kind": "smu_stepped",
    "roles": {
        "drain": {"function": "sweep_v", "measure": ["I"], "module_types": ["MPSMU", "HRSMU", "HPSMU"],
                  "settings": {"start": "$vd_start", "stop": "$vd_stop", "points": "$vd_points",
                               "icomp": "$icomp_drain"}},
        "gate": {"function": "step_v", "measure": ["I"], "module_types": ["MPSMU", "HRSMU", "HPSMU"],
                 "settings": {"start": "$vg_start", "stop": "$vg_stop", "icomp": "$icomp_gate"}},
        "source": {"function": "ground", "allow_gndu": True},
    },
    "params": {
        "vd_start": {"unit": "V", "default": 0.0, "range": [-10, 10]},
        "vd_stop": {"unit": "V", "default": 3.0, "range": [-10, 10]},
        "vd_points": {"type": "int", "default": 61, "range": [11, 1001]},
        "vg_start": {"unit": "V", "default": 0.0, "range": [-10, 10]},
        "vg_stop": {"unit": "V", "default": 2.0, "range": [-10, 10]},
        "icomp_drain": {"unit": "A", "default": 2.0e-2, "range": [1.0e-12, 1.0e-1]},
        "icomp_gate": {"unit": "A", "default": 1.0e-6, "range": [1.0e-12, 1.0e-3]},
    },
}
"""An Id-Vd recipe shaped like the blueprint 2.5 summary example (drain sweep 0..3 V at 20 mA, gate step 0..2 V)."""

FORCE: dict[str, Any] = {
    **copy.deepcopy(IDVG),
    "id": "generic.smu_force",
    "title": "One forced channel against ground (wide ranges for limit tests)",
    "family": "smu",
    "device_types": [],
    "roles": {
        "force": {"function": "bias_v", "measure": ["I"], "settings": {"v": "$v", "icomp": "$icomp"}},
        "source": {"function": "ground", "allow_gndu": True},
    },
    "params": {
        "v": {"unit": "V", "default": 1.0, "range": [-1000, 1000]},
        "icomp": {"unit": "A", "default": 1.0e-3, "range": [1.0e-12, 10.0]},
    },
    "analysis_defaults": [],
}
"""A one-channel bias recipe whose parameter ranges never limit, to isolate module, policy and DUT bands."""

SYSTEM: dict[str, Any] = {
    **copy.deepcopy(IDVG),
    "id": "system.self_test",
    "title": "Instrument self-test",
    "family": "system",
    "kind": "system",
    "device_types": [],
    "roles": {},
    "params": {},
    "analysis_defaults": [],
    "always_confirm": ["system_self_test"],
}

CMU: dict[str, Any] = {
    **copy.deepcopy(IDVG),
    "id": "mosfet.cgg_cv",
    "title": "Gate capacitance",
    "family": "cmu",
    "kind": "cmu_measure",
    "status": "sim_validated",
    "roles": {"gate": {"function": "cmu_high", "measure": [], "module_types": ["MFCMU"],
                       "settings": {"start": "$vg_start", "stop": "$vg_stop", "icomp": "$icomp_gate"}}},
    "params": {
        "vg_start": {"unit": "V", "default": -1.0, "range": [-10, 10]},
        "vg_stop": {"unit": "V", "default": 1.0, "range": [-10, 10]},
        "icomp_gate": {"unit": "A", "default": 1.0e-3, "range": [1.0e-12, 1.0e-1]},
        "freq": {"unit": "Hz", "default": 1.0e6, "range": [1.0e3, 5.0e6]},
    },
    "analysis_defaults": [],
}


def recipe(base: Mapping[str, Any] = IDVG, **changes: Any) -> Recipe:
    """A recipe from ``base`` with top-level fields replaced; ``sha256`` is derived from the content."""
    data = copy.deepcopy(dict(base))
    data.update(copy.deepcopy(changes))
    data.pop("sha256", None)
    data["sha256"] = sha(data)
    return Recipe.model_validate(data)


def recipe_with_role(base: Mapping[str, Any], role: str, **changes: Any) -> Recipe:
    """A recipe from ``base`` with fields of one role replaced (``settings`` replaces the whole mapping)."""
    data = copy.deepcopy(dict(base))
    data["roles"][role].update(copy.deepcopy(changes))
    return recipe(data)


# -- Config bundle ---------------------------------------------------------------------------------------------------


def _file_path(key: str, source: ConfigSource) -> str:
    if source == "example":
        return f"config/{key}.example.yaml"
    return f"config/local/{key}.yaml"


def bundle(
    *,
    policy: Policy | None = None,
    station_profile: StationProfile | None = None,
    pin_maps: Iterable[PinMap] = (),
    duts: Iterable[DutProfile] = (),
    backend: Backend = "sim",
    source: ConfigSource = "local",
    paths: Paths | None = None,
) -> ConfigBundle:
    """A config bundle built in memory, as the loader would return it for files at ``config/local/`` (or the
    committed example paths with ``source="example"``)."""
    settings = Settings(backend=backend)
    policy = policy if policy is not None else Policy()
    station_profile = station_profile if station_profile is not None else example_station()
    pin_maps = list(pin_maps)
    duts = list(duts)
    items: list[tuple[str, Any]] = [("settings", settings), ("station", station_profile), ("policy", policy)]
    items += [(f"pinmaps/{p.name}", p) for p in pin_maps]
    items += [(f"duts/{d.name}", d) for d in duts]
    files = {
        key: ConfigFile(key=key, path=_file_path(key, source), source=source,
                        sha256=sha(model.model_dump(mode="json")))
        for key, model in items
    }
    return ConfigBundle(
        paths=paths if paths is not None else Paths.from_env({}, repo_root=REPO_ROOT),
        settings=settings,
        station=station_profile,
        policy=policy,
        pin_maps={p.name: p for p in pin_maps},
        dut_profiles={d.name: d for d in duts},
        sim_scenario=None,
        files=files,
        backend_reason="test bundle",
        warnings=[],
        digest=sha({k: f.sha256 for k, f in files.items()}),
    )


# -- Plans -----------------------------------------------------------------------------------------------------------


def _setting(settings: Mapping[str, Any], key: str, resolved: Mapping[str, Quantity], default: float = 0.0) -> Any:
    raw = settings.get(key, default)
    if isinstance(raw, str) and raw.startswith("$"):
        quantity = resolved.get(raw[1:])
        return default if quantity is None else quantity.value
    return raw


def compile_plan(
    rec: Recipe,
    pm: PinMap | None,
    station_profile: StationProfile,
    *,
    pin_map_name: str | None = None,
    params: Mapping[str, Any] | None = None,
    request_params: Mapping[str, Any] | None = None,
    resolved_override: Mapping[str, Quantity] | None = None,
    dut_profile: str | None = "nmos-generic",
    backend: Backend = "sim",
    points: int | None = None,
    duration_s: float = 1.0,
    extra_envelope: Mapping[int, ChannelEnvelope] | None = None,
    drop_envelope: Iterable[int] = (),
    routes: Iterable[Route] = (),
    files: Mapping[str, ParamFile] | None = None,
    label: str | None = "W3-D12 batch",
    created_at: datetime = T0,
    program: Mapping[str, Any] | None = None,
    mode: str = "sync",
    routes_by_phase: Mapping[str, list[Route]] | None = None,
    max_segment_s: float | None = None,
    waveform: Mapping[int, WaveformLimits] | None = None,
) -> PlanRecord:
    """A plan record as the planner would build it, with a provisional (empty, ``ok``) plan-phase report."""
    params = dict(params or {})
    resolved: dict[str, Quantity] = {}
    for name, spec in rec.params.items():
        value = params.get(name, spec.default)
        if value is not None:
            resolved[name] = Quantity(value=value, unit=spec.unit)
    if resolved_override is not None:
        resolved.update(resolved_override)
    name = pm.name if pm is not None else (pin_map_name or "mosfet-4t")
    roles: dict[str, BoundChannel] = dict(bind_roles(rec, pm, station_profile, name).roles)
    channels: dict[int, ChannelEnvelope] = {}
    sweep_points = 1
    for role_name, bound in roles.items():
        if bound.channel is None:
            continue
        spec = rec.roles[role_name]
        icomp = abs(float(_setting(spec.settings, "icomp", resolved)))
        if spec.function not in ("sweep_v", "step_v", "bias_v", "ground", "measure_only") and icomp == 0:
            continue  # v2 roles (pulse, WGFMU, MFCMU, current forcing): tests pass their envelope explicitly
        if spec.function in ("sweep_v", "step_v"):
            start = float(_setting(spec.settings, "start", resolved))
            stop = float(_setting(spec.settings, "stop", resolved))
            if spec.function == "sweep_v":
                sweep_points = max(sweep_points, int(_setting(spec.settings, "points", resolved, 1)))
        elif spec.function == "bias_v":
            start = stop = float(_setting(spec.settings, "v", resolved))
        else:
            start = stop = 0.0
        channels[bound.channel] = ChannelEnvelope(role=role_name, max_abs_v=max(abs(start), abs(stop)),
                                                  max_abs_i=icomp, function=spec.function, v_start=start,
                                                  v_stop=stop)
    for channel in drop_envelope:
        channels.pop(channel, None)
    channels.update(extra_envelope or {})
    report = RulesReport.from_findings("plan", [], policy_digest=ZERO_SHA, evaluated_at=created_at)
    request = PlanRequest(recipe_id=rec.id, params=dict(request_params if request_params is not None else params),
                          pin_map=name, dut_profile=dut_profile, label=label)
    return PlanRecord(
        plan_id="P-ABCDEFGH23",
        plan_hash="a" * 64,
        request=request,
        recipe_id=rec.id,
        recipe_version=rec.version,
        recipe_sha=rec.sha256,
        kind=rec.kind,
        resolved_params=resolved,
        binding=ChannelBinding(pin_map=name, roles=roles),
        envelope=CompiledEnvelope(channels=channels, routes=frozenset(routes), waveform=dict(waveform or {})),
        estimate=Estimate(points=points if points is not None else sweep_points, duration_s=duration_s,
                          max_segment_s=max_segment_s),
        flex_preview=[],
        hashes={"station": ZERO_SHA, "policy": ZERO_SHA, "pin_map": ZERO_SHA, "dut_profile": ZERO_SHA},
        backend=backend,
        files=dict(files or {}),
        program=dict(program or {}),
        mode=mode,
        routes_by_phase={k: list(v) for k, v in (routes_by_phase or {}).items()},
        rules=report,
        tier=report.tier,
        summary="pending",
        created_at=created_at,
        expires_at=created_at + timedelta(hours=24),
    )


# -- Live state ------------------------------------------------------------------------------------------------------


def live_state(
    station_profile: StationProfile | None = None,
    *,
    backend: Backend = "sim",
    stb: int | None = 0,
    errors: Iterable[tuple[int, str]] = (),
    slots: Mapping[int, str | None] | None = None,
    model: str | None = "B1500A",
    inventory: bool = True,
) -> LiveState:
    """A snapshot matching ``station_profile`` (inventory per slot, ``slots`` overrides; ``None`` = empty slot)."""
    station_profile = station_profile or example_station()
    installed = {m.slot: m.model for m in station_profile.modules}
    installed.update(slots or {})
    modules = [InstalledModule(slot=s, model=m, revision="0") for s, m in sorted(installed.items()) if m]
    identity = None if model is None else Identity(vendor="Keysight Technologies", model=model, serial="SIM1",
                                                   firmware="A.06", raw=f"Keysight Technologies,{model},SIM1,A.06")
    return LiveState(
        backend=backend,
        resource="SIM::test",
        taken_at=T0,
        identity=identity,
        inventory=ModuleInventory(modules=modules) if inventory else None,
        errors=[InstrumentError(code=c, message=m) for c, m in errors],
        status_byte=None if stb is None else StatusByte(value=stb),
    )


CALIBRATED = CalibrationState(auto_calibration=True, last_self_calibration=T0 - timedelta(days=1),
                              last_self_calibration_run="S20261116T063012Z-00ab")


# -- Contexts --------------------------------------------------------------------------------------------------------


def context(
    *,
    rec: Recipe | None = None,
    pm: PinMap | None | str = "default",
    plan_pin_map: PinMap | None = None,
    du: DutProfile | None | str = "default",
    dut_profile: str | None = "default",
    cfg_policy: Policy | None = None,
    ctx_policy: Policy | None = None,
    station_profile: StationProfile | None = None,
    backend: Backend = "sim",
    cfg_backend: Backend | None = None,
    source: ConfigSource = "local",
    runnable: bool = True,
    live: LiveState | None = None,
    fault: FaultRecord | None = None,
    inflight_unrecovered: bool = False,
    calibration: CalibrationState | None = None,
    recipe_source: str | None = None,
    corrections: Mapping[str, list[CorrectionRecord]] | None = None,
    hw_record: HwRecordEvidence | None = None,
    **plan_kwargs: Any,
) -> tuple[ConfigBundle, RuleContext]:
    """A bundle and rule context for one plan. Defaults: ``mosfet.idvg`` on pin map ``mosfet-4t`` (verified) with
    DUT ``nmos-generic`` on the example station, sim backend, the recipe's kind runnable there: tier ``ok``.

    ``pm``/``du``: ``"default"`` = the standard object, ``None`` = the request names one that does not exist.
    ``hw_record``: the hardware record behind an ``hw_validated`` status (``COUNTING_RECORD`` counts; ``None`` = none
    looked up, R-REC-01 then treats the recipe as ``sim_validated``).
    ``plan_pin_map`` compiles the plan from a different pin map than the one in the config (binding mismatch).
    """
    rec = rec or recipe()
    station_profile = station_profile or example_station()
    pin = pin_map() if pm == "default" else pm
    device = dut() if du == "default" else du
    assert not isinstance(pin, str) and not isinstance(device, str)
    if dut_profile == "default":
        dut_profile = device.name if device is not None else "nmos-generic"
    pin_name = pin.name if pin is not None else plan_kwargs.pop("pin_map_name", "ghost-map")
    plan = compile_plan(rec, plan_pin_map or pin, station_profile, pin_map_name=pin_name, dut_profile=dut_profile,
                        backend=backend, **plan_kwargs)
    cfg = bundle(policy=cfg_policy, station_profile=station_profile, pin_maps=[pin] if pin else [],
                 duts=[device] if device else [], backend=cfg_backend or backend, source=source)
    ctx = RuleContext(
        plan=plan,
        recipe=rec,
        runnable=runnable,
        station=station_profile,
        policy=ctx_policy if ctx_policy is not None else cfg.policy,
        pin_map=pin,
        dut=device,
        live=live,
        backend=backend,
        fault=fault,
        inflight_unrecovered=inflight_unrecovered,
        calibration=calibration,
        recipe_source=recipe_source,
        corrections=dict(corrections or {}),
        hw_record=hw_record,
    )
    return cfg, ctx


COUNTING_RECORD = HwRecordEvidence(path="validation/hw/mosfet.idvg.yaml")
"""A reviewed, passing hardware record that pins the recipe's current definition (``RecipeRegistry.hw_record``)."""


def engine(cfg: ConfigBundle) -> RulesEngine:
    return RulesEngine(cfg, clock=lambda: T0)


def force(v: float, i: float, *, channel: int = 5, **kw: Any) -> tuple[ConfigBundle, RuleContext]:
    """``generic.smu_force`` (one bias channel, wide parameter ranges) with a wide DUT, forcing ``v`` V at
    compliance ``i`` A on ``channel`` (default SMU5, an MPSMU) against the GNDU."""
    return context(rec=recipe(FORCE), pm=pin_map(name="force-1", force=channel), du=wide_dut(),
                   params={"v": v, "icomp": i}, **kw)


# -- v2 plans (pulse, SPGU, routes, MFCMU, WGFMU, run mode, GNDU, ASU) -----------------------------------------------

Ctx = tuple[ConfigBundle, RuleContext]

QUALITY = {"limited": ["C", "T"], "untrusted": ["V", "X", "F", "D", "G", "S", "U"], "max_limited_fraction_in_fit": 0.05}
PROVENANCE = {"sources": ["WP5.4 rules test"], "validation_runs": []}


# -- Station ---------------------------------------------------------------------------------------------------------


def _switch(switch_id: str) -> dict[str, Any]:
    return next(s for s in example_station().switches if s.id == switch_id).model_dump(mode="json")


def lab_station(*, sel1: Mapping[str, Any] | None = None, rsu: Mapping[str, Any] | None = None,
                asu3: Mapping[str, Any] | None = None, rsu_smu: Mapping[int, int | None] | None = None
                ) -> StationProfile:
    """The example station with SEL1 wired (OUT1: SMU5/SPGU 101, OUT2: SMU6/SPGU 102), both RSUs and SEL1 verified
    and present; ``sel1``/``rsu``/``asu3`` replace fields of those switches. ``rsu_smu`` (WP21.13) records the SMU on
    an RSU's "From SMU" input by WGFMU channel (``{202: 3}``; ``None`` = unknown, which makes that RSU unverified);
    an RSU with an SMU recorded there rests on it (``rest: smu``, WG p19 (1-7)); without it the RSUs have no SMU
    input (nothing cabled)."""
    switches = []
    for spec in example_station().switches:
        data = spec.model_dump(mode="json")
        if spec.id == "SEL1":
            data.update(certainty="verified", present=True,
                        ports={"OUT1": {"index": 0, "inputs": {"smu": 5, "pgu": 101}},
                               "OUT2": {"index": 1, "inputs": {"smu": 6, "pgu": 102}}})
            data.update(sel1 or {})
        elif spec.kind == "rsu":
            index = data["ports"]["OUT"]["index"]
            inputs: dict[str, int | None] = {"wgfmu": index}
            if rsu_smu is not None and index in rsu_smu:
                inputs["smu"] = rsu_smu[index]
            certainty = "unverified" if inputs.get("smu", 0) is None else "verified"
            data.update(certainty=certainty, ports={"OUT": {"index": index, "inputs": inputs}})
            if inputs.get("smu") is not None:
                data["rest"] = "smu"
            data.update(rsu or {})
        elif spec.id == "ASU3":
            data.update(asu3 or {})
        switches.append(data)
    return station(switches=switches)


SEL1_PGU = Route(switch="SEL1", output="OUT1", state="pgu")
SEL1_SMU = Route(switch="SEL1", output="OUT1", state="smu")
SEL1_OPEN = Route(switch="SEL1", output="OUT1", state="open")
RSU201 = Route(switch="RSU201", output="OUT", state="wgfmu")
RSU202 = Route(switch="RSU202", output="OUT", state="wgfmu")


def at_rest(profile: StationProfile, **changes: str) -> dict[str, str]:
    """Live switch states: every declared output at rest, ``changes`` (``SEL1_OUT1="pgu"``) applied."""
    states = {f"{s.id}.{o}": s.rest for s in profile.switches for o in s.ports}
    states.update({k.replace("_", "."): v for k, v in changes.items()})
    return states


def live(profile: StationProfile | None = None, **fields: Any) -> LiveState:
    """``live_state`` plus v2 live fields."""
    base = live_state(profile or lab_station(), backend=fields.pop("backend", "sim"))
    return base.model_copy(update=fields)


# -- HV-SPGU pulse plans ---------------------------------------------------------------------------------------------

SPGU_REC: dict[str, Any] = {
    "id": "spgu.pulse_train",
    "version": 1,
    "title": "SPGU pulse train through SEL1",
    "family": "spgu",
    "kind": "spgu_pulse",
    "status": "sim_validated",
    "card": None,
    "device_types": ["fefet"],
    "roles": {
        "gate": {"function": "pgu", "module_types": ["HVSPGU"],
                 "settings": {"base": "$v_base", "peak": "$v_pulse", "width": "$width", "period": "$period",
                              "count": "$count", "load_ohm": "$load_ohm"}},
        "source": {"function": "ground", "allow_gndu": True},
    },
    "params": {
        "v_base": {"unit": "V", "default": 0.0, "range": [-40, 40]},
        "v_pulse": {"unit": "V", "default": 4.0, "range": [-40, 40]},
        "width": {"unit": "s", "default": 1e-6, "range": [1e-8, 10]},
        "period": {"unit": "s", "default": 1e-4, "range": [2e-8, 10]},
        "count": {"type": "int", "default": 1000, "range": [1, 1000000]},
        "load_ohm": {"unit": "Ohm", "default": 1e6, "range": [0.1, 1e6]},
    },
    "quality": QUALITY,
    "analysis_defaults": [],
    "provenance": PROVENANCE,
}

TRAIN = PulseTrain(base_v=0.0, peak_v=4.0, width_s=1e-6, period_s=1e-4, count=1000, load_ohm=1e6)
"""The blueprint 2.9 example: 0 -> 4 V, 1 us, x1000 at 10 kHz, SER 1 MOhm."""

FEFET_GATE = DutTerminal(max_abs_v=5.0, max_abs_i=1e-3, impedance="high_z",
                         pulse=TerminalPulse(max_abs_v=5.0, max_width_s=1e-3, max_duty=0.5, max_count=1_000_000))
RESISTIVE = DutTerminal(max_abs_v=1.0, max_abs_i=1e-3, impedance="resistive", min_series_ohm=1000.0)


def terminal(base: DutTerminal = FEFET_GATE, **changes: Any) -> DutTerminal:
    return base.model_copy(update=changes)


def spgu(trains: Iterable[PulseTrain] = (TRAIN,), *, gate: DutTerminal | None = FEFET_GATE,
         envelope: PulseEnvelope | None | str = "auto", entry_v: float | None = None,
         pm_certainty: str = "verified", station_profile: StationProfile | None = None,
         sources: Mapping[str, Any] | None = None, **kw: Any) -> Ctx:
    """``spgu.pulse_train`` on pin map ``fefet-sel`` (gate = SEL1.OUT1 -> SPGU 101, source GNDU) with DUT
    ``fefet-lab`` (gate high_z with a pulse envelope). ``envelope``: ``"auto"`` = the kind's envelope from the trains
    (``pulse_envelope`` with the SPGU's 50 Ohm), ``None`` = no pulse envelope; ``sources`` replaces the program's
    source plan (raw JSON)."""
    trains = list(trains)
    pulse = pulse_envelope(trains, source_ohm=50.0) if envelope == "auto" else envelope
    assert not isinstance(pulse, str)
    v_max = entry_v if entry_v is not None else (pulse.max_abs_v_dut if pulse is not None else 4.0)
    entry = ChannelEnvelope(role="gate", max_abs_v=v_max, max_abs_i=None, function="pgu", pulse=pulse)
    terminals = {"source": RESISTIVE}
    if gate is not None:
        terminals["gate"] = gate
    du = DutProfile(name="fefet-lab", device_type="fefet", terminals=terminals)
    pm = pin_map_exact("fefet-sel", {"gate": "SEL1.OUT1", "source": "GNDU"}, certainty=pm_certainty)
    program = {SOURCE_PLAN_KEY: dict(sources) if sources is not None
               else SourcePlan(pulses={101: trains}).model_dump(mode="json")}
    kw.setdefault("routes", [SEL1_PGU])
    kw.setdefault("routes_by_phase", {"main": [SEL1_PGU]})
    return context(rec=recipe(SPGU_REC), pm=pm, du=du, station_profile=station_profile or lab_station(),
                   extra_envelope={101: entry}, program=program, **kw)


# -- SMU pulse plans -------------------------------------------------------------------------------------------------

SMU_PULSE_REC: dict[str, Any] = {
    **copy.deepcopy(SPGU_REC),
    "id": "mosfet.idvg_pulsed",
    "title": "Pulsed gate on an SMU",
    "family": "smu",
    "kind": "smu_pulsed",
    "device_types": ["nmos"],
    "roles": {
        "gate": {"function": "pulse_v", "measure": ["I"], "module_types": ["MPSMU", "HRSMU"],
                 "settings": {"base": "$v_base", "peak": "$v_pulse", "width": "$width", "period": "$period",
                              "count": "$count", "icomp": "$icomp"}},
        "source": {"function": "ground", "allow_gndu": True},
    },
    "params": {
        "v_base": {"unit": "V", "default": 0.0, "range": [-10, 10]},
        "v_pulse": {"unit": "V", "default": 2.0, "range": [-10, 10]},
        "width": {"unit": "s", "default": 1e-3, "range": [1e-6, 2]},
        "period": {"unit": "s", "default": 1e-2, "range": [1e-3, 5]},
        "count": {"type": "int", "default": 10, "range": [1, 1000]},
        "icomp": {"unit": "A", "default": 1e-3, "range": [1e-9, 0.1]},
    },
}

SMU_TRAIN = PulseTrain(base_v=0.0, peak_v=2.0, width_s=1e-3, period_s=1e-2, count=10)
NMOS_GATE = DutTerminal(max_abs_v=3.0, max_abs_i=1.2e-3,  # 1 mA compliance + its opposite-polarity margin (R-DUT-01)
                        pulse=TerminalPulse(max_abs_v=3.0, max_width_s=1.0, max_duty=0.5, max_count=1000))


def smu_pulse(trains: Iterable[PulseTrain] = (SMU_TRAIN,), **kw: Any) -> Ctx:
    """``mosfet.idvg_pulsed``: an SMU pulse source (``pulse_v``) on SMU5 against the GNDU."""
    trains = list(trains)
    pulse = pulse_envelope(trains, source_ohm=None)
    entry = ChannelEnvelope(role="gate", max_abs_v=pulse.max_abs_v_dut, max_abs_i=1e-3, function="pulse_v",
                            pulse=pulse)
    du = DutProfile(name="nmos-pulse", device_type="nmos",
                    terminals={"gate": NMOS_GATE, "source": terminal(RESISTIVE, max_abs_i=1.2e-3)})  # GNDU return
    pm = pin_map_exact("gate-5", {"gate": 5, "source": "GNDU"})
    program = {SOURCE_PLAN_KEY: SourcePlan(pulses={5: trains}).model_dump(mode="json")}
    return context(rec=recipe(SMU_PULSE_REC), pm=pm, du=du, station_profile=lab_station(),
                   extra_envelope={5: entry}, program=program, **kw)


# -- WGFMU plans -----------------------------------------------------------------------------------------------------

WG_REC: dict[str, Any] = {
    **copy.deepcopy(SPGU_REC),
    "id": "fecap.pund",
    "title": "PUND on the WGFMU",
    "family": "nvm",
    "kind": "wgfmu_waveform",
    "device_types": ["fecap"],
    "roles": {
        "top": {"function": "wgfmu", "module_types": ["WGFMU"]},
        "bottom": {"function": "wgfmu", "module_types": ["WGFMU"]},
    },
    "params": {"v_pulse": {"unit": "V", "default": 3.0, "range": [-10, 10]}},
}

FECAP = DutTerminal(max_abs_v=4.0, max_abs_i=1e-3, impedance="high_z",
                    pulse=TerminalPulse(max_abs_v=4.0, max_width_s=1e-3, max_duty=0.5, max_count=10_000_000),
                    ac=TerminalAc(max_vrms=0.1))


def wave(**changes: Any) -> dict[str, Any]:
    """A two-channel PUND-like program (JSON): 201 forces a 3 V triangle pair in Fast IV (voltage measured), 202 holds
    0 V and measures current (1 mA range); one measure event per channel pattern, 10 sequences each. ``changes``
    replace top-level fields."""
    program: dict[str, Any] = {
        "builder": "pund",
        "channels": {
            "201": {"mode": "fastiv", "force_range": "5v", "measure": "voltage", "voltage_range": "5v"},
            "202": {"mode": "fastiv", "force_range": "5v", "measure": "current", "current_range": "1ma"},
        },
        "patterns": {
            "drive": {"v0": 0.0, "vectors": [[1e-6, 3.0], [1e-6, 0.0], [1e-6, 3.0], [1e-6, 0.0]]},
            "sense": {"v0": 0.0, "vectors": [[4e-6, 0.0]]},
        },
        "events": [
            {"kind": "measure", "pattern": "drive", "event": "v", "t": 0.0, "points": 400, "interval": 1e-8,
             "average": 0.0},
            {"kind": "measure", "pattern": "sense", "event": "i", "t": 0.0, "points": 400, "interval": 1e-8,
             "average": 1e-8},
        ],
        "sequences": {"201": [["drive", 10]], "202": [["sense", 10]]},
    }
    program.update(copy.deepcopy(changes))
    return program


def wg_limits(**changes: Any) -> WaveformLimits:
    data = {"max_vectors": 2048, "max_points": 4_000_000, "total_time_s": 1.0}
    data.update(changes)
    return WaveformLimits(**data)


def wgfmu(program: Mapping[str, Any] | None | str = "default", *, top_target: Any = "RSU201.OUT",
          limits: Mapping[int, WaveformLimits] | None = None, entry_v: float = 3.0,
          top_pulse: PulseEnvelope | None = None, trains: Iterable[PulseTrain] = (),
          station_profile: StationProfile | None = None, mutate: Callable[[dict[str, Any]], None] | None = None,
          **kw: Any) -> Ctx:
    """``fecap.pund`` on pin map ``fecap-wgfmu`` (top = RSU201.OUT, bottom = RSU202.OUT) with DUT ``fecap-generic``.
    ``program``: the waveform program JSON (``"default"`` = ``wave()``, ``None`` = none); ``mutate`` edits it in
    place; ``top_pulse``/``trains`` make the top channel a pulse channel."""
    data: dict[str, Any] | None = wave() if program == "default" else (dict(program) if program else None)
    if data is not None and mutate is not None:
        mutate(data)
    sources: dict[str, Any] = {}
    if data is not None:
        sources["waveform"] = data
    trains = list(trains)
    if trains:
        sources["pulses"] = {"201": [t.model_dump(mode="json") for t in trains]}
    entries = {
        201: ChannelEnvelope(role="top", max_abs_v=entry_v, max_abs_i=None, function="wgfmu", pulse=top_pulse),
        202: ChannelEnvelope(role="bottom", max_abs_v=entry_v, max_abs_i=None, function="wgfmu"),
    }
    du = DutProfile(name="fecap-generic", device_type="fecap", terminals={"top": FECAP, "bottom": FECAP})
    pm = pin_map_exact("fecap-wgfmu", {"top": top_target, "bottom": "RSU202.OUT"})
    routes = [r for r in (RSU201, RSU202) if top_target == "RSU201.OUT" or r is RSU202]
    kw.setdefault("routes", routes)
    kw.setdefault("routes_by_phase", {"main": routes})
    return context(rec=recipe(WG_REC), pm=pm, du=du, station_profile=station_profile or lab_station(),
                   extra_envelope=entries, waveform=dict(limits) if limits is not None else
                   {201: wg_limits(), 202: wg_limits()}, program={SOURCE_PLAN_KEY: sources}, **kw)


def program_model(**changes: Any) -> WaveformProgram:
    return WaveformProgram.model_validate(wave(**changes))


# -- MFCMU plans -----------------------------------------------------------------------------------------------------

CV_REC: dict[str, Any] = {
    **copy.deepcopy(SPGU_REC),
    "id": "moscap.cv",
    "title": "MOS-C C-V",
    "family": "cmu",
    "kind": "cmu_measure",
    "device_types": ["moscap"],
    "roles": {
        "gate": {"function": "cmu_high", "module_types": ["MFCMU"]},
        "bulk": {"function": "cmu_low", "module_types": ["MFCMU"]},
    },
    "params": {"freq": {"unit": "Hz", "default": 1e6, "range": [1e3, 5e6]},
               "v_start": {"unit": "V", "default": -2.0, "range": [-25, 25]},
               "v_stop": {"unit": "V", "default": 2.0, "range": [-25, 25]}},
}

MOSCAP = DutTerminal(max_abs_v=3.0, max_abs_i=1e-6, impedance="high_z", ac=TerminalAc(max_vrms=0.1))


def corr(kind: str, *, age_h: float = 2.5, freqs: tuple[float, ...] = (1e3, 1e5, 1e6),
         idn: str = "Keysight Technologies,B1500A,SIM1,A.06") -> CorrectionRecord:
    return CorrectionRecord(kind=kind, freqs_hz=[] if kind == "phase" else list(freqs),
                            run_id="S20261117T053012Z-00cd", ts=T0 - timedelta(hours=age_h), idn=idn,
                            pin_map_sha=ZERO_SHA, station_sha=ZERO_SHA,
                            corr_state={"open": True, "short": True, "load": False})


CORRECTED = {"CMU1": [corr("phase"), corr("open"), corr("short")]}
CORR_ON = {"CMU1": CmuCorrectionLive(corr_state={"open": True, "short": True, "load": False}, phase=True)}


def cv(ac: AcEnvelope | None | str = "default", *, gate: DutTerminal = MOSCAP, bulk: DutTerminal = MOSCAP,
       v: tuple[float, float] = (-2.0, 2.0), corrections: Mapping[str, list[CorrectionRecord]] | None = None,
       **kw: Any) -> Ctx:
    """``moscap.cv`` on pin map ``moscap-cmu`` (gate = 7H, bulk = 7L) with DUT ``moscap-generic``: 1 MHz, 30 mVrms,
    DC -2..2 V; correction records 2.5 h old unless ``corrections`` is given."""
    envelope = AcEnvelope(max_vrms=0.03, max_dc_v=2.0, f_min_hz=1e6, f_max_hz=1e6) if ac == "default" else ac
    assert not isinstance(envelope, str)
    dc = envelope.max_dc_v if envelope is not None else max(abs(v[0]), abs(v[1]))
    entry = ChannelEnvelope(role="gate", max_abs_v=max(dc, abs(v[0]), abs(v[1])), max_abs_i=1e-6,
                            function="cmu_high", v_start=v[0], v_stop=v[1], ac=envelope)
    du = DutProfile(name="moscap-generic", device_type="moscap", terminals={"gate": gate, "bulk": bulk})
    pm = pin_map_exact("moscap-cmu", {"gate": "7H", "bulk": "7L"})
    kw.setdefault("rec", recipe(CV_REC))
    return context(pm=pm, du=du, station_profile=lab_station(), extra_envelope={7: entry},
                   corrections=CORRECTED if corrections is None else corrections, **kw)


# -- Misc ------------------------------------------------------------------------------------------------------------


def probe(**changes: Any) -> DllProbe:
    data = {"path": "C:/Windows/System32/wgfmu.dll", "exists": True, "machine": "x64", "python_bits": 64,
            "loadable": True}
    data.update(changes)
    return DllProbe(**data)


IRANGE_REC = recipe(IDVG, roles={**IDVG["roles"], "drain": {**IDVG["roles"]["drain"],
                                                          "settings": {"v": "$vd", "icomp": "$icomp_drain",
                                                                       "irange": "$irange"}}},
                    params={**IDVG["params"], "irange": {"unit": "A", "default": 1e-9, "range": [1e-12, 1.0]}})
"""``mosfet.idvg`` whose drain measures in a fixed current range (setting ``irange``)."""
