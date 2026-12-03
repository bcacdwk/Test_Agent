"""The current docs describe the present: no work-package tags, the paths they name exist, the guides by audience.

- **No work-package tags** in the README, ``docs/*.md``, the acceptance README and the folder signposts
  (``devtools/skills/commands.py`` ``SIGNPOSTS``). History lives in ``docs/design/`` and git; the roadmap (its milestone
  table names the work packages) and the generated pages are exempt.
- **Every path a guide names exists**: a path in backticks in the architecture page, the operator and maintainer
  guides and the signposts resolves under the guide's own folder, the repository, ``tests/``, ``src/``, the package
  or one of its folders
  (placeholders such as ``<family>``, wildcards, the run-time folders ``config/local/``, ``data/``, ``work/``,
  ``.venv/``, the per-machine harness configs and ``tests/fixtures/hw/``, empty until the first reviewed fixture, are
  skipped). The commands they name are checked by
  ``test_docs_commands.py`` (the same scope as ``b1500 dev lint-skills``).
- **The guides by audience**: ``docs/operator.md`` (daily use, short) and ``docs/maintainer.md`` (gate, generated
  files, cookbook, upkeep, harness contract, conventions) exist, the README's "Where to start" sends the operator and
  the maintainer to them, the deployment steps that moved there point to them, and the architecture page stays within
  its size.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from b1500_test_agent.devtools import coverage
from b1500_test_agent.devtools.skills import commands
from b1500_test_agent.devtools.skills import index as card_index

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "src" / "b1500_test_agent"
WORK_PACKAGE_TAG = re.compile(r"\bWP\d+\.\d+")
EXEMPT = {"docs/roadmap.md", coverage.COVERAGE_REL, card_index.QUESTIONS_REL}
"""The roadmap's milestone table names work packages; generated pages are written from their sources."""
PATH = re.compile(r"`([A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+/?)`")
"""A path in backticks: two or more parts, no placeholder, wildcard, space or URL."""
RUNTIME = ("config/local/", "data/", "work/", ".venv/", ".codex/config.toml", "tests/fixtures/hw/")
"""Folders that exist only at run time (gitignored), the per-machine harness config and the hardware fixtures folder
the human creates with the first reviewed fixture."""
GUIDES = ("docs/architecture.md", "docs/maintainer.md", "docs/operator.md", *commands.SIGNPOSTS)
ARCHITECTURE_MAX_BYTES = 26_000
OPERATOR_MAX_LINES = 90


def _rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def current_docs() -> list[str]:
    """README, ``docs/*.md``, the acceptance README and the signposts, without the exempt files."""
    docs = ["README.md", *(_rel(p) for p in sorted((ROOT / "docs").glob("*.md"))), "docs/acceptance/README.md",
            *commands.SIGNPOSTS]
    return [rel for rel in docs if rel not in EXEMPT and (ROOT / rel).is_file()]


def tags(text: str) -> list[str]:
    """``line: tag`` for every work-package tag of ``text``."""
    return [f"{number}: {match}" for number, line in enumerate(text.splitlines(), 1)
            for match in WORK_PACKAGE_TAG.findall(line)]


def missing_paths(text: str, folder: Path = ROOT) -> list[str]:
    """The paths in backticks of ``text`` that exist nowhere (module docstring); a signpost may also name a path
    relative to its own ``folder``."""
    bases = [folder, ROOT, ROOT / "tests", ROOT / "src", PACKAGE, *(p for p in PACKAGE.rglob("*") if p.is_dir()
                                                                     and "__pycache__" not in p.parts)]
    found = sorted(set(PATH.findall(text)))
    return [rel for rel in found if not rel.startswith(RUNTIME) and not any((base / rel).exists() for base in bases)]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


# -- no work-package tags ---------------------------------------------------------------------------------------------


def test_the_checks_find_what_they_look_for() -> None:
    text = "Kind `smu_spot` (WP7.1) runs.\nThe plan `WP30.n` ids and WPx are no tags.\n`driver/guard.py`, `no/such.py`"
    assert tags(text) == ["1: WP7.1"]
    assert missing_paths(text) == ["no/such.py"]
    assert missing_paths("`config/local/station.yaml`, `catalog/kinds/<family>.py`, `docs/*.md`") == []


def test_the_scope_is_every_current_doc() -> None:
    scope = set(current_docs())
    assert {"README.md", "docs/architecture.md", "docs/safety-model.md", "docs/deployment-windows.md",
            "docs/operator.md", "docs/maintainer.md", "docs/manuals.md", "docs/hardware-bringup.md",
            "docs/acceptance/README.md", "tests/README.md", "recipes/README.md", "config/README.md"} <= scope
    assert not scope & EXEMPT and not any(rel.startswith("docs/design/") for rel in scope)


@pytest.mark.parametrize("rel", current_docs())
def test_no_current_doc_carries_a_work_package_tag(rel: str) -> None:
    assert tags(_read(rel)) == [], f"{rel}: history goes to docs/design/ (maintainer.md, Conventions)"


# -- the paths the guides name ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("rel", GUIDES)
def test_every_path_a_guide_names_exists(rel: str) -> None:
    assert missing_paths(_read(rel), (ROOT / rel).parent) == [], rel


# -- the guides by audience -------------------------------------------------------------------------------------------


def test_the_readme_sends_each_audience_to_its_guide() -> None:
    start = _read("README.md").split("## Where to start", 1)[1].split("\n## ", 1)[0]
    rows = {row.split("|")[1].strip(): row for row in start.splitlines() if row.startswith("| ")}
    operator = rows["Operator at the lab PC"]
    assert operator.index("](docs/operator.md)") < operator.index("](docs/deployment-windows.md)")
    maintainer = rows["Maintainer or developer"]
    order = [maintainer.index(f"](docs/{name}.md)") for name in ("architecture", "safety-model", "maintainer")]
    assert order == sorted(order) and maintainer.index("](docs/maintainer.md)") < maintainer.index("](tests/README.md)")


def test_the_operator_guide_holds_the_daily_routine_the_deployment_points_to() -> None:
    operator = _read("docs/operator.md")
    assert len(operator.splitlines()) <= OPERATOR_MAX_LINES
    for heading in ("## Start of the day", "## Working with the agent", "## Updates", "## End of the measurement day"):
        assert heading in operator, heading
    for needle in ("uv run b1500 update", "data\\state\\bringup\\", "work\\bringup\\", "OD30-9", "hard kill",
                   "power plan", "(hw_l1 or hw_l2 or hw_l3)", "ToUniversalTime"):
        assert needle in operator, needle
    deployment = _read("docs/deployment-windows.md")
    for step in ("### Step 11 — End of the measurement day", "### Step 12 — Daily use and updates"):
        body = deployment.split(step, 1)[1].split("\n#", 1)[0]
        assert "](operator.md)" in body, step


def test_the_maintainer_guide_covers_its_topics() -> None:
    text = _read("docs/maintainer.md")
    for heading in ("## The gate and the generated files", "## How we work", "## Acceptance and qualification",
                    "## Cookbook", "## Upkeep", "## Supporting a coding harness", "## Conventions"):
        assert heading in text, heading
    for change in ("**A recipe**", "**A card**", "**An analysis method**", "**A rule**", "**A measurement kind**",
                   "**A simulator device**", "**A bring-up step**", "**A harness**"):
        assert change in text, change
    for generated in (card_index.INDEX_REL, card_index.KNOWLEDGE_REL, card_index.QUESTIONS_REL, coverage.COVERAGE_REL,
                      ".claude/skills/"):
        assert f"`{generated}" in text, generated


def test_the_architecture_page_stays_within_its_size() -> None:
    assert len(_read("docs/architecture.md").encode("utf-8")) <= ARCHITECTURE_MAX_BYTES
