"""``spgu.pulse_train`` and ``spgu.alwg_sequence`` through ``B1500Service`` and the real kind: the 4 V x 1 us x 1000
train on ``fefet_lab`` through SEL1.OUT1 (SER-divider level and count exact, selector at rest), SER 50 Ohm on the
high_z gate blocked, three-level and duration-bounded trains, ALWG, and the ``SPP`` fallback when ``SPST?`` sticks."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from b1500_test_agent.catalog import blocks
from b1500_test_agent.catalog.blocks import spgu_early_end, spgu_poll_s
from b1500_test_agent.catalog.kinds.pulse_read import PulseReadKind
from b1500_test_agent.catalog.kinds.pulse_sources import OpResult, SpguOp, SpguSourceKind
from b1500_test_agent.catalog.kinds.spgu_pulse import SpguPulseKind
from b1500_test_agent.models.spgu import spgu_programs
from b1500_test_agent.transport.sim.state import load_state_file, sim_state_file
from tests.support.pulse_read import BASE, pr_harness, pr_plan
from tests.support.safety_harness import Harness, HookTransport
from tests.support.selector_wiring import recorded_station, selector_states
from tests.support.spgu_pulse import ALWG, PULSE_TRAIN, compile_plan, pulse_harness
from tests.support.world import REPO_ROOT, World

pytestmark = pytest.mark.spgu

SCENARIO = "fefet_lab"
EXAMPLE_SUMMARY = ("spgu.pulse_train@1 | gate=SPGU1:101 via SEL1.OUT1 pulse 0->4 V 1 us x1000 @10 kHz SER 1 MOhm "
                   "Isc<=0.08 A residual | DUT fefet-lab | pins fefet-sel | sim | ~1.37 s | "
                   "R-PIN-02 unverified_pin_map, R-ROUTE-02 unverified_topology")
AT_REST = {"SEL1.OUT1": "open", "SEL1.OUT2": "open", "SEL2.OUT1": "open", "SEL2.OUT2": "open"}


def confirmed(world: World, request: dict[str, Any], **params: Any) -> tuple[Any, Any]:
    service = world.service()
    validation = service.validate_plan(**request, params=params)
    assert validation.ok and validation.tier == "needs_confirmation", validation.message
    return validation, service.run_confirmed_plan(validation.plan_id, summary=validation.summary)


def manifest(world: World, run_id: str) -> dict[str, Any]:
    folder = next(p for p in world.runs_dir.rglob(run_id) if p.is_dir())
    return json.loads((folder / "manifest.json").read_text(encoding="utf-8"))


def fefet_p(world: World) -> float:
    state = load_state_file(sim_state_file(world.state_dir, SCENARIO))
    return float(state.devices["dut"]["p"])


# -- spgu.pulse_train ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("recipe_id", ["spgu.pulse_train"])
def test_card_example_has_the_pulse_summary_and_needs_confirmation(recipe_id: str, world: World) -> None:
    world.use_scenario(SCENARIO)
    validation = world.service().validate_plan(**PULSE_TRAIN)
    assert validation.tier == "needs_confirmation"
    assert sorted(validation.confirm_reasons) == ["unverified_pin_map", "unverified_topology"]
    assert validation.summary == EXAMPLE_SUMMARY  # the pulse form, residual of the high_z gate


@pytest.mark.parametrize("recipe_id", ["spgu.pulse_train"])
def test_four_volt_train_runs_through_the_selector_and_ends_at_rest(recipe_id: str, world: World) -> None:
    """4 V x 1 us x 1000 on fefet_lab runs, selector at rest (verified)."""
    world.use_scenario(SCENARIO)  # the FeFET starts erased (p_init -1)
    validation, result = confirmed(world, PULSE_TRAIN)
    assert result.ok and result.outcome == "completed", result.message
    assert result.cleanup_verified == "sim_state" and result.backend == "sim" and result.simulated
    data = manifest(world, str(result.run_id))
    facts = data["kind_result"]
    assert (facts["mode"], facts["outputs"], facts["pulses_planned"], facts["spp_fallbacks"]) == ("pg", 1, 1000, 0)
    assert facts["output_s_planned"] == pytest.approx(0.1) and 0.1 <= facts["waited_s"] <= 0.2 + 1e-9
    assert {t: s for t, s in data["cleanup"]["switches_after"].items() if t.startswith("SEL")} == AT_REST
    assert data["confirmed_summary"] == validation.summary and not data["cleanup"]["latched_fault"]
    assert fefet_p(world) > 0.9  # the 4 V pulses reached the gate through the PGU path and programmed the FeFET
    routes = [e.data for e in world.audit_events()
              if e.ev == "checkpoint" and e.data and e.data.get("label") == "routes"]
    assert [(r["phase"], r["routes"]) for r in routes] == [("pulse", "SEL1.OUT1->pgu"), ("rest", "SEL1.OUT1->open")]
    sent = [r.command for r in world.sim_log(SCENARIO) if r.outcome == "ok"]
    assert sent.index("ERSSP 0,2") < sent.index("CN 101") < sent.index("SPUPD 101") < sent.index("SRP")
    assert sent.index("SRP") < sent.index("ERSSP 0,0") and "SPRM 1,1000" in sent and "SER 101,1000000" in sent
    assert "SPP" not in sent[:sent.index("ERSSP 0,0")]  # the count ended the train (SPST? 0), no fallback


@pytest.mark.parametrize("recipe_id", ["spgu.pulse_train"])
@pytest.mark.sim_truth("spgu.pulse_train")
def test_level_count_and_timing_follow_the_ser_model_exactly(recipe_id: str, tmp_path: Path) -> None:
    """The SPGU output target on the real kind: the open gate sees V_set (SER + 50) / SER, the output lasts
    count x period exactly, the FeFET switches, the selector port is back at rest."""
    plan = compile_plan(tmp_path / "plan", SCENARIO, PULSE_TRAIN)
    h = pulse_harness(tmp_path / "state", SCENARIO)
    with h.transaction(envelope=plan.envelope, intent="spgu.pulse_train") as tx:
        raw = SpguPulseKind().acquire(tx, plan)
    assert raw.ok and raw.kind_result["pulses_planned"] == 1000
    run = h.sim.instrument.spgu_runs[-1]
    record = run.channels[1]  # canonical channel of 101
    assert record.ser == 1e6 and record.max_set_v == 4.0
    assert record.delivered_v == pytest.approx(4.0 * (1e6 + 50) / 1e6, rel=1e-12)  # open-load level, exact
    assert run.end_s - run.start_s == pytest.approx(1000 * 1e-4, rel=1e-12)  # count x period, exact
    assert h.sim.instrument.circuit.devices["dut"].p > 0.9  # type: ignore[attr-defined]
    assert tx.cleanup is not None and tx.cleanup.verified == "sim_state" and selector_states(h.sim) == {
        0: 0, 1: 0, 2: 0, 3: 0}


@pytest.mark.parametrize("recipe_id", ["spgu.pulse_train"])
def test_ser_50_ohm_on_the_high_z_gate_is_blocked(recipe_id: str, world: World) -> None:
    """SER 50 Ohm on a high_z gate doubles the level at the open gate -> blocked (R-SPGU-01)."""
    world.use_scenario(SCENARIO)
    validation = world.service().validate_plan(**PULSE_TRAIN, params={"load_ohm": 50.0})
    assert validation.tier == "blocked"
    blocks = [f for f in validation.findings if f.severity == "block"]
    assert {f.rule_id for f in blocks} == {"R-SPGU-01"}
    assert any("high_z but SER is 50 Ohm" in f.message for f in blocks)
    assert any("open-load 8 V exceeds terminal gate's pulse limit 5 V" in f.message for f in blocks)
    assert "SER 50 Ohm Isc<=0.16 A residual" in str(validation.summary)
    assert not sim_state_file(world.state_dir, SCENARIO).exists()  # validation never touched the instrument


@pytest.mark.parametrize("recipe_id", ["spgu.pulse_train"])
def test_recorded_wiring_and_a_verified_pin_map_give_tier_ok(recipe_id: str, world: World) -> None:
    import yaml

    world.use_scenario(SCENARIO)
    world.write_config("station.yaml", recorded_station())
    pin_map = yaml.safe_load((REPO_ROOT / "config/pinmaps/fefet-sel.example.yaml").read_text(encoding="utf-8"))
    world.write_config("pinmaps/fefet-sel.yaml", {**pin_map, "certainty": "verified"})
    validation = world.service().validate_plan(**PULSE_TRAIN)
    assert validation.tier == "ok", validation.message
    soft = world.service().validate_plan(**PULSE_TRAIN, params={"count": 20000})
    assert soft.tier == "needs_confirmation" and soft.confirm_reasons == ["soft_pulse"]  # R-PULSE-03 count band


@pytest.mark.parametrize("recipe_id", ["spgu.pulse_train"])
def test_three_level_and_duration_bound(recipe_id: str, world: World) -> None:
    world.use_scenario(SCENARIO)
    validation, result = confirmed(world, PULSE_TRAIN, three_level=True, bound="duration", duration=0.05)
    assert "pulse 0->-4..4 V 2 us x500 @10 kHz SER 1 MOhm" in str(validation.summary)  # both levels; 2 windows
    assert result.ok and result.outcome == "completed", result.message
    sent = [r.command for r in world.sim_log(SCENARIO) if r.outcome == "ok"]
    assert {"SPM 101,3", "SPRM 2,0.05", "SPT 101,2,2E-06,1E-06,2E-08,2E-08", "SPV 101,2,0,-4"} <= set(sent)
    assert fefet_p(world) < -0.9  # source 2 (-4 V) follows source 1 in every period: erased at the end


# -- spgu.alwg_sequence ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("recipe_id", ["spgu.alwg_sequence"])
def test_alwg_card_example_runs_and_ends_at_rest(recipe_id: str, world: World) -> None:
    world.use_scenario(SCENARIO)
    validation, result = confirmed(world, ALWG)
    assert sorted(validation.confirm_reasons) == ["unverified_pin_map", "unverified_topology"]
    assert "pulse 0->-4..4 V 2.4 us x100 @44.64 kHz SER 1 MOhm Isc<=0.08 A residual" in str(validation.summary)
    assert result.ok and result.outcome == "completed", result.message
    data = manifest(world, str(result.run_id))
    assert data["kind_result"]["mode"] == "alwg" and data["kind_result"]["spp_fallbacks"] == 0
    assert {t: s for t, s in data["cleanup"]["switches_after"].items() if t.startswith("SEL")} == AT_REST
    sent = [r.command for r in world.sim_log(SCENARIO) if r.outcome == "ok"]
    assert "SIM 1" in sent and sent.index("ALS 26") < sent.index("SPUPD 101") < sent.index("SRP")
    assert fefet_p(world) < -0.9  # +4 V then -4 V each sequence: erased last


@pytest.mark.parametrize("recipe_id", ["spgu.alwg_sequence"])
@pytest.mark.sim_truth("spgu.alwg_sequence")
def test_alwg_sequences_and_levels_are_exact(recipe_id: str, tmp_path: Path) -> None:
    plan = compile_plan(tmp_path / "plan", SCENARIO, ALWG)
    program = spgu_programs(plan.program)[0]
    h = pulse_harness(tmp_path / "state", SCENARIO)
    with h.transaction(envelope=plan.envelope, intent="spgu.alwg_sequence") as tx:
        SpguPulseKind().acquire(tx, plan)
    run = h.sim.instrument.spgu_runs[-1]
    assert run.mode == "alwg" and run.channels[1].max_set_v == 4.0
    assert run.end_s - run.start_s == pytest.approx(program.output_time_s(), rel=1e-12)  # 100 sequences exactly
    assert program.output_time_s() == pytest.approx(100 * 22.4e-6, rel=1e-12)


@pytest.mark.parametrize("recipe_id", ["spgu.pulse_train"])
def test_fallback_sends_spp_and_the_cleanup_verifies(recipe_id: str, tmp_path: Path) -> None:
    """``SPST?`` stays 1 after the count (fault ``spgu_no_stop`` ignoring the first ``SPP``): the burst block polls the
    planned time plus the margin, sends ``SPP`` (ignored), the run fails because the output is still active, and the
    cleanup's ``SPP`` stops it (``SPST?`` 0 verified). The completed fallback path is ``tests/unit``."""
    from b1500_test_agent.driver.errors import DriverError
    from b1500_test_agent.models.sim import SpguNoStop

    plan = compile_plan(tmp_path / "plan", SCENARIO, PULSE_TRAIN, count=100)
    h = pulse_harness(tmp_path / "state", SCENARIO)
    h.sim.inject(SpguNoStop(spp_ignored=1))
    with pytest.raises(DriverError, match="did not stop"), h.transaction(envelope=plan.envelope, intent="t") as tx:
        SpguPulseKind().acquire(tx, plan)
    assert tx.cleanup is not None and tx.cleanup.verified == "sim_state" and not h.sim.instrument.spgu_output_active()
    marks = [e.data["label"] for e in h.events() if e.ev == "checkpoint" and e.data and "SPST? still 1" in str(e.data)]
    assert marks and "SPP" in marks[0]
    assert [r.mnemonic for r in h.log if r.outcome == "ok"].count("SPP") == 2  # the fallback, then the cleanup's


class EarlyEndHook(HookTransport):
    """The SPGU output ends at the first host wait after ``SRP`` without an instrument error: an ``SPP`` straight to
    the simulator, below the driver and the audit (a count that stops short)."""

    started = False

    def write(self, cmd: str) -> None:
        super().write(cmd)
        self.started = self.started or cmd == "SRP"

    def wait(self, seconds: float) -> None:
        if self.started:
            self.started = False
            self.inner.write("SPP")
        super().wait(seconds)


class QueryTimeHook(HookTransport):
    """Hardware timing: every ``SPST?`` query takes ``QUERY_S`` of instrument time (the bus round trip), which the
    driver's summed poll waits leave out."""

    QUERY_S = 0.05

    def query(self, cmd: str, *, timeout_s: float | None = None) -> str:
        if cmd == "SPST?":
            self.inner.wait(self.QUERY_S)
        return super().query(cmd, timeout_s=timeout_s)


def train_facts(tmp_path: Path, count: int, hook_type: type[HookTransport],
                prepare: Callable[[Harness], None] | None = None) -> tuple[dict[str, Any], str]:
    plan = compile_plan(tmp_path / "plan", SCENARIO, PULSE_TRAIN, count=count)
    h = pulse_harness(tmp_path / "state", SCENARIO, hook_type=hook_type)
    if prepare is not None:
        prepare(h)
    with h.transaction(envelope=plan.envelope, intent="spgu.pulse_train") as tx:
        raw = SpguPulseKind().acquire(tx, plan)
    assert raw.ok and tx.cleanup is not None and tx.cleanup.verified == "sim_state"
    return raw.kind_result, raw.message


@pytest.mark.parametrize("recipe_id", ["spgu.pulse_train"])
def test_a_train_ending_at_its_planned_time_is_not_early(recipe_id: str, tmp_path: Path) -> None:
    """10000 x 100 us = 1 s, polled every 0.1 s: SPST? reads 0 at the end of the count (PG p512 (4-194))."""
    facts, message = train_facts(tmp_path, 10_000, HookTransport)
    assert facts["pulses_planned"] == 10_000 and facts["early_ends"] == 0 and facts["waited_s"] >= 1.0 - 1e-9
    assert "early" not in message


@pytest.mark.parametrize("recipe_id", ["spgu.pulse_train"])
def test_a_train_ending_early_is_reported_in_the_facts(recipe_id: str, tmp_path: Path) -> None:
    """The 1 s output stops after one 0.1 s poll, well before 1 s - 2 polls: ``early_ends`` 1, named in the message."""
    facts, message = train_facts(tmp_path, 10_000, EarlyEndHook)
    assert facts["early_ends"] == 1 and facts["spp_fallbacks"] == 0
    assert facts["waited_s"] == pytest.approx(spgu_poll_s(1.0)) and "output(s) 1 ended early" in message


@pytest.mark.parametrize("recipe_id", ["spgu.pulse_train"])
def test_a_train_within_two_polls_is_never_early(recipe_id: str, tmp_path: Path) -> None:
    """1000 x 100 us = 0.1 s is within two 0.1 s polls: the same early stop is inside the polling granularity."""
    assert 1000 * 1e-4 <= 2 * spgu_poll_s(0.1)
    facts, message = train_facts(tmp_path, 1000, EarlyEndHook)
    assert facts["early_ends"] == 0 and "early" not in message


@pytest.mark.parametrize("recipe_id", ["spgu.pulse_train"])
def test_query_time_counts_in_the_wait_so_a_full_output_is_not_early(recipe_id: str, tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """The 1 s output with 0.05 s per SPST? query: SPST? reads 0 after seven 0.1 s polls (0.7 s, below 1 s - 2 polls),
    but the host clock (here the virtual clock, which the queries advance as on hardware) measures the full output."""

    def host_clock(h: Harness) -> None:
        monkeypatch.setattr(blocks, "time", SimpleNamespace(monotonic=lambda: h.sim.instrument.clock))

    facts, message = train_facts(tmp_path, 10_000, QueryTimeHook, host_clock)
    slept = 7 * spgu_poll_s(1.0)
    assert spgu_early_end(1.0, slept, spgu_poll_s(1.0))  # the summed poll waits alone would flag it
    assert facts["early_ends"] == 0 and "early" not in message
    assert facts["waited_s"] == pytest.approx(slept + 8 * QueryTimeHook.QUERY_S)


# -- pulse_read: the HV-SPGU source reports an early end -------------------------------------------------------------


@pytest.mark.parametrize("recipe_id", ["fefet.endurance"])
def test_an_endurance_burst_ending_early_is_flagged_by_the_spgu_source(recipe_id: str, tmp_path: Path,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """Every output stops after its first poll: only the 900-cycle burst (0.9 s, longer than three 0.1 s polls) is
    early; the single pulses and the 9- and 90-cycle bursts end within the polling granularity."""
    runs: list[tuple[SpguOp, OpResult]] = []
    run = SpguSourceKind.run

    def spy(self: SpguSourceKind, tx: Any, op: Any, programs: Any, **kwargs: Any) -> OpResult:
        result = run(self, tx, op, programs, **kwargs)
        runs.append((op, result))
        return result

    monkeypatch.setattr(SpguSourceKind, "run", spy)
    plan = pr_plan(tmp_path / "plan", {"recipe_id": recipe_id, **BASE}, cycles=1000, reads_per_decade=1,
                   cycle_period=1e-3, read_kind="spot")
    h = pr_harness(tmp_path / "state", hook_type=EarlyEndHook)
    with h.transaction(envelope=plan.envelope, intent=recipe_id) as tx:
        raw = PulseReadKind().acquire(tx, plan)
    assert raw.ok and tx.cleanup is not None and tx.cleanup.verified == "sim_state"
    early = [op.output_s for op, result in runs if result.early_end]
    assert early == [pytest.approx(0.9, abs=0.01)]
    assert all(r.early_end == (op.output_s > 3 * spgu_poll_s(op.output_s)) for op, r in runs)



def endurance_facts(tmp_path: Path, hook_type: type[HookTransport]) -> tuple[dict[str, Any], str]:
    plan = pr_plan(tmp_path / "plan", {"recipe_id": "fefet.endurance", **BASE}, cycles=1000, reads_per_decade=1,
                   cycle_period=1e-3, read_kind="spot")
    h = pr_harness(tmp_path / "state", hook_type=hook_type)
    with h.transaction(envelope=plan.envelope, intent="fefet.endurance") as tx:
        raw = PulseReadKind().acquire(tx, plan)
    assert raw.ok and tx.cleanup is not None and tx.cleanup.verified == "sim_state"
    return raw.kind_result, raw.message


def test_an_endurance_run_counts_and_names_its_early_output(tmp_path: Path) -> None:
    """The same early stop on every output: only the 900-cycle burst (cycles 101-1000) ends early; the facts count it
    and the message names it by the cycle it reaches and its phase."""
    facts, message = endurance_facts(tmp_path, EarlyEndHook)
    assert facts["early_ends"] == 1 and facts["spp_fallbacks"] == 0
    assert "output(s) cycle 1000 cycling ended early" in message


def test_an_endurance_run_ending_on_time_has_no_early_ends(tmp_path: Path) -> None:
    facts, message = endurance_facts(tmp_path, HookTransport)
    assert facts["early_ends"] == 0 and "ended early" not in message


# -- long trains: asynchronous, checkpointed, cancellable ------------------------------------------------------------


@pytest.mark.parametrize("recipe_id", ["spgu.pulse_train"])
def test_a_long_train_runs_async_with_a_checkpoint_every_ten_seconds(recipe_id: str, world: World) -> None:
    from tests.support.async_runs import progress_of

    world.use_scenario(SCENARIO)
    service = world.service(adapter="mcp")
    params = {"bound": "duration", "duration": 400.0, "v_peak": 3.0, "period": 1e-3}
    validation = service.validate_plan(**PULSE_TRAIN, params=params)
    assert validation.resolved is not None and validation.resolved.mode == "async"
    started = service.run_confirmed_plan(validation.plan_id or "", validation.summary or "")
    assert started.outcome == "running"
    final = service.follow_run(started.run_id or "")
    assert final is not None and final.outcome == "completed" and final.cleanup_verified == "sim_state", final
    progress = progress_of(world, final.run_id or "")
    assert progress is not None and (progress.done, progress.total, progress.state) == (40, 40, "completed")
    service.close()


@pytest.mark.parametrize("recipe_id", ["spgu.pulse_train"])
def test_a_long_train_cancels_at_a_checkpoint_and_the_cleanup_stops_it(recipe_id: str, world: World,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.support.async_runs import abort_at, progress_of

    world.use_scenario(SCENARIO)
    service = world.service(adapter="mcp")
    params = {"bound": "duration", "duration": 400.0, "v_peak": 3.0, "period": 1e-3}
    validation = service.validate_plan(**PULSE_TRAIN, params=params)
    abort_at(monkeypatch, world, 5)
    started = service.run_confirmed_plan(validation.plan_id or "", validation.summary or "")
    final = service.follow_run(started.run_id or "")
    assert final is not None and final.outcome == "cancelled" and final.cleanup_verified == "sim_state"
    progress = progress_of(world, final.run_id or "")
    assert progress is not None and (progress.done, progress.total) == (5, 40)
    sent = [r.mnemonic for r in world.sim_log(SCENARIO) if r.outcome == "ok"]
    assert sent[sent.index("SRP"):].count("SPP") == 1  # the cleanup stopped the running output (step 2)
    assert manifest(world, str(final.run_id))["cleanup"]["switches_after"]["SEL1.OUT1"] == "open"
    service.close()


@pytest.mark.parametrize("recipe_id", ["spgu.pulse_train"])
def test_a_gate_wired_directly_to_the_spgu_needs_no_route(recipe_id: str, world: World) -> None:
    world.use_scenario(SCENARIO)
    world.write_config("pinmaps/gate-101.yaml", {"description": "gate on SPGU 101 directly", "certainty": "verified",
                                                 "terminals": {"gate": 101}})
    validation = world.service().validate_plan(recipe_id=recipe_id, pin_map="gate-101", dut_profile="fefet-lab")
    assert validation.tier == "ok", validation.message  # verified pin map, no switch, inside every band
    assert validation.summary is not None and "gate=SPGU1:101 pulse 0->4 V" in validation.summary
    assert " via " not in validation.summary and "routes" not in validation.summary
