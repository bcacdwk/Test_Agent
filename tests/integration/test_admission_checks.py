"""Run admission checks that no test reached before (review-v3 T44, T52; reports R11 and R1, R5):

- E5: a plan expires ``plans.ttl_h`` after its validation whatever its stored ``expires_at`` says (that field lies
  outside the plan hash); the check of ``catalog/admission.py`` takes the earlier of the two;
- E6: a plan validated on the simulator never runs on hardware (``plan_stale``, nothing opened), refused by the
  admission check itself, not only by a rule that re-reads the configuration;
- R-IL-01 at run start, end to end: above a lowered ``interlock.required_above_v`` the pre-execute snapshot's
  interlock signals (``ERRX?`` 202, status byte bit 3) block the run with zero source commands;
- R-CORR-01 at run time (T52): a capacitance plan validated while its corrections were 7 h old ran 23.9 h later on
  corrections 30.9 h old (the age was measured from the plan's creation, so ``max_age_h`` 8 h became 8 + 24 h); it is
  now blocked before anything is sourced.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.models.results import PlanValidation
from b1500_test_agent.rules.builtin.cmu import CORRECTION_NEXT_STEP
from b1500_test_agent.service import B1500Service
from b1500_test_agent.transport.sim.instrument import SimInstrument
from tests.integration.helpers import IDVG, REPO_ROOT, World, plan, run
from tests.visa_loop.helpers import make_visa_world

REGISTRY = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)
CORRECTIONS = ("cmu.phase_compensation", "cmu.correction_open", "cmu.correction_short")
MOSCAP = {"recipe_id": "moscap.cv", "pin_map": "moscap-cmu", "dut_profile": "moscap-generic"}


def example(name: str) -> dict[str, Any]:
    return yaml.safe_load((REPO_ROOT / f"config/{name}.example.yaml").read_text(encoding="utf-8"))


def source_commands(world: World, scenario: str) -> list[str]:
    return [r.command for r in world.sim_log(scenario) if r.source]


# -- E5: the policy TTL bounds a stored plan ---------------------------------------------------------------------------


def test_a_stored_plan_expires_with_the_policy_ttl_whatever_its_expires_at(world: World) -> None:
    executor = world.executor()
    record = plan(executor)
    path = world.state_dir / "plans" / f"{record.plan_id}.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["expires_at"] = (record.created_at + timedelta(days=365)).isoformat()  # unhashed: the plan still loads
    path.write_text(json.dumps(stored), encoding="utf-8")
    assert run(executor, record.plan_id).outcome == "completed"
    world.clock.offset = timedelta(hours=24, minutes=1)  # policy.example: plans.ttl_h 24
    before = world.io_marker()
    result = run(executor, record.plan_id)
    assert (result.ok, result.status, result.error_code, result.outcome) == (False, "refused", "plan_expired",
                                                                             "refused")
    assert f"expired at {(record.created_at + timedelta(hours=24)).isoformat()}" in result.message
    assert world.io_marker() == before


# -- E6: a simulator plan never runs on hardware -----------------------------------------------------------------------


def test_a_plan_validated_on_the_simulator_never_runs_on_hardware(tmp_path: Path) -> None:
    world = make_visa_world(tmp_path)
    try:
        settings = yaml.safe_load((world.local / "settings.yaml").read_text(encoding="utf-8"))
        world.write_local("settings.yaml", {**settings, "backend": "sim"})
        simulator = B1500Service(paths=world.paths, registry=REGISTRY)
        world.services.append(simulator)
        validation = simulator.validate_plan(**IDVG)
        assert validation.ok and validation.plan_id is not None and validation.summary is not None
        assert (validation.tier, validation.backend) == ("ok", "sim")
        world.write_local("settings.yaml", settings)  # the same data folder, now on backend visa
        bus = world.bus("nmos_basic")
        service = world.service(bus, registry=REGISTRY)
        for result in (service.run_plan(validation.plan_id),
                       service.run_confirmed_plan(validation.plan_id, summary=validation.summary)):
            assert (result.ok, result.error_code, result.outcome, result.run_id) == (False, "plan_stale", "refused",
                                                                                     None)
            assert "was validated for backend sim, the configured backend is visa" in result.message
        assert (bus.stats.opens, bus.stats.locks, bus.stats.wgfmu_loads) == (0, 0, 0)
        assert not (world.data / "runs").exists()
    finally:
        world.close()


# -- R-IL-01 at run start ----------------------------------------------------------------------------------------------


def lowered_interlock(world: World, *, required_above_v: float) -> None:
    """The station records a working interlock and the policy needs it closed above ``required_above_v``."""
    station = example("station")
    station["interlock"] = {"available": True, "note": "test: wired and tested"}
    world.write_config("station.yaml", station)
    world.write_config("policy.yaml", {"interlock": {"required_above_v": required_above_v}})


@pytest.mark.parametrize("signal", ["errx 202", "status byte bit 3"])
def test_an_interlock_signal_at_run_start_blocks_above_the_threshold(world: World, signal: str,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """The simulated interlock circuit is open (``interlock_closed: false``) and the instrument reports a refusal
    pending since before the run (error 202 in the queue, or the bit-3 event not yet cleared by a serial poll): a
    3 V plan above a 2 V threshold is blocked by R-IL-01 at run start; the same plan below the default 42 V
    threshold runs."""
    if signal == "errx 202":
        world.use_faults("interlock_refused", [{"kind": "errx", "after_cmd": "UNT?", "code": 202, "nth": 1}])
        scenario, reported = "nmos_interlock_refused", "instrument error 202 (Interlock circuit must be closed.)"
    else:
        original = SimInstrument.__init__

        def pending_event(self: SimInstrument, *args: Any, **kwargs: Any) -> None:
            original(self, *args, **kwargs)
            self._interlock_event = True  # a >42 V request refused before this run, no serial poll since

        monkeypatch.setattr(SimInstrument, "__init__", pending_event)
        scenario, reported = "nmos_basic", "status byte bit 3 (interlock open: a request above the limit was refused)"
    lowered_interlock(world, required_above_v=2.0)
    executor = world.executor()
    record = plan(executor)
    assert record.tier == "ok" and record.envelope.max_abs_v == 3.0
    result = run(executor, record.plan_id)
    assert (result.ok, result.status, result.error_code, result.outcome) == \
        (False, "blocked", "blocked_by_rules", "refused"), result.message
    assert "R-IL-01 |V| 3 V above 2 V needs a closed interlock" in result.message and reported in result.message
    assert world.sim_log(scenario) and source_commands(world, scenario) == []
    manifest = json.loads((world.run_dirs()[0] / "manifest.json").read_text(encoding="utf-8"))
    pre = next(r for r in manifest["rules"] if r["phase"] == "pre_execute")
    assert [f["rule_id"] for f in pre["findings"] if f["severity"] == "block"] == ["R-IL-01"]

    lowered_interlock(world, required_above_v=42.0)
    if signal == "errx 202":
        world.use_faults("interlock_refused", [{"kind": "errx", "after_cmd": "UNT?", "code": 202, "nth": 1}])
    again = executor.plan(record.request)
    assert run(executor, again.plan_id).outcome == "completed"


# -- R-CORR-01 at run time ---------------------------------------------------------------------------------------------


def correct(service: B1500Service, pin_map: str) -> None:
    """Phase compensation, open and short with ``pin_map`` (the test stands in for the human at the probes)."""
    for name in CORRECTIONS:
        validation = service.validate_plan(recipe_id=name, pin_map=pin_map)
        assert validation.tier == "needs_confirmation" and validation.summary is not None, validation.message
        result = service.run_confirmed_plan(validation.plan_id, summary=validation.summary)  # type: ignore[arg-type]
        assert result.ok, result.message


def validate(service: B1500Service) -> PlanValidation:
    validation = service.validate_plan(**MOSCAP)
    assert validation.tier == "needs_confirmation" and validation.summary is not None, validation.message
    return validation


@pytest.mark.cmu
def test_corrections_too_old_at_run_time_block_the_run(world: World) -> None:
    world.use_scenario("moscap_basic")
    service = world.service()
    correct(service, "moscap-cmu")
    world.clock.offset = timedelta(hours=7)
    fresh = validate(service)
    assert "corr 7h" in fresh.summary  # type: ignore[operator]
    world.clock.offset = timedelta(hours=7.5)
    assert service.run_confirmed_plan(fresh.plan_id, summary=fresh.summary).outcome == "completed"  # type: ignore[arg-type]

    world.clock.offset = timedelta(hours=30.9)  # the plan is 23.9 h old: inside plans.ttl_h 24
    before = source_commands(world, "moscap_basic")
    result = service.run_confirmed_plan(fresh.plan_id, summary=fresh.summary)  # type: ignore[arg-type]
    assert (result.ok, result.status, result.error_code, result.outcome) == \
        (False, "blocked", "blocked_by_rules", "refused"), result.message
    assert "R-CORR-01" in result.message and "30.9 h old at run time (it was 7.0 h at validation)" in result.message
    assert CORRECTION_NEXT_STEP in result.next_steps
    assert source_commands(world, "moscap_basic") == before, "a blocked run sources nothing"
