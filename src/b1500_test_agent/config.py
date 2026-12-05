"""Configuration loading, per-file resolution, digests and rule R-CFG-01 (layout: ``config/README.md``).

Each item resolves on its own, first match wins: ``$B1500_CONFIG_DIR`` (tests only, ``override``), ``config/local/``
(human-owned, ``local``), committed ``config/*.example.yaml`` (``example``). Every used file is recorded with its
sha256. R-CFG-01 problems give ``invalid_config`` (structured, never a traceback); ``visa`` needs local core files,
no override folder and the clone's own state folder. One bad pin map or DUT profile disables that name only.
YAML follows the 1.2 core rules (``config_yaml``). ``ConfigLoader`` re-parses only when a digest or the paths change
and serves every thread under one lock. ``ShutdownConfig`` lets ``safe_shutdown`` and the in-flight recovery reach
the instrument while the configuration is invalid. ``init_local``/``adopt`` are the guarded bootstrap (an agent names
whose review it acts on; the report records the actor).
"""

from __future__ import annotations

import difflib
import hashlib
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, TypeVar

import yaml
from pydantic import BaseModel, Field, ValidationError

from b1500_test_agent.config_yaml import INT_TAG, construct_int, core_resolvers, yaml_problem
from b1500_test_agent.errors import InvalidConfigError
from b1500_test_agent.fsio import atomic_write_text, read_bytes
from b1500_test_agent.models.bringup import AdminActor, ConfigAdoptReport, ConfigInitReport, ConfigKind
from b1500_test_agent.models.common import (
    Backend,
    ConfigFile,
    ConfigProblem,
    ConfigReport,
    ConfigSource,
    StrictModel,
)
from b1500_test_agent.models.policy import DutProfile, Policy
from b1500_test_agent.models.routing import RSU_KIND, SELECTOR_KIND, SwitchPort, SwitchSpec
from b1500_test_agent.models.sim import SimFaultProfile
from b1500_test_agent.models.station import PinMap, Settings, SimScenario, StationProfile
from b1500_test_agent.paths import ENV_CONFIG_DIR, Paths

CORE_ITEMS: tuple[str, ...] = ("settings", "station", "policy")
"""Required config items; with ``backend: visa`` each must come from ``config/local/``."""

COLLECTIONS: tuple[str, ...] = ("pinmaps", "duts", "sim/scenarios", "sim/faults")
"""Directories of named config files (file name without suffix = name)."""

_SIM_COLLECTIONS = frozenset({"sim/scenarios", "sim/faults"})
_EXAMPLE_SUFFIX = ".example.yaml"
_LOCAL_SUFFIX = ".yaml"

DISABLED_LABELS: dict[str, tuple[str, str]] = {"pinmaps": ("pin map", "R-PIN-01"), "duts": ("DUT profile", "R-DUT-01")}
"""Collections whose files are disabled one by one when they do not load (``ConfigBundle.disabled``): the label and
the rule that blocks a plan naming a disabled file."""

ModelT = TypeVar("ModelT", bound=BaseModel)


# -- YAML ------------------------------------------------------------------------------------------------------------


class _UniqueKeyLoader(yaml.SafeLoader):
    """Safe YAML loader: duplicate keys are rejected (a repeated limit never silently wins), YAML 1.2 core scalars."""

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
    """Parse UTF-8 (BOM allowed) YAML; raises ``UnicodeDecodeError`` or ``yaml.YAMLError``."""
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


def _fingerprint(paths: Paths, found: list[_Found]) -> str:
    lines = [f"paths\t{paths.model_dump_json()}", f"layers\t{[(s, b.as_posix()) for s, b in _layers(paths)]}"]
    lines += [f"{f.source}\t{f.key}\t{f.path.as_posix()}\t{f.sha256}" for f in found]
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


# -- Bundle ----------------------------------------------------------------------------------------------------------


def _scenario_cabling(scenario: SimScenario, switch: SwitchSpec, port: SwitchPort) -> dict[str, int | None]:
    """The simulator scenario's cabling of one selector or RSU port, by input side."""
    if switch.kind == SELECTOR_KIND:
        cabling = scenario.selectors.get(port.index)
        return {} if cabling is None else {"smu": cabling.smu, "pgu": cabling.pgu}
    return {"smu": scenario.rsu_smu.get(port.index)}


def _planning_station(station: StationProfile, scenario: SimScenario | None, backend: Backend) -> StationProfile:
    """``station`` with the scenario's cabling in its null selector and RSU inputs (simulator only)."""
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
    """A validated configuration: the parsed items, the files used (keyed by item) and the effective paths;
    ``digest`` covers every used file."""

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
    """Item key -> why it does not load: no lower layer stands in and R-PIN-01/R-DUT-01 block plans naming it."""

    @property
    def backend(self) -> Backend:
        """The backend selected by the settings."""
        return self.settings.backend

    def sha256(self, key: str) -> str:
        """Digest of the file used for config item ``key``; raises ``KeyError`` for an unknown item."""
        return self.files[key].sha256

    def planning_station(self) -> StationProfile:
        """The station profile plans bind against, the plan rules read and the session's ``OutputGuard`` holds.

        On visa the configured profile. On the simulator a selector or RSU "From SMU" input recorded ``null`` takes
        the scenario's cabling, so a lab-shaped station rehearses routed plans; recorded inputs are never replaced,
        ``certainty`` stays as configured (R-ROUTE-02), and on hardware a null input keeps blocking (R-PIN-01,
        R-RSU-01) until a human records it at bring-up stage L7 or L8. ``station`` stays the file's content."""
        return _planning_station(self.station, self.sim_scenario, self.backend)

    def planning_switches(self) -> list[SwitchSpec]:
        """The switches of ``planning_station``: the guard admits them at rest, the cleanup returns them to rest."""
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
    """What ``safe_shutdown`` and the in-flight recovery run on while the configuration is invalid: the settings,
    the station profile and policy when they load, the simulator's scenario and faults, the files that do not load
    (``broken``) and the full report. It offers the members a session reads; never a plan's configuration."""

    paths: Paths
    settings: Settings
    station: StationProfile | None = None
    policy: Policy | None = None
    sim_scenario: SimScenario | None = None
    sim_faults: SimFaultProfile | None = None
    broken: list[str]
    """The files or items that do not load; empty when only a cross-file check failed."""
    report: ConfigReport

    @property
    def backend(self) -> Backend:
        return self.settings.backend

    def planning_switches(self) -> list[SwitchSpec]:
        """As ``ConfigBundle.planning_switches``; none without a station profile (instrument-wide cleanup only)."""
        if self.station is None:
            return []
        return list(_planning_station(self.station, self.sim_scenario, self.backend).switches)

    def describe(self) -> str:
        """What the shutdown ran on, e.g. ``the configuration is invalid (... does not load); used: settings``."""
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
"""What a session is built from: a valid bundle or, while the configuration is invalid, the shutdown configuration."""


def _visa_warnings(settings: Settings, policy: Policy | None) -> list[str]:
    """The settings that loosen a protection on backend visa (warnings only); none on the simulator."""
    if settings.backend != "visa":
        return []
    found: list[str] = []
    if not settings.visa.exclusive_lock:
        found.append("settings visa.exclusive_lock is false: another VISA client on this PC can send commands while a "
                     "run holds the instrument; keep it true unless a diagnosed lock problem needs otherwise")
    if policy is not None and not policy.confirmation.claude_require_user_interaction:
        found.append("policy confirmation.claude_require_user_interaction is false: run_confirmed_plan no longer asks "
                     "Claude Code to show the human an approval prompt before each call")
    return found


@dataclass
class _Build:
    """Outcome of one load: the bundle (``None`` when invalid) and the report (always)."""

    bundle: ConfigBundle | None
    report: ConfigReport


class _Builder:
    """Parses and checks one scan of the config files (rule R-CFG-01)."""

    def __init__(self, paths: Paths, found: list[_Found]) -> None:
        self.paths = paths
        self.resolved = _resolve(found)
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
                return f"sim: selected by {where} (${ENV_CONFIG_DIR}, tests and acceptance runs only)"
            return f"sim: selected by {where}"
        if found.source == "example":
            self.problem(where, "An example file can never select backend visa; copy it to "
                         "config/local/settings.yaml and edit it there.", "backend")
        if self.paths.override_config_dir is not None:
            self.problem(None, f"${ENV_CONFIG_DIR} is set: it is for tests and acceptance runs (simulator) only; "
                         "unset it to use backend visa.")
        for override in self.paths.relocated_state():
            self.problem(None, f"{override} moves the state folder (fault latch, in-flight markers, instrument lock, "
                         "abort files) away from the clone's own: tests and acceptance runs (simulator) only; unset it "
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

    def resolve_targets(self, station: StationProfile, pin_maps: dict[str, PinMap]) -> None:
        """Disable every pin map with a switch target the station does not declare (R-CFG-01); the plan rules
        (R-PIN-01, R-INV-01, R-ROUTE-01) judge everything else."""
        for name, pin_map in list(pin_maps.items()):
            where = self.paths.display(self.resolved[f"pinmaps/{name}"].path)
            unresolved = [ConfigProblem(file=where, location=f"terminals.{terminal}",
                                        message=f"{terminal} -> {target}: {problem}")
                          for terminal, target in pin_map.terminals.items()
                          if (problem := station.target_problem(target)) is not None]
            if unresolved:
                self.disable(f"pinmaps/{name}", where, unresolved)
                del pin_maps[name]

    def shutdown(self, report: ConfigReport) -> ShutdownConfig | None:
        """The ``ShutdownConfig`` of this scan, or ``None`` when the settings do not load, R-CFG-01 refuses the
        backend, or the simulator's scenario or fault profile does not load (visa: local files only)."""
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
            self.resolve_targets(station, pin_maps)
        if settings is not None:  # the knobs that loosen a protection on the instrument come first
            self.warnings[:0] = _visa_warnings(settings, policy)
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
    """Digest-cached configuration loader; one per process, safe to share between threads. ``paths`` defaults to
    ``Paths.from_env(environ)`` on every call, so a bad ``$B1500_HOME`` is reported, not raised."""

    def __init__(self, paths: Paths | None = None, *, environ: Mapping[str, str] | None = None) -> None:
        self._paths = paths
        self._environ = environ
        self._fingerprint: str | None = None
        self._last: _Build | None = None
        self._lock = threading.RLock()

    def _load(self) -> _Build:
        """One scan, and a build when the fingerprint changed, under the loader's lock."""
        with self._lock:
            return self._load_locked()

    def base_paths(self) -> Paths:
        """The effective paths before the settings apply; raises ``InvalidConfigError``."""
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
        fingerprint = _fingerprint(paths, found)
        if self._last is None or fingerprint != self._fingerprint:
            self._last = _Builder(paths, found).build()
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
        """The ``ShutdownConfig`` while the configuration is invalid; ``None`` when it is valid (use ``get``) or
        not even that loads. Never raises."""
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


# -- Local configuration bootstrap (CLI ``config init`` / ``config adopt``, guarded) -----------------------------------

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
    """Where ``config init``/``adopt`` write: ``$B1500_CONFIG_DIR`` when set (tests), else ``config/local/``."""
    return paths.override_config_dir if paths.override_config_dir is not None else paths.local_config_dir


def _write_text(path: Path, text: str, *, exclusive: bool = False) -> None:
    """Write UTF-8 text with LF line ends atomically; ``exclusive`` raises ``FileExistsError`` for an existing file."""
    atomic_write_text(path, text.replace("\r\n", "\n").replace("\r", "\n"), exclusive=exclusive)


def reviewer(by: str | None) -> str | None:
    """``--by NAME`` of a bootstrap command as one line of at most 80 characters; ``None`` when blank."""
    return " ".join(str(by or "").split())[:80] or None


AGENT_NEEDS_BY = ("an agent runs it only with --by NAME (the person whose review it acts on: station facts come from "
                  "the human); nothing was written")
"""The refusal of ``config init``/``adopt`` run by an agent without ``--by``."""

AGENT_POLICY = ("the safety policy is the human's to adopt in their own terminal: it sets the limits and tiers that "
                "decide when a plan needs their consent; nothing was written")
"""The refusal of ``config adopt --as policy`` run by an agent, with or without ``--by``."""


def init_local(paths: Paths | None = None, *, actor: AdminActor, visa: bool = False,
               by: str | None = None) -> ConfigInitReport:
    """``b1500 config init [--visa]``: copy every missing core example to ``bootstrap_dir`` and create ``pinmaps/``
    and ``duts/``; never overwrites. ``visa`` sets ``backend: visa`` in a settings file it creates. ``actor``
    (required: no caller is the human by default) and ``by`` go into the report; an agent without ``by`` is refused
    before anything is written."""
    paths = paths if paths is not None else Paths.from_env()
    target = bootstrap_dir(paths)
    who = reviewer(by)
    if actor == "agent" and who is None:
        return ConfigInitReport(ok=False, target_dir=paths.display(target), actor=actor,
                                problems=[f"config init: {AGENT_NEEDS_BY}"])
    report = ConfigInitReport(ok=True, target_dir=paths.display(target), actor=actor, by=who)  # filled below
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
    """The name a pin map or DUT profile is adopted under: its ``name`` key, else the file name stem."""
    name = data.get("name")
    if isinstance(name, str) and name:
        return name
    stem = source.name
    for suffix in (_EXAMPLE_SUFFIX, _LOCAL_SUFFIX, ".yml"):
        if stem.endswith(suffix):
            return stem[: -len(suffix)]
    return source.stem


def _breaks(paths: Paths, key: str, destination: Path, text: str) -> list[str]:
    """What adopting ``text`` as item ``key`` would break, checked in memory: a new problem, the adopted pin map or
    DUT profile disabled, or another one that loads now disabled. Problems already there do not refuse it."""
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


def adopt(source: Path, kind: ConfigKind, paths: Paths | None = None, *, actor: AdminActor,
          by: str | None = None) -> ConfigAdoptReport:
    """``b1500 config adopt FILE --as KIND``: validate ``source``, refuse it when it would break the configuration
    (``_breaks``; nothing written), back the replaced file up as ``<file>.bak``, copy the exact text (LF line ends;
    CRLF compares equal) into ``bootstrap_dir`` and run the check. ``actor`` (required: no caller is the human by
    default) and ``by`` go into the report; an agent without ``by``, or adopting the policy (it decides which plans
    need the human's consent), is refused before the file is read."""
    paths = paths if paths is not None else Paths.from_env()
    source = Path(source)
    shown = paths.display(source)
    who = reviewer(by)
    signed = {"actor": actor, "by": who}

    def refused(*problems: str, target: str | None = None) -> ConfigAdoptReport:
        return ConfigAdoptReport(ok=False, kind=kind, source=shown, target=target, problems=list(problems), **signed)

    if actor == "agent" and who is None:
        return refused(f"config adopt: {AGENT_NEEDS_BY}")
    if actor == "agent" and kind == "policy":
        return refused(f"config adopt: {AGENT_POLICY}")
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
        return ConfigAdoptReport(ok=check.ok, kind=kind, source=shown, target=target, unchanged=True, check=check,
                                 **signed)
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
                             diff=diff, check=check, **signed)
