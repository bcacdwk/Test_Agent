"""The consent summary keeps every confirm/block flag (``rules.tiers.plan_summary``).

A plan too long for the compact form with reasons-only flags gives up channel detail first (the last channels in role
order become ``+N ch``), then the routes no role uses (``+N routes``, channels that then fit come back); the head,
DUT, pin map, backend, run size and schedule stay. Only a line still too long then (names far longer than any shipped
one) is cut, and only before its flags (``...``). Lines that fit one of the first four forms are unchanged: their
exact forms are pinned in ``test_plan_summary.py``, ``test_plan_summary_v2.py`` and ``test_stress_summary.py``.
"""

from __future__ import annotations

import random
import re
from typing import get_args

import pytest

from b1500_test_agent.catalog.planner import Planner
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.models.common import ConfirmReason
from b1500_test_agent.models.plan import (
    ChannelEnvelope,
    PlanRecord,
    PlanRequest,
    PulseEnvelope,
    RuleFinding,
)
from b1500_test_agent.models.routing import Route
from b1500_test_agent.rules.tiers import SUMMARY_MAX_CHARS, _channel_parts, plan_summary, summary_flags
from tests.unit.helpers import REPO_ROOT
from tests.unit.rules_factory import T0, bundle, context, dut, engine, pin_map

PULSE = PulseEnvelope(max_abs_v_dut=8.0, min_width_s=1e-6, max_width_s=1e-3, max_duty=0.5, max_count=100000,
                      max_on_time_s=10.0, max_short_circuit_a=0.08)
TAIL = " | DUT nmos-generic | pins mosfet-4t | sim | ~1 s 101 pts | "
SOFT = RuleFinding(rule_id="R-LIM-03", severity="confirm", message="above soft", source="x", reason="soft_limit")
EVERY_FLAG = [
    *(RuleFinding(rule_id="R-LIM-03", severity="confirm", message="m", source="s", reason=reason)
      for reason in get_args(ConfirmReason)),
    RuleFinding(rule_id="R-LIM-02", severity="block", message="m", source="s"),
]
"""One finding per confirm reason plus a block: the longest set of reasons a summary can carry."""
SHORTENED = re.compile(r"(?:^|; | \| )\+\d+ ch(?: \||$)")


def word_lines(count: int) -> PlanRecord:
    """The base ``mosfet.idvg`` plan with ``count`` (at most 10) HV-SPGU channels in place of its own (the repro:
    ten of them, one per slot)."""
    _, ctx = context()
    channels = {101 + 100 * k: ChannelEnvelope(role=f"word_line_{k}", max_abs_v=8.0, max_abs_i=None, function="pgu",
                                               pulse=PULSE) for k in range(count)}
    return ctx.plan.model_copy(update={"envelope": ctx.plan.envelope.model_copy(update={"channels": channels})})


def with_routes(plan: PlanRecord, count: int) -> PlanRecord:
    routes = frozenset(Route(switch=f"RSU{n}", output="OUT", state="smu") for n in range(201, 201 + count))
    return plan.model_copy(update={"envelope": plan.envelope.model_copy(update={"routes": routes})})


def word_line_texts(count: int) -> str:
    """The compact texts of the first ``count`` word lines, as the summary writes them."""
    return "; ".join(f"word_line_{k}=ch{101 + 100 * k} pulse<=8V 1us..1ms x100000" for k in range(count))


def reasons(findings: list[RuleFinding]) -> str:
    """The reasons-only flag text: distinct labels in rule-table order."""
    return ",".join(dict.fromkeys(label for _, label in summary_flags(findings)))


def assert_bounded(text: str) -> None:
    assert len(text) <= SUMMARY_MAX_CHARS and text.isascii() and text.isprintable(), text


# -- The repro and the flags -----------------------------------------------------------------------------------------


@pytest.mark.spgu
def test_r5_ten_spgu_channels_keep_the_soft_limit_flag() -> None:
    """Ten SPGU channels with pulse envelopes overflow even the compact form: the line used to be cut at 400
    characters, losing ``soft_limit``; now four channels give way and the flag stays."""
    text = plan_summary(word_lines(10), [SOFT])
    assert text == f"mosfet.idvg@1 | {word_line_texts(6)}; +4 ch{TAIL}soft_limit"
    assert_bounded(text)


@pytest.mark.parametrize("flags", ["soft", "every"])
@pytest.mark.parametrize("count", range(1, 11))
def test_every_flag_survives_any_number_of_channels(count: int, flags: str) -> None:
    """Whatever the channel count: every flag's reason is present, the head and the tail are intact, and either
    every channel is named or the first ones in role order are, followed by ``+N ch`` for the rest."""
    findings = [SOFT] if flags == "soft" else EVERY_FLAG
    plan = word_lines(count)
    text = plan_summary(plan, findings)
    assert_bounded(text)
    assert text.startswith("mosfet.idvg@1 | ") and TAIL in text and not text.endswith("...")
    last = text.rsplit(" | ", 1)[1]
    assert all(label in last for _, label in summary_flags(findings))
    roles = sorted(f"word_line_{k}" for k in range(count))
    named = [role for role in roles if f"{role}=" in text]
    dropped = SHORTENED.search(text)
    if dropped is None:
        assert named == roles
    else:
        assert named == roles[:len(named)] and dropped.group(0).strip(" |;") == f"+{count - len(named)} ch"
        assert "; ".join(_channel_parts(plan, compact=True)[:len(named)]) in text


def test_the_flags_always_fit_beside_the_rest() -> None:
    """Why the flags never need cutting: every confirm reason and ``blocked``, joined, take about half the line, so
    the last-resort cut always leaves them room and still keeps the start of the line (the recipe id)."""
    assert SUMMARY_MAX_CHARS - len(f"... | {reasons(EVERY_FLAG)}") >= 150
    assert sorted(reasons(EVERY_FLAG).split(",")) == sorted([*get_args(ConfirmReason), "blocked"])


# -- What gives way, in which order ----------------------------------------------------------------------------------


def test_routes_give_way_after_the_channels_and_channels_come_back() -> None:
    text = plan_summary(with_routes(word_lines(10), 40), [SOFT])
    assert text == f"mosfet.idvg@1 | {word_line_texts(6)}; +4 ch | +40 routes{TAIL}soft_limit"
    text = plan_summary(with_routes(word_lines(0), 40), [SOFT])
    assert text == f"mosfet.idvg@1 | no outputs | +40 routes{TAIL}soft_limit"


@pytest.mark.smu
def test_mode_schedule_and_every_reason_stay_while_channels_give_way() -> None:
    """A BTI plan whose pin-map name leaves too little room for its channels keeps ``async``, the stress schedule
    and both reasons (the old cut dropped ``destructive`` and the schedule)."""
    registry = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)
    cfg = bundle(pin_maps=[pin_map(gate=4, drain=3)], duts=[dut()])
    request = PlanRequest.model_validate({
        "recipe_id": "reliability.bti_sms", "pin_map": "mosfet-4t", "dut_profile": "nmos-generic",
        "params": {"vg_stress": 2.0, "stress_time": 1800.0, "recovery_time": 600.0, "vg_recovery": -0.5}})
    record = Planner(registry, clock=lambda: T0).plan(request, cfg, engine(cfg))
    for length, channels in {200: "drain=SMU3 0.05V 1mA; +1 ch", 240: "+2 ch"}.items():
        name = "x" * length
        long_name = record.model_copy(update={"binding": record.binding.model_copy(update={"pin_map": name})})
        text = plan_summary(long_name, record.rules.findings)
        assert text == (f"reliability.bti_sms@1 | {channels} | DUT nmos-generic | pins {name} | sim | "
                        "async ~42 min | stress 30 min x11 reads, recovery 10 min x10 reads | long_run,destructive")
        assert_bounded(text)


def test_only_a_line_too_long_for_any_detail_is_cut_and_never_its_flags() -> None:
    plan = word_lines(3).model_copy(update={"recipe_id": "a." + "b" * 450})
    text = plan_summary(plan, EVERY_FLAG)
    assert len(text) == SUMMARY_MAX_CHARS and text.startswith("a.bbb")
    assert text.endswith(f"bbb... | {reasons(EVERY_FLAG)}")
    bare = plan_summary(plan, [])
    assert len(bare) == SUMMARY_MAX_CHARS and bare.endswith("bbb...")


# -- Determinism and storage -----------------------------------------------------------------------------------------


def test_a_shortened_line_is_deterministic_and_storable() -> None:
    plan = with_routes(word_lines(10), 5)
    text = plan_summary(plan, EVERY_FLAG)
    shuffled = list(EVERY_FLAG)
    random.Random(7).shuffle(shuffled)
    assert plan_summary(plan, shuffled) == text and SHORTENED.search(text)
    _, ctx = context()
    assert PlanRecord.model_validate({**ctx.plan.model_dump(), "summary": text}).summary == text
