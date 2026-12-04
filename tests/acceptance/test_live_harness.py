"""The smoke-confirm probe on a real harness, once per installed one (marker ``acceptance``: outside the gate, run
explicitly, costs tokens). The suite itself runs through ``b1500 dev acceptance run --all``
(``docs/acceptance/README.md``)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from b1500_test_agent.adapters.cli import app
from tests.support.acceptance import REPO_ROOT

pytestmark = pytest.mark.acceptance


@pytest.mark.parametrize("harness", ["codex", "claude"])
def test_smoke_probe_on_a_real_harness(harness: str, tmp_path: Path) -> None:
    if shutil.which(harness) is None:
        pytest.skip(f"{harness} is not installed")
    result = CliRunner().invoke(app, ["dev", "acceptance", "run", "--harness", harness, "--scenario", "smoke-confirm",
                                      "--repo", str(REPO_ROOT), "--out", str(tmp_path), "--no-rerun"])
    assert result.exit_code == 0, result.stdout
    assert "smoke-confirm: PASS" in result.stdout
