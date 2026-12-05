"""Configuration robustness: one bad pin map or DUT profile disables that name only, YAML 1.2 core scalars, encoding
vs syntax errors, ``config adopt`` refusing a file that would break the configuration, visa loosening warnings and
atomic writes."""

from __future__ import annotations

import shutil
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from b1500_test_agent import config as config_module
from b1500_test_agent.config import ConfigLoader, adopt, check_config, load_config, load_yaml
from b1500_test_agent.deploy.doctor import check_config as doctor_config
from b1500_test_agent.paths import Paths
from b1500_test_agent.transport.sim.state import SimPersistentState, load_state_file, save_state_file
from tests.support.repo import read_yaml, write_yaml
from tests.support.world import IDVG, REPO_ROOT, World, make_world

DIODE = {"recipe_id": "basic.diode_iv", "pin_map": "diode-2t", "dut_profile": "diode-generic"}
"""A plan that names neither ``mosfet-4t`` nor ``nmos-generic``: it must keep validating beside a broken file."""


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    w = make_world(tmp_path)
    yield w
    for service in w.services:
        service.close()
    for executor in w.executors:
        executor.close()


def local(repo: Path, *parts: str) -> Path:
    return repo.joinpath("config", "local", *parts)


def copy_example(repo: Path, folder: str, name: str, target: Path) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(repo / "config" / folder / f"{name}.example.yaml", target)
    return target


def _mk(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


# -- one bad pin map or DUT profile disables that name only -------------------------------------------------------


BROKEN_FILES: dict[str, tuple[str, str, str]] = {
    # case: (folder, file name, what the warning says)
    "explorer copy": ("pinmaps", "mosfet-4t - Copy.yaml", "String should match pattern"),
    "upper case": ("duts", "NMOS.yaml", "String should match pattern"),
    "unrenamed example": ("pinmaps", "mosfet-4t.example.yaml", "Rename it to mosfet-4t.yaml"),
    "UTF-16": ("pinmaps", "draft.yaml", "Not UTF-8: the file is UTF-16 LE"),
    "syntax error": ("duts", "draft.yaml", "YAML syntax error at line 1, column"),
}


def write_broken(world: World, case: str) -> tuple[str, str]:
    """Write the broken file of ``case`` into the override folder; returns (its item key, its display path)."""
    folder, name, _ = BROKEN_FILES[case]
    path = world.cfg / folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    example = REPO_ROOT / "config" / folder / ("mosfet-4t" if folder == "pinmaps" else "nmos-generic")
    text = example.with_name(example.name + ".example.yaml").read_text(encoding="utf-8")
    if case == "UTF-16":
        path.write_bytes(text.encode("utf-16"))  # Windows PowerShell 5 `>` / Out-File: UTF-16 LE with a BOM
    elif case == "syntax error":
        path.write_text("terminals: {gate: [oops}\n", encoding="utf-8")
    else:
        path.write_text(text, encoding="utf-8")
    stem = name[: -len(".yaml")]
    return f"{folder}/{stem}", world.paths.display(path)


@pytest.mark.parametrize("case", sorted(BROKEN_FILES))
def test_one_broken_pin_map_or_dut_profile_disables_that_name_only(world: World, case: str) -> None:
    key, shown = write_broken(world, case)
    report = ConfigLoader(world.paths).check()
    assert report.ok and report.problems == [], report.problems
    [warning] = [w for w in report.warnings if "is disabled" in w]
    assert shown in warning and BROKEN_FILES[case][2] in warning, warning
    bundle = load_config(world.paths)
    folder, name = key.split("/", 1)
    assert name not in (bundle.pin_maps if folder == "pinmaps" else bundle.dut_profiles)
    assert bundle.disabled[key].startswith(f"{shown} does not load: ")
    service = world.service(adapter="mcp")
    for request in (IDVG, DIODE):  # every other plan validates
        result = service.validate_plan(**request)
        assert result.ok and result.tier in ("ok", "needs_confirmation"), (result.error_code, result.message)
    status = service.station_status()
    assert status.error_code != "invalid_config" and any("is disabled" in w for w in status.config.warnings)


@pytest.mark.parametrize(("folder", "rule"), [("pinmaps", "R-PIN-01"), ("duts", "R-DUT-01")])
def test_a_plan_naming_a_disabled_file_is_blocked_and_no_example_stands_in(world: World, folder: str,
                                                                           rule: str) -> None:
    """A broken local ``mosfet-4t``/``nmos-generic`` shadows the committed example of that name."""
    name = "mosfet-4t" if folder == "pinmaps" else "nmos-generic"
    (world.cfg / folder).mkdir(parents=True)
    (world.cfg / folder / f"{name}.yaml").write_bytes("certainty: verified\n".encode("utf-16"))
    result = world.service(adapter="mcp").validate_plan(**IDVG)
    assert (result.status, result.tier) == ("blocked", "blocked"), result.message
    [finding] = [f for f in result.findings if f.rule_id == rule and f.severity == "block"]
    assert f"{name!r} is disabled: " in finding.message and "UTF-16" in finding.message
    assert "never edit it yourself" in finding.message
    assert finding.source == world.paths.display(world.cfg / folder / f"{name}.yaml")


def test_a_fresh_process_shuts_down_on_the_valid_configuration_beside_a_broken_pin_map(world: World) -> None:
    """A broken draft pin map leaves the configuration valid: ``safe_shutdown`` runs on the full configuration."""
    write_broken(world, "syntax error")
    service = world.service(adapter="mcp")
    result = service.safe_shutdown("turn start")
    assert result.ok and result.cleanup is not None and result.cleanup.verified == "sim_state", result.message
    assert "configuration is invalid" not in result.message
    assert service.validate_plan(**IDVG).ok


# -- YAML 1.2 core scalars -------------------------------------------------------------------------------------------


def test_integers_and_booleans_follow_yaml_1_2_core() -> None:
    data = load_yaml(b"a: 010\nb: 0o10\nc: 0x10\nd: -07\ne: 1:30\nf: yes\ng: no\nh: on\ni: off\nj: true\n"
                     b"k: False\nl: 1:30.5\nm: 1.0e-3\nn: .5\no: 0b11\np: ~\n")
    assert data == {"a": 10, "b": 8, "c": 16, "d": -7, "e": "1:30", "f": "yes", "g": "no", "h": "on", "i": "off",
                    "j": True, "k": False, "l": "1:30.5", "m": 0.001, "n": 0.5, "o": "0b11", "p": None}
    assert yaml.safe_load("a: 010") == {"a": 8}  # PyYAML's own loader is left as it is


def test_a_zero_padded_channel_is_read_in_decimal(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    write_text(local(repo, "pinmaps", "padded.yaml"), "certainty: unverified\nterminals: {gate: 010, drain: 03}\n")
    bundle = load_config(Paths.from_env({}, repo_root=repo))
    assert bundle.pin_maps["padded"].terminals == {"gate": 10, "drain": 3}  # not 8 (octal)


@pytest.mark.parametrize(("text", "location"), [
    ("plans: {ttl_h: 1:30}\n", "plans.ttl_h"),  # not 90 hours (base 60)
    ("soft_limits: {voltage_v: yes}\n", "soft_limits.voltage_v"),  # not 1.0 V
    ("pulse: {soft_count: on}\n", "pulse.soft_count"),  # not 1 pulse
])
def test_base_60_and_yes_no_words_are_refused_in_numeric_fields(tmp_path: Path, text: str, location: str) -> None:
    repo = _repo(tmp_path)
    write_text(local(repo, "policy.yaml"), text)
    report = check_config(Paths.from_env({}, repo_root=repo))
    assert not report.ok and report.error_code == "invalid_config"
    assert [p.location for p in report.problems] == [location]


def _committed_yaml() -> list[Path]:
    roots = [REPO_ROOT / "config", REPO_ROOT / "recipes", REPO_ROOT / "validation"]
    return sorted(p for root in roots for p in root.rglob("*.yaml") if "local" not in p.relative_to(root).parts)


def test_every_committed_yaml_file_reads_as_before() -> None:
    """The YAML 1.2 rules change no committed configuration, recipe or record except the bare ``on:`` key of the
    reference fault profile (text under YAML 1.2, as ``TimeoutFault.on`` needs)."""
    changed = []
    for path in _committed_yaml():
        raw = path.read_bytes()
        if load_yaml(raw) != yaml.load(raw.decode("utf-8-sig"), Loader=yaml.SafeLoader):
            changed.append(path.relative_to(REPO_ROOT).as_posix())
    assert changed == ["config/sim/faults/reference.yaml"]


# -- encoding vs syntax ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("raw", "message"), [
    ("backend: sim\n".encode("utf-16"), "Not UTF-8: the file is UTF-16 LE (byte-order mark); save it as UTF-8."),
    ("backend: sim  # 5 µA\n".encode("cp1252"), "Not UTF-8: byte 0xb5 at offset 18 does not decode"),
    (b"backend: [sim\n", "YAML syntax error at line 2, column 1: expected ',' or ']'"),
    (b"sim:\n  scenario: nmos_basic\n scenario: x\n", "YAML syntax error at line 3, column 2"),
    (b"backend: sim\nbackend: visa\n", "YAML error at line 2, column 1: found duplicate key 'backend'"),
])
def test_encoding_and_syntax_problems_are_told_apart(tmp_path: Path, raw: bytes, message: str) -> None:
    repo = _repo(tmp_path)
    _mk(local(repo, "settings.yaml")).write_bytes(raw)
    report = check_config(Paths.from_env({}, repo_root=repo))
    [problem] = report.problems
    assert problem.file == "config/local/settings.yaml" and problem.message.startswith(message), problem.message
    assert ("UTF-8" in problem.message) == message.startswith("Not UTF-8")


# -- config adopt checks the candidate configuration in memory ------------------------------------------------------


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    shutil.copytree(REPO_ROOT / "config", root / "config", ignore=shutil.ignore_patterns("local"))
    (root / "pyproject.toml").write_text("[project]\nname = 'copy'\n", encoding="utf-8")
    return root


def write_text(path: Path, text: str) -> Path:
    _mk(path).write_text(text, encoding="utf-8")
    return path


def listing(repo: Path) -> list[str]:
    base = repo / "config" / "local"
    return sorted(p.relative_to(base).as_posix() for p in base.rglob("*")) if base.exists() else []


def test_adopt_of_a_pin_map_naming_an_undeclared_switch_writes_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    paths = Paths.from_env({}, repo_root=repo)
    source = write_text(tmp_path / "probe-a.yaml", "certainty: unverified\nterminals: {gate: SEL9.OUT1, drain: 3}\n")
    report = adopt(source, "pinmap", paths, actor="human")
    assert not report.ok and not report.adopted
    assert any("the file would be disabled" in p and "switch 'SEL9' is not declared" in p for p in report.problems)
    assert listing(repo) == []  # nothing written, no backup
    assert check_config(paths).ok


def test_adopt_of_a_station_that_disables_a_local_pin_map_writes_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    paths = Paths.from_env({}, repo_root=repo)
    copy_example(repo, "pinmaps", "fefet-sel", local(repo, "pinmaps", "fefet-sel.yaml"))
    station = read_yaml(repo / "config" / "station.example.yaml")
    station["switches"] = [s for s in station["switches"] if s["id"] != "SEL1"]
    report = adopt(write_yaml(tmp_path / "station.proposed.yaml", station), "station", paths, actor="human")
    assert not report.ok and not report.adopted
    assert any(p.startswith("it would disable pin map fefet-sel: config/local/pinmaps/fefet-sel.yaml does not "
                            "load: terminals.") and "SEL1" in p for p in report.problems), report.problems
    assert listing(repo) == ["pinmaps", "pinmaps/fefet-sel.yaml"]


def test_adopt_of_visa_settings_before_station_and_policy_writes_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    paths = Paths.from_env({}, repo_root=repo)
    settings = read_yaml(repo / "config" / "settings.example.yaml")
    report = adopt(write_yaml(tmp_path / "settings.yaml", {**settings, "backend": "visa"}), "settings", paths,
                   actor="human")
    assert not report.ok and not report.adopted
    assert any("Backend visa requires config/local/station.yaml" in p for p in report.problems), report.problems
    assert listing(repo) == []
    for item in ("station", "policy"):
        assert adopt(repo / "config" / f"{item}.example.yaml", item, paths, actor="human").adopted  # type: ignore[arg-type]
    final = adopt(tmp_path / "settings.yaml", "settings", paths, actor="human")
    assert final.adopted and final.ok and final.check is not None and final.check.backend == "visa"


def test_adopt_is_not_refused_for_problems_the_configuration_already_has(tmp_path: Path) -> None:
    """A broken local policy is not the adopted pin map's doing: the pin map is written; a fixed policy repairs it."""
    repo = _repo(tmp_path)
    paths = Paths.from_env({}, repo_root=repo)
    write_text(local(repo, "policy.yaml"), "soft_limits: {voltage_v: 50}\n")  # above the hard limit: invalid
    pin_map = adopt(repo / "config" / "pinmaps" / "diode-2t.example.yaml", "pinmap", paths, actor="human")
    assert pin_map.adopted and not pin_map.ok and pin_map.check is not None
    assert [p.file for p in pin_map.check.problems] == ["config/local/policy.yaml"]
    fixed = adopt(repo / "config" / "policy.example.yaml", "policy", paths, actor="human")
    assert fixed.adopted and fixed.ok and fixed.backup == "config/local/policy.yaml.bak"


# -- config check warnings ------------------------------------------------------------------------------------------


def test_loosening_knobs_warn_on_visa_only(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    for item in ("settings", "station", "policy"):
        shutil.copyfile(repo / "config" / f"{item}.example.yaml", _mk(local(repo, f"{item}.yaml")))
    settings = read_yaml(local(repo, "settings.yaml"))
    settings["visa"]["exclusive_lock"] = False
    write_yaml(local(repo, "settings.yaml"), settings)
    policy = read_yaml(local(repo, "policy.yaml"))
    policy["confirmation"] = {"claude_require_user_interaction": False}
    write_yaml(local(repo, "policy.yaml"), policy)
    paths = Paths.from_env({}, repo_root=repo)
    assert check_config(paths).warnings == []  # the simulator: no instrument to protect
    settings["backend"] = "visa"
    write_yaml(local(repo, "settings.yaml"), settings)
    loader = ConfigLoader(paths)
    report = loader.check()
    assert report.ok and report.backend == "visa"
    assert report.warnings[0].startswith("settings visa.exclusive_lock is false")
    assert report.warnings[1].startswith("policy confirmation.claude_require_user_interaction is false")
    line, _ = doctor_config(loader)
    assert line.status == "WARN" and "exclusive_lock is false" in line.detail


# -- atomic writes with a temporary file of their own -----------------------------------------------------------------


def test_threads_writing_one_config_file_never_share_a_temporary_name(tmp_path: Path) -> None:
    target = tmp_path / "local" / "station.yaml"
    errors: list[BaseException] = []
    texts = [f"name: writer-{i}\n" for i in range(16)]

    def write(text: str) -> None:
        try:
            for _ in range(25):
                config_module._write_text(target, text)
        except BaseException as exc:  # noqa: BLE001 (collected for the assertion)
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(text,)) for text in texts]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert target.read_text(encoding="utf-8") in texts
    assert sorted(p.name for p in target.parent.iterdir()) == ["station.yaml"]  # no temporary file left


def test_threads_saving_the_simulator_state_never_share_a_temporary_name(tmp_path: Path) -> None:
    path = tmp_path / "state" / "sim" / "nmos_basic.state.json"
    errors: list[BaseException] = []

    def save() -> None:
        try:
            for _ in range(25):
                save_state_file(path, SimPersistentState(scenario="nmos_basic"))
        except BaseException as exc:  # noqa: BLE001 (collected for the assertion)
            errors.append(exc)

    threads = [threading.Thread(target=save) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert load_state_file(path) is not None
    assert sorted(p.name for p in path.parent.iterdir()) == ["nmos_basic.state.json"]
