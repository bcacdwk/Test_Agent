"""The SMU pulsed recipes on backend visa through the real ``VisaTransport``: the ``LOP?`` positive control right after
``CN``, the pulsed setup before ``XE`` in the PG example order, cleanup verified by ``LOP?``, chunked reads, and the
same ``data.csv`` bytes as on backend sim."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.analysis.dataset import DATA_FILE
from tests.support.visa_world import (
    CLEANUP_VERIFY,
    VisaWorld,
    assert_confirmation,
    assert_selectors_restored,
    assert_visa_run,
    without_switch_traffic,
)
from tests.support.world import run_to_end, sim_data

pytestmark = pytest.mark.smu

MOSFET = {"pin_map": "mosfet-4t", "dut_profile": "nmos-pulsed"}
RESISTOR = {"pin_map": "resistor-2t", "dut_profile": "resistor-pulsed"}
PULSED_CASES: list[dict[str, Any]] = [
    {"recipe_id": "mosfet.idvg_pulsed", "scenario": "nmos_selfheat", "chunk": 64, "triggers": 1,
     "setup": ["AIT", "MM", "CMM", "PT", "PWV", "WM"], "request": {"params": {"vd": 3.0}, **MOSFET}},
    {"recipe_id": "mosfet.idvd_pulsed", "scenario": "nmos_selfheat", "chunk": 64, "triggers": 5,
     "setup": ["AIT", "MM", "CMM", "PT", "WV", "PV", "WM"], "request": {"params": {}, **MOSFET}},
    {"recipe_id": "basic.pulsed_spot", "scenario": "resistor_100k", "chunk": 8, "triggers": 4,
     "setup": ["AIT", "MM", "CMM", "PT", "PV"], "request": {"params": {}, **RESISTOR}},
    {"recipe_id": "generic.smu_multi_pulsed", "scenario": "resistor_100k", "chunk": 64, "triggers": 1,
     "setup": ["AIT", "MCPT", "MCPNT", "MCPWS", "MCPWNX", "MM", "CMM", "WM"], "request": {"params": {}, **RESISTOR}},
]
"""The card example requests (``mosfet.idvg_pulsed`` at the card's ``vd`` 3 V) on their scenarios; the spot recipe
reads one element per trigger, so it uses 8-byte VISA chunks to keep the chunked path exercised."""


@pytest.mark.parametrize("case", PULSED_CASES, ids=[c["recipe_id"] for c in PULSED_CASES])
def test_pulsed_recipe_runs_on_backend_visa_with_cleanup_verified(case: dict[str, Any], world: VisaWorld,
                                                                  tmp_path: Path) -> None:
    bus = world.bus(case["scenario"], chunk_size=case["chunk"])
    service = world.service(bus)
    validation, result = run_to_end(service, case)
    assert (validation.backend, validation.simulated) == ("visa", False)
    assert_confirmation(validation, case["recipe_id"], ["adhoc_recipe"] if case["recipe_id"].startswith("generic.")
                        else [])
    run_id = assert_visa_run(world, bus, result)

    sent = without_switch_traffic(bus.instrument.command_log)
    # cleanup on the lab mainframe: SPST?, DZ, CL, drain, LOP? + SPST? verify; the declared selectors' rest and
    # verify traffic is checked by assert_selectors_restored
    assert_selectors_restored(bus.instrument.command_log)
    assert sent[-7:] == ["SPST?", "DZ", "CL", "ERRX?", *CLEANUP_VERIFY]
    cn = sent.index("CN")
    control = sent.index("LOP?", cn)
    assert sent[cn + 1:control] == ["ERRX?"] and not {"DV", "PV", "PWV", "MCPNX", "XE"} & set(sent[:control])
    first_xe = sent.index("XE")
    setup = [m for m in sent[control:first_xe] if m in set(case["setup"])]
    assert setup == case["setup"]  # the pulsed setup in the PG example order, before the first trigger
    assert sent.count("XE") == case["triggers"]
    folder = world.run_dir(run_id)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["cleanup"]["positive_control"]["ok"] is True
    assert manifest["kind_result"]["triggers_done"] == case["triggers"]
    assert {a.outcome for a in result.analyses} <= {"ok"}

    assert (folder / DATA_FILE).read_bytes() == sim_data(case, tmp_path / "sim")
