"""What the consent summary shows (``rules.tiers.plan_summary``): the line a human approves states what makes plans
differ, so the server's echo check (``run_confirmed_plan``) binds the consent to the plan (review-v3 T07, T08; R5-1,
R1-2, R11-8). Regression tests: before, a 1001-point plan with a 30 s hold shared the summary of a 101-point plan,
and an SMU pulse list of -0.9 V and +0.5 V read ``pulse 0->-0.9 V``.

1. The forms: a synchronous plan's size (estimated duration to three significant digits and points), an SMU pulse
   channel's level span with its signs, a current source's signed first and last level, a WGFMU pulse channel's
   levels beyond its pulses, the frequency span of several pulse periods, and channel detail kept before the rule ids.
2. The property, over the example request of every recipe (its visa-loop case, ``tests/visa_loop/cases``, planned on
   backend visa: no bus I/O at planning). Each parameter is perturbed (its sign, half, double, the far end of its
   range and a quarter of the way there; a list's first sign and a second level of the other sign; every other
   choice; the other boolean); for every perturbation that plans:

   - shown: when a fact the summary shows changed, the summary changed. The facts (``shown_facts``): per channel the
     envelope (largest |V| and |I| or compliance, first and last forced level with their signs, the pulse and AC
     envelope bounds), the binding and its routes, the pulse trains' base, level, width and frequency spans, their
     total pulses and loads, the WGFMU waveform's level span, points and shortest interval, the DC stress, the stress
     schedule and the run's size (synchronous: duration to three significant digits and points; asynchronous: whole
     minutes);
   - not shown: when what reaches the instrument changed (``instrument_content``) but the summary did not, the
     parameter is in ``NOT_SHOWN`` with the reason the summary leaves it out.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.catalog.planner import PlanStore
from b1500_test_agent.models.plan import ChannelEnvelope, PlanRecord, PulseEnvelope, RuleFinding
from b1500_test_agent.models.recipe import ParamSpec
from b1500_test_agent.models.sources import PulseTrain, source_plan
from b1500_test_agent.models.spgu import spgu_programs
from b1500_test_agent.rules.tiers import SUMMARY_MAX_CHARS, _about, plan_summary, summary_flags
from tests.unit import rules_factory_v2 as v2
from tests.unit.rules_factory import FORCE, context, engine, pin_map, recipe, wide_dut
from tests.visa_loop.cases import case_of, prepare, registry
from tests.visa_loop.helpers import make_visa_world

REGISTRY = registry()
RECIPES = sorted(REGISTRY.ids())

LEVELS_INSIDE = "a level inside the channel's span: the summary shows the lowest and highest level with their signs"
ORDER = "the order of the same levels or pulses"
MEASUREMENT = "a measurement setting: what the DUT sees is unchanged (a duration change shows in the run's size)"
SEARCH = "a search criterion: where the search stops depends on the device; its levels and compliance are shown"
TIMING = "timing inside a pulse or before a reading, below what the summary resolves (widths and the size are shown)"

NOT_SHOWN: dict[str, str] = {
    "ac_start": f"{LEVELS_INSIDE} (the AC levels below the largest one)",
    "amplitudes": LEVELS_INSIDE,
    "levels": LEVELS_INSIDE,
    "v_program": LEVELS_INSIDE,
    "v_erase": LEVELS_INSIDE,
    "v_max": LEVELS_INSIDE,
    "v_base": LEVELS_INSIDE,
    "v_start": LEVELS_INSIDE,
    "vg_start": f"{LEVELS_INSIDE} (a read sweep inside a pulse or stress span)",
    "vg_stop": f"{LEVELS_INSIDE} (a read sweep inside a pulse or stress span)",
    "vg_read": "the spot read level, not applied while the reads sweep a staircase (the example's read_kind)",
    "width": "a pulse width inside the width span: the summary shows the shortest and longest width",
    "sequence": f"{ORDER} (program then erase or erase then program)",
    "ac_sweep": f"{ORDER} (linear or logarithmic steps of the AC level up to the largest)",
    "bound": "an SPGU train bounded by its pulse count or by an output time of the same pulses",
    "irange": MEASUREMENT,
    "irange_a": MEASUREMENT,
    "vrange": MEASUREMENT,
    "integration": MEASUREMENT,
    "interval": MEASUREMENT,
    "average": MEASUREMENT,
    "meas_time": MEASUREMENT,
    "model": MEASUREMENT,
    "offset": MEASUREMENT,
    "leakage": MEASUREMENT,
    "operation": MEASUREMENT,
    "gate_mode": f"{MEASUREMENT} (the WGFMU operation mode)",
    "control": SEARCH,
    "i_bd": SEARCH,
    "i_crit_a": SEARCH,
    "limit_rel": SEARCH,
    "w_over_l": SEARCH,
    "edge": f"{TIMING} (transition times)",
    "t_edge": f"{TIMING} (transition times)",
    "settle": f"{TIMING} (a wait before a reading)",
    "read_settle": f"{TIMING} (a wait before a reading)",
    "first_read": f"{TIMING} (the first read time of a stress schedule; the stress, recovery and reads are shown)",
}
"""Parameters whose change may reach the instrument without changing the summary, with the reason. A parameter here
excuses only a change of what the summary does not show: ``test_a_plan_that_differs_never_shares_the_summary``
requires every change of a shown fact to change the summary, listed or not."""


# -- 1. The forms ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("seconds", "text"), [(5.04, "~5.04 s"), (5.0, "~5 s"), (0.50194, "~0.502 s"),
                                               (242.66, "~243 s"), (41.937, "~41.9 s"), (120.0, "~120 s"),
                                               (0.0, "~0 s"), (1234.5, "~1230 s")])
def test_the_duration_has_three_significant_digits(seconds: float, text: str) -> None:
    assert _about(seconds) == text


def test_a_synchronous_plan_shows_its_duration_and_points() -> None:
    _, ctx = context(duration_s=5.04)
    text = plan_summary(ctx.plan, [])
    assert text.endswith("| DUT nmos-generic | pins mosfet-4t | sim | ~5.04 s 101 pts")
    bigger = ctx.plan.model_copy(update={"estimate": ctx.plan.estimate.model_copy(update={"points": 1001,
                                                                                          "duration_s": 271.24})})
    assert plan_summary(bigger, []).endswith("| sim | ~271 s 1001 pts")
    none = ctx.plan.model_copy(update={"estimate": ctx.plan.estimate.model_copy(update={"points": 0})})
    assert plan_summary(none, []).endswith("| sim | ~5.04 s")


def test_an_asynchronous_plan_keeps_its_minutes_only() -> None:
    _, ctx = context(duration_s=540.0, mode="async")
    assert plan_summary(ctx.plan, []).endswith("| sim | async ~9 min")


def test_an_smu_pulse_list_shows_every_sign() -> None:
    """R1-2: levels -0.9 V and +0.5 V (one train, its extreme -0.9 V) read ``pulse 0->-0.9 V`` before."""
    train = v2.SMU_TRAIN.model_copy(update={"peak_v": -0.9, "levels": (-0.9, 0.5), "count": 1, "repeat": 2})
    text, _ = summarize(v2.smu_pulse([train]))
    assert "gate=SMU5(MPSMU) pulse 0->-0.9..0.5 V 1 ms x2 @100 Hz Icomp 1 mA |" in text
    single, _ = summarize(v2.smu_pulse([train.model_copy(update={"levels": ()})]))
    assert "pulse 0->-0.9 V 1 ms x2" in single and single != text


def test_a_pulse_train_with_levels_keeps_its_extreme_as_peak() -> None:
    with pytest.raises(ValueError, match="largest magnitude"):
        PulseTrain(base_v=0.0, peak_v=0.5, width_s=1e-3, period_s=1e-2, count=1, levels=(-0.9, 0.5))
    stored = v2.SMU_TRAIN.model_dump(mode="json")
    assert "levels" not in stored  # a one-level train stores as before (its plans keep their ids)


def test_a_current_source_shows_its_signed_levels() -> None:
    roles = {"force": {"function": "sweep_i", "measure": ["V"], "settings": {"i": "$icomp", "vcomp": "$v"}},
             "source": {"function": "ground", "allow_gndu": True}}
    texts = {}
    for name, (start, stop) in {"forward": (1e-6, 1e-2), "reverse": (-1e-6, -1e-2), "both": (-1e-2, 1e-2),
                                "inside": (-1e-3, 5e-3)}.items():
        entry = ChannelEnvelope(role="force", max_abs_v=2.0, max_abs_i=1e-2, function="sweep_i", i_start=start,
                                i_stop=stop)
        text, _ = summarize(context(rec=recipe(FORCE, roles=roles), pm=pin_map(name="force-1", force=5),
                                    du=wide_dut(), extra_envelope={5: entry}))
        texts[name] = text.split(" | ")[1]
    assert texts == {"forward": "force=SMU5(MPSMU) sweep I 1 uA..10 mA Vcomp 2 V",
                     "reverse": "force=SMU5(MPSMU) sweep I -1 uA..-10 mA Vcomp 2 V",
                     "both": "force=SMU5(MPSMU) sweep I -10 mA..10 mA Vcomp 2 V",
                     "inside": "force=SMU5(MPSMU) sweep I -1 mA..5 mA (max 10 mA) Vcomp 2 V"}
    with pytest.raises(ValueError, match="outside max_abs_i"):
        ChannelEnvelope(role="force", max_abs_v=2.0, max_abs_i=1e-3, function="bias_i", i_start=2e-3, i_stop=2e-3)


@pytest.mark.wgfmu
def test_a_wgfmu_pulse_channel_shows_levels_beyond_its_pulses() -> None:
    """A WGFMU channel that pulses and also holds a read level: a read beyond the pulses' span is shown (before, a
    read at -5 V hid behind ``pulse 0->-4..4 V``); a read inside the span adds nothing."""
    trains = [PulseTrain(base_v=0.0, peak_v=level, width_s=1e-6, period_s=1e-5, count=1) for level in (-4.0, 4.0)]
    envelope = PulseEnvelope(max_abs_v_dut=4.0, min_width_s=1e-6, max_width_s=1e-6, max_duty=0.1, max_count=1,
                             max_on_time_s=1e-6, max_short_circuit_a=0.0)
    for read, extra in ((-5.0, " levels -5..4 V"), (-0.5, "")):
        def edit(data: dict[str, Any], read: float = read) -> None:
            data["patterns"]["drive"]["vectors"] = [[1e-6, -4.0], [1e-6, 0.0], [1e-6, 4.0], [1e-6, read],
                                                    [1e-6, 0.0]]

        _, ctx = v2.wgfmu(mutate=edit, top_pulse=envelope, trains=trains, entry_v=max(4.0, abs(read)))
        top = next(part for part in plan_summary(ctx.plan, []).split(" | ")[1].split("; ") if part.startswith("top="))
        assert top == f"top=WGFMU1:201 via RSU201.OUT pulse 0->-4..4 V 1 us x2 @100 kHz{extra}"


@pytest.mark.spgu
def test_several_pulse_periods_show_their_frequency_span() -> None:
    trains = [v2.TRAIN.model_copy(update={"period_s": period, "count": 10}) for period in (1e-4, 1e-5, 2e-6)]
    text, _ = summarize(v2.spgu(trains))
    assert "pulse 0->4 V 1 us x30 @10 kHz..500 kHz SER 1 MOhm" in text
    one, _ = summarize(v2.spgu([v2.TRAIN]))
    assert "pulse 0->4 V 1 us x1000 @10 kHz SER 1 MOhm" in one


def test_channel_detail_stays_before_the_rule_ids() -> None:
    """A line too long only by its rule ids drops the ids (every reason stays) and keeps the channels' full form
    (before, the channels went compact first and lost the pulse frequency, the module types and ``SER``)."""
    findings = [RuleFinding(rule_id=rule, severity="confirm", message="m", source="s", reason=reason)
                for rule, reason in (
        ("R-REC-01", "first_hw_run"), ("R-PIN-02", "unverified_pin_map"), ("R-PULSE-03", "soft_pulse"),
        ("R-ROUTE-02", "unverified_topology"), ("R-ALWAYS-01", "destructive"))]
    cfg, ctx = v2.spgu()
    full = plan_summary(ctx.plan, findings)
    long_name = ctx.plan.model_copy(update={"binding": ctx.plan.binding.model_copy(update={"pin_map": "p" * 150})})
    text = plan_summary(long_name, findings)
    assert len(full) <= SUMMARY_MAX_CHARS < len(full) + 150
    channels = full.split(" | ")[1]
    assert f" | {channels} | " in text and "@10 kHz SER 1 MOhm" in channels
    assert text.endswith(" | " + ",".join(label for _, label in summary_flags(findings)))
    assert "R-REC-01 first_hw_run" in full and "R-REC-01" not in text
    del cfg


def summarize(cfg_ctx: tuple[Any, Any]) -> tuple[str, list[Any]]:
    cfg, ctx = cfg_ctx
    report = engine(cfg).evaluate(ctx, "plan")
    return plan_summary(ctx.plan, report.findings), report.findings


# -- 2. The property over every recipe example -------------------------------------------------------------------------


def perturbations(spec: ParamSpec, value: Any) -> list[tuple[str, Any]]:
    """Other valid-looking values of one parameter (the module docstring); the planner decides which plan."""
    if spec.type in ("float", "int") and isinstance(value, int | float) and not isinstance(value, bool):
        low, high = spec.range if spec.range is not None else (-math.inf, math.inf)

        def number(x: float) -> float:
            return round(x) if spec.type == "int" else x

        options = [("sign", -value), ("half", number(value / 2)), ("double", number(value * 2))] if value else []
        if spec.range is not None:
            far = high if abs(high - value) >= abs(low - value) else low
            options += [("far", number(far)), ("near", number(value + 0.25 * (far - value)))]
        elif not value:
            options.append(("one", number(1.0)))
        found: list[tuple[str, Any]] = []
        for label, other in options:
            if other != value and low <= other <= high and other not in [x for _, x in found]:
                found.append((label, other))
        return found
    if spec.type == "float_list" and isinstance(value, list) and value:
        extreme = max(value, key=abs)
        return [("first sign", [-value[0] if value[0] else 1.0, *value[1:]]),
                ("second level", [*value, -extreme if extreme else 0.5])]
    if spec.type == "enum":
        return [(f"choice {c}", c) for c in spec.choices or [] if c != value]
    if spec.type == "bool" and isinstance(value, bool):
        return [("not", not value)]
    return []


def _g(value: float) -> str:
    return f"{value:.4g}"


def _span(values: Any) -> list[str]:
    items = sorted(values)
    return [_g(items[0]), _g(items[-1])]


def shown_facts(plan: PlanRecord) -> dict[str, Any]:
    """What the summary claims to show (module docstring), in plain data."""
    sources = source_plan(plan.program)
    away: dict[int, set[float]] = {}
    for program in spgu_programs(plan.program):
        for channel in program.channels:
            away.setdefault(channel, set()).update(program.away_levels(channel))
    pulses = {}
    for channel, trains in sources.pulses.items():
        levels = away.get(channel) or {level for t in trains for level in t.pulse_levels}
        pulses[channel] = [_span(t.base_v for t in trains), _span(levels), _span(t.width_s for t in trains),
                           sum(t.total_pulses for t in trains), _span(1 / t.period_s for t in trains),
                           _span(t.load_ohm or 0.0 for t in trains)]
    waveform = {}
    if sources.waveform is not None:
        for channel in sources.waveform.channels:
            intervals = sources.waveform.intervals(channel)
            waveform[channel] = [_span(sources.waveform.levels(channel) or [0.0]), sources.waveform.points(channel),
                                 _g(min(intervals)) if intervals else None]
    per_train = {"max_duty", "max_on_time_s", "max_count"}  # per-train maxima: the spans and totals are shown
    channels = {}
    for channel, entry in plan.envelope.channels.items():
        data = entry.model_dump(mode="json", exclude={"pulse": per_train})
        if sources.trains(channel):  # a pulse channel's first and last level: base and pulse spans below
            data.pop("v_start", None)
            data.pop("v_stop", None)
        channels[channel] = data
    size = ([plan.mode, _about(plan.estimate.duration_s), plan.estimate.points] if plan.mode == "sync"
            else [plan.mode, round(plan.estimate.duration_s / 60)])
    return {"channels": channels, "routes": sorted(r.model_dump_json() for r in plan.envelope.routes),
            "binding": plan.binding.model_dump(mode="json"), "pulses": pulses, "waveform": waveform,
            "stress": {c: s.model_dump(mode="json") for c, s in sources.stress.items()},
            "schedule": None if sources.schedule is None else sources.schedule.model_dump(mode="json"), "size": size}


def instrument_content(plan: PlanRecord) -> str:
    """What reaches the instrument: FLEX preview, program, envelope, estimate, routes and settings."""
    return json.dumps({"flex": plan.flex_preview, "program": plan.program,
                       "envelope": plan.envelope.model_dump(mode="json"), "estimate": plan.estimate.model_dump(),
                       "routes": {k: [r.model_dump(mode="json") for r in v] for k, v in plan.routes_by_phase.items()},
                       "settings": None if plan.settings is None else plan.settings.model_dump(mode="json")},
                      sort_keys=True, default=str)


def plan_examples(recipe_id: str, tmp_path: Path, changes: dict[str, list[Any]] | None = None
                  ) -> tuple[tuple[str, PlanRecord], list[tuple[str, str, Any, str, PlanRecord]]]:
    """The summary and plan of ``recipe_id``'s example request and of every perturbation that plans:
    ``(parameter, label, value, summary, plan)``; ``changes`` replaces the perturbations by the values given."""
    recipe_ = REGISTRY.get(recipe_id)
    case = case_of(recipe_id).case
    world = make_visa_world(tmp_path)
    try:
        prepare(world, recipe_, case)
        service = world.service(world.bus(case["scenario"]))
        store = PlanStore(world.state_dir)
        request = dict(case["request"])
        params = dict(request.pop("params", None) or {})
        base = service.validate_plan(recipe_id=recipe_id, params=params, **request)
        assert base.plan_id is not None and base.summary is not None, base.message
        found = []
        for name, spec in recipe_.params.items():
            candidates = ([(f"value {v}", v) for v in changes.get(name, [])] if changes is not None
                          else perturbations(spec, params.get(name, spec.default)))
            for label, value in candidates:
                other = service.validate_plan(recipe_id=recipe_id, params={**params, name: value}, **request)
                if other.plan_id is not None and other.summary is not None:
                    found.append((name, label, value, other.summary, store.load(other.plan_id)))
        return (base.summary, store.load(base.plan_id)), found
    finally:
        world.close()


@pytest.mark.parametrize("recipe_id", RECIPES)
def test_a_plan_that_differs_never_shares_the_summary(recipe_id: str, tmp_path: Path) -> None:
    (summary, plan), others = plan_examples(recipe_id, tmp_path)
    params = case_of(recipe_id).case["request"].get("params") or {}
    perturbable = any(perturbations(spec, params.get(name, spec.default))
                      for name, spec in REGISTRY.get(recipe_id).params.items())
    assert others or not perturbable, f"{recipe_id}: no perturbation planned"
    facts, content = shown_facts(plan), instrument_content(plan)
    unshown, unlisted = [], []
    for name, label, value, text, other in others:
        if text != summary:
            continue
        if shown_facts(other) != facts:
            unshown.append(f"{name} ({label}: {value!r})")
        elif instrument_content(other) != content and name not in NOT_SHOWN:
            unlisted.append(f"{name} ({label}: {value!r})")
    assert not unshown, f"{recipe_id}: a shown fact changed but the summary did not: {unshown}\n{summary}"
    assert not unlisted, (f"{recipe_id}: the plan changed but the summary did not, parameter not in NOT_SHOWN: "
                          f"{unlisted}\n{summary}")


@pytest.mark.parametrize(("recipe_id", "changes", "expected"), [
    ("mosfet.idvg", {"vg_stop": [-3.0], "vg_points": [201, 1001], "hold_s": [1.0, 30.0], "delay_s": [0.01, 0.2],
                     "icomp_gate": [1e-5]},
     {"vg_stop": "sweep -1..-3 V", "vg_points": "201 pts", "hold_s": "~6.04 s", "delay_s": "~6.05 s",
      "icomp_gate": "Icomp 10 uA"}),
    ("basic.pulsed_spot", {"levels": [[-0.9], [-0.9, 0.5]]}, {"levels": "pulse 0->-0.9..0.5 V"}),
    ("mosfet.idvg_pulsed", {"vg_start": [-2.5]}, {"vg_start": "pulse 0->-2.5..3 V"}),
    ("reliability.bti_sms", {"stress_time": [60.0]}, {"stress_time": "stress 60 s"}),
])
def test_the_named_fields_change_the_summary(recipe_id: str, changes: dict[str, list[Any]],
                                             expected: dict[str, str], tmp_path: Path) -> None:
    """The fields review-v3 T07/T08 name (level sign, second level, points, step, hold, duration, compliance): every
    value given changes the summary; one of them shows the text expected."""
    (summary, _), others = plan_examples(recipe_id, tmp_path, changes)
    assert sorted({name for name, *_ in others}) == sorted(changes), "a value given did not plan"
    for name, _, value, text, _ in others:
        assert text != summary, f"{recipe_id}: {name}={value!r} kept the summary {summary}"
    for name, fragment in expected.items():
        assert any(fragment in text for n, _, _, text, _ in others if n == name), (name, fragment)
