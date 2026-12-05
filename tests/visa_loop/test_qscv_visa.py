"""``moscap.qscv`` (kind ``smu_qscv``, MM 13) on backend visa through SCUU1 recorded present: ``SSP 7,3`` switches the
two SMUs on (never ``CN``), positive control and cleanup with ``LOP?`` and the SCUU read-back, the same ``data.csv`` as
on backend sim; the offset measurement also asks for ``physical_setup``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.analysis.dataset import DATA_FILE
from b1500_test_agent.models.station import channel_slot
from tests.support.visa_world import (
    CLEANUP_VERIFY,
    SWITCH_LEARN,
    SWITCH_MNEMONICS,
    VisaWorld,
    assert_visa_run,
    run_case,
    scuu_station,
    status_reasons,
)
from tests.support.world import sim_data

pytestmark = pytest.mark.cmu

CHUNK = 64
CASE: dict[str, Any] = {"recipe_id": "moscap.qscv", "scenario": "moscap_dit", "source": "card moscap-dit",
                        "request": {"params": {}, "pin_map": "moscap-scuu", "dut_profile": "moscap-generic"}}


@pytest.mark.parametrize("recipe_id", ["moscap.qscv"])  # so that ``-k moscap.qscv`` selects it
def test_qscv_completes_on_backend_visa_with_cleanup_verified(recipe_id: str, world: VisaWorld, tmp_path: Path) -> None:
    world.write_local("station.yaml", scuu_station())
    bus = world.bus(CASE["scenario"], chunk_size=CHUNK)
    service = world.service(bus)
    validation = service.validate_plan(recipe_id=CASE["recipe_id"], **CASE["request"])
    assert validation.backend == "visa" and not validation.simulated and validation.tier == "needs_confirmation"
    assert {"unverified_pin_map", "unverified_topology", *status_reasons(recipe_id)} <= set(
        validation.confirm_reasons)
    result = run_case(service, CASE)
    run_id = assert_visa_run(world, bus, result)

    manifest = json.loads((world.run_dir(run_id) / "manifest.json").read_text(encoding="utf-8"))
    cleanup = manifest["cleanup"]
    control = cleanup["positive_control"]
    assert control["ok"] is True and sorted(control["channels"]) == [5, 6]
    assert all(control["codes"][str(channel_slot(ch))] != "00" for ch in (5, 6))
    assert set(cleanup["outputs_after"].values()) == {"00"} and cleanup["verified"] == "lop"
    assert (cleanup["switches_after"]["SCUU1.OUT1"], cleanup["switches_after"]["SCUU1.OUT2"]) == ("smu", "smu")
    log = [r for r in bus.instrument.command_log if r.outcome == "ok" and r.mnemonic not in SWITCH_MNEMONICS
           and r.command not in SWITCH_LEARN]
    commands = [r.command for r in log]
    start = commands.index("SSP 7,3")
    run_part = [r.mnemonic for r in log][start:]
    assert run_part[:5] == ["SSP", "ERRX?", "LOP?", "DV", "MM"] and "XE" in run_part
    assert run_part[-6:] == ["DZ", "CL", "ERRX?", *CLEANUP_VERIFY] and "CN" not in run_part
    assert (world.run_dir(run_id) / DATA_FILE).read_bytes() == sim_data(CASE, tmp_path / "sim")


@pytest.mark.parametrize("recipe_id", ["moscap.qscv"])
def test_qscv_offset_measurement_on_backend_visa(recipe_id: str, world: VisaWorld) -> None:
    world.write_local("station.yaml", scuu_station())
    bus = world.bus(CASE["scenario"], chunk_size=CHUNK)
    service = world.service(bus)
    case = {**CASE, "request": {**CASE["request"], "params": {"offset": "measure"}}}
    validation = service.validate_plan(recipe_id=case["recipe_id"], **case["request"])
    assert "physical_setup" in validation.confirm_reasons
    assert_visa_run(world, bus, run_case(service, case), chunks=False)
    commands = [r.command for r in bus.instrument.command_log if r.outcome == "ok"]
    assert "QSZ 2" in commands and "XE" not in commands[commands.index("QSZ 2"):]
    assert bus.instrument.state.qscv_offsets  # stored in the instrument for a later offset: cancel
