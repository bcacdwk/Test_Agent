"""Hermetic worlds for the visa-loop suite (blueprint v2 7.1, 8.1 ``visa_loop/``).

A ``VisaWorld`` is a temporary repository root whose ``config/local/`` selects backend ``visa`` exactly as the lab
PC's would (settings, station and policy, and every committed example pin map and DUT profile copied as local files;
the real ``config/local/`` is never read or written), its own ``data/`` inside that root (the default data root, as
on the lab PC) and a bus directory for the ``LoopBus`` instruments. No ``B1500_CONFIG_DIR`` and no
``B1500_DATA_DIR`` (backend visa refuses both, rule R-CFG-01): services get the root as their repository
(``Paths.from_env(..., repo_root=root)``, as a package installed in that clone finds it). A child process (CLI, MCP
server, the hardware suite) learns the root from ``$B1500_HOME`` and its test entry point turns it into the same
explicit repository (``loop_paths``), because backend visa refuses a ``$B1500_HOME`` naming another clone than the
one the package runs from. Services get the real ``make_bus`` with the visa-loop resource manager injected, so the
whole stack down to ``VisaTransport`` is real.
The world's ``wgfmu.library`` names a synthetic x64 ``wgfmu.dll`` (``tests/support/pe_builder.py``) and the bus
factory injects the loop's WGFMU library (``LoopBus.wgfmu_library``: the real ``WgfmuDll`` over the fake ABI), so the
library probe and session run as on the lab PC (WP10.2).

Also the per-family setup of visa runs (load standard, SCUU station, MFCMU corrections), the fast BTI cases, a
safety harness on the visa-loop bus (``visa_harness``), the probe's FLEX lines and a WGFMU run on backend visa with
its checks (``run_wgfmu_on_visa``).
"""

from __future__ import annotations

import functools
import json
import os
import shutil
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml

from b1500_test_agent.analysis import load_run
from b1500_test_agent.catalog.executor import BusFactory
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.config import ConfigBundle
from b1500_test_agent.models.audit import AuditEvent
from b1500_test_agent.models.run import RunSummary
from b1500_test_agent.models.sim import SimFault
from b1500_test_agent.models.station import Settings
from b1500_test_agent.paths import ENV_HOME, Paths
from b1500_test_agent.service import B1500Service
from b1500_test_agent.session import Session
from b1500_test_agent.transport.audit import AuditSink, MemoryAuditSink
from b1500_test_agent.transport.base import Bus
from b1500_test_agent.transport.factory import make_bus
from tests.support.fake_visa import DEFAULT_RESOURCE, LoopBus
from tests.support.pe_builder import write_dll
from tests.support.plan_goldens import CASES, GENERIC_3T
from tests.support.safety_harness import Harness, MemoryRun
from tests.support.scenarios import load_scenario
from tests.support.sweep_cases import CASES as SWEEP_CASES
from tests.support.world import make_world, run_to_end

REPO_ROOT = Path(__file__).resolve().parents[2]

STATUS_REASONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"draft_recipe"}), "sim_validated": frozenset({"first_hw_run"}), "hw_validated": frozenset()}
"""The confirmation reason a recipe's own status gives each of its plans on backend visa (rule R-REC-01): a human
confirms every run until a reviewed hardware record promotes the recipe to ``hw_validated``
(``validation/hw/README.md``). The suite derives expected reasons and tiers from the recipe's status, so a promotion
changes no test."""
STATUS_REASON_NAMES: frozenset[str] = frozenset().union(*STATUS_REASONS.values())
"""Every reason ``STATUS_REASONS`` gives; a plan's reasons hold exactly its recipe's ones of these."""


@functools.cache
def committed_registry() -> RecipeRegistry:
    """The committed recipes (``recipes/``), loaded once."""
    return RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)


def status_reasons(recipe_id: str, registry: RecipeRegistry | None = None) -> frozenset[str]:
    """``STATUS_REASONS`` of the status ``recipe_id`` has in ``registry`` (default: the committed recipes)."""
    return STATUS_REASONS[(registry or committed_registry()).get(recipe_id).status]


def expected_tier(reasons: Iterable[str]) -> str:
    """The tier of a plan that is not blocked and whose confirmation reasons are ``reasons``."""
    return "needs_confirmation" if set(reasons) else "ok"


def assert_confirmation(validation: Any, recipe_id: str, others: Iterable[str],
                        registry: RecipeRegistry | None = None) -> None:
    """A plan's confirmation reasons are exactly ``others`` (the request's own) plus those of its recipe's status in
    ``registry`` (``STATUS_REASONS``; default: the committed recipes), and its tier follows from them (``ok`` once
    nothing is left to confirm)."""
    expected = {*others, *status_reasons(recipe_id, registry)}
    assert set(validation.confirm_reasons) == expected, (validation.confirm_reasons, validation.message)
    assert validation.tier == expected_tier(expected), validation.message


SPOT_CASES: list[dict[str, Any]] = [
    {"recipe_id": "system.zero_check", "scenario": "lab_station", "source": "card zero-check", "chunk": 8,
     "request": {"params": {}, "pin_map": "open-smus", "dut_profile": "open-circuit"}},
    {"recipe_id": "generic.smu_spot", "scenario": "resistor_100k", "source": "card smu-spot-kelvin", "chunk": 8,
     "request": {"params": {}, "pin_map": "resistor-2t", "dut_profile": "resistor-generic"}},
    {"recipe_id": "resistor.kelvin_4w", "scenario": "resistor_1r_kelvin", "source": "card smu-spot-kelvin",
     "chunk": 8, "request": {"params": {}, "pin_map": "resistor-4w", "dut_profile": "resistor-1r"}},
]
"""The kind ``smu_spot`` recipes of WP7.1 with their card example requests and scenarios. A spot read is one
element per measured channel (16 to 64 bytes), so these cases read through 8-byte VISA chunks to keep the chunked
path exercised."""

CORRECTION_CASES: list[dict[str, Any]] = [
    {"recipe_id": recipe_id, "scenario": "capacitor_100p", "source": "card cmu-correction",
     "request": {"params": {}, "pin_map": "capacitor-cmu"}}
    for recipe_id in ("cmu.phase_compensation", "cmu.correction_open", "cmu.correction_short", "cmu.correction_load")
]
"""The WP8.2 MFCMU correction recipes (kind ``cmu_correction``) with the card example request; no run table (like
``system.*``), so they are not in ``DATA_CASES``; ``cmu.correction_load`` needs the load standard in the station
profile (``tests/visa_loop/test_cmu_correction_visa.py`` writes it)."""

CORRECTION_RECIPES = frozenset(c["recipe_id"] for c in CORRECTION_CASES)

MEASUREMENT_CASES: list[dict[str, Any]] = [*CASES, *SWEEP_CASES, *SPOT_CASES, *CORRECTION_CASES]
"""The nine v1 runnable recipes with their card example requests (or recipe defaults) and v1 scenarios: the seven
measurement recipes (WP5.5) and ``system.self_test``/``system.self_cal`` (kind ``system`` on visa, WP6.2); plus the
five WP7.2 sweep recipes (``tests/support/sweep_cases.py`` ``CASES``: WI, WSV, MM 16, the two stepped families), the
three WP7.1 spot recipes (``SPOT_CASES``) and the four WP8.2 correction recipes (``CORRECTION_CASES``)."""

SYSTEM_RECIPES = frozenset({"system.self_test", "system.self_cal"})
"""The recipes of kind ``system`` (no output, no run table; ``system.zero_check`` is a measurement)."""

DATA_CASES: list[dict[str, Any]] = [c for c in MEASUREMENT_CASES
                                     if c["recipe_id"] not in SYSTEM_RECIPES | CORRECTION_RECIPES]
"""The cases that write a run table (every recipe but the kind ``system`` and ``cmu_correction`` ones)."""

SYSTEM_CASES: list[dict[str, Any]] = [c for c in MEASUREMENT_CASES if c["recipe_id"] in SYSTEM_RECIPES]

ROUTE_CASES: list[dict[str, Any]] = [
    {"recipe_id": "system.selector_check", "scenario": "lab_station", "source": "card spgu/selector-check",
     "request": {"params": {"dwell_s": 0.0}, "pin_map": "fefet-sel"}},
]
"""Route-only recipes of WP9.2 (kind ``spgu_pulse`` mode ``route_only``: no output, no run table) with their card
example requests (``dwell_s`` 0: the visa-loop sleeps for real between steps)."""


def loop_paths(environ: Mapping[str, str] | None = None) -> Paths:
    """The paths of a visa-loop child process: the temporary repository that ``$B1500_HOME`` names, given as the
    repository itself (as when the package is installed in that clone), with the other overrides of the environment
    (``$B1500_CONFIG_DIR`` still makes backend visa refuse)."""
    env = os.environ if environ is None else environ
    return Paths.from_env({k: v for k, v in env.items() if k != ENV_HOME}, repo_root=Path(env[ENV_HOME]))


def bus_factory(bus: LoopBus) -> BusFactory:
    """The executor's bus factory: the real ``make_bus`` with the visa-loop resource manager and WGFMU library
    injected."""

    def build(bundle: ConfigBundle, sink: AuditSink) -> Bus:
        return make_bus(bundle.settings, sink, rm_factory=bus.manager, wgfmu_factory=bus.wgfmu_library)

    return build


@dataclass
class VisaWorld:
    root: Path
    data: Path
    bus_dir: Path
    services: list[B1500Service] = field(default_factory=list)

    @property
    def paths(self) -> Paths:
        return Paths.from_env({}, repo_root=self.root)

    @property
    def local(self) -> Path:
        return self.root / "config" / "local"

    @property
    def state_dir(self) -> Path:
        return self.data / "state"

    def write_local(self, rel: str, data: Any) -> Path:
        path = self.local / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        return path

    def set_visa(self, **visa: Any) -> None:
        """Change ``visa:`` keys of ``config/local/settings.yaml``."""
        path = self.local / "settings.yaml"
        settings = yaml.safe_load(path.read_text(encoding="utf-8"))
        settings["visa"].update(visa)
        self.write_local("settings.yaml", settings)

    def record_rsu_inputs(self, scenario: str) -> None:
        """Record in ``config/local/station.yaml`` which SMU feeds each RSU's "From SMU" input as committed scenario
        ``scenario`` cables it (``SimScenario.rsu_smu``; no entry: the ``smu`` side deleted, nothing cabled), as the
        human does at bring-up L8; an RSU with an SMU recorded there rests on it (``rest: smu``, WG p19 (1-7)). Until
        then the inputs are unknown and R-RSU-01 blocks every SMU plan above +-25 V on visa (WP21.13)."""
        path = self.local / "station.yaml"
        station = yaml.safe_load(path.read_text(encoding="utf-8"))
        cabling = load_scenario(scenario).rsu_smu
        for switch in station["switches"]:
            if switch["kind"] != "rsu":
                continue
            for port in switch["ports"].values():
                port["inputs"].pop("smu", None)
                if port["index"] in cabling:
                    port["inputs"]["smu"] = cabling[port["index"]]
                    switch["rest"] = "smu"
        self.write_local("station.yaml", station)

    def bus(self, scenario: str, **kwargs: Any) -> LoopBus:
        """A ``LoopBus`` in this world's bus directory simulating committed scenario ``scenario``."""
        return LoopBus(self.bus_dir, load_scenario(scenario), **kwargs)

    def service(self, bus: LoopBus, **kwargs: Any) -> B1500Service:
        """A ``B1500Service`` on backend visa over ``bus`` (adapter ``cli`` unless given); closed by the fixture."""
        kwargs.setdefault("registry", RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT))
        kwargs.setdefault("lock_timeout_s", 2.0)
        service = B1500Service(paths=self.paths, bus_factory=bus_factory(bus), **kwargs)
        self.services.append(service)
        return service

    def env(self, bus: LoopBus) -> dict[str, str]:
        """Environment of a child process (CLI, MCP server or the hardware suite) in this world over ``bus``: the
        root in ``$B1500_HOME`` for its test entry point (``loop_paths``); copies ``recipes/`` into the temporary root
        first (the CLI loads recipes from the repository's ``recipes/``)."""
        if not (self.root / "recipes").exists():
            shutil.copytree(REPO_ROOT / "recipes", self.root / "recipes")
        return {ENV_HOME: str(self.root), **bus.env()}

    def audit_events(self) -> list[AuditEvent]:
        """Every audit event under the data directory (daily files and run folders; the bring-up step ledgers under
        ``state/bringup/`` are no audit)."""
        events = []
        for path in sorted(self.data.rglob("*.jsonl")):
            if path.name in ("index.jsonl", "notes.jsonl") or path.parent.name == "bringup":
                continue
            events += [AuditEvent.from_json_line(line) for line in path.read_text(encoding="utf-8").splitlines()]
        return events

    def daily_events(self) -> list[AuditEvent]:
        events = []
        for path in sorted((self.state_dir / "audit").glob("*.jsonl")):
            events += [AuditEvent.from_json_line(line) for line in path.read_text(encoding="utf-8").splitlines()]
        return events

    def run_events(self, run_id: str) -> list[AuditEvent]:
        path = next(self.data.joinpath("runs").rglob(f"{run_id}/audit.jsonl"))
        return [AuditEvent.from_json_line(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def run_dir(self, run_id: str) -> Path:
        return next(p for p in self.data.joinpath("runs").rglob(run_id) if p.is_dir())

    def close(self) -> None:
        for service in self.services:
            service.close()


def make_visa_world(tmp_path: Path, **visa: Any) -> VisaWorld:
    """A world under ``tmp_path`` (module docstring); ``visa`` overrides ``visa:`` settings keys."""
    root = tmp_path / "repo"
    shutil.copytree(REPO_ROOT / "config", root / "config", ignore=shutil.ignore_patterns("local"))
    (root / "pyproject.toml").write_text("[project]\nname = 'copy'\n", encoding="utf-8")
    world = VisaWorld(root=root, data=root / "data", bus_dir=tmp_path / "bus")
    config = root / "config"
    settings = yaml.safe_load((config / "settings.example.yaml").read_text(encoding="utf-8"))
    settings["backend"] = "visa"
    settings["visa"].update({"resource": DEFAULT_RESOURCE, "lock_timeout_ms": 500, **visa})
    settings["wgfmu"] = {"library": write_dll(tmp_path / "lib" / "wgfmu.dll")}  # synthetic x64 DLL, never loaded
    world.write_local("settings.yaml", settings)
    for item in ("station", "policy"):
        shutil.copyfile(config / f"{item}.example.yaml", world.local / f"{item}.yaml")
    for folder in ("pinmaps", "duts"):
        (world.local / folder).mkdir(parents=True, exist_ok=True)
        for example in sorted((config / folder).glob("*.example.yaml")):
            shutil.copyfile(example, world.local / folder / example.name.replace(".example.yaml", ".yaml"))
    for rel, data in GENERIC_3T.items():  # test-only pin map/DUT of generic.smu_staircase (as in the goldens)
        world.write_local(rel, data)
    return world


def run_case(service: B1500Service, case: dict[str, Any]) -> RunSummary:
    """Validate a ``MEASUREMENT_CASES`` request and run it; when the tier asks for a confirmation, the test confirms
    with the plan's own summary (the test stands in for the human)."""
    validation = service.validate_plan(recipe_id=case["recipe_id"], **case["request"])
    assert validation.ok and validation.plan_id is not None, validation.message
    if validation.tier == "ok":
        return service.run_plan(validation.plan_id)
    assert validation.tier == "needs_confirmation" and validation.summary is not None
    return service.run_confirmed_plan(validation.plan_id, summary=validation.summary)


SWITCH_MNEMONICS = frozenset({"ERMOD", "ERMOD?", "ERSSP", "ERSSP?"})
SWITCH_LEARN = frozenset({"*LRN? 81", "*LRN? 62"})
"""The declared-switch traffic every transaction on the lab station example sends since WP9.2 (blueprint v2 2.6):
the pre-execute snapshot's ``ERMOD?``/``ERMOD 1``/``ERSSP?`` and SCUU/ASU read-backs, cleanup step 5 (``ERMOD 1`` +
``ERSSP p,0`` per declared port, the SCUU/ASU read-backs) and step 8 (``ERSSP?`` per port, ``*LRN? 81``/``62``)."""


def ok_commands(log: list[Any]) -> list[str]:
    """Every executed command of a simulator command log, in order."""
    return [r.command for r in log if r.outcome == "ok"]


def without_switch_traffic(log: list[Any]) -> list[str]:
    """The mnemonics of the executed commands without the declared-switch traffic (``SWITCH_MNEMONICS``,
    ``SWITCH_LEARN``), i.e. the v1/v2 measurement and cleanup flow the older assertions describe."""
    return [r.mnemonic for r in log if r.outcome == "ok" and r.mnemonic not in SWITCH_MNEMONICS
            and r.command not in SWITCH_LEARN]


def assert_selectors_restored(log: list[Any], ports: tuple[int, ...] = (0, 1, 2, 3)) -> None:
    """Cleanup steps 5 and 8 on the lab station example (SEL1/SEL2 declared present, rest open): after the last
    ``DZ`` the control mode and ``ERSSP p,0`` for every declared port, then ``CL``; after ``CL`` the read-back
    ``ERSSP? p`` of every port. Nothing switched a selector to a non-rest state after the last ``DZ``."""
    sent = ok_commands(log)
    dz = len(sent) - 1 - sent[::-1].index("DZ")
    cl = sent.index("CL", dz)
    restore = [c for c in sent[dz:cl] if c.split(" ")[0] in ("ERMOD", "ERSSP")]
    assert restore == ["ERMOD 1", *[f"ERSSP {p},0" for p in ports[:2]], "ERMOD 1",
                       *[f"ERSSP {p},0" for p in ports[2:]]], restore
    assert [c for c in sent[cl:] if c.startswith("ERSSP?")] == [f"ERSSP? {p}" for p in ports]


def bus_events(events: list[AuditEvent]) -> list[str]:
    """The bus lifecycle and lock events, in order (``lock_acquired``/``lock_released`` mark the file lock)."""
    keep = {"bus_open", "bus_lock", "bus_unlock", "bus_close", "lock_acquired", "lock_released"}
    return [e.ev for e in events if e.ev in keep]


BUS_LIFE = ["lock_acquired", "bus_open", "bus_lock", "bus_unlock", "bus_close", "lock_released"]
"""``bus_events`` of one transaction: the bus opened and locked after the instrument lock, released before it."""


def assert_visa_run(world: VisaWorld, bus: LoopBus, result: RunSummary, *, outcomes: tuple[str, ...] = ("completed",),
                    chunks: bool = True) -> str:
    """The checks every run on backend visa shares; returns the run id: completed on the hardware path (``H`` run id,
    not simulated), cleanup verified with ``LOP?``, the bus alive exactly as long as the transaction and closed,
    several VISA chunks per data read (``chunks``), the instrument safe."""
    assert result.ok and result.outcome in outcomes, result.message
    run_id = result.run_id or ""
    assert (result.backend, result.simulated) == ("visa", False) and run_id.startswith("H")
    assert result.cleanup_verified == "lop"
    assert bus_events(world.run_events(run_id)) == BUS_LIFE
    assert bus.stats.opens == bus.stats.closes and bus.lock_is_free()
    assert not chunks or bus.stats.max_chunks > 1
    bus.instrument.assert_safe()
    return run_id


def per_transaction_overhead_ms(events: list[AuditEvent]) -> Iterator[float]:
    """ATV-13: open + lock + unlock + close time of each transaction or snapshot (grouped by ``tx``)."""
    totals: dict[str, float] = {}
    for event in events:
        if event.ev in ("bus_open", "bus_lock", "bus_unlock", "bus_close") and event.tx and event.dur_ms is not None:
            totals[event.tx] = totals.get(event.tx, 0.0) + event.dur_ms
    yield from totals.values()


# -- the station's load standard -------------------------------------------------------------------------------------


LOAD = {"ls_h": 0.0, "rs_ohm": 100.0}


def with_load_standard(world: VisaWorld) -> None:
    station = yaml.safe_load((REPO_ROOT / "config" / "station.example.yaml").read_text(encoding="utf-8"))
    station["corrections"] = {"CMU1": {"load": LOAD}}
    world.write_local("station.yaml", station)


# -- C-V: the SCUU station and the MFCMU corrections -----------------------------------------------------------------


def scuu_station() -> dict[str, Any]:
    """The station example with SCUU1 recorded present (the human records it at bring-up stage L6)."""
    station = yaml.safe_load((REPO_ROOT / "config/station.example.yaml").read_text(encoding="utf-8"))
    for switch in station["switches"]:
        if switch["id"] == "SCUU1":
            switch["present"] = True
    return station


CORRECTIONS = ("cmu.phase_compensation", "cmu.correction_open", "cmu.correction_short")


def correct(service: B1500Service, pin_map: str, params: dict[str, Any] | None = None) -> None:
    for recipe_id in CORRECTIONS:
        extra = {} if recipe_id == "cmu.phase_compensation" else (params or {})
        result = run_case(service, {"recipe_id": recipe_id, "request": {"params": extra, "pin_map": pin_map}})
        assert result.ok, result.message


# -- fast BTI cases --------------------------------------------------------------------------------------------------


FAST = {"recipe_id": "wgfmu.fast_bti", "scenario": "nmos_bti",
        "request": {"params": {"vg_stress": 2.0, "stress_time": 10.0}, "pin_map": "mosfet-wgfmu",
                    "dut_profile": "nmos-wgfmu"}}

BODY = {**FAST, "request": {**FAST["request"], "pin_map": "mosfet-wgfmu-body",
                            "params": {"vg_stress": 2.0, "stress_time": 10.0, "vb": -0.5}}}


# -- a safety harness on the visa-loop bus ---------------------------------------------------------------------------


class InjectHook:
    """The hook ``acquire`` fires (``configure`` after the drain bias, before the sweep): injects ``faults`` then."""

    def __init__(self, bus: LoopBus) -> None:
        self.bus = bus
        self.at_configure: list[SimFault] = []

    def fire(self, moment: str) -> None:
        if moment == "configure":
            for fault in self.at_configure:
                self.bus.inject(fault)


def visa_harness(state_dir: Path, bus: LoopBus) -> Harness:
    settings = Settings.model_validate({"backend": "visa", "visa": {"timeout_ms": 1000, "lock_timeout_ms": 200}})
    daily = MemoryAuditSink()
    session = Session(settings, lambda: make_bus(settings, daily, rm_factory=bus.manager), daily,
                      state_dir=state_dir)
    return Harness(session=session, sim=SimpleNamespace(instrument=bus.instrument),  # type: ignore[arg-type]
                   hook=InjectHook(bus), daily=daily, run=MemoryRun(), state_dir=state_dir)  # type: ignore[arg-type]


# -- the probe's FLEX lines ------------------------------------------------------------------------------------------


FLEX_PART = ["visa library", "visa resources", "bus", "identity", "inventory", "error queue", "status byte",
             "outputs", "settings", "selectors", "spgu", "cmu CMU1", "release", "wgfmu library", "fault latch"]
"""The probe's lines without ``--wgfmu-session``: the FLEX part, then the WGFMU library probe (a file read, WP10.2)."""


# -- running a waveform recipe on backend visa -----------------------------------------------------------------------


def sim_table(case: dict[str, Any], tmp_path: Path) -> Any:
    world = make_world(tmp_path)
    world.use_scenario(case["scenario"])
    service = world.service()
    try:
        _, result = run_to_end(service, case)
    finally:
        service.close()
    assert result.ok and result.backend == "sim", result.message
    return load_run(result.run_id or "", data_root=world.data).table


class LibraryCalls(list[tuple[str, bool]]):
    """``(C function, exclusive VISA lock free)`` at each WGFMU library call (fixture ``lock_state`` of the visa-loop
    suite), each call's arguments in ``args`` (enum values as their numbers); ``checked`` once ``check_library_calls``
    ran on it."""

    def __init__(self) -> None:
        super().__init__()
        self.args: list[tuple[Any, ...]] = []
        self.checked = False


LIBRARY_WORK = frozenset({"WGFMU_execute", "WGFMU_dcforceVoltage", "WGFMU_doSelfTest", "WGFMU_doSelfCalibration"})
"""C functions that do a recipe's work (sequencer run, DC force, self-test, self-calibration)."""


def check_library_calls(calls: LibraryCalls, bus: LoopBus) -> None:
    """What every WGFMU run on backend visa shows on the fake ABI (``LoopWgfmuLibrary``, the C functions the real
    ``WgfmuDll`` calls through ctypes marshalling): the library was loaded through the binding from the synthetic x64
    DLL, every C call ran with the FLEX exclusive VISA lock released (ATV-14), each session it opened was closed and
    the last call closes one, the recipe's own work (sequencer, DC force, self-test/cal) went through it, and every
    RSU channel it connected was disconnected again."""
    assert bus.stats.wgfmu_loads >= 1, "the WGFMU binding never loaded the (fake) wgfmu.dll"
    names = [name for name, _ in calls]
    assert names and all(free for _, free in calls), "a library call while a VISA session held the lock"
    assert names.count("WGFMU_openSession") == names.count("WGFMU_closeSession") >= 1
    assert names[-1] == "WGFMU_closeSession"
    assert LIBRARY_WORK & set(names), f"the recipe's work did not go through the library: {sorted(set(names))}"
    pairs = list(zip(names, calls.args, strict=True))
    for index, (name, args) in enumerate(pairs):
        if name == "WGFMU_connect":
            later = [a for n, a in pairs[index + 1:] if n == "WGFMU_disconnect"]
            assert any(a[:1] == args[:1] for a in later), f"channel {args[0]} connected and never disconnected"
    calls.checked = True


def run_wgfmu_on_visa(world: VisaWorld, case: dict[str, Any], lock_state: LibraryCalls) -> tuple[Any, Any]:
    """Run a WGFMU ``case`` on visa (confirmation reasons: ``case["reasons"]``, default ``unverified_topology``, plus
    the recipe status's): completed, cleanup verified by ``LOP?``, the library calls as ``check_library_calls``
    requires (``lock_state``), every RSU the run used back on its rest path; returns the bus and the result."""
    bus = world.bus(case["scenario"])
    service = world.service(bus)
    validation, result = run_to_end(service, case)
    assert (validation.backend, validation.simulated) == ("visa", False)
    assert_confirmation(validation, case["recipe_id"], case.get("reasons", {"unverified_topology"}))
    assert result.ok and result.outcome == "completed", result.message
    assert (result.backend, result.simulated) == ("visa", False) and (result.run_id or "").startswith("H")
    assert result.cleanup_verified == "lop"
    # ATV-14: the library ran with the FLEX lock released; the transaction locked again and released at the end
    check_library_calls(lock_state, bus)
    assert lock_state[0][0] == "WGFMU_openSession"
    events = bus_events(world.run_events(result.run_id or ""))
    assert events[:3] == ["lock_acquired", "bus_open", "bus_lock"] and events[-3:] == ["bus_unlock", "bus_close",
                                                                                       "lock_released"]
    assert events.count("bus_unlock") == events.count("bus_lock") >= 3  # snapshot read, phase, final release
    assert bus.lock_is_free() and all(s.closed for s in bus.sessions)
    bus.sync_in()
    assert all(not s.connected and not s.running for s in bus.instrument.state.wgfmu.values())
    bus.instrument.assert_safe()
    manifest = json.loads((world.run_dir(result.run_id or "") / "manifest.json").read_text(encoding="utf-8"))
    cleanup = manifest["cleanup"]
    assert cleanup["verified"] == "lop" and not cleanup["latched_fault"]
    rsu = {k: v for k, v in cleanup["switches_after"].items() if k.startswith("RSU")}
    assert "RSU201.OUT" in rsu and set(rsu.values()) == {"open"}  # every RSU the run used is back on its rest path
    assert any("WGFMU phase 1: GPIB link unlocked" in a for a in manifest["assumptions"])
    return bus, result
