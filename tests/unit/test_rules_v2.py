"""Table test per v2 rule id (blueprint v2 2.8, 8.1 ``unit/``): ok / confirm / block (and info) rows for R-PULSE-01..03,
R-SPGU-01, R-ROUTE-01/02, R-CMU-01, R-CORR-01 (live part, multi-record coverage), R-WG-01/02, R-RUN-02, R-GNDU-01,
R-ASU-01, R-RSU-01 (WP21.13), R-CAL-02 and the v1 changes (R-LIM-01 module rows and I-forcing, R-COMP-01,
R-ALWAYS-01 physical setup, R-PIN-01 on both MFCMU sides); the SER arithmetic table; the correction-record source
protocol; the R-QUAL-* letters of MFCMU status codes and WGFMU flags. Live parts are tested with synthetic
``LiveState`` values."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from b1500_test_agent.driver.modules import SPGU_SPEC
from b1500_test_agent.driver.parser import CmuStatus
from b1500_test_agent.models.analysis import TrustPolicy
from b1500_test_agent.models.sources import open_load_voltage, short_circuit_current
from b1500_test_agent.models.station import CorrectionRecord
from b1500_test_agent.rules import correction_records
from b1500_test_agent.rules.builtin import cmu_status_letter, quality_findings, wgfmu_status_letter
from b1500_test_agent.rules.engine import CorrectionRecordSource
from tests.support import plans as v2
from tests.support.plans import engine
from tests.unit.rule_cases import Case, F
from tests.unit.rule_rows_v2 import CASES, train

SPGU_RULE_CASES = ("pulse", "spgu-", "route")
"""Case ids of the HV-SPGU and 16440A rules (R-PULSE-01..03, R-SPGU-01, R-ROUTE-01/02): marked ``spgu`` (WP9.6)."""


def _family_marks(case: Case) -> list[pytest.MarkDecorator]:
    marks = [pytest.mark.spgu] if case.id.startswith(SPGU_RULE_CASES) else []
    if case.rule_id.startswith("R-WG-") or "wgfmu" in case.id or "rsu" in case.id:
        marks.append(pytest.mark.wgfmu)  # R-WG-01/02 and the WGFMU/RSU rows of the shared rules (WP10.8)
    return marks


@pytest.mark.parametrize("case", [pytest.param(c, id=c.id, marks=_family_marks(c)) for c in CASES])
def test_rule_table_v2(case: Case) -> None:
    cfg, ctx = case.build()
    report = engine(cfg).evaluate(ctx, case.phase)  # type: ignore[arg-type]
    mine = [f for f in report.findings if f.rule_id == case.rule_id]
    assert [F(f.severity, f.observed, f.limit, f.source, f.reason) for f in mine] == list(case.expect)
    for finding in mine:
        assert finding.message and finding.message.isascii()
    assert not [f for f in report.findings if "failed (" in f.message], "a rule crashed (fail closed)"


@pytest.mark.parametrize("build", [pytest.param(v2.spgu, id="spgu", marks=pytest.mark.spgu), v2.smu_pulse,
                                   pytest.param(v2.wgfmu, id="wgfmu", marks=pytest.mark.wgfmu), v2.cv],
                         ids=[None, "smu", None, "cv"])
def test_default_v2_plans_are_ok(build: Any) -> None:
    """Each builder's default plan is in spec and inside every band: tier ok, no block or confirm anywhere."""
    cfg, ctx = build()
    report = engine(cfg).evaluate(ctx, "plan")
    assert report.tier == "ok", [(f.rule_id, f.message) for f in report.findings if f.severity != "info"]


def test_new_rule_outcomes_are_covered() -> None:
    """Every outcome of the blueprint v2 2.8 table appears in the rows: block, confirm per new reason, info."""
    seen = {(c.rule_id, f.severity, f.reason) for c in CASES for f in c.expect}
    for row in [
        ("R-PULSE-01", "block", None), ("R-PULSE-02", "block", None), ("R-PULSE-02", "confirm", "dut_envelope"),
        ("R-PULSE-03", "confirm", "soft_pulse"), ("R-SPGU-01", "block", None), ("R-SPGU-01", "info", None),
        ("R-ROUTE-01", "block", None), ("R-ROUTE-02", "confirm", "unverified_topology"),
        ("R-CMU-01", "block", None), ("R-CMU-01", "confirm", "soft_cmu"), ("R-CORR-01", "block", None),
        ("R-CORR-01", "info", None), ("R-WG-01", "block", None), ("R-WG-02", "block", None),
        ("R-RUN-02", "info", None), ("R-RUN-02", "confirm", "long_run"), ("R-RUN-02", "block", None),
        ("R-GNDU-01", "block", None), ("R-ASU-01", "block", None), ("R-RSU-01", "block", None),
        ("R-CAL-02", "info", None),
        ("R-ALWAYS-01", "confirm", "physical_setup"),
    ]:
        assert row in seen, row
    phases = {(c.rule_id, c.phase) for c in CASES if c.expect}
    for rule_id in ("R-ROUTE-01", "R-CORR-01", "R-WG-01"):
        assert (rule_id, "pre_execute") in phases and (rule_id, "plan") in phases


# -- SER arithmetic (R-SPGU-01, decision 9, ATV-20) ------------------------------------------------------------------


@pytest.mark.spgu
@pytest.mark.parametrize(
    ("v_set", "ser", "open_v"),
    [(4.0, 50.0, 8.0), (2.0, 50.0, 4.0), (20.0, 50.0, 40.0), (-3.0, 50.0, 6.0), (4.0, 1e6, 4.0002),
     (2.0, 1000.0, 2.1), (1.0, 0.1, 501.0), (4.0, None, 8.0)],
)
def test_ser_open_load_voltage(v_set: float, ser: float | None, open_v: float) -> None:
    """``|V| (SER + 50) / SER``: 50 Ohm declared on an open (high_z) load doubles the set level; without a SER the
    initial 50 Ohm applies (the 2x worst case)."""
    assert SPGU_SPEC.open_load_v(abs(v_set), ser) == pytest.approx(open_v, rel=1e-12)
    assert open_load_voltage(v_set, load_ohm=ser, source_ohm=50.0) == pytest.approx(open_v, rel=1e-12)
    assert open_load_voltage(v_set, load_ohm=ser, source_ohm=None) == abs(v_set)  # SMU pulse / WGFMU: set level


@pytest.mark.spgu
@pytest.mark.parametrize(
    ("open_v", "series", "isc"),
    [(8.0, 0.0, 0.16), (4.0002, 0.0, 0.080004), (4.0002, 1000.0, 4.0002 / 1050), (40.0, 0.0, 0.8),
     (5.0, 0.0, 0.1)],
)
def test_short_circuit_current_table(open_v: float, series: float, isc: float) -> None:
    """``V_open / (50 + min_series_ohm)``: a short at the output of a 40 V SPGU draws 0.8 A."""
    assert short_circuit_current(open_v, source_ohm=50.0, series_ohm=series) == pytest.approx(isc, rel=1e-12)


@pytest.mark.spgu
@pytest.mark.parametrize(
    ("peak", "ser", "impedance", "series", "tier", "blocked"),
    [
        (2.0, 50.0, "high_z", None, "blocked", {"R-SPGU-01"}),            # 50 Ohm on high_z: x2 -> blocked
        (2.0, 1e6, "high_z", None, "ok", set()),                          # residual Isc 0.04 A, shown in the summary
        (4.0, 1e6, "resistive", 1000.0, "ok", set()),                     # 3.8 mA into the series resistance
        (6.0, 1e6, "resistive", 0.0, "blocked", {"R-SPGU-01"}),           # 0.12 A into a short
        (4.0, 1e6, "unknown", None, "ok", set()),                         # 0.08 A <= 0.1 A
        (6.0, 1e6, "unknown", None, "blocked", {"R-SPGU-01"}),            # unknown = a short: 0.12 A
        (3.0, 1000.0, "high_z", None, "ok", set()),                       # 3.15 V open load inside 5 V
        (2.5, 50.0, "unknown", None, "ok", set()),                        # 5 V open, 0.1 A: at the limit
    ],
)
def test_spgu_outcome_table(peak: float, ser: float, impedance: str, series: float | None, tier: str,
                            blocked: set[str]) -> None:
    gate = v2.terminal(impedance=impedance, min_series_ohm=series)
    cfg, ctx = v2.spgu([train(peak_v=peak, load_ohm=ser)], gate=gate)
    report = engine(cfg).evaluate(ctx, "plan")
    assert report.tier == tier
    assert {f.rule_id for f in report.findings if f.severity == "block"} == blocked


# -- Correction-record source ----------------------------------------------------------------------------------------


def test_correction_records_reads_every_mfcmu_from_the_source() -> None:
    calls: list[str] = []

    def records_for(cmu_alias: str) -> list[CorrectionRecord]:  # the archive/corrections.py shape
        calls.append(cmu_alias)
        return v2.CORRECTED.get(cmu_alias, [])

    source: CorrectionRecordSource = records_for
    records = correction_records(v2.lab_station(), source)
    assert calls == ["CMU1"] and records == {"CMU1": v2.CORRECTED["CMU1"]}
    assert correction_records(v2.lab_station(), None) == {}


def test_store_backed_context_lets_r_corr_01_pass() -> None:
    cfg, ctx = v2.cv(corrections={})
    blocked = engine(cfg).evaluate(ctx, "plan")
    assert {f.rule_id for f in blocked.findings if f.severity == "block"} == {"R-CORR-01"}
    stored = ctx.model_copy(update={"corrections": correction_records(ctx.station, v2.CORRECTED.__getitem__)})
    assert engine(cfg).evaluate(stored, "plan").tier == "ok"


# -- R-QUAL-*: MFCMU status codes and WGFMU flags --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("eee", "letter"),
    [(0, "N"), (128, "N"), (1, "V"), (2, "U"), (4, "D"), (64, "V"), (2 | 4, "D"), (1 | 2, "V"), (4 | 128, "D")],
)
def test_cmu_status_letters(eee: int, letter: str) -> None:
    assert cmu_status_letter(eee) == letter
    assert cmu_status_letter(int(CmuStatus(eee))) == letter


@pytest.mark.parametrize("eee", [8, 16, 32, 256, -1])
def test_cmu_status_letters_refuse_unassigned_bits(eee: int) -> None:
    with pytest.raises(ValueError):
        cmu_status_letter(eee)


@pytest.mark.wgfmu
def test_wgfmu_flags_map_to_v_and_x() -> None:
    assert wgfmu_status_letter(range_overflow=False, error=False) == "N"
    assert wgfmu_status_letter(range_overflow=True, error=False) == "V"
    assert wgfmu_status_letter(range_overflow=True, error=True) == "X"
    assert wgfmu_status_letter(range_overflow=False, error=True) == "X"


def test_quality_names_cmu_and_wgfmu_meanings() -> None:
    findings = quality_findings({"N": 10, "U": 2, "D": 1, "V": 3, "X": 1}, TrustPolicy(), source="s")
    assert [(f.rule_id, f.observed) for f in findings] == [("R-QUAL-01", 17), ("R-QUAL-03", 7)]
    text = findings[-1].message
    assert "CMU NULL loop unbalance" in text and "CMU IV amplifier saturation" in text
    assert "over range or aborted" in text and "oscillation or error" in text


@pytest.mark.spgu
def test_plan_routes_are_read_from_every_place() -> None:
    from b1500_test_agent.rules.builtin.common import plan_routes

    _, ctx = v2.spgu(routes_by_phase={"main": [v2.SEL1_PGU, v2.SEL1_OPEN]})
    where = [(str(r.route), r.where) for r in plan_routes(ctx)]
    assert where == [("SEL1.OUT1->pgu", "envelope.routes"), ("SEL1.OUT1->pgu", "routes_by_phase.main[0]"),
                     ("SEL1.OUT1->open", "routes_by_phase.main[1]"), ("SEL1.OUT1->pgu", "binding.roles.gate.via")]


def test_factory_programs_are_valid_models() -> None:
    program = v2.program_model()
    assert program.points(201) == 4000 and program.points(202) == 4000
    assert program.sequence_time_s(201) == pytest.approx(4e-5)
    data = copy.deepcopy(v2.wave())
    assert data["builder"] == "pund"
