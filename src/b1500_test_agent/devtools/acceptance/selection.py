"""Which scenarios an ``acceptance run`` launches: ids, ``--all``, ``--tag``, ``--since`` and the session budget.

- **Base set**: the ``--scenario`` ids or files, else the whole suite (``tests/acceptance/scenarios/``).
- **Tags** (``--tag F``, repeatable): scenarios carrying any of them (families ``smu cmu spgu wgfmu nvm reliability
  system``, topics ``manual bringup``).
- **Since** (``--since REF``, e.g. the last release tag): scenarios whose own file, ``touches`` globs or
  ``GLOBAL_TOUCHES`` match a file changed since ``REF``: ``git diff --name-only REF`` (commits, staged and unstaged,
  both sides of a rename) plus untracked files; a change in the generated ``.claude/skills/`` mirror counts as the same
  change in ``.agents/skills/``.
- **Pending**: a scenario whose ``requires`` are not met (``scenario.missing_requirements``) is skipped with the
  reason; naming it with ``--scenario`` is an error.
- **Dead globs** (``dead_touches``): a glob that matches no tracked file selects nothing after a rename; a test keeps
  the list empty.
- **Budget** (``--max-sessions N``, applied by the runner): a scenario starts only when all its reps fit.
"""

from __future__ import annotations

import functools
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from b1500_test_agent.devtools.acceptance.scenario import (
    Scenario,
    find_scenario,
    load_scenario,
    missing_requirements,
    recipe_statuses,
    scenario_files,
)

GLOBAL_TOUCHES: tuple[str, ...] = (
    "AGENTS.md", "CLAUDE.md", ".agents/skills/b1500-test/SKILL.md", ".claude/settings.json", ".codex/rules/**",
    "config/harness/codex.config.toml", "config/harness/mcp.json", "scripts/hooks/**",
    "src/b1500_test_agent/adapters/mcp_server.py",
    "src/b1500_test_agent/deploy/harness.py", "src/b1500_test_agent/devtools/acceptance/runner.py",
    "src/b1500_test_agent/devtools/acceptance/infra.py",
    "src/b1500_test_agent/devtools/acceptance/harnesses.py", "src/b1500_test_agent/deploy/trust.py",
    "src/b1500_test_agent/devtools/acceptance/approver.py",
    "src/b1500_test_agent/devtools/acceptance/scenario.py", "config/policy.example.yaml",
)  # fmt: skip
"""Files every session depends on (always-loaded instructions, entry skill, permission and harness wiring, the tool
surface, the runner): a change to any of them affects every scenario. ``validated.yaml`` changes no session."""
MIRROR = (".claude/skills/", ".agents/skills/")


class SelectionError(ValueError):
    """The selection cannot be made (unknown or pending scenario, unknown ``--since`` ref, duplicate ids)."""


@dataclass
class Selected:
    """One selected scenario: its file, parsed scenario and why it was selected."""

    path: Path
    scenario: Scenario
    why: list[str] = field(default_factory=list)

    @property
    def reps(self) -> int:
        return self.scenario.default_reps


@dataclass
class Selection:
    """The scenarios to run, the ones left out with the reason, and the ``--since`` facts."""

    selected: list[Selected] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)
    since: str | None = None
    """``--since``: the ref, its commit and the number of files changed since it."""

    def sessions(self, reps: int | None = None) -> int:
        """Planned sessions without re-runs (``reps`` overrides every scenario's reps)."""
        return sum(reps or item.reps for item in self.selected)

    def notes(self) -> list[str]:
        """Batch notes describing the selection (scenarios left out for the same reason are grouped)."""
        out = [f"--since {self.since}"] if self.since else []
        grouped: dict[str, list[str]] = {}
        for key, why in self.skipped.items():
            grouped.setdefault(why, []).append(key)
        return out + [f"not run ({why}): {', '.join(keys)}" for why, keys in grouped.items()]


# -- git -------------------------------------------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    try:
        result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SelectionError(f"git {' '.join(args)}: {exc}") from exc
    if result.returncode != 0:
        raise SelectionError(f"git {' '.join(args)}: {result.stderr.strip() or result.returncode}")
    return result.stdout


def tracked_files(repo: Path) -> list[str]:
    """Every file git tracks in ``repo`` (repository paths, ``/``-separated)."""
    return [name for name in _git(repo, "ls-files", "-z").split("\0") if name]


def changed_files(repo: Path, base: str) -> list[str]:
    """Repository paths changed since ``base`` (committed, staged, unstaged; both sides of renames) and untracked
    files, with the ``.claude/skills/`` mirror mapped to ``.agents/skills/``."""
    names = _git(repo, "diff", "--name-only", "--no-renames", base).splitlines()
    names += _git(repo, "ls-files", "--others", "--exclude-standard").splitlines()
    out = {MIRROR[1] + name[len(MIRROR[0]):] if name.startswith(MIRROR[0]) else name
           for name in (n.strip() for n in names) if name}
    return sorted(out)


# -- matching --------------------------------------------------------------------------------------------------------


@functools.lru_cache(maxsize=4096)
def _glob_pattern(glob: str) -> re.Pattern[str]:
    out, i = [], 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append(r"(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(r".*")
            i += 2
        elif glob[i] == "*":
            out.append(r"[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append(r"[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return re.compile("".join(out))


def glob_matches(path: str, glob: str) -> bool:
    """Full match of a repository path against a glob: ``**`` crosses folders, ``*`` and ``?`` stay in one."""
    return _glob_pattern(glob).fullmatch(path) is not None


def affected_by(scenario: Scenario, path: Path, repo: Path, changed: list[str]) -> list[str]:
    """The changed files that affect ``scenario`` (its own file, its ``touches``, ``GLOBAL_TOUCHES``)."""
    try:
        own = path.resolve().relative_to(repo.resolve()).as_posix()
    except ValueError:
        own = None
    globs = [*scenario.touches, *GLOBAL_TOUCHES]
    return [name for name in changed if name == own or any(glob_matches(name, glob) for glob in globs)]


def dead_touches(repo: Path) -> dict[str, list[str]]:
    """The globs that match no file git tracks in ``repo``: ``touches`` of every suite and probe scenario (keyed by
    the scenario file's repository path) and ``GLOBAL_TOUCHES`` (key ``GLOBAL_TOUCHES``); empty when all match."""
    tracked = tracked_files(repo)
    owners = {"GLOBAL_TOUCHES": list(GLOBAL_TOUCHES)}
    for path in scenario_files(repo):
        owners[path.relative_to(repo).as_posix()] = load_scenario(path).touches
    dead = {}
    for owner, globs in owners.items():
        missing = [glob for glob in globs if not any(glob_matches(name, glob) for name in tracked)]
        if missing:
            dead[owner] = missing
    return dead


# -- selection -------------------------------------------------------------------------------------------------------


def _key(scenario: Scenario, path: Path) -> str:
    """How a pending scenario is named in notes: id and file (a rewritten scenario shares its id with the old one)."""
    return f"{scenario.id} ({path.name})"


def _keep_changed(repo: Path, since: str, candidates: list[Selected], selection: Selection) -> list[Selected]:
    """``--since``: the candidates touched by the changes since ``since``."""
    try:
        sha = _git(repo, "rev-parse", "--verify", "--quiet", f"{since}^{{commit}}").strip()
    except SelectionError as exc:
        raise SelectionError(f"--since {since}: no such commit in this clone") from exc
    changed = changed_files(repo, sha)
    selection.since = f"{since} ({sha[:12]}): {len(changed)} changed file(s)"
    kept = []
    for item in candidates:
        hits = affected_by(item.scenario, item.path, repo, changed)
        if hits:
            item.why.append(f"changed {hits[0]}" + (f" (+{len(hits) - 1})" if len(hits) > 1 else ""))
            kept.append(item)
        else:
            selection.skipped[item.scenario.id] = f"unchanged since {since}"
    return kept


def select(repo: Path, *, scenarios: list[str] | None = None, all_: bool = False, tags: list[str] | None = None,
           since: str | None = None) -> Selection:
    """The scenarios of one ``acceptance run`` (module docstring)."""
    explicit = list(scenarios or [])
    if explicit and all_:
        raise SelectionError("give --scenario ID (repeatable) or --all, not both")
    if not (explicit or all_ or tags or since):
        raise SelectionError("give --scenario ID (repeatable), --all, --tag F or --since REF")
    statuses = recipe_statuses(repo)
    selection = Selection()
    if explicit:
        paths = [find_scenario(repo, s) for s in explicit]
    else:
        paths = scenario_files(repo, probes=False)
    candidates: list[Selected] = []
    for path in paths:
        scenario = load_scenario(path)
        missing = missing_requirements(scenario, repo, statuses)
        if missing:
            if explicit:
                raise SelectionError(f"{scenario.id} is pending: missing {', '.join(missing)}")
            selection.skipped[_key(scenario, path)] = "pending: missing " + ", ".join(missing)
            continue
        candidates.append(Selected(path, scenario, ["named" if explicit else "suite"]))
    if tags:
        wanted = set(tags)
        kept = []
        for item in candidates:
            hit = sorted(wanted & set(item.scenario.tags))
            if hit:
                item.why.append("tag " + ",".join(hit))
                kept.append(item)
            else:
                selection.skipped[item.scenario.id] = f"no tag of {sorted(wanted)}"
        candidates = kept
    if since:
        candidates = _keep_changed(repo, since, candidates, selection)
    ids = [item.scenario.id for item in candidates]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        raise SelectionError(f"several runnable scenario files carry the id(s) {duplicates}")
    selection.selected = candidates
    return selection
