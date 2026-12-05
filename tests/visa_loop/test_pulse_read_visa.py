"""The ``pulse_read`` recipes (and the test-only SMU pulse source ``generic.smu_pulse_read``) on backend visa with the
selector wiring recorded: the gate routed to the SMU for each read and to the PGU for each output, each route read
back, cleanup verified per port, ``data.csv`` byte-identical to backend sim."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.analysis.dataset import DATA_FILE
from b1500_test_agent.catalog.registry import RecipeRegistry
from tests.support.pulse_read import AT_REST, recipes_with_fixture
from tests.support.selector_wiring import recorded_station
from tests.support.visa_world import (
    CLEANUP_VERIFY,
    REPO_ROOT,
    VisaWorld,
    assert_confirmation,
    assert_selectors_restored,
    assert_visa_run,
    ok_commands,
    without_switch_traffic,
)
from tests.support.world import make_world, run_to_end

pytestmark = pytest.mark.spgu

REQUEST = {"pin_map": "fefet-sel", "dut_profile": "fefet-lab"}
PULSE_READ_CASES: list[dict[str, Any]] = [
    {"recipe_id": "fefet.pulse_write_read", "scenario": "fefet_lab", "request": {"params": {}, **REQUEST},
     "reasons": ["unverified_pin_map", "unverified_topology"], "pgu": 2, "reads": 3},
    {"recipe_id": "spgu.program_smu_read", "scenario": "fefet_lab", "request": {"params": {"cycles": 1}, **REQUEST},
     "reasons": ["adhoc_recipe", "unverified_pin_map", "unverified_topology"], "pgu": 2, "reads": 3},
    {"recipe_id": "generic.smu_pulse_read", "scenario": "fefet_lab", "request": {"params": {}, **REQUEST},
     "reasons": ["adhoc_recipe", "unverified_pin_map", "unverified_topology"], "pgu": 0, "reads": 3},
]
"""The card example requests (the generic recipe on one cycle) and the SMU pulse source request (a test-only draft
recipe: ``draft_recipe`` instead of ``first_hw_run``), with their confirmation reasons besides the recipe status's
(``STATUS_REASONS``)."""


def sim_data(case: dict[str, Any], tmp_path: Path) -> bytes:
    """``data.csv`` of the same request on backend sim (fixture recipes included)."""
    world = make_world(tmp_path)
    world.recipes = recipes_with_fixture(tmp_path)
    world.use_scenario(case["scenario"])
    service = world.service()
    try:
        _, result = run_to_end(service, case)
    finally:
        service.close()
    assert result.ok and result.backend == "sim", result.message
    folder = next(p for p in world.runs_dir.rglob(str(result.run_id)) if p.is_dir())
    return (folder / DATA_FILE).read_bytes()


@pytest.mark.parametrize("case", PULSE_READ_CASES, ids=[c["recipe_id"] for c in PULSE_READ_CASES])
def test_pulse_read_recipe_runs_confirmed_on_backend_visa(case: dict[str, Any], world: VisaWorld,
                                                          tmp_path: Path) -> None:
    world.write_local("station.yaml", recorded_station())
    bus = world.bus(case["scenario"], chunk_size=16)
    registry = RecipeRegistry.load(recipes_with_fixture(tmp_path / "recipes-root"), repo_root=REPO_ROOT)
    service = world.service(bus, registry=registry)
    validation, result = run_to_end(service, case)
    assert (validation.backend, validation.simulated) == ("visa", False)
    assert_confirmation(validation, case["recipe_id"], case["reasons"], registry)
    run_id = assert_visa_run(world, bus, result, chunks=False)
    log = bus.instrument.command_log
    sent = ok_commands(log)
    cn = next(i for i, c in enumerate(sent) if c.startswith("CN"))
    assert sent.index("ERSSP 0,1") < cn and sent[sent.index("ERSSP 0,1") + 1] == "ERSSP? 0"
    assert sent.count("ERSSP 0,2") == case["pgu"] and sent.count("SRP") == case["pgu"]
    for start in [i for i, c in enumerate(sent) if c == "SRP"]:
        back = sent.index("ERSSP 0,1", start)  # each output ends before the gate returns to the SMU for its read
        assert "XE" not in sent[start:back]
    assert "SPP" not in sent and sent.count("ERSSP 0,0") >= 1
    assert without_switch_traffic(log)[-6:] == ["DZ", "CL", "ERRX?", *CLEANUP_VERIFY]
    assert_selectors_restored(log)
    folder = world.run_dir(run_id)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    facts = manifest["kind_result"]
    assert manifest["cleanup"]["verified"] == "lop" and facts["reads_done"] == case["reads"]
    assert manifest["cleanup"]["positive_control"]["ok"] is True
    assert {t: s for t, s in manifest["cleanup"]["switches_after"].items() if t.startswith("SEL")} == AT_REST
    assert facts["routes"].endswith("end rest SEL1.OUT1->open")
    assert all(session.closed for session in bus.sessions) and bus.lock_is_free()
    assert (folder / DATA_FILE).read_bytes() == sim_data(case, tmp_path / "sim")
