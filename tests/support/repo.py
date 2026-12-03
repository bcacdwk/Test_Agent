"""The repository for the tests: its root and committed ``config/``, the validated recipe statuses, YAML read and
write, and a model round trip through JSON and YAML."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = REPO_ROOT / "config"
VALIDATED: frozenset[str] = frozenset({"sim_validated", "hw_validated"})
"""The status of a committed recipe: validated on the simulator against model truth (``sim_validated``), and on
hardware once a reviewed record promotes it (``hw_validated`` iff ``validation/hw/<recipe_id>.yaml``, enforced by
``b1500 dev recipe-check``). Tests assert this rule, never ``sim_validated`` itself, so a promotion changes no test."""


def write_yaml(path: Path, data: Any) -> Path:
    """Write ``data`` as UTF-8 YAML, creating parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return path


def read_yaml(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def assert_roundtrip(model: BaseModel) -> None:
    """The model survives JSON and YAML serialization unchanged."""
    cls = type(model)
    assert cls.model_validate_json(model.model_dump_json()) == model
    as_yaml = yaml.safe_dump(model.model_dump(mode="json"), sort_keys=False, allow_unicode=True)
    assert cls.model_validate(yaml.safe_load(as_yaml)) == model
