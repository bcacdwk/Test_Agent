"""Mainframe settings between runs on backend visa through the real ``VisaTransport`` (review-v3 T03, T15, T55).

The B1500A keeps its data format, time stamps, A/D converter, series resistor, filter, ranging mode, wait times,
parallel measurement, trigger mode and response mode until power-on, ``*RST`` or a device clear (PG p175 (2-87)), and
a ``LoopBus`` keeps them the same way: in its in-memory instrument and, per resource, in the mainframe file that a bus
of any scenario on that resource loads (``tests/support/fake_visa.py``). Every run sets the time stamps its read parses
and its plan's settings to their initial values before it measures, so:

- R2-1: ``mosfet.id_t_sampling`` then ``mosfet.idvg`` on one bus both complete, the Id-Vg with the data of a mainframe
  at its initial settings (on the parent commit the Id-Vg swept the DUT, then failed: 505 elements for 303);
- every kind runs after another kind on one resource (the settings each kind's run leaves on its resource, then the
  reader's run on a bus of its own scenario there) with the data it reads on a fresh mainframe: each distinct set of
  leftover settings is dealt to a reader whose own run leaves other settings, so every leftover and every reader
  runs once (a pair other than the dealt one: the dirty-mainframe test below, every leftover at once);
- every kind runs on a mainframe that another program left dirty (``dirty_mainframe``, every leftover at once) with
  the data of a fresh one, sets its plan's settings back and keeps the readback in its manifest;
- a read that times out leaves the partial data in the output buffer: the cleanup reads it (kept in ``raw/``) before
  its first query, so its first attempt verifies without a misparsed answer.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.analysis.dataset import DATA_FILE, MANIFEST_FILE
from b1500_test_agent.catalog.kinds import default_kinds
from b1500_test_agent.driver import flex
from b1500_test_agent.models.run import RunManifest, RunSummary
from b1500_test_agent.models.sim import DirtyMainframe, SimFault, Slow
from b1500_test_agent.session.lock import resource_slug
from b1500_test_agent.transport.sim.state import SimMainframe
from tests.support.fake_visa import DEFAULT_RESOURCE, LoopBus
from tests.support.scenarios import initial_settings
from tests.support.visa_cases import case_of, correct, prepare, registry
from tests.support.visa_world import BODY as FAST_BTI_BODY
from tests.support.visa_world import VisaWorld, make_visa_world
from tests.support.world import run_to_end

pytestmark = pytest.mark.smu

REGISTRY = registry()

READERS: dict[str, str] = {
    "smu_staircase": "mosfet.idvg", "smu_stepped": "mosfet.idvd", "smu_spot": "generic.smu_spot",
    "smu_sampling": "generic.smu_sampling", "smu_pulsed": "basic.pulsed_spot", "smu_search": "mosfet.vth_search",
    "smu_qscv": "moscap.qscv", "cmu_measure": "cmu.spot", "cmu_correction": "cmu.phase_compensation",
    "spgu_pulse": "spgu.pulse_train", "stress_measure": "reliability.silc", "pulse_read": "spgu.program_smu_read",
    "wgfmu_waveform": "wgfmu.pulsed_iv", "system": "system.self_test",
}
"""One recipe per registered kind (its first visa-loop case, ``cases.case_of``): each is the reader and, through the
settings its run leaves, the setter of the matrix."""

DIRTY_CASES: dict[str, dict[str, Any]] = {
    **{recipe_id: case_of(recipe_id).case for recipe_id in sorted(READERS.values())},
    "wgfmu.fast_bti+smu": FAST_BTI_BODY}
"""The readers and the WGFMU path of kind ``stress_measure`` with its SMU body bias, whose monitor reads over FLEX
between the WGFMU executions (``kind_result`` facts, no table rows)."""

WORST_CASE = DirtyMainframe(fmt=21, time_stamp=True, adc=1, adc_zero=True, filter=True, series_resistor=True,
                            range_mode=3, wait_n=2.5, parallel=True, trigger_mode=4, fast_response=True)
"""Every leftover the ``dirty_mainframe`` fault can leave at once (the lab script's ``FMT 21,0``, ``TSC 1``, ``AIT
0,2,1`` and the EasyEXPERT-style SMU settings)."""

SAMPLING: dict[str, Any] = {"recipe_id": "mosfet.id_t_sampling", "request": {
    "params": {"vd": 0.1, "points": 201}, "pin_map": "mosfet-4t", "dut_profile": "nmos-generic"}}
IDVG: dict[str, Any] = {"recipe_id": "mosfet.idvg", "request": {
    "params": {}, "pin_map": "mosfet-4t", "dut_profile": "nmos-generic"}}


@dataclass
class Outcome:
    result: RunSummary
    manifest: RunManifest
    data: bytes
    """``data.csv`` (empty without a table) and the manifest's ``kind_result`` (monitor readings, results)."""
    bus: LoopBus


def _outcome(world: VisaWorld, result: RunSummary, bus: LoopBus) -> Outcome:
    folder = world.run_dir(str(result.run_id))
    manifest = RunManifest.model_validate_json((folder / MANIFEST_FILE).read_text(encoding="utf-8"))
    table = folder / DATA_FILE
    data = (table.read_bytes() if table.exists() else b"") + json.dumps(manifest.kind_result, sort_keys=True).encode()
    return Outcome(result, manifest, data, bus)


def run_kind(world: VisaWorld, recipe_id: str, *, faults: list[SimFault] | None = None,
             mainframe: bytes | None = None, case: dict[str, Any] | None = None) -> Outcome:
    """Run ``recipe_id``'s case (``case``, else its first visa-loop case) on its scenario in ``world`` (its
    configuration and, for a C-V plan, the corrections first), on a resource whose mainframe file holds ``mainframe``
    when given (what another run left there)."""
    case = case or case_of(recipe_id).case
    recipe = REGISTRY.get(recipe_id)
    prepare(world, recipe, case)
    if mainframe is not None:
        world.bus_dir.mkdir(parents=True, exist_ok=True)
        (world.bus_dir / f"{resource_slug(DEFAULT_RESOURCE)}.mainframe.json").write_bytes(mainframe)
    bus = world.bus(case["scenario"], faults=faults or [])
    service = world.service(bus)
    correct(service, recipe, case)
    _, result = run_to_end(service, case)
    assert result.ok and result.outcome in ("completed", "completed_with_flags"), (recipe_id, result.message)
    return _outcome(world, result, bus)


def test_the_readers_are_one_recipe_of_every_kind() -> None:
    assert set(READERS) == set(default_kinds())
    assert all(REGISTRY.get(recipe_id).kind == kind for kind, recipe_id in READERS.items())


# -- R2-1 -------------------------------------------------------------------------------------------------------------


def _sampling_then_idvg(world: VisaWorld, *, power_on_between: bool) -> Outcome:
    bus = world.bus("igzo_transient")
    service = world.service(bus)
    _, first = run_to_end(service, SAMPLING)
    assert first.ok and first.outcome == "completed", first.message
    if power_on_between:  # the reference: the mainframe settings at their initial values, nothing else changed
        bus.instrument.import_mainframe(SimMainframe(layout=bus.instrument.export_mainframe().layout))
        bus.touch()
        bus.sync_out()
    _, second = run_to_end(service, IDVG)
    assert second.ok and second.outcome == "completed", second.message
    return _outcome(world, second, bus)


def test_idvg_after_a_sampling_run_on_one_bus_completes_with_the_data_of_a_fresh_mainframe(tmp_path: Path) -> None:
    reference = _sampling_then_idvg(make_visa_world(tmp_path / "ref"), power_on_between=True)
    world = make_visa_world(tmp_path / "one")
    outcome = _sampling_then_idvg(world, power_on_between=False)
    world.close()
    assert outcome.data == reference.data
    raw = sorted((world.run_dir(str(outcome.result.run_id)) / "raw").glob("block-*.txt"))
    assert len(raw) == 1 and raw[0].read_text(encoding="utf-8").count(",") + 1 == 101 * 3  # no time stamps
    assert outcome.manifest.persistent_settings is not None
    assert outcome.manifest.persistent_settings["*LRN? 60"] == "TSC1"  # what the sampling left, recorded


# -- every kind after every kind ---------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def leftovers(tmp_path_factory: pytest.TempPathFactory) -> dict[str, bytes]:
    """The mainframe file each kind's run leaves on its resource (one run per kind on a fresh bus)."""
    found: dict[str, bytes] = {}
    for kind, recipe_id in READERS.items():
        world = make_visa_world(tmp_path_factory.mktemp(f"setter-{kind}"))
        outcome = run_kind(world, recipe_id)
        world.close()
        found[kind] = outcome.bus.mainframe_file.read_bytes()
    return found


def _settings(mainframe: bytes) -> str:
    return SimMainframe.model_validate_json(mainframe).model_copy(update={"saved_at": None}).model_dump_json()


def test_the_kinds_leave_different_settings_behind(leftovers: dict[str, bytes]) -> None:
    left = {kind: SimMainframe.model_validate_json(data) for kind, data in leftovers.items()}
    assert left["smu_sampling"].time_stamp and not left["smu_staircase"].time_stamp
    assert len({_settings(data) for data in leftovers.values()}) >= 3


def _dealt(leftovers: dict[str, bytes]) -> dict[str, tuple[str, bytes]]:
    """``reader -> (setter, mainframe)``: the distinct leftovers (deduplicated by their settings: the reader's bus sees
    only the mainframe file of the resource) dealt to the readers in turn, each reader one that its own run does not
    leave; a reader after the last unread leftover gets the next foreign one in rotation."""
    distinct: dict[str, tuple[str, bytes]] = {}
    for setter, mainframe in sorted(leftovers.items()):
        distinct.setdefault(_settings(mainframe), (setter, mainframe))
    unread = list(distinct)
    dealt: dict[str, tuple[str, bytes]] = {}
    for index, reader in enumerate(sorted(READERS)):
        own = _settings(leftovers[reader])
        foreign = [settings for settings in unread if settings != own]
        if not foreign:
            others = [settings for settings in distinct if settings != own]
            foreign = [others[index % len(others)]]
        dealt[reader] = distinct[foreign[0]]
        if foreign[0] in unread:
            unread.remove(foreign[0])
    return dealt


def test_every_distinct_leftover_is_dealt_to_a_kind_that_leaves_other_settings(leftovers: dict[str, bytes]) -> None:
    dealt = _dealt(leftovers)
    assert set(dealt) == set(READERS)
    assert {_settings(mainframe) for _, mainframe in dealt.values()} == {_settings(m) for m in leftovers.values()}
    assert all(_settings(mainframe) != _settings(leftovers[reader]) for reader, (_, mainframe) in dealt.items())


@pytest.mark.parametrize("reader", sorted(READERS))
def test_a_kind_reads_the_same_data_after_another_kind_ran_on_the_mainframe(reader: str, leftovers: dict[str, bytes],
                                                                           tmp_path: Path) -> None:
    """The leftover dealt to the reader under its run on that resource; the data equal those of a fresh mainframe."""
    reference = run_kind(make_visa_world(tmp_path / "fresh"), READERS[reader])
    setter, mainframe = _dealt(leftovers)[reader]
    world = make_visa_world(tmp_path / f"after-{setter}")
    outcome = run_kind(world, READERS[reader], mainframe=mainframe)
    world.close()
    assert outcome.data == reference.data, f"{READERS[reader]} after {READERS[setter]}"


# -- a dirty mainframe -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(DIRTY_CASES))
def test_a_kind_on_a_dirty_mainframe_reads_the_data_of_a_fresh_one_and_sets_its_settings_back(name: str,
                                                                                             tmp_path: Path) -> None:
    case = DIRTY_CASES[name]
    recipe_id = case["recipe_id"]
    reference = run_kind(make_visa_world(tmp_path / "fresh"), recipe_id, case=case)
    world = make_visa_world(tmp_path / "dirty")
    outcome = run_kind(world, recipe_id, faults=[WORST_CASE], case=case)
    world.close()
    assert outcome.data == reference.data
    found = outcome.manifest.persistent_settings
    assert found is not None and set(found) == {flex.lrn_q(t) for t in flex.PERSISTENT_LRN_TYPES}
    assert found["*LRN? 60"] == "TSC1" and found["*LRN? 56"].endswith("AZ1")  # the leftovers, as read before
    after = outcome.bus.instrument.export_mainframe()
    settings = outcome.manifest.plan.settings
    if settings is None:  # no SMU, no MFCMU: nothing of this plan's reads depends on them
        assert REGISTRY.get(recipe_id).kind in ("system", "wgfmu_waveform", "spgu_pulse"), recipe_id
        return
    written = [e.cmd for e in world.run_events(str(outcome.result.run_id)) if e.ev == "write"]
    expected = initial_settings(*settings.smu, mfcmu=settings.cmu)
    first = written.index("TM 1")
    assert written[first:first + len(expected)] == expected == outcome.manifest.plan.flex_preview[:len(expected)]
    assert not [c for c in written[:first] if c.split()[0] not in ("ERMOD", "CM")]  # the snapshot's control mode only
    assert after.trigger_mode == 1
    if settings.smu:
        assert (after.adc_zero, after.parallel) == (False, False)
        assert all(after.wait_times.get(t, (1.0, 0.0)) == (1.0, 0.0) for t in (1, 2))
        assert all(after.range_mode.get(ch, (1, 50)) == (1, 50) for ch in settings.smu)
        assert not any(after.series_resistor.get(ch) for ch in settings.series_resistor)
        assert not any(after.filter.get(ch) for ch in settings.smu)
        assert not settings.response_mode or not after.fast_response
    if settings.cmu:
        assert after.wait_times.get(3, (1.0, 0.0)) == (1.0, 0.0)


# -- a read timeout, then the cleanup ------------------------------------------------------------------------------


def test_a_read_timeout_then_the_cleanup_reads_the_partial_data_and_verifies_at_the_first_attempt(
        world: VisaWorld) -> None:
    """The sweep runs ten times slower than its estimate, so the read times out half way; ``AB`` leaves the steps
    measured so far in the output buffer, ahead of the cleanup's first query answer (PG p352 (4-34), p364 (4-46))."""
    bus = world.bus("nmos_basic", faults=[Slow(factor=10.0)])
    service = world.service(bus)
    _, result = run_to_end(service, IDVG)
    assert not result.ok and result.error_code == "transport_error", result.message
    manifest = RunManifest.model_validate_json(
        (world.run_dir(str(result.run_id)) / MANIFEST_FILE).read_text(encoding="utf-8"))
    cleanup = manifest.cleanup
    assert cleanup is not None and cleanup.verified == "lop"
    assert {step.attempt for step in cleanup.steps} == {1} and all(step.ok for step in cleanup.steps), cleanup.steps
    abort = next(step for step in cleanup.steps if step.step == "abort")
    assert "measured before it read from the output buffer" in abort.detail, abort.detail
    assert cleanup.errors == []  # no answer of a query read as another's
    raw = sorted((world.run_dir(str(result.run_id)) / "raw").glob("block-*.txt"))
    assert len(raw) == 1  # the timed-out read got nothing; the partial data is kept
    elements = raw[0].read_text(encoding="utf-8").strip().split(",")
    assert 0 < len(elements) < 101 * 3 and len(elements) % 3 == 0
    events = world.run_events(str(result.run_id))
    assert not any(e.ev == "instrument_error" and (e.data or {}).get("phase") == "cleanup" for e in events)
