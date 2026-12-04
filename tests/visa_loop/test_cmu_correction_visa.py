"""The four MFCMU correction recipes on backend visa through the real ``VisaTransport``: confirmed run, ``LOP?``
positive control and cleanup on the MFCMU slot, the record in the correction store with ``*IDN?``, the 30 s ``ADJ?``
and ``CORR?`` within the kind's read timeouts, and a sequence on one bus that keeps the earlier corrections."""

from __future__ import annotations

import json
from typing import Any

import pytest

from b1500_test_agent.archive.corrections import CorrectionStore
from tests.support.visa_world import (
    CORRECTION_CASES,
    VisaWorld,
    assert_visa_run,
    run_case,
    status_reasons,
    with_load_standard,
)

pytestmark = pytest.mark.cmu

CMU = 7


def manifest(world: VisaWorld, run_id: str) -> dict[str, Any]:
    return json.loads((world.run_dir(run_id) / "manifest.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", CORRECTION_CASES, ids=[c["recipe_id"] for c in CORRECTION_CASES])
def test_correction_recipe_runs_confirmed_on_backend_visa(case: dict[str, Any], world: VisaWorld) -> None:
    with_load_standard(world)
    bus = world.bus(case["scenario"])
    service = world.service(bus)
    validation = service.validate_plan(recipe_id=case["recipe_id"], **case["request"])
    assert validation.backend == "visa" and not validation.simulated
    assert validation.tier == "needs_confirmation"
    assert {"physical_setup", "unverified_pin_map", *status_reasons(case["recipe_id"])} <= set(
        validation.confirm_reasons)

    result = run_case(service, case)
    run_id = assert_visa_run(world, bus, result, chunks=False)
    cleanup = manifest(world, run_id)["cleanup"]
    control = cleanup["positive_control"]
    assert control["ok"] is True and control["channels"] == [CMU] and control["codes"][str(CMU)] != "00"
    assert set(cleanup["outputs_after"].values()) == {"00"}

    records = CorrectionStore(world.state_dir).records("CMU1")
    assert len(records) == 1 and records[0].run_id == run_id
    assert records[0].idn == bus.instrument.scenario.idn and result.artifacts["corrections"].endswith("CMU1.json")
    sent = [r.mnemonic for r in bus.instrument.command_log if r.outcome == "ok"]
    measured = "ADJ?" if case["recipe_id"] == "cmu.phase_compensation" else "CORR?"
    assert measured in sent and "CORRST?" in sent[:sent.index("CN")]  # the live correction state before the run


def test_the_correction_sequence_on_one_bus_keeps_the_earlier_corrections(world: VisaWorld) -> None:
    with_load_standard(world)
    bus = world.bus("capacitor_100p")
    service = world.service(bus)
    results = [run_case(service, case) for case in CORRECTION_CASES]
    assert [r.outcome for r in results] == ["completed"] * 4, [r.message for r in results]
    setups = [manifest(world, r.run_id)["kind_result"].get("setup") for r in results]  # type: ignore[arg-type]
    assert setups == [None, "rewritten", "kept", "kept"]
    last = manifest(world, results[-1].run_id)["kind_result"]  # type: ignore[arg-type]
    assert (last["after_phase"], last["after_open"], last["after_short"], last["after_load"]) == (True,) * 4
    assert [r.kind for r in CorrectionStore(world.state_dir).records("CMU1")] == ["phase", "open", "short", "load"]
    status = service.station_status(refresh=True)
    assert status.corrections["CMU1"].startswith("fresh: phase")
