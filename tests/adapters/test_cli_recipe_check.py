"""``b1500 dev recipe-check [--json]`` exits 0 iff the recipe tree has no problems (the committed tree is a gate
step); an owner-accepted exception file in ``validation/hw/exceptions/`` is checked against its model, not flagged."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from b1500_test_agent.adapters.cli import app
from b1500_test_agent.paths import ENV_CONFIG_DIR, ENV_DATA_DIR, ENV_HOME
from tests.support.repo import REPO_ROOT

runner = CliRunner()


@pytest.fixture
def clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A temporary clone with a copy of recipes/, the test cards they point at and the reviewed hardware records
    (``validation/hw/``: a promoted recipe needs its record), selected through B1500_HOME."""
    for name in (ENV_CONFIG_DIR, ENV_DATA_DIR):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "clone"
    shutil.copytree(REPO_ROOT / "recipes", root / "recipes")
    cards = Path(".agents", "skills", "b1500-test", "cards")
    shutil.copytree(REPO_ROOT / cards, root / cards)  # recipe `card:` paths must resolve
    shutil.copytree(REPO_ROOT / "validation" / "hw", root / "validation" / "hw")
    (root / "pyproject.toml").write_text("[project]\nname = 'copy'\n", encoding="utf-8")
    monkeypatch.setenv(ENV_HOME, str(root))
    return root


def test_problems_exit_non_zero_with_json(clone: Path) -> None:
    path = clone / "recipes" / "mosfet" / "idvg.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("kind: smu_staircase", "kind: warp_drive"),
                    encoding="utf-8")
    result = runner.invoke(app, ["dev", "recipe-check", "--json"])
    assert result.exit_code == 1
    report = json.loads(result.output)
    assert report["ok"] is False
    assert report["problems"] and all(p.startswith("recipes/mosfet/idvg.yaml: ") for p in report["problems"])
    assert any("unknown kind 'warp_drive'" in p for p in report["problems"])
    assert {r["id"] for r in report["recipes"]} >= {"mosfet.idvg", "system.self_test"}


def _exception(clone: Path, name: str, data: dict[str, Any] | str) -> Path:
    folder = clone / "validation" / "hw" / "exceptions"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(data if isinstance(data, str) else yaml.safe_dump(data), encoding="utf-8")
    return path


ACCEPTED = {"step": "L2.A3", "reason": "no 1 Ohm standard on this station", "accepted_by": "Owner",
            "accepted_on": "2026-12-04"}


def test_an_owner_accepted_exception_file_is_checked_not_flagged(clone: Path) -> None:
    _exception(clone, "L2.A3.yaml", ACCEPTED)
    result = runner.invoke(app, ["dev", "recipe-check", "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    row = next(r for r in report["records"] if r["path"] == "validation/hw/exceptions/L2.A3.yaml")
    assert (row["step"], row["stage"], row["key"], row["problems"]) == ("L2.A3", "L2", None, [])
    assert any(n.startswith("validation/hw/exceptions/L2.A3.yaml: owner-accepted exception of L2.A3")
               for n in report["notes"])
    text = runner.invoke(app, ["dev", "recipe-check"])
    assert text.exit_code == 0 and "and 1 exception file(s) in validation/hw" in text.output


@pytest.mark.parametrize(("name", "data", "problem"), [
    ("L2.A4.yaml", ACCEPTED, "the exception of L2.A3 is named L2.A3.yaml"),
    ("L2.A3.yaml", {**ACCEPTED, "reason": " "}, "not an accepted exception (step, reason, accepted_by, accepted_on)"),
    ("L2.A3.yaml", {k: v for k, v in ACCEPTED.items() if k != "accepted_by"}, "not an accepted exception"),
    ("L2.A3.yaml", {**ACCEPTED, "step": "L2.X3"}, "not an accepted exception"),
    ("L2.A3.yaml", "step: [unclosed", "not an accepted exception"),
    ("L2.A3.txt", "step: L2.A3", "an exception file is <step>.yaml"),
])
def test_an_invalid_exception_file_is_a_problem(clone: Path, name: str, data: dict[str, Any] | str,
                                                problem: str) -> None:
    _exception(clone, name, data)
    result = runner.invoke(app, ["dev", "recipe-check", "--json"])
    assert result.exit_code == 1, result.output
    report = json.loads(result.output)
    found = [p for p in report["problems"] if p.startswith(f"validation/hw/exceptions/{name}: ")]
    assert len(found) == 1 and problem in found[0], report["problems"]
    assert not any("owner-accepted exception" in n for n in report["notes"])
    text = runner.invoke(app, ["dev", "recipe-check"]).output
    assert "and 1 exception file(s) in validation/hw" in text  # counted by its folder, never as a hardware record
