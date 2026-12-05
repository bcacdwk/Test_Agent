"""The NVM schedule recipes (``fefet.switching_kinetics``, ``fefet.endurance``, ``fefet.retention``) on backend visa
with the selector wiring recorded: the gate routed to the PGU for every pulse or burst and back to the SMU for every
read, each route read back, cleanup verified per port, ``data.csv`` byte-identical to backend sim. Retention is the
exception the link clock makes: its read times are measured on each link's own clock (the host's on VISA, the virtual
one in the simulator), so it runs on ``fefet_lab`` without retention loss on both links (``retention_free``: the drain
current then does not depend on the elapsed time) and ``t_s`` is checked against each link's own measurements, every
other column byte for byte. The decay itself is tested on the simulator
(``tests/integration/test_retention_timing.py``)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from b1500_test_agent.analysis.dataset import DATA_FILE
from tests.support.fake_visa import LoopBus
from tests.support.pulse_read import AT_REST, retention_free
from tests.support.scenarios import load_scenario
from tests.support.selector_wiring import recorded_station
from tests.support.visa_world import (
    CLEANUP_VERIFY,
    VisaWorld,
    assert_confirmation,
    assert_selectors_restored,
    assert_visa_run,
    ok_commands,
    table_text,
    without_switch_traffic,
)
from tests.support.world import run_to_end, sim_data

pytestmark = pytest.mark.spgu

REQUEST = {"pin_map": "fefet-sel", "dut_profile": "fefet-lab"}
REASONS = ["unverified_pin_map", "unverified_topology"]
"""The confirmation reasons of every case besides the recipe status's (``STATUS_REASONS``)."""
NVM_CASES: list[dict[str, Any]] = [
    {"recipe_id": "fefet.switching_kinetics", "scenario": "fefet_lab",
     "request": {"params": {"amplitudes": [3.6, 4.4], "widths": [1e-8, 1e-7, 1e-6, 1e-5], "precycles": 100},
                 **REQUEST},
     "reasons": REASONS, "srp": 1 + 16, "reads": 17, "mm10": 0},
    {"recipe_id": "fefet.endurance", "scenario": "fefet_lab",
     "request": {"params": {"cycles": 1000, "reads_per_decade": 1, "cycle_period": 1e-4}, **REQUEST},
     "reasons": REASONS, "srp": 3 + 8, "reads": 9, "mm10": 0},
    {"recipe_id": "fefet.retention", "scenario": "fefet_lab",
     "request": {"params": {"retention_time": 100.0, "first_read": 1.0}, **REQUEST},
     "reasons": REASONS, "srp": 2, "reads": 15, "mm10": 14, "retention": True},
]
"""Small versions of the card examples (fewer points, cycles and seconds, retention from 1 s; the visa path is the
same)."""


@pytest.mark.parametrize("case", NVM_CASES, ids=[c["recipe_id"] for c in NVM_CASES])
def test_nvm_schedule_recipe_runs_confirmed_on_backend_visa(case: dict[str, Any], world: VisaWorld,
                                                            tmp_path: Path) -> None:
    world.write_local("station.yaml", recorded_station())
    retention = case.get("retention", False)
    scenario = load_scenario(case["scenario"])
    if retention:
        scenario = retention_free(scenario)
    bus = LoopBus(world.bus_dir, scenario, chunk_size=16)
    service = world.service(bus)
    validation, result = run_to_end(service, case)
    assert (validation.backend, validation.simulated) == ("visa", False)
    assert_confirmation(validation, case["recipe_id"], case["reasons"])
    run_id = assert_visa_run(world, bus, result, chunks=False)
    log = bus.instrument.command_log
    sent = ok_commands(log)
    cn = next(i for i, c in enumerate(sent) if c.startswith("CN"))
    assert sent.index("ERSSP 0,1") < cn and sent[sent.index("ERSSP 0,1") + 1] == "ERSSP? 0"
    assert sent.count("SRP") == case["srp"] and sent.count("ERSSP 0,2") == case["srp"]
    for start in [i for i, c in enumerate(sent) if c == "SRP"]:
        back = sent.index("ERSSP 0,1", start)  # every output ends before the gate returns to the SMU
        assert "XE" not in sent[start:back]
    assert sum(1 for c in sent if c.startswith("MM 10,")) == case["mm10"]
    assert "SPP" not in sent and without_switch_traffic(log)[-6:] == ["DZ", "CL", "ERRX?", *CLEANUP_VERIFY]
    assert_selectors_restored(log)
    folder = world.run_dir(run_id)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    facts = manifest["kind_result"]
    assert manifest["cleanup"]["verified"] == "lop" and facts["reads_done"] == case["reads"]
    assert {t: s for t, s in manifest["cleanup"]["switches_after"].items() if t.startswith("SEL")} == AT_REST
    assert facts["routes"].endswith("end rest SEL1.OUT1->open")
    assert all(session.closed for session in bus.sessions) and bus.lock_is_free()
    if retention:  # the simulator runs the same retention-free scenario, put over the committed one by name
        sim_data({**case, "config": {f"sim/scenarios/{scenario.name}.yaml": scenario.model_dump(mode="json")}},
                 tmp_path / "sim")
        assert_retention_matches_sim(folder, next((tmp_path / "sim").rglob("manifest.json")).parent)
    else:
        assert (folder / DATA_FILE).read_bytes() == sim_data(case, tmp_path / "sim")


# -- retention: visa against sim ---------------------------------------------------------------------------------------


def read_groups(table: pd.DataFrame) -> list[list[int]]:
    """Row labels of every retention read (cycle > 0) in table order: program reads 1..n, then erase reads 1..n."""
    timed = table[table["cycle"] != "0"]
    return [list(rows) for rows in timed.groupby(["cycle", "phase"], sort=False).groups.values()]


def measured_times(folder: Path) -> list[float]:
    """The run's measured read times (``read_t_s``), in read order."""
    facts = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))["kind_result"]
    return [float(t) for t in facts["read_t_s"].split(",")]


def assert_retention_matches_sim(visa: Path, sim: Path) -> None:
    """``fefet.retention`` on VISA against the simulator, both on the retention-free ``fefet_lab``.

    - Every column but ``t_s``: text-identical (the drain current does not depend on the elapsed time).
    - ``t_s``: on each link every row of read k carries that link's own measured time of read k (``read_t_s``), the
      reference read none, and the times rise within a phase. The links differ on purpose: the VISA link counts the
      host's clock, the simulator the virtual clock in which the reads take seconds.
    """
    visa_t, sim_t = table_text(visa), table_text(sim)
    assert list(visa_t.columns) == list(sim_t.columns) and len(visa_t) == len(sim_t) and "t_s" in sim_t
    pd.testing.assert_frame_equal(visa_t.drop(columns="t_s"), sim_t.drop(columns="t_s"))

    groups = read_groups(sim_t)
    assert groups == read_groups(visa_t)
    for table, folder in ((visa_t, visa), (sim_t, sim)):
        assert set(table.loc[table["cycle"] == "0", "t_s"]) == {""}  # the reference read has no time
        times = measured_times(folder)
        assert len(times) == len(groups)
        for rows, measured in zip(groups, times, strict=True):
            assert table.loc[rows, "t_s"].astype(float).tolist() == [measured] * len(rows)
        firsts = table.loc[[rows[0] for rows in groups]]
        for _, phase in firsts.groupby("phase", sort=False):
            assert phase["t_s"].astype(float).is_monotonic_increasing and phase["t_s"].nunique() == len(phase)
