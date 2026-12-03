"""``_clean_env`` of ``tests/conftest.py``: a ``B1500_*`` variable set in the developer's shell reaches no test.

The fixture is autouse at the root, so every folder gets it (before, four folders had a copy and six had none). The
second test runs the first in a child pytest with the variables set: it passes with the root ``conftest.py`` and fails
without it (``--noconftest``), so the check is not vacuous.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from b1500_test_agent.paths import ENV_CONFIG_DIR, ENV_DATA_DIR, ENV_HOME
from b1500_test_agent.service import ENV_SESSION_TAG

ROOT = Path(__file__).resolve().parents[2]
VARIABLES = (ENV_HOME, ENV_CONFIG_DIR, ENV_DATA_DIR, ENV_SESSION_TAG)


def test_no_b1500_variable_reaches_this_test() -> None:
    assert {name: os.environ[name] for name in VARIABLES if name in os.environ} == {}


def _child(tmp_path: Path, *options: str) -> subprocess.CompletedProcess[str]:
    """The test above in a child pytest whose environment sets every variable."""
    env = {**os.environ, ENV_HOME: str(tmp_path / "home"), ENV_CONFIG_DIR: str(tmp_path / "config"),
           ENV_DATA_DIR: str(tmp_path / "data"), ENV_SESSION_TAG: "shell"}
    node = f"{Path(__file__).relative_to(ROOT).as_posix()}::test_no_b1500_variable_reaches_this_test"
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *options, node], cwd=ROOT,
                          env=env, capture_output=True, text=True, encoding="utf-8", timeout=300, check=False)


def test_a_shell_variable_is_removed_for_every_test(tmp_path: Path) -> None:
    clean = _child(tmp_path)
    assert clean.returncode == 0 and "1 passed" in clean.stdout, clean.stdout + clean.stderr
    leaked = _child(tmp_path, "--noconftest")
    assert leaked.returncode == 1 and "1 failed" in leaked.stdout, leaked.stdout + leaked.stderr
    assert all(name in leaked.stdout for name in VARIABLES), leaked.stdout
