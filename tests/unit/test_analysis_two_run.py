"""Provenance of two-run methods (review item T30, reviewer R4's ``mixed.py``): a reference from another backend or
with another DUT geometry is refused, so simulated data never become the reference of hardware data (or the other way
round) and an area never comes silently from another device; a different DUT profile, pin map or DUT instance is
named in every result's warnings. The check runs in every two-run function (agent scripts call them directly) and in
the registry before any two-run method (``analyze_run``)."""

from __future__ import annotations

from pathlib import Path

import pytest

from b1500_test_agent.analysis import ANALYSIS_METHODS, RunData, load_run, run_method
from b1500_test_agent.analysis.dit import dit_high_low
from b1500_test_agent.errors import InvalidInputError
from b1500_test_agent.models.policy import DutGeometry
from tests.integration.helpers import make_world
from tests.unit.analysis_helpers import idvg_table, manifest, write_run
from tests.unit.test_analysis_dit import CRITERIA, GEOMETRY, hf_run, qscv_run

HW_RUN = "H20261124T000000Z-0002"


def on_hardware(data: RunData) -> RunData:
    """``data`` as if measured on the visa backend (its own run id ``H...``)."""
    return RunData(manifest=data.manifest.model_copy(update={"backend": "visa", "simulated": False,
                                                             "run_id": HW_RUN}), table=data.table)


def with_request(data: RunData, **changes: object) -> RunData:
    """``data`` with its plan request (``pin_map``, ``dut_profile``) or manifest fields changed."""
    request = data.manifest.plan.request.model_copy(update={k: v for k, v in changes.items()
                                                           if k in ("pin_map", "dut_profile")})
    plan = data.manifest.plan.model_copy(update={"request": request})
    rest = {k: v for k, v in changes.items() if k not in ("pin_map", "dut_profile")}
    return RunData(manifest=data.manifest.model_copy(update={"plan": plan, **rest}), table=data.table)


def test_a_simulated_reference_of_a_hardware_run_is_refused() -> None:
    """R4 mixed.py: an HF C-V relabelled ``visa`` against a simulator QSCV of a profile with half the area gave
    ``dit_mid`` ok 4.0e11, the area taken silently from the reference and nothing SIMULATED in the response."""
    hw = on_hardware(hf_run())
    sim_ref = qscv_run(geometry=DutGeometry(area_um2=5.0e3))
    with pytest.raises(InvalidInputError, match="different backends"):
        dit_high_low(hw, reference=sim_ref, criteria=CRITERIA)
    with pytest.raises(InvalidInputError, match="different backends"):
        run_method("dit_high_low", hw, {"reference_run": sim_ref.run_id}, criteria=CRITERIA,
                   load_reference=lambda _: sim_ref)
    with pytest.raises(InvalidInputError, match="different backends"):  # either way round
        dit_high_low(qscv_run(), reference=hw, criteria=CRITERIA)


def test_a_reference_of_another_geometry_is_refused() -> None:
    other = qscv_run(geometry=DutGeometry(area_um2=5.0e3, tox_nm=5.0))
    with pytest.raises(InvalidInputError, match="different DUT geometries"):
        dit_high_low(hf_run(), reference=other, criteria=CRITERIA)


@pytest.mark.parametrize("name", sorted(n for n, m in ANALYSIS_METHODS.items() if m.two_run))
def test_every_two_run_method_refuses_a_reference_from_another_backend(name: str) -> None:
    """The registry checks before the method runs, so a two-run method added later cannot forget it."""
    method = ANALYSIS_METHODS[name]
    recipe_id = next(r for r in method.recipes if "*" not in r)
    kind = next(k for k in method.kinds if "*" not in k)
    run = RunData(manifest(recipe_id=recipe_id, kind=kind), idvg_table([0.0, 1.0, 2.0], [1e-9, 1e-8, 1e-7]))
    hardware = on_hardware(run)
    with pytest.raises(InvalidInputError, match="different backends"):
        run_method(name, hardware, {"reference_run": run.run_id}, load_reference=lambda _: run)


def test_a_weaker_mismatch_is_named_once_in_every_result() -> None:
    lf = with_request(qscv_run(), pin_map="moscap-smu", dut_instance="W1-D1")
    hf = with_request(hf_run(), dut_profile="moscap-other", dut_instance="W1-D2")
    results = run_method("dit_high_low", lf, {"reference_run": hf.run_id}, criteria=CRITERIA,
                         load_reference=lambda _: hf)
    assert results and all(r.outcome == "ok" for r in results)  # type: ignore[union-attr]
    for result in results:  # type: ignore[union-attr]
        notes = [w for w in result.warnings if w.startswith(("different DUT profiles", "different pin maps",
                                                               "different DUT instances"))]
        assert len(notes) == 3 and len(set(result.warnings)) == len(result.warnings), result.warnings
    edited = with_request(hf_run(), hashes={**hf_run().manifest.hashes, "dut_profile": "1" * 64})
    direct = dit_high_low(qscv_run(), reference=edited, criteria=CRITERIA)
    assert all(any("changed between" in w for w in r.warnings) for r in direct)
    one_sided = dit_high_low(qscv_run(), reference=hf_run(geometry=None), criteria=CRITERIA)
    assert all(any("only one of the two runs records a DUT geometry" in w for w in r.warnings) for r in one_sided)


def test_the_service_refuses_a_mixed_pair_and_flags_a_simulated_one(tmp_path: Path) -> None:
    """Through ``analyze_run``: the hardware HF run against the simulator QSCV is an ``invalid_input`` error naming
    both backends; the simulated pair answers ``simulated`` with "derived from SIMULATED data"."""
    world = make_world(tmp_path)
    lf, hf = qscv_run(), hf_run()
    assert lf.manifest.dut_geometry == hf.manifest.dut_geometry == GEOMETRY
    for data in (lf, hf, on_hardware(hf)):
        write_run(world.data, data.table, data.manifest)
    service = world.service()
    try:
        mixed = service.analyze_run(HW_RUN, "dit_high_low", {"reference_run": lf.run_id})
        assert not mixed.ok and mixed.error_code == "invalid_input" and "different backends" in mixed.message
        simulated = service.analyze_run(lf.run_id, "dit_high_low", {"reference_run": hf.run_id})
        assert simulated.ok and simulated.simulated and "SIMULATED" in simulated.message
        assert load_run(HW_RUN, data_root=world.data).manifest.backend == "visa"
    finally:
        service.close()
