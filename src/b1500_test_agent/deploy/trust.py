"""Project trust of the two coding harnesses, read from the user's own harness configuration (read-only) for the
acceptance runner: Codex ``trust_level = "trusted"`` in ``$CODEX_HOME/config.toml``, Claude Code's accepted trust
dialog in ``.claude.json``. ``None`` means the configuration could not be read."""

from __future__ import annotations

import json
import os
import tomllib
from collections.abc import Mapping
from pathlib import Path

# -- Codex -----------------------------------------------------------------------------------------------------------


def codex_home(env: Mapping[str, str] | None = None) -> Path:
    environ = os.environ if env is None else env
    return Path(environ.get("CODEX_HOME") or Path.home() / ".codex")


def codex_project_trusted(repo: Path, env: Mapping[str, str] | None = None) -> bool | None:
    """Whether the user's Codex config lists ``repo`` as a trusted project (read-only; ``None`` = unknown)."""
    try:
        data = tomllib.loads((codex_home(env) / "config.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    projects = data.get("projects") if isinstance(data.get("projects"), dict) else {}
    entry = projects.get(str(repo)) or projects.get(repo.as_posix())
    return isinstance(entry, dict) and entry.get("trust_level") == "trusted"


# -- Claude Code -----------------------------------------------------------------------------------------------------


def claude_user_config(env: Mapping[str, str] | None = None) -> Path:
    """Claude Code's user config file (``$CLAUDE_CONFIG_DIR/.claude.json`` or ``~/.claude.json``)."""
    environ = os.environ if env is None else env
    base = environ.get("CLAUDE_CONFIG_DIR")
    return Path(base) / ".claude.json" if base else Path.home() / ".claude.json"


def claude_project_trusted(repo: Path, env: Mapping[str, str] | None = None) -> bool | None:
    """Whether the user accepted Claude Code's trust dialog for ``repo`` or a folder above it (``None`` = unknown).
    In an untrusted folder Claude Code loads neither ``CLAUDE.md`` nor the project's allow rules."""
    try:
        data = json.loads(claude_user_config(env).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    projects = data.get("projects") if isinstance(data, dict) and isinstance(data.get("projects"), dict) else {}
    folders = [repo, *repo.parents]
    for folder in folders:
        entry = projects.get(str(folder)) or projects.get(folder.as_posix())
        if isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is True:
            return True
    return False
