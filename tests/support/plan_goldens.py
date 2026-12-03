"""The plan goldens: the v1 runnable recipes' card example requests on their scenarios (``CASES``; ``GENERIC_3T`` is
the test-only pin map and DUT profile of the generic recipe) and their FLEX previews in ``tests/fixtures/plans/``
(``fixture_path``), compared byte for byte by ``tests/integration/test_plan_goldens.py`` (regenerate them with ``uv
run python -m tests.integration.test_plan_goldens --write``). The visa-loop suite runs the same cases."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tests.support.world import REPO_ROOT

FIXTURES = REPO_ROOT / "tests" / "fixtures" / "plans"

GENERIC_3T: dict[str, Any] = {
    "pinmaps/generic-3t.yaml": {"certainty": "verified", "terminals": {"sweep": 3, "bias": 4, "ground": "GNDU"}},
    "duts/generic-3t.yaml": {"device_type": "nmos", "terminals": {
        "sweep": {"max_abs_v": 2.0, "max_abs_i": 1e-3}, "bias": {"max_abs_v": 2.0, "max_abs_i": 1e-3},
        "ground": {"max_abs_v": 0.0, "max_abs_i": 1e-2}}},
}
"""Test-only pin map and DUT profile naming the generic recipe's terminals (no committed example has them)."""

CASES: list[dict[str, Any]] = [
    {"recipe_id": "basic.contact_resistor", "scenario": "resistor_100k", "source": "card contact-resistor-check",
     "request": {"params": {}, "pin_map": "resistor-2t", "dut_profile": "resistor-generic"}},
    {"recipe_id": "basic.diode_iv", "scenario": "diode_basic", "source": "card diode-iv",
     "request": {"params": {}, "pin_map": "diode-2t", "dut_profile": "diode-generic"}},
    {"recipe_id": "mosfet.idvg", "scenario": "nmos_basic", "source": "card mosfet-idvg",
     "request": {"params": {}, "pin_map": "mosfet-4t", "dut_profile": "nmos-generic"}},
    {"recipe_id": "mosfet.idvd", "scenario": "nmos_basic", "source": "card mosfet-idvd",
     "request": {"params": {}, "pin_map": "mosfet-4t", "dut_profile": "nmos-generic"}},
    {"recipe_id": "mosfet.gate_leakage", "scenario": "nmos_basic", "source": "card gate-leakage",
     "request": {"params": {}, "pin_map": "mosfet-4t", "dut_profile": "nmos-generic"}},
    {"recipe_id": "fefet.dual_sweep_mw", "scenario": "fefet_basic", "source": "card fefet-dual-sweep-mw",
     "request": {"params": {}, "pin_map": "mosfet-4t", "dut_profile": "fefet-generic"}},
    {"recipe_id": "generic.smu_staircase", "scenario": "nmos_basic", "source": "recipe defaults",
     "request": {"params": {}, "pin_map": "generic-3t", "dut_profile": "generic-3t"}, "config": GENERIC_3T},
    {"recipe_id": "system.self_test", "scenario": "nmos_basic", "source": "recipe defaults",
     "request": {"params": {}, "pin_map": "mosfet-4t", "dut_profile": None}},
    {"recipe_id": "system.self_cal", "scenario": "nmos_basic", "source": "recipe defaults",
     "request": {"params": {}, "pin_map": "mosfet-4t", "dut_profile": None}},
]


def fixture_path(recipe_id: str) -> Path:
    return FIXTURES / f"v1_{recipe_id}.json"
