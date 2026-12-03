"""Settings and fixtures of the whole suite (pytest loads this file before every folder's own ``conftest.py``).

- ``tests/support/`` (the shared helpers) gets pytest's assertion rewriting, like a test module: a failing ``assert``
  inside a helper shows its operands.
- ``_clean_env`` (autouse): no test inherits ``B1500_HOME``, ``B1500_CONFIG_DIR``, ``B1500_DATA_DIR`` or
  ``B1500_SESSION_TAG`` from the developer's shell; a test that needs one sets it with ``monkeypatch``. Tests marked
  ``hardware`` keep the environment: they read the lab PC's configuration through it (``tests/hardware/support.py``).
"""

from __future__ import annotations

import pytest

from b1500_test_agent.paths import ENV_CONFIG_DIR, ENV_DATA_DIR, ENV_HOME
from b1500_test_agent.service import ENV_SESSION_TAG

pytest.register_assert_rewrite("tests.support")  # before any test module imports a helper

CLEANED_ENV = (ENV_HOME, ENV_CONFIG_DIR, ENV_DATA_DIR, ENV_SESSION_TAG)
"""The variables ``_clean_env`` removes for every test but the hardware ones."""


@pytest.fixture(autouse=True)
def _clean_env(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """No test inherits ``CLEANED_ENV`` from the developer's shell (module docstring)."""
    if request.node.get_closest_marker("hardware") is not None:
        return
    for name in CLEANED_ENV:
        monkeypatch.delenv(name, raising=False)
