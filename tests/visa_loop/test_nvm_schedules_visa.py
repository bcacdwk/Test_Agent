"""The NVM schedule recipes (``fefet.switching_kinetics``, ``fefet.endurance``, ``fefet.retention``) on backend visa
with the selector wiring recorded: the gate routed to the PGU for every pulse or burst and back to the SMU for every
read, each route read back, cleanup verified per port, ``data.csv`` byte-identical to backend sim. Retention is the
exception the link clock makes: its read times are measured on each link's own clock (the host's on VISA, the virtual
one in the simulator) and its holds shrink by the elapsed time, so ``t_s`` and the drain current are checked against
each link's own measurements and a bound derived from the hold difference, every other column byte for byte."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from b1500_test_agent.analysis.dataset import DATA_FILE
from tests.support.pulse_read import AT_REST, fresh_fefet
from tests.support.scenarios import load_scenario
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
     "request": {"params": {"retention_time": 100.0}, **REQUEST},
     "reasons": REASONS, "srp": 2, "reads": 15, "mm10": 14, "retention": True},
]
"""Small versions of the card examples (fewer points, cycles and seconds; the visa path is the same)."""


@pytest.mark.parametrize("case", NVM_CASES, ids=[c["recipe_id"] for c in NVM_CASES])
def test_nvm_schedule_recipe_runs_confirmed_on_backend_visa(case: dict[str, Any], world: VisaWorld,
                                                            tmp_path: Path) -> None:
    world.write_local("station.yaml", recorded_station())
    bus = world.bus(case["scenario"], chunk_size=16)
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
    sim = sim_data(case, tmp_path / "sim")
    if case.get("retention"):
        assert_retention_matches_sim(folder, next((tmp_path / "sim").rglob("manifest.json")).parent)
    else:
        assert (folder / DATA_FILE).read_bytes() == sim


# -- retention: visa against sim ---------------------------------------------------------------------------------------

TIMED = ("t_s", "drain_I")
"""The retention columns that depend on elapsed time: the measured read time and the current of a decaying state."""
HOLD = re.compile(r"retention: hold (\S+) s before read (\d+) ")
DIGITS_REL = 1e-5
"""Two ASCII readings of six significant digits (FMT 1) differ by up to 2 x 5e-6 of their value from rounding alone."""


def table_text(folder: Path) -> pd.DataFrame:
    return pd.read_csv(folder / DATA_FILE, dtype=str, keep_default_na=False)


def read_groups(table: pd.DataFrame) -> list[list[int]]:
    """Row labels of every retention read (cycle > 0) in table order: program reads 1..n, then erase reads 1..n."""
    timed = table[table["cycle"] != "0"]
    return [list(rows) for rows in timed.groupby(["cycle", "phase"], sort=False).groups.values()]


def measured_times(folder: Path) -> list[float]:
    facts = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))["kind_result"]
    return [float(t) for t in facts["read_t_s"].split(",")]


def hold_seconds(folder: Path) -> list[tuple[int, float]]:
    """``(read, seconds)`` of every retention hold the run's audit marks, in order."""
    holds = []
    for line in (folder / "audit.jsonl").read_text(encoding="utf-8").splitlines():
        found = HOLD.match(str((json.loads(line).get("data") or {}).get("label", "")))
        if found:
            holds.append((int(found[2]), float(found[1])))
    return holds


def assert_retention_matches_sim(visa: Path, sim: Path) -> None:
    """``fefet.retention`` on VISA against the simulator.

    - Every column but ``TIMED``: text-identical.
    - ``t_s``: on each link every row of read k carries that link's own measured time of read k (``read_t_s``), the
      reference read none, and the times rise within a phase. The links differ on purpose: the VISA link counts the
      host's clock, the simulator the virtual clock in which the reads take seconds.
    - ``drain_I``: the device ages by the virtual time on both links, so they differ only by the holds: the VISA link
      measures little host time and holds the planned times, the simulator's holds shrink by the reads' durations. With
      ``delta_k`` the cumulative hold difference of a phase up to read k (from both audits, >= 0) and ``t_k`` the
      simulator's measured ``t_s`` (a lower bound of the device age at any row of read k), the written state
      ``P = P_w (1 - r log10(1 + t/t0))``, ``|P_w| <= 1`` and ``Vth = vth0 - k_v P`` give
      ``|dVth| <= k_v r log10((t0 + t_k + delta_k) / (t0 + t_k))``; the EKV channel current's ``|d ln I / d Vth|`` is at
      most ``1 / (n U_T)`` (subthreshold; less above threshold, with mobility loss and series resistance), so
      ``|I_visa - I_sim| <= expm1(dVth / (n U_T)) (|I| + 5 floor + leak) (1 + 5 rel) + DIGITS_REL |I|``: ``|I|`` the
      larger reading, the noise draws identical on both links (same seed and order: up to 5 sigma of the floor and of
      the relative noise), ``leak`` the gate leakage ``g |Vg - Vd|``, which needs no polarization. The decay also
      fixes the sign: a programmed state (P > 0) reads lower on VISA, an erased one higher.
    """
    visa_t, sim_t = table_text(visa), table_text(sim)
    assert list(visa_t.columns) == list(sim_t.columns) and len(visa_t) == len(sim_t) and set(TIMED) <= set(sim_t)
    exact = [c for c in sim_t.columns if c not in TIMED]
    pd.testing.assert_frame_equal(visa_t[exact], sim_t[exact])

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

    visa_holds, sim_holds = hold_seconds(visa), hold_seconds(sim)
    assert [k for k, _ in visa_holds] == [k for k, _ in sim_holds] and len(sim_holds) == len(groups)
    deltas, delta = [], 0.0
    for (k, held_visa), (_, held_sim) in zip(visa_holds, sim_holds, strict=True):
        assert held_visa >= held_sim  # the simulator's clock counts the reads, the host's barely moves in the loop
        delta = (0.0 if k == 1 else delta) + held_visa - held_sim
        deltas.append(delta)

    device, noise = fresh_fefet(), load_scenario("fefet_lab").noise
    p, floor = device.params, noise.floor_a["HRSMU"]
    n_ut = p.slope_factor * device.ut
    numbers = {name: table[["drain_I", "gate_read_V", "drain_V"]].astype(float) for name, table in
               (("visa", visa_t), ("sim", sim_t))}
    for rows, delta, t_k in zip(groups, deltas, measured_times(sim), strict=True):
        dvth = p.k_v * p.retention_rate * math.log10((p.retention_t0_s + t_k + delta) / (p.retention_t0_s + t_k))
        i_visa, i_sim = numbers["visa"].loc[rows, "drain_I"], numbers["sim"].loc[rows, "drain_I"]
        largest = np.maximum(i_visa.abs(), i_sim.abs())
        leak = p.gate_leak_s * (numbers["sim"].loc[rows, "gate_read_V"] - numbers["sim"].loc[rows, "drain_V"]).abs()
        digits = DIGITS_REL * largest
        bound = math.expm1(dvth / n_ut) * (largest + 5 * floor + leak) * (1 + 5 * noise.rel) + digits
        assert ((i_visa - i_sim).abs() <= bound).all(), (sim_t.loc[rows[0], ["cycle", "phase"]].tolist(), dvth)
        programmed = sim_t.loc[rows[0], "phase"] == "program"
        assert ((i_visa <= i_sim + digits) if programmed else (i_visa >= i_sim - digits)).all()
