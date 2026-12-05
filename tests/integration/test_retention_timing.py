"""Measured read times: the retention reads of ``pulse_read`` (``t0`` = the time after ``SRP`` returns plus the end of
the last pulse, which a long period does not move; ``t_s`` = the read's ``XE`` minus ``t0``; each read's duration
beside it; holds shortened so reads land on schedule; reads that start after the next read's planned time warned and
the largest lateness reported), the simulator's device clock following
its virtual clock, the slope on measured times against the model truth, and the measured recovery reads of
``stress_measure``. The WGFMU retention path keeps its planned holds and times
(``test_recipes_pund.py::test_wgfmu_retention_reads_follow_the_log_decay``)."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from b1500_test_agent.analysis import load_run, pulse_reads, vth_constant_current
from b1500_test_agent.analysis.common import line_fit
from b1500_test_agent.catalog.kinds.pulse_read import READ_DURATIONS_KEY, READ_TIMES_KEY, PulseReadKind, stored_program
from b1500_test_agent.catalog.kinds.stress_measure import RECOVERY_TIMES_KEY, StressMeasureKind, StressProgram
from b1500_test_agent.catalog.planner import Planner
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.driver import flex
from b1500_test_agent.driver.modules import SPGU_SPEC
from b1500_test_agent.models.plan import PlanRecord, PlanRequest
from b1500_test_agent.models.spgu import SpguPulseProgram
from b1500_test_agent.transport.sim.instrument import SimTransport
from b1500_test_agent.transport.sim.state import load_state_file, sim_state_file
from tests.support.async_runs import manifest_of
from tests.support.plans import T0, bundle, dut, engine, pin_map
from tests.support.pulse_read import BASE, SCENARIO, fresh_fefet, pr_harness, pr_plan
from tests.support.repo import REPO_ROOT
from tests.support.safety_harness import HookTransport, make_harness
from tests.support.scenarios import load_scenario, noiseless
from tests.support.world import World

pytestmark = pytest.mark.spgu

RETENTION = {"recipe_id": "fefet.retention", **BASE}
SER_GAIN = (1e6 + 50) / 1e6
"""Open-load gain of the 1 MOhm SER setting at the insulated gate (the level the FeFET sees)."""

HOST_S = 0.05
"""Tolerance for the host's own time between the link-clock sample and ``XE`` (real time, counted on the simulator's
virtual clock) and for the 10 ms hold grid."""


class Clocked(HookTransport):
    """Records the simulator's virtual clock when ``SRP`` and each read's ``XE`` are written (a read: an ``XE`` outside
    ``MM 10``), when each read's data have been read and when each hold block's data have been read (inside
    ``MM 10``)."""

    def __init__(self, inner: SimTransport) -> None:
        super().__init__(inner)
        self.mode = ""
        self.srp: list[float] = []
        self.reads: list[float] = []
        self.reads_done: list[float] = []
        self.holds_read: list[float] = []

    @property
    def clock(self) -> float:
        return float(self.inner.instrument.clock)  # type: ignore[attr-defined]

    def write(self, cmd: str) -> None:
        if cmd.startswith("MM "):
            self.mode = cmd
        elif cmd == "SRP":
            self.srp.append(self.clock)
        elif cmd == flex.XE and not self.mode.startswith("MM 10"):
            self.reads.append(self.clock)
        super().write(cmd)

    def read(self, *, timeout_s: float | None = None, scaled: bool = True) -> str:
        text = super().read(timeout_s=timeout_s, scaled=scaled)
        if self.mode.startswith("MM 10"):
            self.holds_read.append(self.clock)
        elif len(self.reads_done) < len(self.reads):
            self.reads_done.append(self.clock)
        return text


def harness_run(tmp_path: Path, **params: Any) -> tuple[Any, PlanRecord, Clocked]:
    """``fefet.retention`` (``params``) acquired in a transaction harness on ``fefet_lab``: raw, plan, the hook."""
    plan = pr_plan(tmp_path / "plan", RETENTION, **params)
    h = pr_harness(tmp_path / "state", hook_type=Clocked)
    with h.transaction(envelope=plan.envelope, intent="fefet.retention") as tx:
        raw = PulseReadKind().acquire(tx, plan)
    assert raw.ok and tx.cleanup is not None and tx.cleanup.verified == "sim_state"
    assert isinstance(h.hook, Clocked)
    return raw, plan, h.hook


def retention_times(raw: Any, plan: PlanRecord) -> tuple[list[float], list[float]]:
    """``(measured t_s, planned t_s)`` of the retention reads of the table, in read order."""
    table = PulseReadKind().to_table(raw, plan)
    assert table is not None
    firsts = table.groupby(["cycle", "phase"], sort=False)["t_s"].first()
    program, _ = stored_program(plan)
    measured = [float(t) for (cycle, _), t in firsts.items() if int(cycle) > 0]
    planned = [program.read_times[int(cycle) - 1] for (cycle, _) in firsts.index if int(cycle) > 0]
    return measured, planned


def write_end(plan: PlanRecord) -> float:
    """The end of the last pulse of the plan's first write, from the output start (``last_pulse_end_s``)."""
    _, programs = stored_program(plan)
    program = programs[0]
    assert isinstance(program, SpguPulseProgram)
    return program.last_pulse_end_s(SPGU_SPEC.edge_fraction)


# -- t0, t_s and the holds -------------------------------------------------------------------------------------------


def test_t_s_is_the_read_trigger_minus_the_write_end_not_the_planned_time(tmp_path: Path) -> None:
    """Dense early reads (from 20 ms, 5 per decade) cannot keep the schedule: each ``t_s`` is the virtual clock at its
    ``XE`` minus (the clock at ``SRP`` + the planned output time); most are far from their planned times."""
    raw, plan, hook = harness_run(tmp_path, retention_time=10.0, first_read=0.02, reads_per_decade=5,
                                  sequence="program")
    measured, planned = retention_times(raw, plan)
    t0 = hook.srp[0] + write_end(plan)
    triggers = hook.reads[1:]  # the reference read comes before the write
    assert len(measured) == len(triggers) == len(planned) == 15
    assert measured == pytest.approx([xe - t0 for xe in triggers], abs=HOST_S)
    assert sum(abs(m - p) > 1.0 for m, p in zip(measured, planned, strict=True)) >= 10
    assert raw.kind_result[READ_TIMES_KEY] == ",".join(f"{t:.6f}" for t in measured)


def test_a_long_period_does_not_move_t0_past_the_single_pulse(tmp_path: Path) -> None:
    """One 1 us pulse in a 1 s period: the output runs for the period (``SPST?`` 1 that long), but ``t0`` is the end of
    the pulse (``delay + width + trailing/0.8`` after ``SRP``), so the first ``t_s`` stays near ``first_read`` instead
    of losing the period."""
    raw, plan, hook = harness_run(tmp_path, retention_time=4.0, first_read=2.0, reads_per_decade=1, period=1.0,
                                  count=1, sequence="program")
    _, programs = stored_program(plan)
    assert programs[0].output_time_s() == pytest.approx(1.0)
    assert write_end(plan) == pytest.approx(1e-6 + 2e-8 / 0.8)
    measured, _ = retention_times(raw, plan)
    t0 = hook.srp[0] + write_end(plan)
    assert measured == pytest.approx([xe - t0 for xe in hook.reads[1:]], abs=HOST_S)
    assert measured[0] == pytest.approx(2.0, abs=HOST_S)


def test_each_read_reports_its_duration_beside_its_time(tmp_path: Path) -> None:
    """``read_duration_s`` holds one duration per ``read_t_s`` time, in the same order: the virtual clock when the
    read's data arrived less its ``XE``; the staircase reads last over a second, and each ends before the next one
    starts."""
    raw, plan, hook = harness_run(tmp_path, retention_time=40.0, first_read=10.0, reads_per_decade=3,
                                  sequence="program")
    measured, _ = retention_times(raw, plan)
    durations = [float(t) for t in raw.kind_result[READ_DURATIONS_KEY].split(",")]
    expected = [done - xe for xe, done in zip(hook.reads[1:], hook.reads_done[1:], strict=True)]
    assert len(durations) == len(measured) == 3
    assert durations == pytest.approx(expected, abs=HOST_S)
    assert all(d > 1.0 for d in durations)
    assert all(t + d < following for t, d, following in zip(measured, durations, measured[1:], strict=False))


def test_holds_shrink_so_the_reads_land_on_schedule(tmp_path: Path) -> None:
    """Reads 10 s apart and shorter than that: hold k = max(one hold block, planned - elapsed), so every read starts on
    its planned time, none is late, and the run holds less than planned (by the reads' durations)."""
    raw, plan, _ = harness_run(tmp_path, retention_time=40.0, first_read=10.0, reads_per_decade=3,
                               sequence="program")
    measured, planned = retention_times(raw, plan)
    assert planned == [10.0, 21.54, 40.0]
    assert measured == pytest.approx(planned, abs=HOST_S)
    facts = raw.kind_result
    assert facts["late_reads"] == 0 and abs(facts["read_lateness_max_s"]) < HOST_S
    held = facts["held_s"]
    assert isinstance(held, float) and held < planned[-1] - 2.0  # each of the first two reads lasts over a second
    assert "could not be kept" not in raw.message


def test_reads_after_the_next_planned_time_are_warned_with_the_largest_lateness(tmp_path: Path) -> None:
    raw, plan, _ = harness_run(tmp_path, retention_time=1.0, first_read=0.02, reads_per_decade=3, sequence="program")
    measured, planned = retention_times(raw, plan)
    late = [k for k in range(len(measured) - 1) if measured[k] > planned[k + 1]]
    facts = raw.kind_result
    assert facts["late_reads"] == len(late) >= 3
    lateness = max(m - p for m, p in zip(measured, planned, strict=True))
    assert facts["read_lateness_max_s"] == pytest.approx(lateness, abs=1e-6)
    assert f"{len(late)} retention read(s) started after the next read's planned time" in raw.message
    assert f"read 1 (program) at {measured[0]:g} s, after read 2's planned {planned[1]:g} s" in raw.message


def test_the_simulated_device_ages_with_the_virtual_clock(tmp_path: Path) -> None:
    """The FeFET's retention clock at the end is the virtual time since the write: reads (``sweep_stress``), holds and
    host waits all age it in a ``timing: instant`` scenario."""
    _, _, hook = harness_run(tmp_path, retention_time=5.0, first_read=0.1, reads_per_decade=2, sequence="program")
    state = load_state_file(sim_state_file(tmp_path / "state", SCENARIO))
    assert state is not None
    t_ret = float(state.devices["dut"]["t_ret"])
    assert t_ret == pytest.approx(hook.clock - hook.srp[0], abs=HOST_S)
    assert t_ret > hook.reads[-1] - hook.srp[0] + 1.0  # the last read itself aged it too


# -- sim truth --------------------------------------------------------------------------------------------------------


def read_vths(world: World, run_id: str) -> tuple[list[float], list[float]]:
    """``(t_s, Vth)`` of every retention read (constant current 100 nA)."""
    data = load_run(run_id, data_root=world.data)
    times, vths = [], []
    for read in pulse_reads(data, "test"):
        if read.state == "initial":
            continue
        found = vth_constant_current(data.subset(read.rows), x="gate_read_V", i_crit_a=1e-7)
        assert found.value is not None, found.error
        times.append(float(read.rows["t_s"].iloc[0]))
        vths.append(found.value)
    return times, vths


@pytest.mark.parametrize("recipe_id", ["fefet.retention"])
@pytest.mark.sim_truth("fefet.retention")
def test_the_slope_on_measured_times_matches_the_truth_and_planned_times_would_not(recipe_id: str,
                                                                                   world: World) -> None:
    """Reads every 12 % of time from 1 s cannot keep up early: the slope on the measured ``t_s`` (``retention_fit``,
    which names its time axis and warns about the late reads) stays within 10 % of the model's
    ``k_v P_w retention_rate``, while the same Vth values on the planned times miss it by more than 25 %."""
    world.use_scenario(SCENARIO)
    service = world.service()
    validation = service.validate_plan(recipe_id=recipe_id, pin_map=BASE["pin_map"], dut_profile=BASE["dut_profile"],
                                       params={"retention_time": 300.0, "first_read": 1.0, "reads_per_decade": 20,
                                               "sequence": "program"})
    assert validation.ok, validation.message
    result = service.run_confirmed_plan(validation.plan_id or "", summary=validation.summary or "")
    if result.outcome == "running":
        result = service.follow_run(result.run_id or "")
    assert result.ok and result.outcome == "completed", result.message
    device = fresh_fefet()
    truth = device.retention_slope(device.pulse_truth(4.0 * SER_GAIN, 1e-6, device.polarization_after(1.8)))
    found = {r.quantity: r for r in result.analyses}
    slope = found["retention_slope_program"]
    assert slope.value == pytest.approx(truth, rel=0.10)
    assert slope.method_record.params["time_axis"] == "measured time since the write's end (t_s)"
    assert any("started after the next read's planned time" in w for w in slope.warnings)
    times, vths = read_vths(world, str(result.run_id))
    manifest = manifest_of(world, str(result.run_id))
    assert manifest is not None
    planned = stored_program(manifest.plan)[0].read_times
    assert manifest.kind_result["late_reads"] > 10
    slope_planned, _, _ = line_fit(np.log10(np.array(planned)), np.array(vths))
    assert line_fit(np.log10(np.array(times)), np.array(vths))[0] == pytest.approx(truth, rel=0.10)
    assert not math.isclose(slope_planned, truth, rel_tol=0.25)
    service.close()


# -- stress_measure recovery reads -----------------------------------------------------------------------------------


def bti_plan() -> PlanRecord:
    """``reliability.bti_sms`` on ``nmos_bti`` (gate SMU4, drain SMU3): stress reads at 1, 10, 30 s, recovery reads
    planned at 1 and 10 s after the stress, one hold block per segment."""
    registry = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)
    cfg = bundle(pin_maps=[pin_map(gate=4, drain=3)], duts=[dut()])
    req = PlanRequest.model_validate({
        "recipe_id": "reliability.bti_sms", "pin_map": "mosfet-4t", "dut_profile": "nmos-generic",
        "params": {"vg_stress": 2.0, "stress_time": 30.0, "reads_per_decade": 1, "recovery_time": 10.0}})
    return Planner(registry, clock=lambda: T0).plan(req, cfg, engine(cfg))


def test_recovery_reads_get_the_measured_time_since_the_stress_ended(tmp_path: Path) -> None:
    """Stress reads and hold rows keep the cumulative hold time; each recovery read's ``t_s`` is the stress time plus
    its ``XE`` minus the end of the last stress hold, so the stress read and the recovery reads before it count."""
    plan = bti_plan()
    program = StressProgram.model_validate(plan.program)
    h = make_harness(tmp_path, noiseless(load_scenario("nmos_bti")), hook_type=Clocked)
    with h.transaction(envelope=plan.envelope, intent="reliability.bti_sms") as tx:
        raw = StressMeasureKind().acquire(tx, plan)
    assert raw.ok and tx.cleanup is not None and tx.cleanup.verified == "sim_state"
    hook = h.hook
    assert isinstance(hook, Clocked) and len(hook.reads) == 6 and len(hook.holds_read) == 5
    stress_end = hook.holds_read[2]  # holds: stress 1, 9, 20 s, then recovery 1, 9 s
    expected = [30.0 + xe - stress_end for xe in hook.reads[4:]]
    table = StressMeasureKind().to_table(raw, plan)
    reads = table[table["phase"] == "read"].groupby("cycle")["t_s"].first()
    assert list(reads.iloc[:4]) == [0.0, 1.0, 10.0, 30.0]
    assert list(reads.iloc[4:]) == pytest.approx(expected, abs=HOST_S)
    planned = [op.t_s for op in program.timeline() if program.recovery_read(op)]
    assert planned == [31.0, 40.0] and all(m > p + 1.0 for m, p in zip(reads.iloc[4:], planned, strict=True))
    holds = table[table["phase"] != "read"]
    assert list(holds["t_s"]) == [1.0, 10.0, 30.0, 31.0, 40.0]
    assert raw.kind_result[RECOVERY_TIMES_KEY] == ",".join(f"{t:.6f}" for t in reads.iloc[4:])
