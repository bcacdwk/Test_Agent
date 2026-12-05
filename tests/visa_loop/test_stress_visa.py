"""The stress-measure recipes on backend visa through the real ``VisaTransport``: one bus session around the whole
composite run (reads and instrument-timed holds), the positive control right after ``CN``, cleanup verified, chunked
reads, the same ``data.csv`` bytes as on backend sim. The exception is the time of a recovery read, measured on each
link's own clock (the host's on VISA, the virtual one in the simulator): those rows' ``t_s`` are checked against each
link's own measurements, every other cell byte for byte."""

from __future__ import annotations

import json
from itertools import pairwise
from pathlib import Path
from typing import Any

import pandas as pd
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

CHUNK = 256
SHORT = {"stress_time": 30.0, "reads_per_decade": 1}
BASE = {"pin_map": "mosfet-4t", "dut_profile": "nmos-generic"}
STRESS_CASES: list[dict[str, Any]] = [
    {"recipe_id": "reliability.bti_sms", "scenario": "nmos_bti", "reads": 6, "holds": 5, "recovery_reads": 2,
     "request": {"params": {"vg_stress": 2.0, **SHORT, "recovery_time": 10.0}, **BASE}},
    {"recipe_id": "igzo.bias_stress", "scenario": "igzo_transient", "reads": 12, "holds": 11,
     "request": {"params": {"vg_stress": 3.0, "stress_time": 30.0}, **BASE}},
    {"recipe_id": "reliability.hci", "scenario": "nmos_bti", "reads": 4, "holds": 3, "chunk": 16,
     "request": {"params": {"vg_stress": 1.2, "vd_stress": 2.5, **SHORT}, **BASE}},
    {"recipe_id": "reliability.silc", "scenario": "nmos_bti", "reads": 6, "holds": 7, "chunk": 16,
     "request": {"params": {"vg_stress": 2.8, "stress_time": 100.0, "reads_per_decade": 2}, **BASE}},
]
"""Card requests shortened to 30 s of stress (the BTI one with a recovery; IGZO keeps its 4 reads per decade from
0.1 s: the stretched-exponential fit needs 8 reads; SILC 100 s at 2 per decade: its exponent needs 3 reads with a
2 % change). The spot-read recipes use 16-byte VISA chunks (a spot block is one element per channel)."""


@pytest.mark.parametrize("case", STRESS_CASES, ids=[c["recipe_id"] for c in STRESS_CASES])
def test_stress_recipe_runs_on_backend_visa_with_cleanup_verified(case: dict[str, Any], world: VisaWorld,
                                                                  tmp_path: Path) -> None:
    bus = world.bus(case["scenario"], chunk_size=case.get("chunk", CHUNK))
    service = world.service(bus)
    validation, result = run_to_end(service, case)
    assert (validation.backend, validation.simulated) == ("visa", False)
    assert_confirmation(validation, case["recipe_id"], ["destructive"])
    run_id = assert_visa_run(world, bus, result, chunks=False)
    assert bus.stats.max_chunks > 1 and bus.stats.signed_errx > 0

    sent = without_switch_traffic(bus.instrument.command_log)
    # cleanup on the lab mainframe (SPGU in slot 1): SPST? (no SPP: inactive), DZ, CL, drain, LOP? + SPST? verify;
    # the declared selectors' rest/verify traffic is checked by assert_selectors_restored
    assert_selectors_restored(bus.instrument.command_log)
    assert sent[-7:] == ["SPST?", "DZ", "CL", "ERRX?", *CLEANUP_VERIFY] and "MT" in sent and "SPP" not in sent
    cn = sent.index("CN")
    assert sent.index("TSC") < cn  # time stamps off before the outputs: the read parsers expect none
    control = sent.index("LOP?", cn)
    assert sent[cn + 1:control] == ["ERRX?"] and not {"DV", "WV", "XE"} & set(sent[:control])
    assert sent.count("XE") >= case["reads"] + case["holds"]
    folder = world.run_dir(run_id)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["cleanup"]["positive_control"]["ok"] is True
    assert (manifest["kind_result"]["reads_done"], manifest["kind_result"]["holds_done"]) == (case["reads"],
                                                                                             case["holds"])
    assert {a.outcome for a in result.analyses} == {"ok"}

    sim = sim_data(case, tmp_path / "sim")
    if case.get("recovery_reads"):
        assert_recovery_matches_sim(folder, next((tmp_path / "sim").rglob("manifest.json")).parent,
                                    case["recovery_reads"])
    else:
        assert (folder / DATA_FILE).read_bytes() == sim


def table_text(folder: Path) -> pd.DataFrame:
    return pd.read_csv(folder / DATA_FILE, dtype=str, keep_default_na=False)


def assert_recovery_matches_sim(visa: Path, sim: Path, reads: int) -> None:
    """A stress-recovery run on VISA against the simulator. The holds stay as planned on both links, so the device
    sees the same virtual times and every cell is text-identical but the ``t_s`` of the ``reads`` recovery reads: the
    stress time plus the time since the stress ended, measured on each link's own clock (the host's on VISA, where the
    loop's instrument-timed holds and reads take little host time; the virtual clock in the simulator). On each link
    every row of recovery read k carries that link's own ``recovery_read_t_s[k]``, later than the end of the stress and
    rising; in the simulator also no earlier than the recovery hold before it (its clock counts the hold)."""
    visa_t, sim_t = table_text(visa), table_text(sim)
    assert list(visa_t.columns) == list(sim_t.columns) and len(visa_t) == len(sim_t)
    recovery_cycles = set(sim_t.loc[sim_t["phase"] == "recovery", "cycle"])
    measured = (sim_t["phase"] == "read") & sim_t["cycle"].isin(recovery_cycles)
    assert len(recovery_cycles) == reads and measured.equals(
        (visa_t["phase"] == "read") & visa_t["cycle"].isin(recovery_cycles))
    pd.testing.assert_frame_equal(visa_t.drop(columns="t_s"), sim_t.drop(columns="t_s"))
    pd.testing.assert_series_equal(visa_t.loc[~measured, "t_s"], sim_t.loc[~measured, "t_s"])

    stress_end = sim_t.loc[sim_t["phase"] == "stress", "t_s"].astype(float).max()
    for table, folder in ((visa_t, visa), (sim_t, sim)):
        facts = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))["kind_result"]
        times = [float(t) for t in facts["recovery_read_t_s"].split(",")]
        rows = table[measured]
        cycles = list(dict.fromkeys(rows["cycle"]))
        assert len(times) == len(cycles) == reads
        for cycle, t_s in zip(cycles, times, strict=True):
            found = rows.loc[rows["cycle"] == cycle, "t_s"].astype(float)
            assert len(found) > 0 and (found == t_s).all()
        assert stress_end < times[0] and all(a < b for a, b in pairwise(times))
    hold_ends = sim_t[sim_t["phase"] == "recovery"].groupby("cycle", sort=False)["t_s"].first().astype(float)
    sim_times = sim_t[measured].groupby("cycle", sort=False)["t_s"].first().astype(float)
    assert (sim_times >= hold_ends.loc[sim_times.index]).all()
