"""Configuration loading, per-file resolution, digests and rule R-CFG-01 (blueprint 4.1, 4.2, 2.9).

Every config item resolves on its own, first match wins:

1. ``$B1500_CONFIG_DIR/<file>.yaml`` (tests and the M3 runner only; source ``override``)
2. ``config/local/<file>.yaml`` (human-owned live config, gitignored; source ``local``)
3. ``config/<file>.example.yaml`` (committed examples; source ``example``). Simulator scenarios and fault profiles
   are committed as ``config/sim/{scenarios,faults}/<name>.yaml`` (no ``.example`` suffix).

Items: ``settings``, ``station``, ``policy`` (required), ``pinmaps/<name>``, ``duts/<name>``, and for the simulator
``sim/scenarios/<settings.sim.scenario>`` plus its ``sim/faults/<name>``. Each used file is recorded with its path
and the sha256 of its raw bytes (for plan hashes and run manifests).

R-CFG-01 (any violation → ``invalid_config``, reported as structured ``ConfigProblem``s, never a traceback):
the settings, station profile, policy and (simulator) the selected scenario and fault profile parse and validate; an
example file can never select ``backend: visa``; ``visa`` requires ``config/local/{settings,station,policy}.yaml``
(no example, no ``$B1500_CONFIG_DIR`` file, and ``$B1500_CONFIG_DIR`` must be unset), refuses ``$B1500_DATA_DIR`` and
a ``$B1500_HOME`` that names another clone (``Paths.relocated_state``: the state folder must be the clone's own) and
sees only ``config/local/`` pin maps and DUT profiles; ``policy.hard_limits`` above the code ceiling (42 V / 0.1 A)
does not validate; the station's switches must be wired to channels of fitting module types (schema).

One bad pin map or DUT profile never invalidates the configuration: a file that does not parse or validate (not
UTF-8, a YAML syntax error with its line and column, a schema error, a name that is no ``ConfigName`` such as an
Explorer copy ``mosfet-4t - Copy.yaml``, an unrenamed ``x.example.yaml`` in ``config/local/``), or a pin map whose
switch target (``SEL1.OUT1``) names no declared switch or output (blueprint v2 2.3), disables that name only
(``ConfigBundle.disabled``, with a warning): no file of a lower layer stands in, and R-PIN-01/R-DUT-01 block the
plans that name it. Channel and MFCMU-side targets without a fitting module stay warnings: the plan-phase rule
R-PIN-01 blocks the plans that use them.

YAML is read by the YAML 1.2 core rules for booleans and integers (``config_yaml``: ``010`` is ten, ``1:30`` and
``yes`` are text). ``config check`` also warns about YAML-looking files the loader never reads (``*.yml``,
``*.YAML``, unscanned folders and names), envelopes and soft bands that can never limit a plan, and on backend visa
the settings that loosen a protection (``config_lint``).

``ConfigLoader.get()`` re-reads the raw bytes on every call (cheap: a few small files) and re-parses only when a
digest, the set of files or the effective paths (``$B1500_DATA_DIR`` included) changed (the "digest cache" of
blueprint 2.9). One loader serves every thread of its process (tool calls, the MCP server's shutdown hook, the run
worker) under its lock, so a caller never gets the bundle of other files than the ones it scanned.

Emergency stop on an invalid configuration (``ConfigLoader.shutdown_config``): ``safe_shutdown`` and the in-flight
recovery must reach the instrument from any process, also while a file that invalidates the configuration (a policy
or station edit) does not load. ``ShutdownConfig`` holds what they need from the files that do load: the settings
(backend, resource, VISA and WGFMU library, data folder; R-CFG-01's backend and state-location checks hold), the
station profile when it loads (the switches the cleanup returns to rest), the policy when it loads (the cancel wait)
and on the simulator its scenario and fault profile (the simulated instrument). It names the files that do not load.
It is never a plan's configuration: plans and runs need a valid ``ConfigBundle``.

Bootstrap (blueprint v2 7.1; human-only CLI, blocked for agents by the harness rules and the guard hook):
``init_local`` copies the missing core examples into ``config/local/`` (``config init [--visa]``, never overwrites)
and ``adopt`` validates one file against its schema and against the configuration it would give (built in memory:
a new problem or a pin map or DUT profile it would disable refuses it, nothing written), shows the diff and copies it
there (``config adopt FILE --as station|settings|policy|pinmap|dut``, previous file kept as ``<file>.bak``). Both
write atomically (``fsio.atomic_write_text``). With ``$B1500_CONFIG_DIR`` set (tests, M3 runner) both write into
that directory instead, so tests never touch the clone's ``config/local/``.
"""

from __future__ import annotations

import difflib
import hashlib
import os
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, TypeVar

import yaml
from pydantic import BaseModel, Field, ValidationError

from b1500_test_agent.config_lint import envelope_warnings, policy_warnings, visa_warnings
from b1500_test_agent.config_yaml import INT_TAG, construct_int, core_resolvers, yaml_problem
from b1500_test_agent.errors import InvalidConfigError
from b1500_test_agent.fsio import atomic_write_text, read_bytes
from b1500_test_agent.models.bringup import ConfigAdoptReport, ConfigInitReport, ConfigKind
from b1500_test_agent.models.common import (
    Backend,
    ConfigFile,
    ConfigProblem,
    ConfigReport,
    ConfigSource,
    StrictModel,
)
from b1500_test_agent.models.pads import co_wired
from b1500_test_agent.models.policy import DutProfile, Policy
from b1500_test_agent.models.routing import RSU_KIND, SELECTOR_KIND, SwitchPort, SwitchSpec
from b1500_test_agent.models.sim import SimFaultProfile
from b1500_test_agent.models.station import (
    PinMap,
    Settings,
    SimScenario,
    StationProfile,
    cmu_side,
    switch_target,
)
from b1500_test_agent.paths import ENV_CONFIG_DIR, Paths

CORE_ITEMS: tuple[str, ...] = ("settings", "station", "policy")
"""Required config items; with ``backend: visa`` each must come from ``config/local/``."""

COLLECTIONS: tuple[str, ...] = ("pinmaps", "duts", "sim/scenarios", "sim/faults")
"""Directories of named config files (file name without suffix = name)."""

_SIM_COLLECTIONS = frozenset({"sim/scenarios", "sim/faults"})
_EXAMPLE_SUFFIX = ".example.yaml"
_LOCAL_SUFFIX = ".yaml"
_YAML_SUFFIXES = (".yaml", ".yml")

DISABLED_LABELS: dict[str, tuple[str, str]] = {"pinmaps": ("pin map", "R-PIN-01"), "duts": ("DUT profile", "R-DUT-01")}
"""Collections whose files are disabled one by one when they do not load (``ConfigBundle.disabled``): the label and
the rule that blocks a plan naming a disabled file."""

ModelT = TypeVar("ModelT", bound=BaseModel)


# -- YAML ------------------------------------------------------------------------------------------------------------


class _UniqueKeyLoader(yaml.SafeLoader):
    """Safe YAML loader that rejects duplicate mapping keys (a repeated limit must never silently win) and reads
    booleans and integers by the YAML 1.2 core schema (``config_yaml``: ``010`` is ten, ``1:30`` and ``yes`` are
    text)."""

    yaml_implicit_resolvers: ClassVar[dict[Any, Any]] = core_resolvers(yaml.SafeLoader)


def _construct_unique_mapping(loader: _UniqueKeyLoader, node: yaml.MappingNode) -> dict[Any, Any]:
    seen: set[Any] = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=True)
        try:
            duplicate = key in seen
            seen.add(key)
        except TypeError:  # unhashable key: construct_mapping reports it
            continue
        if duplicate:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping", node.start_mark, f"found duplicate key {key!r}", key_node.start_mark
            )
    return loader.construct_mapping(node, deep=True)


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping)
_UniqueKeyLoader.add_constructor(INT_TAG, construct_int)


def load_yaml(raw: bytes) -> Any:
    """Parse UTF-8 (optionally BOM-prefixed) YAML with the safe loader, rejecting duplicate keys; booleans and
    integers follow the YAML 1.2 core schema. Raises ``UnicodeDecodeError`` or ``yaml.YAMLError`` (worded for a
    human by ``config_yaml.yaml_problem``)."""
    return yaml.load(raw.decode("utf-8-sig"), Loader=_UniqueKeyLoader)  # a SafeLoader subclass


# -- Discovery -------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Found:
    """One config file found on disk (before parsing)."""

    key: str
    name: str
    path: Path
    source: ConfigSource
    raw: bytes
    sha256: str


def _layers(paths: Paths) -> list[tuple[ConfigSource, Path]]:
    layers: list[tuple[ConfigSource, Path]] = []
    if paths.override_config_dir is not None:
        layers.append(("override", paths.override_config_dir))
    layers.append(("local", paths.local_config_dir))
    layers.append(("example", paths.config_dir))
    return layers


def _suffix(source: ConfigSource, collection: str | None) -> str:
    if source == "example" and collection not in _SIM_COLLECTIONS:
        return _EXAMPLE_SUFFIX
    return _LOCAL_SUFFIX


def _read(key: str, name: str, path: Path, source: ConfigSource) -> _Found:
    raw = read_bytes(path)  # on Windows a sharing violation (``config adopt`` publishing the file) is retried
    return _Found(key, name, path, source, raw, hashlib.sha256(raw).hexdigest())


def _scan(paths: Paths) -> list[_Found]:
    """Every candidate config file in every layer, in resolution order (override, local, example)."""
    found: list[_Found] = []
    for source, base in _layers(paths):
        if not base.is_dir():
            continue
        for item in CORE_ITEMS:
            path = base / f"{item}{_suffix(source, None)}"
            if path.is_file():
                found.append(_read(item, item, path, source))
        for collection in COLLECTIONS:
            directory = base.joinpath(*collection.split("/"))
            if not directory.is_dir():
                continue
            suffix = _suffix(source, collection)
            for path in sorted(directory.iterdir()):
                if path.is_file() and path.name.endswith(suffix):
                    name = path.name[: -len(suffix)]
                    found.append(_read(f"{collection}/{name}", name, path, source))
    return found


def _unread_reason(rel: Path, source: ConfigSource) -> str:
    """Why the loader does not read the YAML-looking file ``rel`` (relative to its layer folder)."""
    folder = rel.parent.as_posix()
    if folder != "." and folder not in COLLECTIONS:
        return f"the loader reads only the folders {', '.join(c + '/' for c in COLLECTIONS)} of a configuration folder"
    collection = None if folder == "." else folder
    suffix = _suffix(source, collection)
    name = rel.name
    stem = name[: name.lower().rfind(".y")]
    if not name.endswith(suffix):
        if source == "example" and name.endswith(_LOCAL_SUFFIX):
            return "committed examples end in .example.yaml; your own files belong in config/local/"
        return f"the loader reads only names ending in {suffix} (lower case); rename it to {stem}{suffix}"
    item = stem.lower().removesuffix(".example")
    hint = f"; rename it to {item}{suffix}" if item in CORE_ITEMS else ""
    return f"at the top of a configuration folder the loader reads only {', '.join(CORE_ITEMS)}{hint}"


def _unscanned(paths: Paths, found: list[_Found]) -> list[str]:
    """Files that look like configuration (``*.yaml``/``*.yml`` in any letter case) but that the loader never reads:
    a ``.yml`` or ``.YAML`` name, an example without ``.example``, a file in an unscanned folder or with an unknown
    name at the top (``config check`` warns, so nobody believes such a file is in use). The example layer is checked
    at its top and in its collection folders only (``config/harness/`` belongs to the harness tooling); ``.bak``
    copies of ``config adopt`` are no YAML names."""
    read = {f.path for f in found}
    notes: list[str] = []

    def is_read(path: Path) -> bool:  # a case-insensitive file system (Windows, macOS) reads Settings.yaml as settings
        return path in read or any(r.parent == path.parent and r.name.lower() == path.name.lower()
                                   and os.path.samefile(r, path) for r in read)

    for source, base in _layers(paths):
        if not base.is_dir():
            continue
        if source == "example":
            folders = [base, *(base.joinpath(*c.split("/")) for c in COLLECTIONS)]
            candidates = [path for folder in folders if folder.is_dir() for path in folder.iterdir()]
        else:
            candidates = list(base.rglob("*"))
        for path in sorted(candidates):
            if not path.name.lower().endswith(_YAML_SUFFIXES) or not path.is_file() or is_read(path):
                continue
            notes.append(f"{paths.display(path)} is not read: {_unread_reason(path.relative_to(base), source)}.")
    return notes


def _resolve(found: list[_Found]) -> dict[str, _Found]:
    """First match per key (``found`` is in layer order)."""
    resolved: dict[str, _Found] = {}
    for item in found:
        resolved.setdefault(item.key, item)
    return resolved


def _tried(paths: Paths, key: str, collection: str | None) -> str:
    rel = key.split("/")
    tried = []
    for source, base in _layers(paths):
        path = base.joinpath(*rel[:-1], rel[-1] + _suffix(source, collection))
        tried.append(paths.display(path))
    return ", ".join(tried)


def _fingerprint(paths: Paths, found: list[_Found], unread: list[str]) -> str:
    lines = [f"paths\t{paths.model_dump_json()}", f"layers\t{[(s, b.as_posix()) for s, b in _layers(paths)]}"]
    lines += [f"{f.source}\t{f.key}\t{f.path.as_posix()}\t{f.sha256}" for f in found]
    lines += [f"unread\t{note}" for note in unread]
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


# -- Bundle ----------------------------------------------------------------------------------------------------------


def _scenario_cabling(scenario: SimScenario, switch: SwitchSpec, port: SwitchPort) -> dict[str, int | None]:
    """The simulator scenario's cabling of one switch port by input side: a 16440A selector port's SMU and SPGU
    channels (``SimScenario.selectors``), an RSU's SMU on its "From SMU" input (``SimScenario.rsu_smu`` of the RSU's
    WGFMU channel, its port index)."""
    if switch.kind == SELECTOR_KIND:
        cabling = scenario.selectors.get(port.index)
        return {} if cabling is None else {"smu": cabling.smu, "pgu": cabling.pgu}
    return {"smu": scenario.rsu_smu.get(port.index)}


def _planning_station(station: StationProfile, scenario: SimScenario | None, backend: Backend) -> StationProfile:
    """``station`` with the simulator scenario's cabling filled into its null selector and RSU inputs (see
    ``ConfigBundle.planning_station``); unchanged on visa and without a scenario."""
    if backend != "sim" or scenario is None or not (scenario.selectors or scenario.rsu_smu):
        return station
    switches = []
    changed = False
    for switch in station.switches:
        if switch.kind not in (SELECTOR_KIND, RSU_KIND):
            switches.append(switch)
            continue
        ports = {}
        for output, port in switch.ports.items():
            inputs = dict(port.inputs)
            for side, wired in _scenario_cabling(scenario, switch, port).items():
                if side in inputs and inputs[side] is None and wired is not None:
                    inputs[side] = wired  # type: ignore[index]
                    changed = True
            ports[output] = port.model_copy(update={"inputs": inputs})
        switches.append(switch.model_copy(update={"ports": ports}))
    return station.model_copy(update={"switches": switches}) if changed else station


class ConfigBundle(StrictModel):
    """A validated configuration: the parsed items, the files used (path + sha256) and the effective paths.

    ``files`` is keyed by config item (``settings``, ``pinmaps/mosfet-4t`` ...). ``digest`` covers every used file,
    so any edit gives a new digest.
    """

    paths: Paths
    settings: Settings
    station: StationProfile
    policy: Policy
    pin_maps: dict[str, PinMap]
    dut_profiles: dict[str, DutProfile]
    sim_scenario: SimScenario | None
    sim_faults: SimFaultProfile | None = None
    files: dict[str, ConfigFile]
    backend_reason: str
    warnings: list[str]
    digest: str
    disabled: dict[str, str] = Field(default_factory=dict)
    """Pin maps and DUT profiles that do not load, by item key (``pinmaps/draft``) -> why (the file and its first
    problems). The name is unavailable: it is not in ``pin_maps``/``dut_profiles``, no file of a lower layer stands in
    for it, R-PIN-01/R-DUT-01 block a plan naming it, and every other name works (one bad file never invalidates the
    configuration); ``warnings`` says so too."""

    @property
    def backend(self) -> Backend:
        """The backend selected by the settings (already checked against R-CFG-01)."""
        return self.settings.backend

    def sha256(self, key: str) -> str:
        """Digest of the file used for config item ``key``; raises ``KeyError`` for an unknown item."""
        return self.files[key].sha256

    def planning_station(self) -> StationProfile:
        """The station profile plans bind against, the plan rules read (binding, compile, ``RuleContext``, R-CFG-01)
        and the session's ``OutputGuard`` holds (``Executor.session``).

        Hardware (``visa``): the configured profile. Simulator: the configured profile, except that a 16440A selector
        input recorded ``null`` (wiring unknown) takes the simulator scenario's cabling of the same ``ERSSP`` port
        (``SimScenario.selectors``: the rehearsal wiring the simulated mainframe really has), so a lab-shaped example
        station can rehearse routed plans; likewise an RSU's "From SMU" input recorded ``null`` takes the scenario's
        ``rsu_smu`` SMU of that WGFMU channel, so the simulator holds that SMU to the input's +-25 V (R-RSU-01) as the
        hardware does once L8 records it (WP21.13). Recorded inputs are never replaced, ``certainty`` stays as
        configured (R-ROUTE-02 still asks for ``unverified_topology``), and on hardware a null input keeps blocking
        (R-PIN-01, R-RSU-01) until a human records it at bring-up stage L7 or L8 (blueprint v2 ATV-28). ``station``
        itself stays the file's content (proposals and status read it)."""
        return _planning_station(self.station, self.sim_scenario, self.backend)

    def planning_switches(self) -> list[SwitchSpec]:
        """The switches of ``planning_station``: the ones a session's guard admits at rest and its cleanup returns to
        rest and verifies."""
        return list(self.planning_station().switches)

    def report(self) -> ConfigReport:
        """The ``ok`` config report of this bundle."""
        return ConfigReport(
            ok=True,
            backend=self.backend,
            backend_reason=self.backend_reason,
            files=list(self.files.values()),
            warnings=list(self.warnings),
            paths=self.paths.report(),
            digest=self.digest,
        )


class ShutdownConfig(StrictModel):
    """What ``safe_shutdown`` and the in-flight recovery run on while the configuration is invalid (module docstring,
    "Emergency stop"): the settings, the station profile and the policy when they load, on the simulator the scenario
    and its fault profile, the files that do not load (``broken``) and the full report. Never a plan's configuration.

    It offers the members a session and the run archive read (``paths``, ``settings``, ``backend``, ``sim_scenario``,
    ``sim_faults``, ``station``, ``policy``, ``planning_switches``), so ``Executor.session``, the in-flight recovery's
    orphan finalize, ``active_run`` and the shutdown take it where they take a ``ConfigBundle``."""

    paths: Paths
    settings: Settings
    station: StationProfile | None = None
    policy: Policy | None = None
    sim_scenario: SimScenario | None = None
    sim_faults: SimFaultProfile | None = None
    broken: list[str]
    """The files (repository-relative where possible) or items that do not load; empty when only a cross-file check
    failed."""
    report: ConfigReport

    @property
    def backend(self) -> Backend:
        return self.settings.backend

    def planning_switches(self) -> list[SwitchSpec]:
        """The station's switches as ``ConfigBundle.planning_switches`` gives them; none without a station profile
        (the cleanup then runs the instrument-wide steps only)."""
        if self.station is None:
            return []
        return list(_planning_station(self.station, self.sim_scenario, self.backend).switches)

    def describe(self) -> str:
        """``the configuration is invalid (config/local/policy.yaml does not load); used: settings, station profile,
        sim scenario nmos_basic``: what the shutdown ran on."""
        used = ["settings"]
        used += ["station profile"] if self.station is not None else []
        used += ["policy"] if self.policy is not None else []
        if self.sim_scenario is not None:
            used.append(f"sim scenario {self.sim_scenario.name}")
        if self.broken:
            listed = ", ".join(self.broken[:4]) + (f" and {len(self.broken) - 4} more" if len(self.broken) > 4 else "")
            why = f"{listed} {'does' if len(self.broken) == 1 else 'do'} not load"
        else:
            why = "a cross-file check failed"
        missing = [] if self.station is not None else ["without a station profile only the instrument-wide steps ran"]
        return "; ".join([f"the configuration is invalid ({why}); used: {', '.join(used)}", *missing])


SessionConfig = ConfigBundle | ShutdownConfig
"""What a session, the shutdown and the in-flight recovery are built from: a valid bundle or, while the configuration
is invalid, the shutdown configuration."""


@dataclass
class _Build:
    """Outcome of one load: the bundle (``None`` when invalid) and the report (always)."""

    bundle: ConfigBundle | None
    report: ConfigReport


class _Builder:
    """Parses and checks one scan of the config files (rule R-CFG-01)."""

    def __init__(self, paths: Paths, found: list[_Found], unread: list[str] | None = None) -> None:
        self.paths = paths
        self.resolved = _resolve(found)
        self.unread = list(unread or [])
        self.problems: list[ConfigProblem] = []
        self.warnings: list[str] = []
        self.used: dict[str, _Found] = {}
        self.disabled: dict[str, str] = {}
        self.sim_faults: SimFaultProfile | None = None

    def problem(self, file: str | None, message: str, location: str | None = None) -> None:
        self.problems.append(ConfigProblem(file=file, location=location, message=message))

    def disable(self, key: str, where: str, problems: list[ConfigProblem]) -> None:
        """Disable the pin map or DUT profile ``key`` (``ConfigBundle.disabled``) for ``problems``, with a warning."""
        collection, name = key.split("/", 1)
        label, rule = DISABLED_LABELS[collection]
        reasons = [(f"{p.location}: {p.message}" if p.location else p.message).rstrip(".") for p in problems]
        text = "; ".join(reasons[:3]) + (f" (and {len(reasons) - 3} more)" if len(reasons) > 3 else "")
        self.disabled[key] = f"{where} does not load: {text}"
        self.warnings.append(f"{label} {name!r} is disabled: {where} does not load ({text}). Plans that name it are "
                             f"blocked ({rule}) until a human fixes the file; no other file of that name stands in.")

    def parse(self, found: _Found, model: type[ModelT], *, named: bool = False) -> ModelT | None:
        self.used[found.key] = found
        where = self.paths.display(found.path)
        if found.source != "example" and found.path.name.endswith(_EXAMPLE_SUFFIX):
            self.problem(where, f"Rename it to {found.path.name[: -len(_EXAMPLE_SUFFIX)]}.yaml: the .example suffix "
                         "is only for committed examples.")
            return None
        try:
            data = load_yaml(found.raw)
        except (yaml.YAMLError, UnicodeDecodeError) as exc:
            self.problem(where, yaml_problem(exc, found.raw))
            return None
        if not isinstance(data, dict):
            self.problem(where, "The top level must be a mapping.")
            return None
        if named:
            if "name" in data and data["name"] != found.name:
                self.problem(where, f"name {data['name']!r} differs from the file name {found.name!r}.", "name")
                return None
            data = {**data, "name": found.name}
        try:
            return model.model_validate(data)
        except ValidationError as exc:
            for err in exc.errors(include_url=False, include_input=False):
                location = ".".join(str(part) for part in err["loc"]) or None
                self.problem(where, err["msg"], location)
            return None

    def core(self, item: str, model: type[ModelT]) -> ModelT | None:
        found = self.resolved.get(item)
        if found is None:
            self.problem(item, f"No {item} file found; looked for {_tried(self.paths, item, None)}.")
            return None
        return self.parse(found, model)

    def backend_check(self, settings: Settings) -> str:
        found = self.resolved["settings"]
        where = self.paths.display(found.path)
        if settings.backend == "sim":
            if found.source == "example":
                return (f"sim: {where} is the committed example (no config/local/settings.yaml); "
                        "examples always run the simulator")
            if found.source == "override":
                return f"sim: selected by {where} (${ENV_CONFIG_DIR}, tests and M3 only)"
            return f"sim: selected by {where}"
        if found.source == "example":
            self.problem(where, "An example file can never select backend visa; copy it to "
                         "config/local/settings.yaml and edit it there.", "backend")
        if self.paths.override_config_dir is not None:
            self.problem(None, f"${ENV_CONFIG_DIR} is set: it is for tests and the M3 runner (simulator) only; "
                         "unset it to use backend visa.")
        for override in self.paths.relocated_state():
            self.problem(None, f"{override} moves the state folder (fault latch, in-flight markers, instrument lock, "
                         "abort files) away from the clone's own: tests and the M3 runner (simulator) only; unset it "
                         "to use backend visa.")
        for item in CORE_ITEMS:
            used = self.resolved.get(item)
            if used is None or used.source == "local" or used is found and found.source == "example":
                continue
            self.problem(self.paths.display(used.path),
                         f"Backend visa requires config/local/{item}.yaml (resolved to the {used.source} file).")
        return f"visa: selected by {where}; settings, station and policy must all be config/local files"

    def collection(self, prefix: str, model: type[ModelT], backend: Backend | None) -> dict[str, ModelT]:
        items: dict[str, ModelT] = {}
        skipped = 0
        for key, found in sorted(self.resolved.items()):
            if not key.startswith(f"{prefix}/"):
                continue
            if backend == "visa" and found.source != "local":
                skipped += 1
                continue
            start = len(self.problems)
            parsed = self.parse(found, model, named=True)
            if parsed is None:  # this name only: R-PIN-01/R-DUT-01 block the plans that use it
                self.disable(key, self.paths.display(found.path), self.problems[start:])
                del self.problems[start:]
            else:
                items[found.name] = parsed
        if skipped:
            self.warnings.append(f"{skipped} {prefix} file(s) outside config/local/ ignored: backend visa uses "
                                 "config/local/ only.")
        return items

    def scenario(self, settings: Settings) -> SimScenario | None:
        key = f"sim/scenarios/{settings.sim.scenario}"
        found = self.resolved.get(key)
        if found is None:
            self.problem("settings", f"Sim scenario {settings.sim.scenario!r} not found; looked for "
                         f"{_tried(self.paths, key, 'sim/scenarios')}.", "sim.scenario")
            return None
        scenario = self.parse(found, SimScenario, named=True)
        if scenario is not None and scenario.faults is not None:
            fault_key = f"sim/faults/{scenario.faults}"
            fault = self.resolved.get(fault_key)
            if fault is None:
                self.problem(self.paths.display(found.path), f"Fault profile {scenario.faults!r} not found; looked "
                             f"for {_tried(self.paths, fault_key, 'sim/faults')}.", "faults")
            else:
                self.sim_faults = self.parse(fault, SimFaultProfile, named=True)
        return scenario

    def cross_checks(self, station: StationProfile, pin_maps: dict[str, PinMap],
                     scenario: SimScenario | None) -> None:
        """Pin-map switch targets must resolve in the station (else that pin map is disabled and leaves
        ``pin_maps``); the rest are non-blocking hints, the plan-phase rules (R-PIN-01, R-INV-01, R-ROUTE-01) make
        the binding decisions; pads two or more terminals can share (``models/pads.co_wired``, not the GNDU) are
        named, since R-DUT-01 then holds every plan to the smallest envelope of them."""
        for name, pin_map in list(pin_maps.items()):
            where = self.paths.display(self.resolved[f"pinmaps/{name}"].path)
            unresolved = [ConfigProblem(file=where, location=f"terminals.{terminal}",
                                        message=f"{terminal} -> {target}: {problem}")
                          for terminal, target in pin_map.terminals.items()
                          if (problem := station.target_problem(target)) is not None]
            if unresolved:
                self.disable(f"pinmaps/{name}", where, unresolved)
                del pin_maps[name]
                continue
            for terminal, target in pin_map.terminals.items():
                ref = switch_target(target)
                side = cmu_side(target)
                if ref is not None:
                    switch = station.switch(ref[0])
                    if switch is not None and switch.present is False:
                        self.warnings.append(f"pin map {name}: {terminal} -> {target} goes through switch "
                                             f"{switch.id}, which the station declares absent.")
                elif target == "GNDU" and not station.mainframe.gndu:
                    self.warnings.append(f"pin map {name}: {terminal} uses the GNDU, which the station lacks.")
                elif side is not None:
                    module = station.module_for_channel(side[0])
                    if module is None or module.type != "MFCMU":
                        found = "no module" if module is None else f"a {module.type}"
                        self.warnings.append(f"pin map {name}: {terminal} -> {target} needs an MFCMU in slot "
                                             f"{side[0]}; the station profile has {found} there.")
                elif isinstance(target, int) and station.module_for_channel(target) is None:
                    self.warnings.append(f"pin map {name}: {terminal} -> channel {target} has no module in the "
                                         "station profile.")
            for _node, terminals in co_wired(pin_map, station):
                pads = ", ".join(f"{t} -> {pin_map.terminals[t]}" for t in terminals)
                self.warnings.append(f"pin map {name}: pads {pads} can be driven by one instrument node (the same "
                                     "channel or MFCMU side, directly or through a switch); a plan is held to the "
                                     "smallest DUT envelope of those pads.")
        if scenario is not None:
            simulated = {(s.slot, s.model) for s in scenario.slots}
            profile = {(m.slot, m.model) for m in station.modules}
            if simulated != profile:
                self.warnings.append(f"sim scenario {scenario.name}: simulated modules differ from the station "
                                     "profile (rule R-INV-01 will block affected plans).")

    def shutdown(self, report: ConfigReport) -> ShutdownConfig | None:
        """The ``ShutdownConfig`` of this scan (``report``: the full build's), or ``None`` when the settings do not
        load, an example selects visa, ``$B1500_CONFIG_DIR`` or a relocated state folder meets backend visa
        (R-CFG-01), or the simulator's scenario or fault profile does not load. On visa only ``config/local/``
        station and policy files are used."""
        settings = self.core("settings", Settings)
        if settings is None:
            return None
        before = len(self.problems)
        self.backend_check(settings)
        visa = settings.backend == "visa"
        where = self.paths.display(self.resolved["settings"].path)
        refused = [p for p in self.problems[before:]  # a station or policy outside config/local/ is only not used
                   if p.file == where or not p.message.startswith("Backend visa requires")]
        if refused:
            return None

        def item(key: str, model: type[ModelT]) -> ModelT | None:
            found = self.resolved.get(key)
            if found is None or (visa and found.source != "local"):
                return None
            return self.parse(found, model)

        station = item("station", StationProfile)
        policy = item("policy", Policy)
        scenario = None
        if not visa:
            scenario = self.scenario(settings)
            if scenario is None or (scenario.faults is not None and self.sim_faults is None):
                return None
        broken = list(dict.fromkeys(p.file for p in report.problems if p.file))
        return ShutdownConfig(paths=self.paths.with_settings(settings.paths), settings=settings, station=station,
                              policy=policy, sim_scenario=scenario, sim_faults=self.sim_faults if not visa else None,
                              broken=broken, report=report)

    def build(self) -> _Build:
        settings = self.core("settings", Settings)
        station = self.core("station", StationProfile)
        policy = self.core("policy", Policy)
        backend: Backend | None = None
        reason = ""
        paths = self.paths
        if settings is not None:
            backend = settings.backend
            reason = self.backend_check(settings)
            paths = self.paths.with_settings(settings.paths)
        pin_maps = self.collection("pinmaps", PinMap, backend)
        dut_profiles = self.collection("duts", DutProfile, backend)
        scenario = self.scenario(settings) if settings is not None and backend == "sim" else None
        if station is not None:
            self.cross_checks(station, pin_maps, scenario)
        if policy is not None:
            self.warnings += envelope_warnings(policy, dut_profiles) + policy_warnings(policy)
        self.warnings += self.unread
        if settings is not None:  # the knobs that loosen a protection on the instrument come first
            self.warnings[:0] = visa_warnings(settings, policy)
        files = {
            key: ConfigFile(key=key, path=paths.display(f.path), source=f.source, sha256=f.sha256)
            for key, f in self.used.items()
        }
        digest = hashlib.sha256(
            "\n".join(f"{k}\t{f.source}\t{f.sha256}" for k, f in sorted(files.items())).encode("utf-8")
        ).hexdigest()
        if self.problems or settings is None or station is None or policy is None:
            report = ConfigReport(
                ok=False,
                error_code="invalid_config",
                backend=backend,
                backend_reason=reason,
                files=list(files.values()),
                problems=self.problems,
                warnings=self.warnings,
                paths=paths.report(),
            )
            return _Build(None, report)
        bundle = ConfigBundle(
            paths=paths,
            settings=settings,
            station=station,
            policy=policy,
            pin_maps=pin_maps,
            dut_profiles=dut_profiles,
            sim_scenario=scenario,
            sim_faults=self.sim_faults,
            files=files,
            backend_reason=reason,
            warnings=self.warnings,
            digest=digest,
            disabled=self.disabled,
        )
        return _Build(bundle, bundle.report())


# -- Loader ----------------------------------------------------------------------------------------------------------


class ConfigLoader:
    """Digest-cached configuration loader; one per process (service, CLI), safe to share between threads.

    ``paths`` defaults to ``Paths.from_env(environ)``, evaluated on every call so a bad ``$B1500_HOME`` is reported
    as ``invalid_config`` rather than raised at construction, and a changed ``$B1500_DATA_DIR`` is seen at once.
    """

    def __init__(self, paths: Paths | None = None, *, environ: Mapping[str, str] | None = None) -> None:
        self._paths = paths
        self._environ = environ
        self._fingerprint: str | None = None
        self._last: _Build | None = None
        self._lock = threading.RLock()

    def _load(self) -> _Build:
        """One scan, and a build when the fingerprint changed, under the loader's lock (the cached build and its
        fingerprint always change together)."""
        with self._lock:
            return self._load_locked()

    def base_paths(self) -> Paths:
        """The effective paths before the settings apply (``Paths.from_env`` unless given); raises
        ``InvalidConfigError`` (e.g. a ``$B1500_HOME`` that is no directory)."""
        return self._paths if self._paths is not None else Paths.from_env(self._environ)

    def _load_locked(self) -> _Build:
        try:
            paths = self.base_paths()
        except InvalidConfigError as exc:
            self._fingerprint, self._last = None, None
            return _Build(None, ConfigReport(ok=False, error_code="invalid_config", problems=list(exc.problems)))
        try:
            found = _scan(paths)
        except OSError as exc:
            self._fingerprint, self._last = None, None
            problem = ConfigProblem(file=getattr(exc, "filename", None), message=f"Cannot read config: {exc}")
            return _Build(None, ConfigReport(ok=False, error_code="invalid_config", problems=[problem]))
        unread = _unscanned(paths, found)
        fingerprint = _fingerprint(paths, found, unread)
        if self._last is None or fingerprint != self._fingerprint:
            self._last = _Builder(paths, found, unread).build()
            self._fingerprint = fingerprint
        return self._last

    def get(self) -> ConfigBundle:
        """The current valid bundle; raises ``InvalidConfigError`` (code ``invalid_config``) otherwise."""
        build = self._load()
        if build.bundle is None:
            raise InvalidConfigError(build.report.problems)
        return build.bundle

    def check(self) -> ConfigReport:
        """The current config report; never raises."""
        return self._load().report

    def shutdown_config(self) -> ShutdownConfig | None:
        """While the configuration is invalid: what ``safe_shutdown`` and the in-flight recovery run on
        (``ShutdownConfig``; module docstring), ``None`` when not even that loads. Never raises. A valid
        configuration has no shutdown configuration (``None``): use ``get``."""
        with self._lock:
            build = self._load_locked()
            if build.bundle is not None:
                return None
            try:
                paths = self.base_paths()
                found = _scan(paths)
            except (InvalidConfigError, OSError):
                return None
            return _Builder(paths, found).shutdown(build.report)


def load_config(paths: Paths | None = None) -> ConfigBundle:
    """Load and validate the configuration once; raises ``InvalidConfigError``."""
    return ConfigLoader(paths).get()


def check_config(paths: Paths | None = None) -> ConfigReport:
    """Check the configuration once; never raises."""
    return ConfigLoader(paths).check()


# -- Local configuration bootstrap (human-only CLI ``config init`` / ``config adopt``; blueprint v2 7.1) --------------

ADOPT_TARGETS: dict[ConfigKind, tuple[str, type[BaseModel]]] = {
    "settings": ("settings.yaml", Settings),
    "station": ("station.yaml", StationProfile),
    "policy": ("policy.yaml", Policy),
    "pinmap": ("pinmaps", PinMap),
    "dut": ("duts", DutProfile),
}
"""``--as`` kind -> local file (core items) or directory (named items) and its schema."""

_BACKEND_LINE = re.compile(r"^backend:[ \t]*sim\b", re.MULTILINE)


def bootstrap_dir(paths: Paths) -> Path:
    """Where ``config init``/``config adopt`` write: ``$B1500_CONFIG_DIR`` when it is set (tests and the M3 runner,
    which must never touch the clone's ``config/local/``), else ``config/local/``."""
    return paths.override_config_dir if paths.override_config_dir is not None else paths.local_config_dir


def _write_text(path: Path, text: str, *, exclusive: bool = False) -> None:
    """Write UTF-8 text with LF line ends atomically (``fsio.atomic_write_text``: a temporary file of its own, so a
    crash or a full disk never leaves a half-written configuration file); with ``exclusive`` only when the file does
    not exist yet (``FileExistsError`` otherwise)."""
    atomic_write_text(path, text.replace("\r\n", "\n").replace("\r", "\n"), exclusive=exclusive)


def init_local(paths: Paths | None = None, *, visa: bool = False) -> ConfigInitReport:
    """``b1500 config init [--visa]`` (human only): copy every missing ``config/<item>.example.yaml`` (settings,
    station, policy) to ``<item>.yaml`` in ``bootstrap_dir`` and create its empty ``pinmaps/`` and ``duts/``
    directories. An existing file is never overwritten. ``visa`` writes ``backend: visa`` into a settings file it
    creates (a kept settings file is only reported). Pin maps and DUT profiles are adopted one by one with
    ``config adopt`` (examples are never used with backend visa). The configuration check runs at the end."""
    paths = paths if paths is not None else Paths.from_env()
    target = bootstrap_dir(paths)
    report = ConfigInitReport(ok=True, target_dir=paths.display(target))  # lists filled below, flags at the end
    for item in CORE_ITEMS:
        source = paths.config_dir / f"{item}{_EXAMPLE_SUFFIX}"
        destination = target / f"{item}{_LOCAL_SUFFIX}"
        shown = paths.display(destination)
        if destination.exists():
            report.kept.append(shown)
            if visa and item == "settings":
                try:
                    current = load_yaml(destination.read_bytes())
                except (OSError, yaml.YAMLError, UnicodeDecodeError) as exc:
                    report.problems.append(f"{shown}: cannot read it ({exc})")
                    continue
                if not isinstance(current, dict) or current.get("backend") != "visa":
                    report.notes.append(f"{shown} exists and does not select backend visa; it was kept: edit "
                                        "`backend: visa` there yourself")
            continue
        try:
            text = source.read_text(encoding="utf-8")
        except OSError as exc:
            report.problems.append(f"{paths.display(source)}: cannot read the example ({exc}; git pull)")
            continue
        if visa and item == "settings":
            text, count = _BACKEND_LINE.subn("backend: visa", text, count=1)
            if count != 1:
                report.problems.append(f"{paths.display(source)} has no `backend: sim` line to switch; copy it "
                                       "and set backend: visa by hand")
                continue
        try:
            _write_text(destination, text, exclusive=True)
        except FileExistsError:
            report.kept.append(shown)
            continue
        except OSError as exc:
            report.problems.append(f"{shown}: cannot write it ({exc})")
            continue
        report.copied.append(shown)
    for folder in ("pinmaps", "duts"):
        try:
            (target / folder).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            report.problems.append(f"{paths.display(target / folder)}: cannot create it ({exc})")
    if visa and paths.override_config_dir is not None:
        report.notes.append(f"${ENV_CONFIG_DIR} is set: backend visa refuses it (R-CFG-01); this is a test copy")
    return report.model_copy(update={"ok": not report.problems, "check": ConfigLoader(paths).check()})


def _adopted_name(source: Path, data: dict[str, Any]) -> str:
    """The name a pin map or DUT profile is adopted under: its ``name`` key, else the file name without
    ``.yaml``/``.example.yaml``."""
    name = data.get("name")
    if isinstance(name, str) and name:
        return name
    stem = source.name
    for suffix in (_EXAMPLE_SUFFIX, _LOCAL_SUFFIX, ".yml"):
        if stem.endswith(suffix):
            return stem[: -len(suffix)]
    return source.stem


def _breaks(paths: Paths, key: str, destination: Path, text: str) -> list[str]:
    """What adopting ``text`` as config item ``key`` at ``destination`` would break, found on the configuration in
    memory before anything is written: a problem the configuration does not have now (the file's own cross-file
    checks included, e.g. backend visa without local station and policy), the adopted pin map or DUT profile being
    disabled (a switch target the station does not declare), or another pin map or DUT profile that loads now being
    disabled (a station without a switch a pin map uses). Problems the configuration has already are not the file's
    doing and do not refuse it."""
    try:
        found = _scan(paths)
    except OSError as exc:
        return [f"cannot read the configuration to check the file against it: {exc}"]
    layer: ConfigSource = "override" if paths.override_config_dir is not None else "local"
    raw = text.encode("utf-8")
    candidate = _Found(key, key.split("/")[-1], destination, layer, raw, hashlib.sha256(raw).hexdigest())
    before, after = _Builder(paths, found), _Builder(paths, [candidate, *(f for f in found if f.path != destination)])
    before.build()
    after.build()
    known = {(p.file, p.location, p.message) for p in before.problems}
    broken = [f"{p.file or 'config'}{f' [{p.location}]' if p.location else ''}: {p.message}"
              for p in after.problems if (p.file, p.location, p.message) not in known]
    if key in after.disabled:
        broken.append(f"the file would be disabled: {after.disabled[key]}")
    for other in sorted(set(after.disabled) - set(before.disabled) - {key}):
        label = DISABLED_LABELS[other.split("/")[0]][0]
        broken.append(f"it would disable {label} {other.split('/', 1)[1]}: {after.disabled[other]}")
    return broken


def adopt(source: Path, kind: ConfigKind, paths: Paths | None = None) -> ConfigAdoptReport:
    """``b1500 config adopt FILE --as KIND`` (human only): validate ``source`` against the schema of ``kind``,
    check the configuration it would give in memory (``_breaks``), diff it against the local file it replaces, back
    that file up as ``<file>.bak`` and copy ``source`` (its exact text, comments included, with LF line ends) into
    ``bootstrap_dir``; then run the configuration check. A file that does not validate, or that would break the
    configuration, is refused and nothing is written; an identical file is left alone. Line ends are normalised
    before the comparison: a proposal saved with CRLF on Windows (Notepad, ``Out-File``) equals the LF file it was
    copied from."""
    paths = paths if paths is not None else Paths.from_env()
    source = Path(source)
    shown = paths.display(source)

    def refused(*problems: str, target: str | None = None) -> ConfigAdoptReport:
        return ConfigAdoptReport(ok=False, kind=kind, source=shown, target=target, problems=list(problems))

    where, model = ADOPT_TARGETS[kind]
    try:
        raw = source.read_bytes()
        data = load_yaml(raw)
        text = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except OSError as exc:
        return refused(f"cannot read {shown}: {exc}")
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        return refused(f"{shown}: {yaml_problem(exc, raw)}")
    if not isinstance(data, dict):
        return refused(f"{shown}: the top level must be a mapping")
    target_dir = bootstrap_dir(paths)
    if kind in ("pinmap", "dut"):
        name = _adopted_name(source, data)
        candidate = {**data, "name": name}
        destination = target_dir / where / f"{name}{_LOCAL_SUFFIX}"
        key = f"{where}/{name}"
    else:
        candidate = data
        destination = target_dir / where
        key = kind
    try:
        model.model_validate(candidate)
    except ValidationError as exc:
        return refused(*(f"{'.'.join(str(part) for part in err['loc']) or 'file'}: {err['msg']}"
                         for err in exc.errors(include_url=False, include_input=False)))
    target = paths.display(destination)
    if destination.exists() and destination.resolve() == source.resolve():
        return refused(f"{shown} already is the local file", target=target)
    try:
        current = destination.read_text(encoding="utf-8-sig") if destination.exists() else None
    except OSError as exc:
        return refused(f"cannot read {target}: {exc}", target=target)
    if current is not None and current == text:
        check = ConfigLoader(paths).check()
        return ConfigAdoptReport(ok=check.ok, kind=kind, source=shown, target=target, unchanged=True, check=check)
    broken = _breaks(paths, key, destination, text)
    if broken:
        return refused(*broken, target=target)
    diff = list(difflib.unified_diff((current or "").splitlines(), text.splitlines(),
                                     fromfile=target if current is not None else "/dev/null", tofile=shown,
                                     lineterm=""))
    backup: str | None = None
    try:
        if current is not None:
            backup_path = destination.with_name(destination.name + ".bak")
            _write_text(backup_path, current)
            backup = paths.display(backup_path)
        _write_text(destination, text)
    except OSError as exc:
        return refused(f"cannot write {target}: {exc}", target=target)
    check = ConfigLoader(paths).check()
    return ConfigAdoptReport(ok=check.ok, kind=kind, source=shown, target=target, adopted=True, backup=backup,
                             diff=diff, check=check)
