"""Repository-relative runtime paths: everything lives in the clone.

``config/local/`` (human-owned config), ``data/runs/`` (archive), ``data/state/`` (plans, locks, fault latch,
simulator state) and ``work/`` (agent scratch). The root is ``$B1500_HOME`` or the editable-install clone. The
overrides ``B1500_CONFIG_DIR`` (a config layer before ``config/local/``) and ``B1500_DATA_DIR`` (moves ``runs/`` and
``state/``) are for tests only. Safety invariant: backend ``visa`` refuses them and a ``B1500_HOME`` naming another
clone, because every process driving the instrument must share one state folder (``Paths.relocated_state``).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from pydantic import computed_field

from b1500_test_agent.errors import InvalidConfigError
from b1500_test_agent.models.common import ConfigProblem, StrictModel
from b1500_test_agent.models.station import PathSettings

ENV_HOME = "B1500_HOME"
ENV_CONFIG_DIR = "B1500_CONFIG_DIR"
ENV_DATA_DIR = "B1500_DATA_DIR"

_PACKAGE_DIR = Path(__file__).resolve().parent


def _env(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def _absolute(value: str | Path, base: Path) -> Path:
    """``value`` as an absolute path; relative values resolve against ``base``."""
    path = Path(value).expanduser()
    return (path if path.is_absolute() else base / path).resolve()


def package_clone() -> Path | None:
    """The clone the package runs from (editable install), else ``None``."""
    root = _PACKAGE_DIR.parents[1]
    return root if (root / "pyproject.toml").is_file() else None


def find_repo_root(environ: Mapping[str, str] | None = None) -> Path:
    """The repository root: ``$B1500_HOME`` or ``package_clone()``; raises ``InvalidConfigError`` when neither."""
    home = _env(environ).get(ENV_HOME)
    if home:
        root = _absolute(home, Path.cwd())
        if not root.is_dir():
            raise InvalidConfigError([ConfigProblem(message=f"{ENV_HOME}={home} is not a directory.")])
        return root
    root = package_clone()
    if root is None:
        raise InvalidConfigError(
            [
                ConfigProblem(
                    message=f"Cannot locate the repository from the package location {_PACKAGE_DIR}; "
                    f"set {ENV_HOME} to the clone's root directory."
                )
            ]
        )
    return root


class Paths(StrictModel):
    """Effective runtime paths. Build with ``Paths.from_env()``; ``with_settings()`` applies ``settings.paths``."""

    repo_root: Path
    config_dir: Path
    local_config_dir: Path
    override_config_dir: Path | None = None
    data_root: Path
    work_dir: Path
    data_root_from_env: bool = False
    repo_root_from_env: bool = False
    """``$B1500_HOME`` selected the repository (a test or a non-editable install)."""

    @computed_field  # type: ignore[prop-decorator]
    @property
    def state_dir(self) -> Path:
        """``<data_root>/state``: plans, locks, fault latch, in-flight marker, simulator state, audit."""
        return self.data_root / "state"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def runs_dir(self) -> Path:
        """``<data_root>/runs``: the run archive and ``index.jsonl``."""
        return self.data_root / "runs"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def recipes_dir(self) -> Path:
        """``<repo>/recipes``: recipe registry source YAML."""
        return self.repo_root / "recipes"

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None, *, repo_root: Path | None = None) -> Paths:
        """Default paths for ``repo_root`` (or the located repository) with the environment overrides applied."""
        env = _env(environ)
        root = find_repo_root(env) if repo_root is None else _absolute(repo_root, Path.cwd())
        home = repo_root is None and bool(env.get(ENV_HOME))
        cwd = Path.cwd()
        override = env.get(ENV_CONFIG_DIR) or None
        data_dir = env.get(ENV_DATA_DIR) or None
        defaults = PathSettings()
        return cls(
            repo_root=root,
            config_dir=root / "config",
            local_config_dir=root / "config" / "local",
            override_config_dir=_absolute(override, cwd) if override else None,
            data_root=_absolute(data_dir, cwd) if data_dir else _absolute(defaults.data_root, root),
            work_dir=_absolute(defaults.work_dir, root),
            data_root_from_env=data_dir is not None,
            repo_root_from_env=home,
        )

    def with_settings(self, settings: PathSettings) -> Paths:
        """Apply ``settings.paths`` (relative to the repository root); ``B1500_DATA_DIR`` still wins."""
        data_root = self.data_root if self.data_root_from_env else _absolute(settings.data_root, self.repo_root)
        work_dir = _absolute(settings.work_dir, self.repo_root)
        return self.model_copy(update={"data_root": data_root, "work_dir": work_dir})

    def relocated_state(self) -> list[str]:
        """The overrides that move the state folder away from the clone's own, as ``$NAME=<path>``.

        A process reading another state folder would miss a latched fault, a crashed run and the instrument lock, so
        backend visa refuses them (R-CFG-01). Without a package clone ``$B1500_HOME`` is the only way in and is kept.
        """
        found = []
        if self.data_root_from_env:
            found.append(f"${ENV_DATA_DIR}={self.data_root.as_posix()}")
        clone = package_clone()
        if self.repo_root_from_env and clone is not None and self.repo_root.resolve() != clone.resolve():
            found.append(f"${ENV_HOME}={self.repo_root.as_posix()} (this package runs from {clone.as_posix()})")
        return found

    def display(self, path: Path) -> str:
        """``path`` relative to the repository root (POSIX) when inside it, else absolute."""
        resolved = path.resolve()
        try:
            return resolved.relative_to(self.repo_root).as_posix()
        except ValueError:
            return resolved.as_posix()

    def report(self) -> dict[str, str]:
        """The effective directories for ``b1500 config check`` and ``station_status``."""
        report = {
            "repo_root": self.repo_root.as_posix(),
            "local_config_dir": self.display(self.local_config_dir),
            "data_root": self.display(self.data_root),
            "runs_dir": self.display(self.runs_dir),
            "state_dir": self.display(self.state_dir),
            "work_dir": self.display(self.work_dir),
        }
        if self.override_config_dir is not None:
            override = self.override_config_dir.as_posix()
            report["override_config_dir"] = f"{override} (${ENV_CONFIG_DIR}; tests/acceptance only)"
        if self.data_root_from_env:
            report["data_root"] += f" (${ENV_DATA_DIR}; tests/acceptance only)"
        return report
