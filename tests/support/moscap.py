"""The MOSCAP C-V model truth of the C-V tests: the ``moscap.cv`` request (``MOSCAP``), the committed scenario's device
(``moscap_truth``, ``scenario``) and an analysis value of a run (``value``)."""

from __future__ import annotations

from typing import Any

import yaml

from b1500_test_agent.models.run import RunSummary
from b1500_test_agent.models.sim import MoscapParams
from b1500_test_agent.transport.sim.devices.moscap import MoscapDevice
from tests.support.world import REPO_ROOT

MOSCAP = {"recipe_id": "moscap.cv", "pin_map": "moscap-cmu", "dut_profile": "moscap-generic"}


def scenario(name: str) -> dict[str, Any]:
    return yaml.safe_load((REPO_ROOT / f"config/sim/scenarios/{name}.yaml").read_text(encoding="utf-8"))


def moscap_truth() -> MoscapDevice:
    return MoscapDevice("dut", MoscapParams(**scenario("moscap_basic")["models"]["dut"]["params"]))


def value(result: RunSummary, method: str, quantity: str) -> float:
    found = next(a for a in result.analyses if a.method == method and a.quantity == quantity)
    assert found.outcome == "ok" and found.value is not None, found.error
    return found.value
