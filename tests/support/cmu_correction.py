"""MFCMU correction helpers: ``cmu_correction`` plans compiled by the real planner against the example station
(``plan``; default pin map ``CAP``, a capacitor between CMU1 High and Low), correction records as the R-CORR rules read
them (``corr``) and the CMU recipe's rule context (``cmu``)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from b1500_test_agent.catalog.planner import Planner
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.config import ConfigBundle
from b1500_test_agent.models.plan import PlanRequest
from b1500_test_agent.models.station import CorrectionRecord
from b1500_test_agent.rules.engine import RuleContext
from tests.support.plans import CMU, T0, ZERO_SHA, bundle, context, engine, pin_map, pin_map_exact, recipe
from tests.support.repo import REPO_ROOT

# -- compiling cmu_correction plans ----------------------------------------------------------------------------------


REGISTRY = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)

CAP = pin_map_exact("capacitor-cmu", {"a": "7H", "b": "7L"})


def plan(recipe_id: str, pin_map=CAP, dut_profile: str | None = None, duts=(), station=None, **params):
    cfg = bundle(pin_maps=[pin_map], duts=list(duts), station_profile=station)
    req = PlanRequest.model_validate({"recipe_id": recipe_id, "pin_map": pin_map.name, "dut_profile": dut_profile,
                                      "params": params})
    return Planner(REGISTRY, clock=lambda: T0).plan(req, cfg, engine(cfg))


# -- MFCMU correction records and the CMU rule context ---------------------------------------------------------------


def corr(kind: str, freqs: tuple[float, ...] = (1e3, 1e5, 1e6), *, age_h: float = 1.0,
         station_sha: str = ZERO_SHA) -> CorrectionRecord:
    """A correction record measured ``age_h`` hours before the plan (``T0``) on the factory's config hashes."""
    return CorrectionRecord(kind=kind, freqs_hz=[] if kind == "phase" else list(freqs), run_id="S20261117T053012Z-00cd",
                            ts=T0 - timedelta(hours=age_h), idn="Keysight Technologies,B1500A,SIM1,A.06",
                            pin_map_sha=ZERO_SHA, station_sha=station_sha,
                            corr_state={"open": True, "short": True, "load": False})


def cmu(**kw: Any) -> tuple[ConfigBundle, RuleContext]:
    """The CMU recipe (gate = cmu_high) on pin map ``cmu-1`` with the gate on CMU1 High (``7H``)."""
    kw.setdefault("rec", recipe(CMU))
    kw.setdefault("pm", pin_map(name="cmu-1", gate="7H"))
    return context(**kw)
