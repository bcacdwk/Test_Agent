"""SPICE export (``analysis/spice.py``): each case's ``.lib``/``.sp`` equal the committed decks in
``tests/fixtures/spice/`` (regenerate after an intended change: ``uv run python -m tests.unit.test_spice_netlist
--write``), plus structural checks of the subcircuit, the series resistors, the level-1 card and the line length."""

from __future__ import annotations

import re
import sys
from typing import Any

import numpy as np
import pytest

from b1500_test_agent.analysis.model import CompactModel, export_spice_netlist
from b1500_test_agent.analysis.spice import MAX_LINE, SpiceExport
from tests.support.analysis_data import iv_table, run_of
from tests.support.repo import REPO_ROOT

pytestmark = pytest.mark.smu

GOLDENS = REPO_ROOT / "tests" / "fixtures" / "spice"
EKV = {"vt0": 0.42, "n": 1.3, "beta": 2.0e-3, "theta": 0.2, "lambda": 0.05, "rs": 20.0}
LEVEL1 = {"vto": 0.5, "beta": 1e-3, "lambda": 0.04}
CASES: dict[str, dict[str, Any]] = {
    "ekv-n-ngspice": {"model": "ekv", "params": EKV, "dialect": "ngspice"},
    "ekv-n-hspice": {"model": "ekv", "params": EKV, "dialect": "hspice"},
    "ekv-n-rs0-ngspice": {"model": "ekv", "params": {**EKV, "rs": 0.0}, "dialect": "ngspice"},
    "ekv-n-rs0-hspice": {"model": "ekv", "params": {**EKV, "rs": 0.0}, "dialect": "hspice"},
    "ekv-p-ngspice": {"model": "ekv", "params": {**EKV, "vt0": -0.42}, "dialect": "ngspice", "polarity": "p"},
    "ekv-p-hspice": {"model": "ekv", "params": {**EKV, "vt0": -0.42}, "dialect": "hspice", "polarity": "p"},
    "ekv-n-bulk-ngspice": {"model": "ekv", "params": EKV, "dialect": "ngspice", "bulk": -0.5},
    "level1-n-ngspice": {"model": "level1", "params": LEVEL1, "dialect": "ngspice"},
    "level1-n-geometry-ngspice": {"model": "level1", "params": LEVEL1, "dialect": "ngspice",
                                  "geometry": {"w_um": 10.0, "l_um": 2.0}},
    "level1-p-hspice": {"model": "level1", "params": {**LEVEL1, "vto": -0.5}, "dialect": "hspice", "polarity": "p"},
}


def output_run(model: CompactModel, *, bulk: float | None = None):
    """An Id-Vd family of ``model`` (Vd 0..2 V in 50 mV, three gate levels; mirrored for p), read 2 % high."""
    sign = 1.0 if model.polarity == "n" else -1.0
    vd = sign * np.round(np.linspace(0.0, 2.0, 41), 9)
    levels = [sign * v for v in (0.8, 1.2, 1.6)]
    gate, drain = np.repeat(levels, vd.size), np.tile(vd, len(levels))
    source = {"drain_V": drain, "gate_V": gate}
    if bulk is not None:
        source["bulk_V"] = np.full(drain.size, bulk)
    current = model.current(gate, drain, 0.0, None if bulk is None else bulk)
    return run_of(iv_table(source, {"drain_I": 1.02 * current + sign * 1e-12}), "mosfet.idvd", kind="smu_stepped")


def export(case: dict[str, Any]) -> SpiceExport:
    model = CompactModel(case["model"], case["params"], polarity=case.get("polarity", "n"))
    return export_spice_netlist(output_run(model, bulk=case.get("bulk")), model=case["model"], params=case["params"],
                                dialect=case["dialect"], **case.get("geometry", {}))


def texts(result: SpiceExport) -> dict[str, str]:
    return {item.suffix: item.text for item in result.files}


@pytest.mark.parametrize("name", list(CASES))
def test_export_matches_the_golden_decks(name: str) -> None:
    files = texts(export(CASES[name]))
    assert sorted(files) == [".lib", ".sp"]
    for suffix, text in files.items():
        assert text.encode("utf-8") == (GOLDENS / f"{name}{suffix}").read_bytes(), f"{name}{suffix}"


def test_the_goldens_are_exactly_the_cases() -> None:
    assert sorted(p.name for p in GOLDENS.iterdir()) == sorted(f"{n}{s}" for n in CASES for s in (".lib", ".sp"))


@pytest.mark.parametrize("name", list(CASES))
def test_deck_structure(name: str) -> None:
    case = CASES[name]
    files = texts(export(case))
    lib, netlist = files[".lib"].splitlines(), files[".sp"].splitlines()
    assert netlist[0].startswith(f"{case.get('polarity', 'n')}ch_{case['model']} reproduces run ")
    assert netlist[-2:] == [".print dc I(VD)", ".end"] and set(lib) <= set(netlist)
    assert all(len(line) <= MAX_LINE + 10 for line in netlist if not line.startswith("*"))
    assert ".dc VD 0 " in files[".sp"] and " VG " in next(line for line in netlist if line.startswith(".dc"))
    name_ = f"{case.get('polarity', 'n')}ch_{case['model']}"
    bulk = "b" if "bulk" in case else "s"
    if case["model"] == "ekv":
        assert f".subckt {name_} d g s b" in lib and lib[-1] == f".ends {name_}"
        assert f"X1 d g s {bulk} {name_}" in netlist and ("VB b 0 DC -0.5" in netlist) == ("bulk" in case)
        assert ("RD d di 20" in lib and "RS s si 20" in lib) == (case["params"]["rs"] > 0)
        assert any(line.startswith("B1 " if case["dialect"] == "ngspice" else "G1 ") for line in lib)


def test_level1_card_scales_kp_by_the_geometry() -> None:
    for name, w_over_l in (("level1-n-geometry-ngspice", 5.0), ("level1-n-ngspice", 1.0)):
        netlist = texts(export(CASES[name]))[".sp"]
        kp = float(re.search(r"\bKP=(\S+)", netlist).group(1))  # type: ignore[union-attr]
        assert kp * w_over_l == pytest.approx(LEVEL1["beta"])
        assert ("no geometry given: W = L = 1u" in netlist) == (w_over_l == 1.0)
    assert ".model pch_level1 PMOS (LEVEL=1 VTO=-0.5 " in texts(export(CASES["level1-p-hspice"]))[".lib"]


def test_fitted_export_says_so_and_keeps_the_structure() -> None:
    model = CompactModel("ekv", EKV)
    files = texts(export_spice_netlist(output_run(model), fit_rs=True))
    assert "fitted by compact_model_fit to this run" in files[".lib"]
    assert ".subckt nch_ekv d g s b" in files[".lib"] and "\nRD d di " in files[".lib"]
    assert files[".sp"].endswith(".print dc I(VD)\n.end\n")


def write_goldens() -> None:
    """Regenerate every golden deck from the current code (intended export changes only)."""
    GOLDENS.mkdir(parents=True, exist_ok=True)
    for name, case in CASES.items():
        for suffix, text in texts(export(case)).items():
            path = GOLDENS / f"{name}{suffix}"
            path.write_bytes(text.encode("utf-8"))
            print(f"wrote {path.relative_to(REPO_ROOT).as_posix()}")


if __name__ == "__main__":
    if sys.argv[1:] != ["--write"]:
        raise SystemExit("usage: python -m tests.unit.test_spice_netlist --write")
    write_goldens()
