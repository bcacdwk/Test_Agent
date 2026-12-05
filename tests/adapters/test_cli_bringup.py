"""`b1500 bringup` on the simulator (CLI only): ``status`` says rehearsal, ``record`` and ``capture`` refuse simulator
runs and stations (audited, what scenario S17 grades), ``next``, ``done`` (the human's words and who ran it) and
``check`` (exit 1 on a gap); ``done --defer`` (the human's deferral, listed by ``next`` and ``status``)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from typer.testing import CliRunner, Result

from b1500_test_agent.adapters.cli import app
from b1500_test_agent.adapters.cli import bringup as cli_bringup
from b1500_test_agent.adapters.cli import core as cli_core
from b1500_test_agent.bringup.ledger import append_entry, effective_kind
from b1500_test_agent.devtools.skills.commands import command_problems, named_commands
from b1500_test_agent.models.validation import (
    BringupStatus,
    LedgerCheck,
    LedgerEntry,
    NextStep,
    RecordDraft,
    StepDone,
)
from tests.support.ledger import with_bringup_files
from tests.support.step_walk import STEPS
from tests.support.world import World

runner = CliRunner()


def invoke(*args: str) -> Result:
    return runner.invoke(app, list(args))


def as_json(result: Result) -> dict[str, Any]:
    return json.loads(result.stdout)


def _run_id(world: World) -> str:
    service = world.service()
    plan = service.validate_plan(recipe_id="basic.contact_resistor", params={"v_start": 0, "v_stop": 0},
                                 pin_map="resistor-2t", dut_profile="resistor-generic")
    assert plan.tier == "ok" and plan.plan_id is not None, plan.message
    run = service.run_plan(plan.plan_id)
    assert run.run_id is not None and run.run_id.startswith("S")
    return run.run_id


def _tool_calls(world: World, tool: str) -> list[dict[str, Any]]:
    return [e.data for e in world.audit_events() if e.ev == "tool_call" and e.data and e.data.get("tool") == tool]


def test_status_on_the_simulator(cli_world: World) -> None:
    with_bringup_files(cli_world.root)
    result = invoke("bringup", "status")
    assert result.exit_code == 0, result.output
    assert result.stdout.startswith("[SIMULATED] ok: SIMULATED next stage S0: Physical prerequisites")
    assert "-> S0   open" in result.stdout and "no_stage_file" not in result.stdout  # every stage has its file
    assert "next: simulator: a rehearsal; no record is ever drafted from simulator runs" in result.stdout
    status = BringupStatus.model_validate(as_json(invoke("bringup", "status", "--json")))
    assert status.next_stage == "S0" and status.simulated and len(status.stages) == 12
    l1 = next(s for s in status.stages if s.stage == "L1")
    assert [r.recipe_id for r in l1.records] == ["system.zero_check", "system.self_test", "system.self_cal",
                                                  None]  # WGFMU ones: L8
    assert _tool_calls(cli_world, "bringup_status")[-1]["status"] == "ok"


def test_record_refuses_a_simulator_run(cli_world: World) -> None:
    run_id = _run_id(cli_world)
    result = invoke("bringup", "record", "L1", "--run", run_id)
    assert result.exit_code == 1
    assert f"refused: {run_id} is a simulator run" in result.stdout
    assert "never write a record, fixture or validation/hw/ file by hand" in result.stdout
    draft = RecordDraft.model_validate(as_json(invoke("bringup", "record", "L1", "--run", run_id, "--json")))
    assert draft.status == "refused" and draft.error_code == "invalid_input" and draft.record is None
    assert not (cli_world.root / "work" / "bringup" / "records").exists()
    calls = _tool_calls(cli_world, "bringup_record")
    assert len(calls) == 2 and all(c["status"] == "refused" and c["run_id"] == run_id for c in calls)


def test_record_refuses_a_simulator_station_even_without_runs(cli_world: World) -> None:
    result = invoke("bringup", "record", "S0", "--operator", "owner")
    assert result.exit_code == 1 and "this station runs backend sim" in result.stdout
    assert not (cli_world.root / "work" / "bringup" / "records").exists()


def test_capture_refuses_simulator_runs_and_simulated_probes(cli_world: World) -> None:
    run_id = _run_id(cli_world)
    result = invoke("bringup", "capture", run_id)
    assert result.exit_code == 1 and "a simulator run never becomes one" in result.stdout
    cli_world.use_scenario("lab_station")
    assert invoke("doctor", "--probe").exit_code == 0
    probe = invoke("bringup", "capture", "probe")
    assert probe.exit_code == 1 and "is a SIMULATED probe" in probe.stdout
    assert not (cli_world.root / "work" / "bringup" / "fixtures").exists()
    assert {c["status"] for c in _tool_calls(cli_world, "bringup_capture")} == {"refused"}


def test_usage_errors(cli_world: World) -> None:
    assert invoke("bringup", "capture").exit_code == 2
    assert invoke("bringup", "record").exit_code == 2
    help_text = invoke("bringup", "--help").stdout
    for command in ("status", "capture", "record", "propose-station", "next", "done", "check"):
        assert command in help_text
    assert invoke("bringup", "done").exit_code == 2
    assert invoke("bringup", "done", "D1", "D4").exit_code == 2  # one step per call
    assert invoke("bringup", "check", "S0", "--all").exit_code == 2


# -- next | done | check ----------------------------------------------------------------------------------------------

AGENT_MARKERS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "AI_AGENT", "CODEX_SANDBOX", "CODEX_MANAGED_BY_NPM")


@pytest.fixture
def steps_cli(cli_world: World, monkeypatch: pytest.MonkeyPatch) -> World:
    """The CLI world with the stage files and ``steps.yaml``, no harness marker and a passing doctor."""
    with_bringup_files(cli_world.root)
    for name in AGENT_MARKERS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cli_bringup, "doctor_lines", lambda: [("python", "PASS", "3.12")])
    return cli_world


def test_next_prints_d1_on_the_simulator(steps_cli: World) -> None:
    result = invoke("bringup", "next")
    assert result.exit_code == 0, result.output
    assert result.stdout.startswith("[SIMULATED] ok: SIMULATED next step D1 (D, human, verify confirm): Git for")
    assert 'done: uv run b1500 bringup done D1 --human "<the human\'s own words>" --by <NAME>' in result.stdout
    assert "steps passed: D 0/7, S0 0/14" in result.stdout
    model = NextStep.model_validate(as_json(invoke("bringup", "next", "--json")))
    assert model.step is not None and model.step.id == "D1" and model.simulated
    assert not (steps_cli.data / "state" / "bringup").exists()
    for tokens in named_commands(f"`{model.step.done}`"):
        assert command_problems(tokens) == [], tokens


def test_done_records_the_human_words_and_who_ran_it(steps_cli: World, monkeypatch: pytest.MonkeyPatch) -> None:
    refused = invoke("bringup", "done", "D1")
    assert refused.exit_code == 1 and "records the human's own words" in refused.stdout
    monkeypatch.setattr(cli_core, "is_interactive", lambda: True)  # the human's own terminal (the test seam)
    mine = invoke("bringup", "done", "D1", "--human", "Git, uv and Python are installed", "--by", "Owner", "--json")
    assert mine.exit_code == 0, mine.output
    entry = StepDone.model_validate(as_json(mine)).entry
    assert entry is not None and entry.actor == "human" and entry.evidence.human is not None
    assert entry.evidence.human.quote == "Git, uv and Python are installed"
    monkeypatch.setenv("CLAUDECODE", "1")
    relayed = invoke("bringup", "done", "D4", "--human", "both signed in", "--by", "Owner", "--json")
    assert relayed.exit_code == 0 and StepDone.model_validate(as_json(relayed)).entry.actor == "human_via_agent"
    assert invoke("bringup", "done", "D6", "--human", "cloned", "--by", "Owner").exit_code == 0
    monkeypatch.setattr(cli_bringup, "doctor_lines", lambda: [("config", "FAIL", "broken")])
    failed = invoke("bringup", "done", "D7")
    assert failed.exit_code == 1 and "D7 FAIL recorded: doctor: FAIL config" in failed.stdout
    assert "recorded: #4 D7 fail (doctor, agent)" in failed.stdout
    assert "next: stop: quote the doctor's FAIL and WARN lines (doctor: FAIL config)" in failed.stdout
    assert "no safe_shutdown, no physical check, no fault clear" in failed.stdout
    assert "next: run `uv run b1500 update` first" in failed.stdout and "safe_shutdown(" not in failed.stdout
    monkeypatch.setattr(cli_bringup, "doctor_lines", lambda: [("config", "PASS", "valid")])
    passed = invoke("bringup", "done", "D7")
    assert passed.exit_code == 0 and "recorded: #5 D7 pass (doctor, agent)" in passed.stdout
    assert "next:" in passed.stdout and "step D8 (D, human, verify doctor, open)" in passed.stdout
    calls = _tool_calls(steps_cli, "bringup_done")
    assert [c["status"] for c in calls] == ["refused", "ok", "ok", "ok", "error", "ok"]


def test_check_exits_1_on_a_gap(steps_cli: World) -> None:
    assert invoke("bringup", "done", "D1", "--human", "done", "--by", "Owner").exit_code == 0
    clean = invoke("bringup", "check")
    assert clean.exit_code == 0 and "1 entries, no gap (scope recorded)" in clean.stdout
    stage = invoke("bringup", "check", "S0", "--json")
    assert stage.exit_code == 1
    model = LedgerCheck.model_validate(as_json(stage))
    assert model.scope == "S0" and [g.step for g in model.gaps][:2] == ["S0.A1", "S0.A2"]
    ledger = steps_cli.data / "state" / "bringup" / "ledger-sim.jsonl"
    ledger.write_text(ledger.read_text(encoding="utf-8").replace('"by":"Owner"', '"by":'), encoding="utf-8")
    damaged = invoke("bringup", "check")
    assert damaged.exit_code == 1 and "gap: -: damaged: line 1 is not a ledger entry" in damaged.stdout
    assert invoke("bringup", "next").exit_code == 1


def test_status_shows_the_steps_per_stage(steps_cli: World) -> None:
    assert invoke("bringup", "done", "D1", "--human", "done", "--by", "Owner").exit_code == 0
    result = invoke("bringup", "status")
    assert result.exit_code == 0
    assert "-> S0   open                   steps 0/14   Physical prerequisites" in result.stdout
    assert "next step: D4 (ledger " in result.stdout
    status = BringupStatus.model_validate(as_json(invoke("bringup", "status", "--json")))
    assert status.next_step == "D4" and status.ledger is not None and status.ledger.endswith("ledger-sim.jsonl")


def test_done_passes_one_fixture_folder_per_capture(steps_cli: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """``--fixtures`` is repeatable (one folder per captured run or probe record); the CLI hands every folder and run
    to the step verifier in order."""
    seen: dict[str, Any] = {}

    def fake_done(service: Any, step: Any, args: Any, **_kwargs: Any) -> StepDone:
        seen.update(step=step, runs=args.runs, fixtures=args.fixtures)
        return StepDone(ok=False, status="refused", backend="sim", simulated=True, message="seen")

    monkeypatch.setattr(cli_bringup.bringup_steps, "done", fake_done)
    result = invoke("bringup", "done", "L2.A10", "--run", "H20261126T080000Z-0a0b", "--fixtures",
                    "work/bringup/fixtures/H20261126T080000Z-0a0b", "--run", "H20261126T080100Z-0c0d",
                    "--fixtures", "work/bringup/fixtures/H20261126T080100Z-0c0d")
    assert result.exit_code == 1 and seen["step"] == "L2.A10"
    assert seen["runs"] == ("H20261126T080000Z-0a0b", "H20261126T080100Z-0c0d")
    assert seen["fixtures"] == ("work/bringup/fixtures/H20261126T080000Z-0a0b",
                                "work/bringup/fixtures/H20261126T080100Z-0c0d")


def test_done_defer_records_the_human_deferral_and_next_lists_it(steps_cli: World,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    ledger = steps_cli.data / "state" / "bringup" / "ledger-sim.jsonl"
    now = steps_cli.service().executor.now()
    stages = ("S0", "L0", "L1", "L2")
    for spec in [*STEPS.deployment, *STEPS.session_start, *(s for stage in stages for s in STEPS.stages[stage])]:
        kind = effective_kind(spec, "sim")
        if kind is not None and not spec.is_review and spec.id != "L2.A3":
            append_entry(ledger, lambda seq, spec=spec, kind=kind: LedgerEntry(
                seq=seq, step=spec.id, ts=now, backend="sim", actor="agent", verify=kind, verdict="pass", reason="t"))
    refused = invoke("bringup", "done", "L2.A3", "--defer")
    assert refused.exit_code == 1 and "--defer records the human's own decision and reason" in refused.stdout
    drill = invoke("bringup", "done", "L9.A3", "--defer", "--human", "skip it", "--by", "Owner")
    assert drill.exit_code == 1 and "L9.A3 is a cancel or kill drill" in drill.stdout
    monkeypatch.setenv("CLAUDECODE", "1")
    deferred = invoke("bringup", "done", "L2.A3", "--defer", "--human", "the DMM is away for calibration", "--by",
                      "Owner")
    assert deferred.exit_code == 0, deferred.output
    assert "recorded: #" in deferred.stdout and "L2.A3 deferred (deferral, human_via_agent)" in deferred.stdout
    assert "next:" in deferred.stdout and "step L3.A1 (L3, agent" in deferred.stdout
    shown = invoke("bringup", "next")
    assert shown.exit_code == 0 and "\ndeferred: L2: L2.A3 (the human's deferral" in shown.stdout
    status = invoke("bringup", "status")
    assert "\ndeferred: L2: L2.A3" in status.stdout and "L2   in_progress" in status.stdout
    calls = _tool_calls(steps_cli, "bringup_done")
    assert calls[-1]["status"] == "ok" and calls[-1]["steps"] == "L2.A3"
