"""The ``wgfmu_waveform`` recipes on backend visa (WP10.4; per-recipe AC ``tests/visa_loop -k <recipe>``; blueprint v2
7.1 visa-loop, 8.1 ``visa_loop/``): the real ``VisaTransport`` over the visa-loop resource manager and the real
``WgfmuDll`` over the fake ABI (``LoopWgfmuLibrary``: ``SimWgfmu`` on the loop's instrument; its online calls fail
while any VISA session holds the exclusive lock, as the lab's VISA would).

Each recipe runs its card request (``WAVEFORM_CASES``) through ``B1500Service`` as on the lab PC: ``validate_plan`` asks
for ``unverified_topology`` (the example RSUs) and ``first_hw_run`` until the recipe is promoted, the confirmed run
completes with its cleanup verified on the hardware path (``LOP?`` and a complete WGFMU safe state), the library ran
only while the FLEX link's exclusive lock was released and the transaction locked again afterwards (ATV-14), every WGFMU
channel ends disconnected and idle, and the table equals the simulator backend's for the same request. The body-bias
case also switches an SMU on over FLEX inside the same transaction (``LOP?`` positive control before its level).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.analysis import load_run
from tests.support.visa_world import (
    VisaWorld,
    run_wgfmu_on_visa,
    sim_table,
    without_switch_traffic,
)

pytestmark = pytest.mark.wgfmu

MOSFET = {"pin_map": "mosfet-wgfmu", "dut_profile": "nmos-wgfmu"}
WAVEFORM_CASES: list[dict[str, Any]] = [
    {"recipe_id": "wgfmu.pulsed_iv", "scenario": "nmos_wgfmu", "request": {"params": {}, **MOSFET}, "rows": 21},
    {"recipe_id": "wgfmu.fast_iv", "scenario": "nmos_wgfmu", "request": {"params": {}, **MOSFET}, "rows": 200},
    {"recipe_id": "wgfmu.pulse_train", "scenario": "nmos_wgfmu",
     "request": {"params": {"count": 20, "samples": 3}, **MOSFET}, "rows": 60},
    {"recipe_id": "wgfmu.pulse_train", "scenario": "nmos_wgfmu",  # the gate in PG mode (WP11.2)
     "request": {"params": {"count": 20, "samples": 3, "gate_mode": "pg"}, **MOSFET}, "rows": 60},
    {"recipe_id": "wgfmu.custom_waveform", "scenario": "nmos_rtn", "request": {"params": {}, **MOSFET},
     "rows": 55200},
    {"recipe_id": "wgfmu.dc_spot", "scenario": "resistor_100k",
     "request": {"params": {}, "pin_map": "resistor-wgfmu", "dut_profile": "resistor-generic"}, "rows": 5},
    {"recipe_id": "wgfmu.rtn", "scenario": "nmos_rtn", "request": {"params": {"points": 20000}, **MOSFET},
     "rows": 20000},
    {"recipe_id": "wgfmu.lfn", "scenario": "nmos_rtn", "request": {"params": {"points": 150000}, **MOSFET},
     "rows": 150000},
]
"""The card example requests on their scenarios (the pulse train and the noise records shortened; the LFN record
still reads back in two 100,000-value chunks per channel through the real ``WgfmuDll``; WP10.5)."""
BODY_CASE: dict[str, Any] = {"recipe_id": "wgfmu.pulsed_iv", "scenario": "nmos_wgfmu", "rows": 5,
                             "request": {"params": {"vg_points": 5, "vb": -0.5}, "pin_map": "mosfet-wgfmu-body",
                                         "dut_profile": "nmos-wgfmu"}}


@pytest.mark.parametrize("case", WAVEFORM_CASES, ids=[c["recipe_id"] + ("-pg" if "gate_mode" in c["request"]["params"]
                                                                          else "") for c in WAVEFORM_CASES])
def test_waveform_recipe_runs_on_backend_visa_with_cleanup_verified(case: dict[str, Any], world: VisaWorld,
                                                                    tmp_path: Path,
                                                                    lock_state: list[tuple[str, bool]]) -> None:
    bus, result = run_wgfmu_on_visa(world, case, lock_state)
    sent = without_switch_traffic(bus.instrument.command_log)
    assert sent[-6:] == ["SPST?", "DZ", "CL", "ERRX?", "LOP?", "SPST?"] and "CN" not in sent  # WGFMU only
    names = [name for name, _ in lock_state]
    if case["recipe_id"] == "wgfmu.dc_spot":
        assert "WGFMU_dcforceVoltage" in names and "WGFMU_execute" not in names
    else:
        assert "WGFMU_execute" in names and names.count("WGFMU_getMeasureValues") >= 1
    if case["recipe_id"] == "wgfmu.lfn":  # the lab's layout: both channels measure, each read back in two chunks
        assert names.count("WGFMU_getMeasureValues") == 4
    visa = load_run(result.run_id or "", data_root=world.data).table
    assert len(visa) == case["rows"]
    assert visa.equals(sim_table(case, tmp_path / "sim"))  # same values as the simulator backend


def test_an_smu_body_bias_and_the_wgfmu_share_one_transaction_on_visa(world: VisaWorld, tmp_path: Path,
                                                                     lock_state: list[tuple[str, bool]]) -> None:
    bus, result = run_wgfmu_on_visa(world, BODY_CASE, lock_state)
    sent = without_switch_traffic(bus.instrument.command_log)
    cn = sent.index("CN")
    control = sent.index("LOP?", cn)
    assert sent[cn + 1:control] == ["ERRX?"] and "DV" not in sent[:control]  # positive control before the level
    manifest = json.loads((world.run_dir(result.run_id or "") / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["cleanup"]["positive_control"]["ok"] is True
    assert any("(flex_io)" in a for a in manifest["assumptions"])  # FLEX stays open, unlocked, for the bias
    assert load_run(result.run_id or "", data_root=world.data).table.equals(sim_table(BODY_CASE, tmp_path / "sim"))
