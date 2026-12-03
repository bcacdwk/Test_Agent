"""The ``Source_data`` slot after an automatic abort (review-v3 T29, R2-4).

With ``FMT 1,1`` and ``WM 2`` (every staircase recipe) the instrument returns the dummy ``199.999E+99`` "for the data
after abort" (PG p553 (4-235)), the source value of each later step included, and the manual does not say which status
letter that element carries: Table 1-7 lists only ``W``/``E`` for source data (PG p52 (1-32)), Table 1-10 gives ``V``
to the dummy measurement data (p53 (1-33)). The decoder used to accept only ``W``/``E`` there, so a ``V`` turned the
normal end of a breakdown or leaky-device sweep into a failed run without ``data.csv``; and the dummy was stored as
``1.99999e+101`` in the source column. Now the slot accepts the dummy with ``V``, ``W`` or ``E`` and the table holds an
empty cell for it (``TODO(verify)[L3.A6]`` in ``driver/parser.py``).

The repros: the golden fixture ``fmt11_auto_abort_source_v.txt`` through the staircase and QSCV rows, and whole runs
on backend visa whose instrument puts ``V`` (or ``W``/``E``) on those elements (``LoopBus.abort_source_status``): each
``completed_with_flags`` with its ``data.csv`` and empty source cells. On the parent commit the ``V`` cases fail with
"the last element is not the sweep source value" and the ``W``/``E`` ones store ``1.99999e+101``.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from b1500_test_agent.analysis.dataset import DATA_FILE
from b1500_test_agent.catalog.kinds._smu_common import MeasureColumn
from b1500_test_agent.catalog.kinds.smu_qscv import QscvProgram, qscv_rows
from b1500_test_agent.catalog.kinds.smu_staircase import StaircaseProgram, staircase_rows
from b1500_test_agent.driver.b1500 import RawBlock, StaircaseSetup
from b1500_test_agent.driver.parser import MeasurementStatus, parse_element, parse_fmt1
from b1500_test_agent.models.measurement import Integration
from b1500_test_agent.models.sim import ComplianceAt
from b1500_test_agent.service import ENV_SESSION_TAG
from tests.support.flex_fixtures import FIXTURE_DIR, load_fixture
from tests.support.qscv import compile_recipe as compile_qscv
from tests.support.visa_world import VisaWorld, make_visa_world
from tests.support.world import run_to_end

pytestmark = pytest.mark.smu

FIXTURE = load_fixture(FIXTURE_DIR / "fmt11_auto_abort_source_v.txt")


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[VisaWorld]:
    monkeypatch.delenv(ENV_SESSION_TAG, raising=False)
    w = make_visa_world(tmp_path)
    yield w
    w.close()


def block_of(text: str) -> RawBlock:
    points = tuple(parse_fmt1(text))
    now = datetime.now(UTC)
    return RawBlock(raw=text, points=points, fmt=1, expected_points=len(points), xe_at=now, read_at=now,
                    duration_s=0.0)


# -- the element -----------------------------------------------------------------------------------------------------


def test_the_fixture_ends_with_dummy_source_elements_of_status_v() -> None:
    points = parse_fmt1(FIXTURE.body)
    sources = points[1::2]
    assert [str(p.status.value) for p in sources] == ["W", "W", "V", "V"]
    assert all(p.fills_source_slot for p in sources)
    assert [p.source_value for p in sources[:2]] == [0.0, 1.0]
    assert all(math.isnan(p.source_value) for p in sources[2:])


@pytest.mark.parametrize(("element", "fills"), [
    ("WAV+1.00000E+00", True), ("EAV+3.00000E+00", True),                 # source data (Table 1-7)
    ("VAV+199.999E+99", True), ("WAV+199.999E+99", True), ("EAV+199.999E+99", True),  # the dummy, any of the three
    ("VAI+1.00000E-03", False),                                            # over range with a value: not a source
    ("NAV+1.00000E+00", False), ("CAI+1.00000E-03", False), ("XAV+199.999E+99", False),
])
def test_what_fills_the_source_slot(element: str, fills: bool) -> None:
    point = parse_element(element)
    assert point.fills_source_slot is fills
    if fills:
        assert math.isnan(point.source_value) is point.invalid


# -- the kinds' rows -------------------------------------------------------------------------------------------------


def fixture_program() -> StaircaseProgram:
    """The program of the fixture's command line: ``MM 2,1``, ``WV 1,1,0,0,3,4,1E-03``, ``WM 2,1``, ``FMT 1,1``."""
    setup = StaircaseSetup(channel=1, start=0.0, stop=3.0, points=4, source="V", icomp=1e-3, measure=(1,),
                           operation={1: 1}, auto_abort=True, post="start")
    return StaircaseProgram(integration=Integration(adc="high_speed", mode="plc", n=1), enable=[1], sweep_role="anode",
                            sweep=setup, measure=[MeasureColumn(channel=1, role="anode", quantity="I")])


def test_staircase_rows_keep_the_measured_steps_and_leave_the_dummy_source_empty() -> None:
    rows = pd.DataFrame(staircase_rows(fixture_program(), block_of(FIXTURE.body)))
    assert rows["anode_V"].tolist()[:2] == [0.0, 1.0] and rows["anode_V"].iloc[2:].isna().all()
    assert rows["anode_I_status"].tolist() == ["N", "C", "V", "V"]
    assert rows["anode_I"].iloc[2] == pytest.approx(199.999e99)  # measured data keep the dummy as read


def test_qscv_rows_leave_the_dummy_step_voltage_empty() -> None:
    program = QscvProgram.model_validate(compile_qscv(v_start=0.2, v_stop=0.0, step_v=0.05).program)
    raw = ("NFI+1.00000E-12,NFC+6.00000E-11,WFV+1.50000E-01,NFI+1.00000E-12,NFC+6.10000E-11,WFV+1.00000E-01,"
           "VFI+199.999E+99,VFC+199.999E+99,VFV+199.999E+99")
    rows = qscv_rows(program, block_of(raw))
    assert [r["dc_v"] for r in rows[:2]] == pytest.approx([0.15, 0.1])
    assert math.isnan(float(rows[2]["dc_v"])) and rows[2]["gate_Cp_status"] == "V"  # type: ignore[arg-type]


# -- whole runs on backend visa ------------------------------------------------------------------------------------

RUNS: list[dict[str, Any]] = [
    {"recipe_id": "basic.diode_iv", "scenario": "diode_basic", "fault": ComplianceAt(step=200, ch=3),
     "request": {"params": {}, "pin_map": "diode-2t", "dut_profile": "diode-generic"}, "source": "anode_V",
     "steps": 291, "measured": 1},
    {"recipe_id": "mosfet.idvg", "scenario": "nmos_basic", "fault": ComplianceAt(step=60, ch=3),
     "request": {"params": {}, "pin_map": "mosfet-4t", "dut_profile": "nmos-generic"}, "source": "gate_V",
     "steps": 101, "measured": 2},
    {"recipe_id": "mosfet.idvg_pulsed", "scenario": "nmos_selfheat", "fault": ComplianceAt(step=40, ch=3),
     "request": {"params": {"vd": 3.0}, "pin_map": "mosfet-4t", "dut_profile": "nmos-pulsed"},
     "source": "gate_V", "steps": None, "measured": None},
]
"""Sweeps that end in an automatic abort: the compliance fault at ``fault.step`` of the drain/anode SMU."""


@pytest.mark.parametrize("letter", ["V", "W", "E"])
@pytest.mark.parametrize("case", RUNS, ids=[c["recipe_id"] for c in RUNS])
def test_an_aborted_sweep_completes_with_flags_and_empty_source_cells(case: dict[str, Any], letter: str,
                                                                      world: VisaWorld) -> None:
    bus = world.bus(case["scenario"], faults=[case["fault"]])
    bus.abort_source_status = letter
    service = world.service(bus)
    _, result = run_to_end(service, {"recipe_id": case["recipe_id"], "request": case["request"]})
    assert result.ok and result.outcome == "completed_with_flags", result.message
    assert result.status_counts.get("C", 0) >= 1 and result.status_counts.get("V", 0) > 0
    folder = world.run_dir(str(result.run_id))
    raw = "".join(p.read_text(encoding="utf-8") for p in sorted((folder / "raw").glob("block-*.txt")))
    assert f",{letter}" in raw and "199.999E+99" in raw  # the instrument's post-abort source letter reached us
    table = pd.read_csv(folder / DATA_FILE)
    source = table[case["source"]]
    flagged = table[[c for c in table.columns if c.endswith("_status")]].eq(
        MeasurementStatus.OVER_RANGE_OR_SWEEP_ABORTED.value).all(axis=1)
    assert flagged.any() and source[flagged].isna().all()  # every step after the abort: an empty source cell
    assert source[~flagged].notna().all() and (source.dropna().abs() < 1e3).all()  # no 1.99999e+101 anywhere
    if case["steps"] is not None:
        assert len(table) == case["steps"]
        assert result.status_counts["V"] == int(flagged.sum()) * case["measured"]
