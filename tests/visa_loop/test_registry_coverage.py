"""Every runnable recipe of the registry runs on backend visa in this suite, and every recipe that drives the WGFMU
runs through the fake ABI (WP11.3; blueprint v2 7.1 visa-loop, 8.1 ``visa_loop/``).

The recipes come from the registry, the cases from the suite's own run tests (``cases.collect_cases``: the
parametrizations of every ``..._on_backend_visa...`` test), so a new recipe without a visa-loop run, or a run test
that stops naming its recipe, fails here.

The WGFMU recipes (a ``wgfmu`` role, or kind ``system``'s library self-test/cal) are checked on the fake
``wgfmu.dll`` by their own run tests: each requests the fixture ``lock_state`` (every library call with its arguments
and the VISA lock at the time), and a passing test must have run ``check_library_calls`` on it
(``tests/support/visa_world.py``: the library loaded through the binding from the synthetic x64 DLL, every C call with
the FLEX exclusive VISA lock released, each session it opened closed, the recipe's own work through it, every RSU
channel it connected disconnected again); the run helpers also assert the cleanup verified on the hardware path
(``LOP?``) and both buses safe.
"""

from __future__ import annotations

import inspect

from tests.support.visa_cases import FIXTURE_RECIPES, collect_cases, recipe_families, registry, run_test

REGISTRY = registry()
RUNNABLE = sorted(rid for rid in REGISTRY.ids() if REGISTRY.runnable(rid, "visa"))
WGFMU_RECIPES = sorted(rid for rid in RUNNABLE if "wgfmu" in recipe_families(REGISTRY.get(rid)))


def test_every_runnable_recipe_has_a_visa_loop_case() -> None:
    assert RUNNABLE == sorted(REGISTRY.ids()), "a registered recipe is not runnable on backend visa"
    covered = {found.recipe_id for found in collect_cases()}
    assert not set(RUNNABLE) - covered, f"no visa-loop run test for {sorted(set(RUNNABLE) - covered)}"
    assert covered - set(RUNNABLE) <= FIXTURE_RECIPES, "a visa-loop case names an unknown recipe"
    for found in collect_cases():
        assert {"recipe_id", "scenario", "request"} <= set(found.case), found.test


def test_the_wgfmu_recipes_are_every_recipe_with_a_wgfmu_path() -> None:
    assert len(WGFMU_RECIPES) == 13
    roles = {rid for rid in RUNNABLE if any(r.function == "wgfmu" for r in REGISTRY.get(rid).roles.values())}
    assert roles | {"system.wgfmu_self_test", "system.wgfmu_self_cal"} == set(WGFMU_RECIPES)


def test_every_wgfmu_recipe_runs_in_a_test_that_checks_its_library_calls() -> None:
    """Each WGFMU recipe's run tests request ``lock_state``; its teardown fails a passing test that did not run
    ``check_library_calls`` (``tests/visa_loop/conftest.py``)."""
    tests = {(found.recipe_id, found.test): run_test(found) for found in collect_cases()
             if found.recipe_id in WGFMU_RECIPES}
    assert {recipe_id for recipe_id, _ in tests} == set(WGFMU_RECIPES)
    for (recipe_id, name), function in tests.items():
        assert "lock_state" in inspect.signature(function).parameters, (recipe_id, name)
