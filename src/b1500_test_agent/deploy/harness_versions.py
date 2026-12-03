"""The two coding harnesses: their profile table, the validated versions and the one installer per harness.

``PROFILES`` holds every fact that differs between the harnesses as data (label, executable, install method, npm
package, MCP config template, generated config and example, ``harness init`` flag, permission file, skills folder,
instruction file, sign-in commands); behaviour that differs stays code in the readers. ``config/harness/validated.yaml``
names per harness the version the maintainer qualified (``write_validated`` after a qualify PASS); ``update`` installs
exactly it with the one installer: Codex from npm (``npm install -g @openai/codex@<version>``), Claude Code native
(``claude install <version>``). Commands run here are read-only (``--version``).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Final, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

HarnessName = Literal["codex", "claude"]
"""The coding harnesses this repository supports (the one definition; their facts are ``PROFILES``)."""
InstallMethod = Literal["npm", "native"]


@dataclass(frozen=True)
class HarnessProfile:
    """What differs between the harnesses as data (paths repository-relative, POSIX)."""

    name: HarnessName
    label: str
    """How messages name it."""
    executable: str
    """The CLI on ``PATH``."""
    install: InstallMethod
    """The one install method on every OS: ``npm`` (``npm install -g <package>@<version>``) or ``native`` (the
    harness's own installer, ``<executable> install <version>``)."""
    package: str
    """The npm package."""
    config_template: str
    """The committed MCP config template (``harness init`` renders it)."""
    generated_config: str
    """The gitignored, machine-specific MCP config ``harness init`` writes for this clone."""
    example_config: str
    """The committed example: the template rendered with a placeholder path."""
    init_flag: str
    """``b1500 harness init`` option that selects the harness."""
    permission_file: str
    """The committed permission file (``harness`` checks its rules)."""
    skills_dir: str
    """The folder the harness reads skills from (``sync_harness`` copies Codex's into Claude Code's)."""
    instruction_file: str
    """The project instruction file the harness loads in every session."""
    sign_in_status: tuple[str, ...]
    """Arguments after the executable that exit 0 when the harness is signed in."""
    sign_in: tuple[str, ...]
    """Arguments after the executable that sign it in (the human runs them)."""


PROFILES: Final[dict[HarnessName, HarnessProfile]] = {
    "codex": HarnessProfile(
        name="codex", label="Codex", executable="codex", install="npm", package="@openai/codex",
        config_template="config/harness/codex.config.toml", generated_config=".codex/config.toml",
        example_config=".codex/config.example.toml", init_flag="--codex", permission_file=".codex/rules/b1500.rules",
        skills_dir=".agents/skills", instruction_file="AGENTS.md", sign_in_status=("login", "status"),
        sign_in=("login",)),
    "claude": HarnessProfile(
        name="claude", label="Claude Code", executable="claude", install="native",
        package="@anthropic-ai/claude-code", config_template="config/harness/mcp.json", generated_config=".mcp.json",
        example_config=".mcp.example.json", init_flag="--claude", permission_file=".claude/settings.json",
        skills_dir=".claude/skills", instruction_file="CLAUDE.md", sign_in_status=("auth", "status"),
        sign_in=("auth", "login")),
}
"""The harness profile table (module docstring)."""
HARNESSES: Final[tuple[HarnessName, ...]] = tuple(PROFILES)
VALIDATED_FILE: Final = "config/harness/validated.yaml"
VERSION_TIMEOUT_S: Final = 30.0
_VERSION = re.compile(r"\d+\.\d+\.\d+(?:[-+.][0-9A-Za-z.]+)?")

Runner = Callable[[list[str]], tuple[int | None, str]]
"""``argv -> (exit code or None when it could not run, stdout + stderr)``."""
Which = Callable[[str], str | None]


class ValidatedError(ValueError):
    """``config/harness/validated.yaml`` is missing or invalid."""


class ValidatedVersion(BaseModel):
    """One harness entry of ``validated.yaml``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str = Field(strict=True, pattern=r"^\d+\.\d+\.\d+([-+.][0-9A-Za-z.]+)?$",
                         description="The validated version (a string: quote a version YAML reads as a number).")
    validated: date = Field(description="When the maintainer qualified it.")
    report: str = Field(min_length=1, description="The acceptance or qualify report, repository-relative.")


class ValidatedHarnesses(BaseModel):
    """``config/harness/validated.yaml``: the versions ``update`` installs, one entry per harness."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    codex: ValidatedVersion
    claude: ValidatedVersion

    def get(self, name: HarnessName) -> ValidatedVersion:
        entry: ValidatedVersion = getattr(self, name)
        return entry


def _scalar(value: str) -> str:
    """A YAML plain scalar when it reads back as the same string, else a quoted one."""
    return value if yaml.safe_load(value) == value and ":" not in value and "#" not in value else json.dumps(value)


def render_validated(validated: ValidatedHarnesses, header: str) -> str:
    """The file text: ``header`` (comment lines) and one flow-style line per harness, values aligned."""
    lines = [line for line in header.splitlines() if line.startswith("#")]
    for name in HARNESSES:
        entry = validated.get(name)
        lines.append(f"{name + ':':<7} {{version: {_scalar(entry.version)}, validated: {entry.validated.isoformat()}, "
                     f"report: {_scalar(entry.report)}}}")
    return "\n".join(lines) + "\n"


def write_validated(repo_root: Path, name: HarnessName, entry: ValidatedVersion) -> ValidatedHarnesses:
    """Bump one harness in ``validated.yaml`` (the other entry and the header stay); returns what was written. The
    result is validated before anything is written."""
    path = repo_root / VALIDATED_FILE
    current = load_validated(repo_root)
    updated = ValidatedHarnesses.model_validate({**current.model_dump(), name: entry.model_dump()})
    text = render_validated(updated, path.read_text(encoding="utf-8"))
    if ValidatedHarnesses.model_validate(yaml.safe_load(text)) != updated:
        raise ValidatedError(f"{VALIDATED_FILE}: the rendered file does not read back as written")
    path.write_text(text, encoding="utf-8", newline="\n")
    return updated


def load_validated(repo_root: Path) -> ValidatedHarnesses:
    """The validated versions of ``repo_root``; raises ``ValidatedError`` with a plain reason."""
    path = repo_root / VALIDATED_FILE
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValidatedError(f"{VALIDATED_FILE} is missing (git pull)") from exc
    except (OSError, yaml.YAMLError) as exc:
        raise ValidatedError(f"{VALIDATED_FILE} cannot be read: {exc}") from exc
    try:
        return ValidatedHarnesses.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"]) or "file"
        raise ValidatedError(f"{VALIDATED_FILE} is invalid: {where}: {first['msg']}") from exc


# -- installed CLIs --------------------------------------------------------------------------------------------------


class Installed(BaseModel):
    """A harness CLI found on ``PATH``: where and which version (``None`` when unreadable)."""

    model_config = ConfigDict(frozen=True)

    harness: HarnessName
    executable: str
    version: str | None
    raw: str = Field(description="What --version printed (first line).")


def parse_version(text: str) -> str | None:
    """The first ``x.y.z`` version in ``text`` (``codex-cli 0.170.0``, ``2.1.328 (Claude Code)``)."""
    match = _VERSION.search(text)
    return match.group() if match else None


def version_key(version: str) -> tuple[int, ...]:
    """Numeric sort key of a version (``2.1.328`` -> ``(2, 1, 328)``; a suffix is ignored)."""
    core = re.split(r"[-+]", version, maxsplit=1)[0]
    return tuple(int(part) for part in re.findall(r"\d+", core)[:3])


def run_text(argv: list[str], environ: Mapping[str, str] | None = None,
             timeout: float = VERSION_TIMEOUT_S) -> tuple[int | None, str]:
    """Run ``argv`` without a terminal and return ``(exit code, stdout + stderr)``; ``None`` when it could not run."""
    try:
        result = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=timeout, stdin=subprocess.DEVNULL, check=False,
                                env=None if environ is None else dict(environ))
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)
    return result.returncode, f"{result.stdout}{result.stderr}"


def find_installed(harness: HarnessName, *, which: Which, run: Runner) -> Installed | None:
    """The harness CLI on ``PATH`` with its version; ``None`` when it is not installed."""
    executable = which(PROFILES[harness].executable)
    if executable is None:
        return None
    code, text = run([executable, "--version"])
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    version = parse_version(first) if code == 0 else None
    return Installed(harness=harness, executable=executable, version=version, raw=first or f"exit {code}")


def default_which(environ: Mapping[str, str]) -> Which:
    """``shutil.which`` over the ``PATH`` of ``environ``."""
    path = environ.get("PATH") or environ.get("Path") or os.defpath
    return lambda name: shutil.which(name, path=path)


# -- installers ------------------------------------------------------------------------------------------------------


def installer_argv(harness: HarnessName, version: str, executable: str) -> list[str]:
    """The one installer per harness; ``executable`` is ``npm`` (an npm install, Codex) or the installed harness CLI
    (a native install, ``claude``)."""
    profile = PROFILES[harness]
    if profile.install == "npm":
        return [executable, "install", "-g", f"{profile.package}@{version}"]
    return [executable, "install", version]


def installer_command(harness: HarnessName, version: str) -> str:
    """The installer as the human types it."""
    profile = PROFILES[harness]
    return " ".join(installer_argv(harness, version, "npm" if profile.install == "npm" else profile.executable))


def installer_tool(harness: HarnessName, found: Installed | None, which: Which) -> str | None:
    """The program the installer of ``installer_argv`` starts: ``npm`` from ``PATH`` for an npm install, else the
    installed harness CLI (``found``, or the one on ``PATH``); ``None`` when it is not there."""
    profile = PROFILES[harness]
    if profile.install == "npm":
        return which("npm")
    return found.executable if found is not None else which(profile.executable)
