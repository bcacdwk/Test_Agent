"""Where the state of an instrument lives, and that every process finds the same place (``paths.py``
``Paths.relocated_state``, ``config.py`` and rule R-CFG-01, ``session/lock.py`` ``canonical_resource``,
``deploy/doctor.py`` ``check_data_dir``; review-v3 T13, T14).

The state folder holds the fault latch, the in-flight markers, the instrument lock and the abort files. What must hold:

- **Backend visa refuses an environment that moves it:** ``$B1500_DATA_DIR``, and ``$B1500_HOME`` naming another
  directory than the clone the package runs from (a stale ``setx`` on the lab PC would give one process another
  folder: it would not see a latched fault, not recover a crashed run, not wait for the lock). The loader reports
  ``invalid_config`` (nothing is sent) and R-CFG-01 blocks such a bundle as defence in depth. The simulator keeps both
  overrides (tests and the M3 runner). ``settings.paths.data_root`` stays a setting, with a doctor WARN on visa when it
  is not the clone's ``data/``.
- **One instrument, one name:** the lock, the marker and the abort file are named by the canonical GPIB spelling, so
  ``GPIB0::17``, ``GPIB::17`` and ``GPIB0::17::INSTR`` share them; a marker written under one spelling is recovered by a
  session configured with another.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from b1500_test_agent.config import ConfigLoader
from b1500_test_agent.deploy.doctor import check_data_dir
from b1500_test_agent.models.run import LockHolder
from b1500_test_agent.paths import ENV_DATA_DIR, ENV_HOME, Paths, package_clone
from b1500_test_agent.service import B1500Service
from b1500_test_agent.session import InflightMarker, InstrumentLock, abort_path, canonical_resource, resource_slug
from b1500_test_agent.session.inflight import marker_files, marker_path, write_inflight
from tests.support.fake_visa import DEFAULT_RESOURCE
from tests.support.plans import context, engine
from tests.support.repo import REPO_ROOT
from tests.support.visa_world import VisaWorld, bus_factory, make_visa_world
from tests.support.world import IDVG, make_world


@pytest.fixture
def visa(tmp_path: Path) -> Iterator[VisaWorld]:
    w = make_visa_world(tmp_path / "visa")
    yield w
    w.close()


# -- the environment overrides ---------------------------------------------------------------------------------------


def test_relocated_state_names_the_overrides_that_move_the_state_folder(tmp_path: Path) -> None:
    other = tmp_path / "other-clone"
    other.mkdir()
    assert Paths.from_env({}, repo_root=other).relocated_state() == []  # a repository given by the caller
    assert Paths.from_env({ENV_HOME: str(other)}).relocated_state() == [
        f"${ENV_HOME}={other.resolve().as_posix()} (this package runs from {REPO_ROOT.as_posix()})"]
    assert package_clone() == REPO_ROOT
    assert Paths.from_env({ENV_HOME: str(REPO_ROOT)}).relocated_state() == []  # names this clone: nothing moves
    data = Paths.from_env({ENV_DATA_DIR: str(tmp_path / "data")}, repo_root=REPO_ROOT)
    assert data.relocated_state() == [f"${ENV_DATA_DIR}={(tmp_path / 'data').resolve().as_posix()}"]


def test_the_visa_loop_world_keeps_its_state_in_its_own_clone(visa: VisaWorld) -> None:
    assert visa.paths.data_root == visa.root.resolve() / "data" and visa.paths.relocated_state() == []
    report = ConfigLoader(visa.paths).check()
    assert report.ok and report.backend == "visa", report.problems


def test_visa_refuses_b1500_data_dir_and_sends_nothing(visa: VisaWorld, tmp_path: Path) -> None:
    paths = Paths.from_env({ENV_DATA_DIR: str(tmp_path / "elsewhere")}, repo_root=visa.root)
    report = ConfigLoader(paths).check()
    assert not report.ok and report.backend == "visa"
    assert any(f"${ENV_DATA_DIR}=" in p.message and "unset it to use backend visa" in p.message
               for p in report.problems), report.problems
    bus = visa.bus("nmos_basic")
    service = B1500Service(paths=paths, bus_factory=bus_factory(bus), lock_timeout_s=2.0)
    visa.services.append(service)
    validation = service.validate_plan(**IDVG)
    assert (validation.ok, validation.error_code) == (False, "invalid_config")
    shutdown = service.safe_shutdown("stop")
    assert (shutdown.ok, shutdown.error_code) == (False, "invalid_config")
    assert "could NOT reach the instrument" in shutdown.message and "outputs may still be on" in shutdown.message
    assert bus.instrument.command_log == []
    # no lock, marker, latch or abort file in the relocated folder: only the audit lines of the two refused calls
    written = [p.relative_to(tmp_path / "elsewhere").parts[:2] for p in (tmp_path / "elsewhere").rglob("*.*")]
    assert written and set(written) == {("state", "audit")}, written


def test_visa_refuses_a_b1500_home_naming_another_clone(visa: VisaWorld) -> None:
    report = ConfigLoader(environ={ENV_HOME: str(visa.root)}).check()
    assert not report.ok and report.backend == "visa"
    assert any(f"${ENV_HOME}=" in p.message and "this package runs from" in p.message for p in report.problems)


def test_the_simulator_keeps_both_overrides(tmp_path: Path) -> None:
    world = make_world(tmp_path)
    env = {ENV_HOME: str(world.root), ENV_DATA_DIR: str(world.data), "B1500_CONFIG_DIR": str(world.cfg)}
    report = ConfigLoader(environ=env).check()
    assert report.ok and report.backend == "sim", report.problems


def test_r_cfg_01_blocks_a_relocated_state_folder_on_visa(tmp_path: Path) -> None:
    cfg, ctx = context(backend="visa")
    assert not [f for f in engine(cfg).evaluate(ctx, "plan").findings if f.rule_id == "R-CFG-01"]
    other = tmp_path / "other-clone"
    other.mkdir()
    for env in ({ENV_DATA_DIR: str(tmp_path / "data")}, {ENV_HOME: str(other)}):
        relocated = Paths.from_env(env, repo_root=None if ENV_HOME in env else REPO_ROOT)
        report = engine(cfg.model_copy(update={"paths": relocated})).evaluate(ctx, "plan")
        blocks = [f for f in report.findings if f.rule_id == "R-CFG-01" and f.severity == "block"]
        assert len(blocks) == 1 and "must be the clone's own" in blocks[0].message, report.findings
        assert report.tier == "blocked"
    sim_cfg, sim_ctx = context(backend="sim")
    sim_paths = Paths.from_env({ENV_DATA_DIR: str(tmp_path / "data")}, repo_root=REPO_ROOT)
    assert not [f for f in engine(sim_cfg.model_copy(update={"paths": sim_paths})).evaluate(sim_ctx, "plan").findings
                if f.rule_id == "R-CFG-01"]


def test_doctor_warns_when_visa_keeps_its_data_outside_the_clones_data_folder(visa: VisaWorld) -> None:
    bundle = ConfigLoader(visa.paths).get()
    default = check_data_dir(bundle.paths, bundle)
    assert default.status == "PASS" and "not the clone's data/" not in default.detail
    settings = yaml.safe_load((visa.local / "settings.yaml").read_text(encoding="utf-8"))
    settings["paths"] = {"data_root": "data2"}
    visa.write_local("settings.yaml", settings)
    moved = ConfigLoader(visa.paths).get()
    check = check_data_dir(moved.paths, moved)
    assert check.status == "WARN" and "settings.paths.data_root = 'data2', not the clone's data/" in check.detail


# -- one instrument, one name ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("spelling", "canonical"), [
    ("GPIB0::17::INSTR", "GPIB0::17::INSTR"), ("GPIB0::17", "GPIB0::17::INSTR"), ("GPIB::17", "GPIB0::17::INSTR"),
    ("gpib0::17::instr", "GPIB0::17::INSTR"), (" GPIB0::017 ", "GPIB0::17::INSTR"),
    ("GPIB1::17::INSTR", "GPIB1::17::INSTR"), ("GPIB0::17::96::INSTR", "GPIB0::17::96::INSTR"),
    ("SIM::nmos_basic", "SIM::nmos_basic"), ("B1500A", "B1500A"), ("TCPIP0::host::inst0::INSTR",
                                                                  "TCPIP0::host::inst0::INSTR"),
])
def test_canonical_resource(spelling: str, canonical: str) -> None:
    assert canonical_resource(spelling) == canonical


def test_spellings_of_one_gpib_instrument_share_lock_marker_and_abort_file(tmp_path: Path) -> None:
    spellings = ("GPIB0::17::INSTR", "GPIB0::17", "GPIB::17", "gpib0::17::instr")
    assert {resource_slug(s) for s in spellings} == {"gpib0-17-instr"}
    assert resource_slug("gpib0-17-instr") == "gpib0-17-instr"  # a slug is its own slug
    assert len({marker_path(tmp_path, s) for s in spellings}) == 1
    assert len({abort_path(tmp_path, s) for s in spellings}) == 1
    assert resource_slug("GPIB1::17::INSTR") != resource_slug("GPIB0::17")  # another board, another instrument
    holder = LockHolder(pid=4242, host="lab-pc", adapter="cli", since=datetime.now(UTC))
    with InstrumentLock(tmp_path, "GPIB0::17").acquire(holder):
        other = InstrumentLock(tmp_path, "GPIB0::17::INSTR")
        assert other.is_held() and other.holder() == holder


@pytest.mark.full
def test_a_marker_written_under_another_spelling_is_this_resources_and_is_recovered(visa: VisaWorld) -> None:
    assert DEFAULT_RESOURCE == "GPIB0::17::INSTR"
    marker = marker_path(visa.state_dir, "GPIB0::17")
    write_inflight(marker, InflightMarker(tx="T20261202T000000Z-dead", intent="crashed transaction",
                                          resource="GPIB0::17", backend="visa", pid=999_999, host="lab-pc",
                                          adapter="cli", since=datetime.now(UTC)))
    bus = visa.bus("nmos_basic")
    service = visa.service(bus, adapter="mcp")
    status = service.station_status(refresh=False)
    assert (status.status, status.error_code) == ("fault", "interrupted_run") and status.inflight_marker
    result = service.safe_shutdown("recover")
    assert result.ok and result.cleanup is not None and result.cleanup.verified == "lop", result.message
    assert not marker.exists() and marker_files(visa.state_dir) == []
    assert any(e.ev == "recovery_cleanup" for e in visa.audit_events())
