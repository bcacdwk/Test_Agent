"""Measured slots after an automatic abort (``WM 2,1``): the dummy ``199.999E+99`` (PG p553 (4-235)) is accepted at its
programmed position in any status, channel or data type letters (channel ``Z`` = extraneous data, PG p54 (1-34)) and
stored as an empty cell with the status letter read (``is_dummy_any_letters`` in ``driver/parser.py``); an element with
a real value in the wrong letters still fails the table. Golden fixtures for the staircase and the pulsed row builders,
then whole visa-loop runs whose instrument writes channel ``Z`` into the dummy measurement elements (S-1)."""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from b1500_test_agent.analysis.dataset import DATA_FILE
from b1500_test_agent.catalog.kinds._smu_common import MeasureColumn
from b1500_test_agent.catalog.kinds.smu_pulsed import PulsedProgram, trigger_rows
from b1500_test_agent.catalog.kinds.smu_staircase import StaircaseProgram, staircase_rows
from b1500_test_agent.driver.b1500 import RawBlock, StaircaseSetup
from b1500_test_agent.driver.parser import parse_element, parse_fmt1
from b1500_test_agent.models.measurement import Integration
from b1500_test_agent.models.sim import ComplianceAt
from b1500_test_agent.service import ENV_SESSION_TAG
from tests.support.flex_fixtures import FIXTURE_DIR, load_fixture
from tests.support.visa_world import VisaWorld, make_visa_world
from tests.support.world import run_to_end
from tests.unit.test_catalog_pulsed import compile_recipe as compile_pulsed

pytestmark = pytest.mark.smu

STAIRCASE = load_fixture(FIXTURE_DIR / "fmt1_auto_abort_dummy_channel_z.txt")
PULSED = load_fixture(FIXTURE_DIR / "fmt1_pulsed_sweep_auto_abort_channel_z.txt")


def block_of(text: str) -> RawBlock:
    points = tuple(parse_fmt1(text))
    now = datetime.now(UTC)
    return RawBlock(raw=text, points=points, fmt=1, expected_points=len(points), xe_at=now, read_at=now,
                    duration_s=0.0)


def staircase_program() -> StaircaseProgram:
    """The program of the staircase fixture: ``MM 2,1``, ``WV 1,1,0,0,3,4,1E-03``, ``WM 2,1``, ``FMT 1,1``."""
    setup = StaircaseSetup(channel=1, start=0.0, stop=3.0, points=4, source="V", icomp=1e-3, measure=(1,),
                           operation={1: 1}, auto_abort=True, post="start")
    return StaircaseProgram(integration=Integration(adc="high_speed", mode="plc", n=1), enable=[1], sweep_role="anode",
                            sweep=setup, measure=[MeasureColumn(channel=1, role="anode", quantity="I")])


def pulsed_program() -> PulsedProgram:
    """The program of the pulsed fixture: ``mosfet.idvg_pulsed`` with four gate pulses (its command line)."""
    compiled = compile_pulsed("mosfet.idvg_pulsed", vd=3.0, vg_points=4)
    assert [c for c in compiled.flex_preview if c.startswith(("MM", "PWV", "WM"))] == [
        "MM 4,3", "PWV 4,1,0,0,0,3,4,0.0001", "WM 2,1"]
    return PulsedProgram.load(compiled.program)


def staircase_text(third: str, fourth: str = "VZI+199.999E+99") -> str:
    """A four-step staircase block (``FMT 1,1``) whose steps 3 and 4 hold ``third``/``fourth`` as measured data."""
    return (f"NAI+1.00000E-04,WAV+0.00000E+00,CAI+1.00000E-03,WAV+1.00000E+00,{third},VZV+199.999E+99,{fourth},"
            "VZV+199.999E+99")


# -- the predicate ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("element", "dummy"), [
    ("VZI+199.999E+99", True), ("NZV+199.999E+99", True), ("VAI+199.999E+99", True), ("CBZ+199.999E+99", True),
    ("WZV+199.999E+99", True), ("EAI+199.999E+99", True),
    ("VZI+1.00000E-03", False), ("NAI+1.00000E-04", False), ("WAV+1.00000E+00", False),
])
def test_is_dummy_any_letters_looks_at_the_value_only(element: str, dummy: bool) -> None:
    assert parse_element(element).is_dummy_any_letters is dummy


# -- the golden fixtures ---------------------------------------------------------------------------------------------


def test_staircase_rows_empty_the_channel_z_dummies_after_the_abort() -> None:
    rows = pd.DataFrame(staircase_rows(staircase_program(), block_of(STAIRCASE.body)))
    assert rows["step"].tolist() == [0, 1, 2, 3]
    assert rows["anode_I"].tolist()[:2] == [1e-4, 1e-3] and rows["anode_I"].iloc[2:].isna().all()
    assert rows["anode_I_status"].tolist() == ["N", "C", "V", "V"]
    assert rows["anode_V"].tolist()[:2] == [0.0, 1.0] and rows["anode_V"].iloc[2:].isna().all()


def test_pulsed_rows_empty_the_channel_z_dummies_after_the_abort() -> None:
    rows = pd.DataFrame(trigger_rows(pulsed_program(), 0, None, block_of(PULSED.body)))
    assert rows["step"].tolist() == [0, 1, 2, 3]
    assert rows["drain_I"].tolist()[:2] == [1e-6, 1e-3] and rows["drain_I"].iloc[2:].isna().all()
    assert rows["drain_I_status"].tolist() == ["N", "C", "V", "V"]
    assert rows["gate_V"].tolist()[:2] == [0.0, 1.0] and rows["gate_V"].iloc[2:].isna().all()


@pytest.mark.parametrize("element", ["NZI+199.999E+99", "VBI+199.999E+99", "VAV+199.999E+99", "WZI+199.999E+99",
                                     "CAZ+199.999E+99"])
def test_a_dummy_in_any_letters_is_an_empty_cell_with_the_letter_read(element: str) -> None:
    (row,) = staircase_rows(staircase_program(), block_of(staircase_text(element)))[2:3]
    assert math.isnan(float(row["anode_I"])) and row["anode_I_status"] == element[0]  # type: ignore[arg-type]


def test_a_dummy_in_its_own_letters_stays_as_read() -> None:
    rows = staircase_rows(staircase_program(), block_of(staircase_text("VAI+199.999E+99")))
    assert rows[2]["anode_I"] == pytest.approx(199.999e99) and rows[2]["anode_I_status"] == "V"


@pytest.mark.parametrize("element", ["NZI+1.00000E-03", "VBI+1.00000E-03", "NAV+1.00000E-03", "WAI+1.00000E-03"])
def test_a_real_value_in_the_wrong_letters_still_raises(element: str) -> None:
    with pytest.raises(ValueError, match="step 2: element"):
        staircase_rows(staircase_program(), block_of(staircase_text(element)))
    pulsed = PULSED.body.replace("VZI+199.999E+99", element.replace("A", "C").replace("B", "D"), 1)
    with pytest.raises(ValueError, match="step 2: element"):
        trigger_rows(pulsed_program(), 0, None, block_of(pulsed))


# -- whole runs on backend visa: the instrument writes channel Z into the dummy measurement elements -----------------

_DUMMY_MEASURED = re.compile(r"(^|,)V[A-Ja-j]([VI]\+199\.999E\+99)")
"""A dummy measurement element (status ``V``, a channel letter, ``V``/``I``); the simulator's source dummies carry
``W``/``E`` and are left alone."""


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[VisaWorld]:
    monkeypatch.delenv(ENV_SESSION_TAG, raising=False)
    w = make_visa_world(tmp_path)
    yield w
    w.close()


RUNS: list[dict[str, Any]] = [
    {"recipe_id": "basic.diode_iv", "scenario": "diode_basic", "fault": ComplianceAt(step=200, ch=3),
     "request": {"params": {}, "pin_map": "diode-2t", "dut_profile": "diode-generic"}, "measured": "anode_I"},
    {"recipe_id": "mosfet.idvg_pulsed", "scenario": "nmos_selfheat", "fault": ComplianceAt(step=40, ch=3),
     "request": {"params": {"vd": 3.0}, "pin_map": "mosfet-4t", "dut_profile": "nmos-pulsed"},
     "measured": "drain_I"},
]
"""A staircase and a pulsed sweep that end in an automatic abort: the compliance fault at ``fault.step``."""


@pytest.mark.parametrize("case", RUNS, ids=[c["recipe_id"] for c in RUNS])
def test_an_aborted_sweep_with_channel_z_dummies_is_not_failed(case: dict[str, Any], world: VisaWorld,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    bus = world.bus(case["scenario"], faults=[case["fault"]])
    plain = bus.quirks
    monkeypatch.setattr(bus, "quirks", lambda message: _DUMMY_MEASURED.sub(r"\1VZ\2", plain(message)))
    service = world.service(bus)
    _, result = run_to_end(service, {"recipe_id": case["recipe_id"], "request": case["request"]})
    assert result.ok and result.outcome == "completed_with_flags", result.message
    folder = world.run_dir(str(result.run_id))
    raw = "".join(p.read_text(encoding="utf-8") for p in sorted((folder / "raw").glob("block-*.txt")))
    assert ",VZI+199.999E+99" in raw  # the channel Z dummies reached the row builder
    table = pd.read_csv(folder / DATA_FILE)
    measured = table[case["measured"]]
    flagged = table[f"{case['measured']}_status"].eq("V")
    assert flagged.any() and measured[flagged].isna().all()  # every dummy after the abort: an empty cell
    assert measured[~flagged].notna().all() and (measured.dropna().abs() < 1).all()
