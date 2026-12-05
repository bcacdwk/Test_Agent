"""The ``spgu_pulse`` recipes on backend visa with the selector wiring recorded: the gate routed to the PGU, the SPGU
set up and started through the guard, ``SPST?`` polled to the end, the gate back to rest, cleanup verified per port;
charge pumping reads the bulk during every train and writes the same ``data.csv`` as backend sim."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.analysis.dataset import DATA_FILE
from tests.support.selector_wiring import recorded_station
from tests.support.visa_world import (
    CLEANUP_VERIFY,
    VisaWorld,
    assert_confirmation,
    assert_selectors_restored,
    assert_visa_run,
    ok_commands,
    without_switch_traffic,
)
from tests.support.world import run_to_end, sim_data

pytestmark = pytest.mark.spgu

PULSE_CASES: list[dict[str, Any]] = [
    {"recipe_id": "spgu.pulse_train", "scenario": "fefet_lab",
     "request": {"params": {}, "pin_map": "fefet-sel", "dut_profile": "fefet-lab"},
     "reasons": ["unverified_pin_map", "unverified_topology"]},
    {"recipe_id": "spgu.alwg_sequence", "scenario": "fefet_lab",
     "request": {"params": {}, "pin_map": "fefet-sel", "dut_profile": "fefet-lab"},
     "reasons": ["unverified_pin_map", "unverified_topology"]},
    {"recipe_id": "mosfet.charge_pumping", "scenario": "nmos_cv",
     "request": {"params": {"frequency": [1e4, 1e5, 1e6]}, "pin_map": "mosfet-cp", "dut_profile": "nmos-cv"},
     "reasons": ["soft_pulse", "unverified_pin_map", "unverified_topology"]},
]
"""The card example requests (charge pumping on three frequencies to keep the loop short) and their confirmation
reasons besides the recipe status's (``STATUS_REASONS``)."""


@pytest.mark.parametrize("case", PULSE_CASES, ids=[c["recipe_id"] for c in PULSE_CASES])
def test_pulse_recipe_runs_confirmed_on_backend_visa(case: dict[str, Any], world: VisaWorld, tmp_path: Path) -> None:
    station = recorded_station()
    world.write_local("station.yaml", station)
    bus = world.bus(case["scenario"], chunk_size=16)
    service = world.service(bus)
    validation, result = run_to_end(service, case)
    assert (validation.backend, validation.simulated) == ("visa", False)
    assert_confirmation(validation, case["recipe_id"], case["reasons"])
    run_id = assert_visa_run(world, bus, result, chunks=False)

    log = bus.instrument.command_log
    sent = ok_commands(log)
    route = sent.index("ERSSP 0,2")
    assert sent[route + 1] == "ERSSP? 0" and route < next(i for i, c in enumerate(sent) if c.startswith("CN"))
    assert sent.index("SRP") < len(sent) - 1 - sent[::-1].index("ERSSP 0,0")
    assert "SPP" not in sent  # every output ended at its count/duration (SPST? 0), nothing to stop at cleanup
    assert without_switch_traffic(log)[-6:] == ["DZ", "CL", "ERRX?", *CLEANUP_VERIFY]
    assert_selectors_restored(log)
    folder = world.run_dir(run_id)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["cleanup"]["verified"] == "lop" and manifest["kind_result"]["spp_fallbacks"] == 0
    assert {t: s for t, s in manifest["cleanup"]["switches_after"].items() if t.startswith("SEL")} == {
        "SEL1.OUT1": "open", "SEL1.OUT2": "open", "SEL2.OUT1": "open", "SEL2.OUT2": "open"}
    assert all(session.closed for session in bus.sessions) and bus.lock_is_free()
    if case["recipe_id"] == "mosfet.charge_pumping":
        assert sent.count("XE") == 3 and manifest["cleanup"]["positive_control"]["ok"] is True
        assert {a.quantity: a.outcome for a in result.analyses} == {"qcp": "ok", "icp_max": "ok"}
        assert (folder / DATA_FILE).read_bytes() == sim_data(case, tmp_path / "sim")
    else:
        assert "XE" not in sent and not (folder / DATA_FILE).exists()


def test_a_null_selector_input_blocks_the_pulse_plan_on_visa(world: VisaWorld) -> None:
    """The committed lab example leaves the selector inputs null: on hardware the gate's PGU path is unknown, so the
    plan is blocked (R-PIN-01) until the human records it at L7 (the simulator rehearses with its own cabling)."""
    bus = world.bus("fefet_lab")
    validation = world.service(bus).validate_plan(**{"recipe_id": "spgu.pulse_train", **PULSE_CASES[0]["request"]})
    assert validation.tier == "blocked"
    assert any(f.rule_id == "R-PIN-01" and "pgu input of SEL1.OUT1 is unknown (null)" in f.message
               for f in validation.findings)
    assert not [r for r in bus.instrument.command_log if r.mnemonic in ("SRP", "SPUPD", "ERSSP")]
