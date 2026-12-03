"""The simulator's terminal accounting and the terminal oracle: what each wired DUT terminal saw, taken from the
scenario's physical wiring alone, against the DUT profile the plan was checked with (rule R-DUT-01 and the rules
beside it).

- ``Circuit`` keeps every wired terminal's largest |V| and |I| and the largest |V(a) - V(b)| of each pair of one
  device in an applied state (an SMU solve, ``advance``, a WGFMU level set, an MFCMU step with its AC peak riding on
  the High side's DC level); a trial evaluation does not count, a floating idle terminal neither; the simulator state
  keeps the peaks across processes.
- The oracle: example plans and adversarial landings whose scenario wires the DUT as the pin map says (two pads on one
  SMU, a weak pad on the GNDU, an SMU on the From SMU input of an RSU the plan routes through, the MFCMU's AC peak, a
  terminal pair). For every plan the rules give tier ``ok``, every simulated DUT terminal stayed within its envelope
  (|V|, |I|, pairs) over the whole run; the adversarial plans are not ``ok`` (before these rules they were, and the
  simulated DUT left its envelope).
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import yaml

from b1500_test_agent.devtools.skills.cards import run_corrections
from b1500_test_agent.models.policy import DutProfile
from b1500_test_agent.paths import ENV_CONFIG_DIR, ENV_DATA_DIR, ENV_HOME
from b1500_test_agent.transport.sim import SimTransport
from b1500_test_agent.transport.sim.devices import Circuit
from b1500_test_agent.transport.sim.devices import circuit as circuit_module
from b1500_test_agent.transport.sim.state import SimPersistentState, load_state_file, sim_state_file
from tests.integration.helpers import REPO_ROOT, World, make_world
from tests.sim.helpers import load_scenario, noiseless

pytestmark = pytest.mark.cmu


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (ENV_HOME, ENV_CONFIG_DIR, ENV_DATA_DIR):
        monkeypatch.delenv(name, raising=False)


# -- the accounting --------------------------------------------------------------------------------------------------


def test_an_applied_state_is_kept_and_a_trial_is_not() -> None:
    circuit = Circuit(noiseless(load_scenario("nmos_basic")))  # gate 4, drain 3, source GNDU, bulk 5
    levels = {4: 2.0, 3: 0.1}
    currents = circuit.channel_currents(levels)  # a trial, as a compliance solve makes many
    assert circuit.terminal_peaks == {} and circuit.pair_peaks == {}
    circuit.note_applied()
    peaks = circuit.terminal_peaks
    assert peaks["dut.gate"][0] == 2.0 and peaks["dut.drain"] == (0.1, pytest.approx(abs(currents[3])))
    assert peaks["dut.source"][0] == 0.0 and peaks["dut.source"][1] == pytest.approx(abs(circuit.last_ground_a))
    assert "dut.bulk" not in peaks  # SMU5 is off: the bulk floats
    assert circuit.pair_peaks["dut.drain-gate"] == pytest.approx(1.9)
    assert circuit.pair_peaks["dut.gate-source"] == 2.0
    circuit.channel_currents({4: 3.0, 3: 0.1})  # a larger trial changes nothing
    assert circuit.terminal_peaks["dut.gate"][0] == 2.0
    circuit.advance(1e-3, {4: -1.0, 3: 0.1})  # an advance is an applied state; peaks are magnitudes
    assert circuit.terminal_peaks["dut.gate"][0] == 2.0 and circuit.pair_peaks["dut.drain-gate"] == pytest.approx(1.9)
    circuit.advance(1e-3, {4: -2.5, 3: 0.1})
    assert circuit.terminal_peaks["dut.gate"][0] == 2.5 and circuit.pair_peaks["dut.drain-gate"] == pytest.approx(2.6)


def test_an_mfcmu_step_adds_its_ac_peak_to_the_high_side() -> None:
    circuit = Circuit(noiseless(load_scenario("moscap_basic")))  # gate 7H, bulk 7L
    circuit.note_levels({"7H": -2.0, "7L": 0.0}, {"7H": math.sqrt(2) * 0.05})
    peak = 2.0 + math.sqrt(2) * 0.05
    assert circuit.terminal_peaks["dut.gate"][0] == pytest.approx(peak)
    assert circuit.terminal_peaks["dut.bulk"] == (0.0, 0.0)
    assert circuit.pair_peaks["dut.bulk-gate"] == pytest.approx(peak)


def test_the_peaks_survive_in_the_simulator_state(tmp_path: Path) -> None:
    state_file = tmp_path / "nmos.state.json"
    sim = SimTransport(noiseless(load_scenario("nmos_basic")), state_file=state_file)
    sim.open()
    for command in ("CN 3,4", "DV 4,0,1.5,0.001", "DV 3,0,0.2,0.001"):
        sim.write(command)
    sim.query("ERRX?")
    sim.write("DZ")
    sim.save_state()  # what a transaction does at its end
    sim.close()
    state = load_state_file(state_file)
    assert state is not None and state.terminal_peaks["dut.gate"][0] == pytest.approx(1.5)
    assert state.terminal_peaks["dut.drain"][1] > 0.0 and state.pair_peaks["dut.drain-gate"] == pytest.approx(1.5)
    again = SimTransport(noiseless(load_scenario("nmos_basic")), state_file=state_file)
    again.open()
    assert again.instrument.circuit.terminal_peaks == state.terminal_peaks  # type: ignore[attr-defined]
    again.close()
    assert SimPersistentState(scenario="x").terminal_peaks == {}  # an older state file loads without them


# -- the accounting's cost: each level set kept in full once -------------------------------------------------------

AppliedState = tuple[str, dict[str, float | None], dict[str, float]]
READ, PROGRAM, ERASE, DRAIN_OPEN = {4: 1.0, 3: 0.1}, {4: 3.0, 3: 0.0}, {4: -4.0, 3: 0.0}, {4: 0.5}
"""Level sets of a FeFET pulse train (``fefet_basic``: gate SMU4, drain SMU3, source and bulk GNDU): the read current
grows as the pulses program the film, so a repeated level set raises a current peak; the drain floats in the last."""


def _applied(circuit: Circuit) -> list[AppliedState]:
    """The device states of the last evaluation (what ``note_applied`` keeps)."""
    return [(name, dict(voltages), dict(currents)) for name, (voltages, currents) in circuit._last.items()]


def _peaks_by_definition(states: list[AppliedState]) -> tuple[dict[str, tuple[float, float]], dict[str, float]]:
    """Every applied state's |V|, |I| and pair |V(a) - V(b)| in full, in order (the accounting as specified)."""
    terminal: dict[str, tuple[float, float]] = {}
    pair: dict[str, float] = {}
    for name, voltages, currents in states:
        for t, level in voltages.items():
            current = abs(currents.get(t, 0.0))
            if level is None and current == 0.0:
                continue
            peak_v, peak_i = terminal.get(f"{name}.{t}", (0.0, 0.0))
            terminal[f"{name}.{t}"] = (max(peak_v, abs(level) if level is not None else 0.0), max(peak_i, current))
        known = sorted((t, v) for t, v in voltages.items() if v is not None)
        for (a, va), (b, vb) in itertools.combinations(known, 2):
            pair[f"{name}.{a}-{b}"] = max(pair.get(f"{name}.{a}-{b}", 0.0), abs(va - vb))
    return terminal, pair


@pytest.mark.parametrize("remembered", [None, 2])
def test_a_pulse_train_keeps_each_level_set_in_full_once_and_every_peak(remembered: int | None,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    """Hundreds of applied states over four level sets: the full accounting (|V|, the pairs, the key strings) runs
    once per level set and a repeat compares its currents only, yet every peak equals the accounting by definition,
    entry by entry and in order. With room for only two level sets (forgotten and kept again) the peaks are the same."""
    if remembered is not None:
        monkeypatch.setattr(circuit_module, "_KEPT_LEVEL_SETS_MAX", remembered)
    in_full: list[str] = []
    keep_in_full = Circuit._keep_in_full

    def counting(self: Circuit, name: str, *args: Any) -> None:
        in_full.append(name)
        keep_in_full(self, name, *args)

    monkeypatch.setattr(Circuit, "_keep_in_full", counting)
    circuit = Circuit(noiseless(load_scenario("fefet_basic")))
    states: list[AppliedState] = []
    raised_by_repeat = 0
    for step in range(500):
        before = dict(circuit.terminal_peaks)
        circuit.advance(1e-5, (READ, PROGRAM, READ, ERASE, DRAIN_OPEN)[step % 5])
        states += _applied(circuit)
        if step >= 5 and dict(circuit.terminal_peaks) != before:
            raised_by_repeat += 1
    terminal, pair = _peaks_by_definition(states)
    assert list(circuit.terminal_peaks.items()) == list(terminal.items())
    assert list(circuit.pair_peaks.items()) == list(pair.items())
    assert raised_by_repeat > 0  # a repeated read raised its current peaks
    assert any(voltages["drain"] is None for _, voltages, _ in states)
    if remembered is None:
        assert len(in_full) == 4
    else:
        assert len(in_full) > 4


def _apply(circuit: Circuit, levels: dict[int, float], drain_a: float = 0.0) -> None:
    """An applied state of ``levels`` in which only the drain carries a current (``drain_a``)."""
    circuit._collect(levels, lambda _name, _device, voltages: {t: drain_a if t == "drain" else 0.0 for t in voltages})
    circuit.note_applied()


@pytest.mark.parametrize("table", ["terminal_peaks", "pair_peaks"])
def test_a_replaced_peak_table_is_kept_again_and_both_are_read_only(table: str) -> None:
    """Replacing a table (a state import) forgets the level sets kept so far: a level set applied before, without any
    current, is kept in full again. The tables are read-only views, so nothing else can drop an entry behind the
    accounting's back."""
    circuit = Circuit(noiseless(load_scenario("nmos_basic")))  # gate 4, drain 3, source GNDU, bulk 5
    _apply(circuit, {4: 2.0, 3: 0.1})
    setattr(circuit, table, {})  # what importing a fresh simulator state does
    _apply(circuit, {4: 2.0, 3: 0.1})
    assert circuit.terminal_peaks["dut.gate"] == (2.0, 0.0)
    assert circuit.pair_peaks["dut.drain-gate"] == pytest.approx(1.9)
    with pytest.raises(TypeError):
        circuit.terminal_peaks["dut.gate"] = (0.0, 0.0)  # type: ignore[index]
    with pytest.raises(TypeError):
        circuit.pair_peaks["dut.drain-gate"] = 0.0  # type: ignore[index]


def test_a_current_into_a_terminal_that_floated_idle_is_kept() -> None:
    """A level set kept while a terminal floated idle, applied again with a current into that terminal: the entry is
    made as the full accounting makes it (|V| 0, the current)."""
    circuit = Circuit(noiseless(load_scenario("nmos_basic")))
    for drain_a in (0.0, 2e-9, 0.0):
        _apply(circuit, {4: 1.0}, drain_a)  # the drain (SMU3) and the bulk (SMU5) float
    assert circuit.terminal_peaks["dut.drain"] == (0.0, 2e-9) and "dut.bulk" not in circuit.terminal_peaks


# -- the oracle ------------------------------------------------------------------------------------------------------


def _example(kind: str, name: str) -> dict[str, Any]:
    data = yaml.safe_load((REPO_ROOT / "config" / kind / f"{name}.example.yaml").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _scenario(name: str, **wiring: Any) -> dict[str, Any]:
    data = yaml.safe_load((REPO_ROOT / "config/sim/scenarios" / f"{name}.yaml").read_text(encoding="utf-8"))
    data["wiring"]["dut"].update(wiring)
    return data


def _dut(base: str, *, pairs: dict[str, Any] | None = None, **terminals: dict[str, Any]) -> dict[str, Any]:
    data = _example("duts", base)
    data["terminals"].update(terminals)
    if pairs is not None:
        data["pairs"] = pairs
    return data


def _verified(name: str) -> dict[str, Any]:
    return {**_example("pinmaps", name), "certainty": "verified"}


def _rsu_station() -> dict[str, Any]:
    """The example station with both RSUs recorded present, verified and cabled as scenario ``nmos_wgfmu`` cables
    them (SMU4 -> RSU201, SMU3 -> RSU202), as bring-up L8 records them (each resting on its SMU: ``rest: smu``,
    WG p19 (1-7))."""
    station = yaml.safe_load((REPO_ROOT / "config" / "station.example.yaml").read_text(encoding="utf-8"))
    for switch in station["switches"]:
        if switch["kind"] == "rsu":
            index = switch["ports"]["OUT"]["index"]
            switch.update(certainty="verified", present=True, rest="smu")
            switch["ports"]["OUT"]["inputs"]["smu"] = {201: 4, 202: 3}[index]
    return station


@dataclass(frozen=True)
class Row:
    """One oracle plan: scenario, extra config files (written to the override folder), request, whether the landing is
    adversarial (the rules must not let it run unconfirmed) and whether a C-V plan needs its corrections first."""

    id: str
    scenario: str
    recipe_id: str
    pin_map: str
    dut: str
    params: dict[str, Any] = field(default_factory=dict)
    files: dict[str, Any] = field(default_factory=dict)
    adversarial: bool = False
    corrections: bool = False


WIDE_GATE = {"max_abs_v": 3.0, "max_abs_i": 1e-2, "impedance": "high_z", "ac": {"max_vrms": 0.25}}
TIGHT_GATE = {"max_abs_v": 1.5, "max_abs_i": 1e-3,
              "pulse": {"max_abs_v": 1.5, "max_width_s": 1e-2, "max_duty": 0.5, "max_count": 1000000}}

ROWS: list[Row] = [
    Row("idvg", "nmos_basic", "mosfet.idvg", "mosfet-4t", "nmos-generic"),
    Row("idvd", "nmos_basic", "mosfet.idvd", "mosfet-4t", "nmos-generic"),
    Row("body-effect", "nmos_basic", "mosfet.body_effect", "mosfet-4t-body", "nmos-generic"),
    Row("fefet-mw", "fefet_basic", "fefet.dual_sweep_mw", "mosfet-4t", "fefet-generic"),
    Row("diode", "diode_basic", "basic.diode_iv", "diode-2t", "diode-generic"),
    Row("contact", "resistor_100k", "basic.contact_resistor", "resistor-2t", "resistor-generic"),
    Row("idvg-pulsed", "nmos_selfheat", "mosfet.idvg_pulsed", "mosfet-4t", "nmos-pulsed", {"vd": 3.0}),
    Row("idvg-pair", "nmos_basic", "mosfet.idvg", "mosfet-4t", "nmos-pair",
        files={"duts/nmos-pair.yaml": _dut("nmos-generic", pairs={"gate-drain": {"max_abs_v": 4.0}})}),
    Row("cv-within", "moscap_basic", "moscap.cv", "moscap-cmu-v", "moscap-wide",
        {"v_start": -2.9, "v_stop": 2.9, "ac_vrms": 0.03}, corrections=True,
        files={"pinmaps/moscap-cmu-v.yaml": _verified("moscap-cmu"),
               "duts/moscap-wide.yaml": _dut("moscap-generic", gate=WIDE_GATE, bulk=WIDE_GATE)}),
    Row("shared-gate-bulk", "nmos_shared", "mosfet.idvg", "shared-gate-bulk", "nmos-generic", {"vg_stop": 2.9},
        files={"sim/scenarios/nmos_shared.yaml": _scenario("nmos_basic", bulk=4),
               "pinmaps/shared-gate-bulk.yaml": {"certainty": "verified", "terminals": {
                   "gate": 4, "drain": 3, "source": "GNDU", "bulk": 4}}}, adversarial=True),
    Row("weak-gndu-pad", "nmos_basic", "mosfet.idvg", "mosfet-4t", "nmos-weak-source", adversarial=True,
        files={"duts/nmos-weak-source.yaml": _dut("nmos-generic", source={"max_abs_v": 1.0, "max_abs_i": 1e-5})}),
    Row("rsu-input", "nmos_wgfmu", "wgfmu.pulsed_iv", "alias", "nmos-tight-gate",
        {"vg_points": 3, "vg_stop": 1.2, "vb": -2.0}, adversarial=True,
        files={"station.yaml": _rsu_station(),
               "pinmaps/alias.yaml": {"certainty": "verified", "terminals": {
                   "gate": "RSU201.OUT", "drain": "RSU202.OUT", "source": "GNDU", "bulk": 4}},
               "duts/nmos-tight-gate.yaml": _dut("nmos-wgfmu", gate=TIGHT_GATE)}),
    Row("cv-ac-peak", "moscap_basic", "moscap.cv", "moscap-cmu-v", "moscap-wide",
        {"v_start": -3.0, "v_stop": 3.0, "ac_vrms": 0.05}, corrections=True, adversarial=True,
        files={"pinmaps/moscap-cmu-v.yaml": _verified("moscap-cmu"),
               "duts/moscap-wide.yaml": _dut("moscap-generic", gate=WIDE_GATE, bulk=WIDE_GATE)}),
    Row("pair-exceeded", "nmos_basic", "mosfet.idvg", "mosfet-4t", "nmos-pair",
        {"vg_start": 0.0, "vg_stop": 3.0, "vd": -3.0}, adversarial=True,
        files={"duts/nmos-pair.yaml": _dut("nmos-generic", pairs={"gate-drain": {"max_abs_v": 4.0}})}),
]
"""Shipped example plans (tier ok) and adversarial landings (each wired in its scenario as its pin map says)."""


def violations(state: SimPersistentState, dut: DutProfile) -> list[str]:
    """What the simulated DUT (device ``dut``) saw outside ``dut``'s envelope: a terminal's |V| or |I|, a pair's |V|,
    or anything on a terminal the profile does not describe."""
    found: list[str] = []
    for key, (v, i) in sorted(state.terminal_peaks.items()):
        device, terminal = key.split(".", 1)
        if device != "dut":
            continue  # a fixture or path device of the scenario, not the DUT
        limits = dut.terminals.get(terminal)
        if limits is None:
            if v > 0.0 or i > 0.0:
                found.append(f"{terminal}: {v:g} V, {i:g} A on an undescribed terminal")
            continue
        if v > limits.max_abs_v * (1 + 1e-9):
            found.append(f"{terminal}: |V| {v:g} V > {limits.max_abs_v:g} V")
        if i > limits.max_abs_i * (1 + 1e-9):
            found.append(f"{terminal}: |I| {i:g} A > {limits.max_abs_i:g} A")
    for a, b, limit in dut.pair_terminals():
        key = f"dut.{min(a, b)}-{max(a, b)}"
        seen = state.pair_peaks.get(key, 0.0)
        if seen > limit.max_abs_v * (1 + 1e-9):
            found.append(f"{a}-{b}: |V| {seen:g} V > {limit.max_abs_v:g} V")
    return found


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    w = make_world(tmp_path)
    yield w
    for service in w.services:
        service.close()


def run_row(world: World, row: Row) -> tuple[str, Callable[[], list[str]]]:
    for rel, data in row.files.items():
        world.write_config(rel, data)
    world.use_scenario(row.scenario)
    svc = world.service()
    if row.corrections:
        assert run_corrections(svc, row.pin_map)
    plan = svc.validate_plan(recipe_id=row.recipe_id, pin_map=row.pin_map, dut_profile=row.dut,
                             params=row.params or None)
    assert plan.tier is not None, plan.message

    def oracle() -> list[str]:
        assert plan.plan_id is not None
        result = svc.run_plan(plan.plan_id)
        assert result.ok and result.outcome in ("completed", "completed_with_flags"), result.message
        state = load_state_file(sim_state_file(world.state_dir, row.scenario))
        assert state is not None
        dut = svc.config.get().dut_profiles[row.dut]
        return violations(state, dut)

    return plan.tier, oracle


@pytest.mark.parametrize("row", ROWS, ids=[r.id for r in ROWS])
def test_tier_ok_keeps_every_simulated_terminal_inside_its_envelope(row: Row, world: World) -> None:
    tier, oracle = run_row(world, row)
    if tier == "ok":
        assert oracle() == [], row.id  # the oracle: what the DUT saw stayed inside the profile
    if row.adversarial:
        assert tier != "ok", f"{row.id}: an adversarial landing must not run unconfirmed"
    else:
        assert tier == "ok", row.id  # the shipped examples run without a confirmation
