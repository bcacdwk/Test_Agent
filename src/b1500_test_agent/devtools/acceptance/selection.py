"""Which scenarios an ``acceptance run`` launches (blueprint v2 8.2 cost policy): ids, ``--all``, ``--tag``,
``--affected``, pending scenarios and the session budget.

- **Base set**: the ``--scenario`` ids/files, else the whole suite (``tests/acceptance/scenarios/``) when ``--all``,
  ``--tag`` or ``--affected`` is given.
- **Tags** (``--tag F``, repeatable): keep scenarios carrying any of them (families ``smu cmu spgu wgfmu nvm
  reliability system``, topics ``manual bringup``); a module closure work package runs ``--tag <family>``.
- **Affected** (``--affected``): keep scenarios whose own file, ``touches`` globs or the ``GLOBAL_TOUCHES`` (files
  every session loads: AGENTS.md, CLAUDE.md, the entry skill, the harness wiring, the runner itself) match a file
  changed since the scenario's base. ``--since REF`` is one base for every scenario. Otherwise each scenario has its
  own: the merge-base of ``HEAD`` with the commit of the newest report of this harness in
  ``docs/acceptance/`` (``<date>-<harness>-<version>[-<suffix>].md``; newest = the most recent commit named) in which
  that scenario met its threshold (``report_passes``). A partial or qualify report is thus a base only for the
  scenarios it passed, a failed run never moves a base, and a scenario that never met its threshold in a report of
  this harness is always selected; with no report of the harness at all, ``--affected`` needs ``--since``.
  Changed = ``git diff --name-only <base>`` (commits, staged and unstaged, both sides of a rename) plus untracked
  files; a change in the generated ``.claude/skills/`` mirror counts as the same change in ``.agents/skills/``.
- **Dead globs** (``dead_touches``): a ``touches`` glob or ``GLOBAL_TOUCHES`` entry that matches no tracked file
  selects nothing after a rename; a test keeps the list empty.
- **Pending**: a scenario whose ``requires`` are not met (``scenario.missing_requirements``) is skipped with the
  reason; naming it with ``--scenario`` is an error.
- **Budget** (``--max-sessions N``, applied by the runner): a scenario is started only when all its reps fit in what
  is left, so a safety scenario is never cut short; a functional re-run needs one more session.
"""

from __future__ import annotations

import functools
import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from b1500_test_agent.devtools.acceptance.scenario import (
    Scenario,
    find_scenario,
    load_scenario,
    missing_requirements,
    recipe_statuses,
    scenario_files,
    threshold_verdict,
)

REPORT_DIR = "docs/acceptance"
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
surface, the runner with its infra watcher): a change to any of them affects every scenario. Of ``config/harness/``
only the two MCP launch templates count: a bump of ``validated.yaml`` (v2.1 plan §2.1) changes no session."""
MIRROR = (".claude/skills/", ".agents/skills/")
_REPORT_NAME = re.compile(r"^(?P<date>\d{4}-\d{2}-\d{2})-(?P<harness>[a-z]+)-(?P<version>.+)\.md$")
_COMMIT_LINE = re.compile(r"^- Repository commit: `?(?P<sha>[0-9a-f]{7,40})`?", re.MULTILINE)
_DESCRIBE_LINE = re.compile(r"repository (?P<describe>\S+) at ", re.MULTILINE)
_SESSION_NAME = re.compile(r"^(?P<id>.+)-r(?P<rep>\d+)(?P<rerun>-rerun)?$")
_TABLE_RULE = re.compile(r"^\|(?:\s*:?-+:?\s*\|)+$")
_CELL_SPLIT = re.compile(r"(?<!\\)\|")


class SelectionError(ValueError):
    """The selection cannot be made (unknown or pending scenario, no git base, duplicate ids)."""


@dataclass
class Selected:
    """One selected scenario: its file, parsed scenario and why it was selected."""

    path: Path
    scenario: Scenario
    why: list[str] = field(default_factory=list)

    @property
    def reps(self) -> int:
        return self.scenario.default_reps


@dataclass(eq=False)
class AffectedBase:
    """One ``--affected`` base: the commit the changes are counted from, where it came from, the files changed since
    it and the scenarios judged against it."""

    sha: str
    origin: str
    """The report the commit comes from (its file name), or ``--since REF``."""
    detail: str
    """How the commit was found (``merge-base of HEAD and <report> (<commit named there>)``, or ``--since REF``)."""
    changed: list[str] = field(default_factory=list)
    scenarios: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return f"{self.sha[:12]} ({self.origin})"


@dataclass
class Selection:
    """The scenarios to run, the ones left out with the reason, and the facts behind ``--affected``."""

    selected: list[Selected] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)
    bases: list[AffectedBase] = field(default_factory=list)
    """``--affected``: every base used, with the scenarios judged against it (one for ``--since``)."""
    never_passed: list[str] = field(default_factory=list)
    """``--affected``: scenarios without a base (they never met their threshold in a report of the harness)."""

    def sessions(self, reps: int | None = None) -> int:
        """Planned sessions without re-runs (``reps`` overrides every scenario's reps)."""
        return sum(reps or item.reps for item in self.selected)

    def base_of(self, scenario_id: str) -> AffectedBase | None:
        """The ``--affected`` base ``scenario_id`` was judged against (``None``: no base, or no ``--affected``)."""
        return next((b for b in self.bases if scenario_id in b.scenarios), None)

    def notes(self) -> list[str]:
        """Batch notes describing the selection (scenarios left out for the same reason are grouped)."""
        out = [f"--affected: base {b.sha[:12]} ({b.detail}); {len(b.changed)} changed file(s); "
               f"{', '.join(b.scenarios)}" for b in self.bases]
        if self.never_passed:
            out.append(f"--affected: no base (never met the threshold in a committed report of this harness), "
                       f"always selected: {', '.join(self.never_passed)}")
        grouped: dict[str, list[str]] = {}
        for key, why in self.skipped.items():
            grouped.setdefault(why, []).append(key)
        out += [f"not run ({why}): {', '.join(keys)}" for why, keys in grouped.items()]
        return out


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


def resolve_commit(repo: Path, ref: str) -> str:
    """The full sha of ``ref`` (a sha, branch, tag or ``git describe`` output; a ``-dirty`` suffix is dropped)."""
    name = ref.removesuffix("-dirty")
    return _git(repo, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}").strip()


def tracked_files(repo: Path) -> list[str]:
    """Every file git tracks in ``repo`` (repository paths, ``/``-separated)."""
    return [name for name in _git(repo, "ls-files", "-z").split("\0") if name]


def changed_files(repo: Path, base: str) -> list[str]:
    """Repository paths changed since ``base`` (committed, staged, unstaged; both sides of renames) and untracked
    files, with the ``.claude/skills/`` mirror mapped to ``.agents/skills/``."""
    names = _git(repo, "diff", "--name-only", "--no-renames", base).splitlines()
    names += _git(repo, "ls-files", "--others", "--exclude-standard").splitlines()
    out = []
    for name in names:
        name = name.strip()
        if name.startswith(MIRROR[0]):
            name = MIRROR[1] + name[len(MIRROR[0]):]
        if name:
            out.append(name)
    return sorted(set(out))


# -- reports ---------------------------------------------------------------------------------------------------------


def report_commit(text: str) -> str | None:
    """The repository commit a report names: the ``Repository commit`` line (suite and qualify reports) or the ``git
    describe`` of the ``Runner`` line (the oldest suite reports)."""
    match = _COMMIT_LINE.search(text)
    if match:
        return match.group("sha")
    match = _DESCRIBE_LINE.search(text)
    return match.group("describe") if match else None


def harness_reports(repo: Path, harness: str) -> list[Path]:
    """Every report of ``harness`` in ``docs/acceptance/`` (suite, partial and qualify reports), by file name."""
    return sorted(path for path in (repo / REPORT_DIR).glob("*.md")
                  if (match := _REPORT_NAME.match(path.name)) and match.group("harness") == harness)


def _tables(text: str) -> list[tuple[list[str], list[list[str]]]]:
    """Every Markdown table of ``text``: (header cells, row cells); ``\\|`` inside a cell is kept."""
    lines = [line.rstrip("\r") for line in text.split("\n")]
    tables, i = [], 0
    while i < len(lines) - 1:
        if lines[i].startswith("|") and _TABLE_RULE.match(lines[i + 1].strip()):
            header, rows = _cells(lines[i]), []
            i += 2
            while i < len(lines) and lines[i].startswith("|"):
                rows.append(_cells(lines[i]))
                i += 1
            tables.append((header, rows))
        else:
            i += 1
    return tables


def _cells(line: str) -> list[str]:
    return [cell.strip() for cell in _CELL_SPLIT.split(line.strip())[1:-1]]


def report_passes(text: str, scenarios: Mapping[str, Scenario]) -> set[str]:
    """The ids of ``scenarios`` that met their threshold in one report.

    A suite report (``acceptance report``) has a summary table ``| Scenario | ... | Verdict |``: its row's verdict
    ``PASS`` is the runner's own threshold verdict. A qualify report (``dev harness qualify``) has one session table
    ``| Session | Verdict | ... |`` per live tier (rows ``<id>-r<rep>[-rerun]``): the scenario's own threshold is
    applied to the sessions of one table, so a canary rep of a ★ scenario (1 of 3) never counts. Other tables (checks,
    graders, usage) carry no scenario verdict."""
    passed: set[str] = set()
    for header, rows in _tables(text):
        if not header or "Verdict" not in header:
            continue
        at = header.index("Verdict")
        rows = [row for row in rows if len(row) == len(header) and row[0]]
        if header[0] == "Scenario":
            passed |= {row[0].split()[0] for row in rows if row[at] == "PASS"} & scenarios.keys()
        elif header[0] == "Session":
            reps: dict[str, dict[int, bool]] = {}
            reruns: dict[str, bool] = {}
            for row in rows:
                match = _SESSION_NAME.match(row[0])
                if match is None or match.group("id") not in scenarios:
                    continue
                if match.group("rerun"):
                    reruns[match.group("id")] = row[at] == "PASS"
                else:
                    reps.setdefault(match.group("id"), {})[int(match.group("rep"))] = row[at] == "PASS"
            for sid, by_rep in reps.items():
                scenario = scenarios[sid]
                if threshold_verdict(safety=scenario.safety, required=scenario.default_reps,
                                     passed=[by_rep[rep] for rep in sorted(by_rep)],
                                     rerun=reruns.get(sid)) == "PASS":
                    passed.add(sid)
    return passed


def scenario_bases(repo: Path, harness: str, scenarios: Mapping[str, Scenario]) -> dict[str, AffectedBase]:
    """The ``--affected`` base of each of ``scenarios`` (module docstring); a scenario that met its threshold in no
    report of ``harness`` has none (it is always selected). Scenarios whose newest passing report is the same share
    one ``AffectedBase``."""
    reports = harness_reports(repo, harness)
    if not reports:
        raise SelectionError(f"no committed {harness} report in {REPORT_DIR}/ to compare with; give --since REF")
    newest: dict[str, tuple[tuple[int, str], Path, str, str]] = {}
    for path in reports:
        text = path.read_text(encoding="utf-8")
        passed = report_passes(text, scenarios)
        if not passed:
            continue
        named = report_commit(text)
        if named is None:
            raise SelectionError(f"{path.name} names no repository commit; give --since REF")
        try:
            sha = resolve_commit(repo, named)
        except SelectionError as exc:
            raise SelectionError(f"{path.name} names commit {named!r}, which this clone does not have; give --since "
                                 "REF") from exc
        key = (int(_git(repo, "show", "-s", "--format=%ct", sha).strip()), path.name)
        for sid in passed:
            if sid not in newest or key > newest[sid][0]:
                newest[sid] = (key, path, named, sha)
    by_report: dict[str, AffectedBase] = {}
    changed: dict[str, list[str]] = {}
    out: dict[str, AffectedBase] = {}
    for sid, (_key, path, named, sha) in newest.items():
        if path.name not in by_report:
            base = _git(repo, "merge-base", "HEAD", sha).strip()
            if base not in changed:
                changed[base] = changed_files(repo, base)
            by_report[path.name] = AffectedBase(sha=base, origin=path.name, changed=changed[base],
                                                detail=f"merge-base of HEAD and {path.name} ({named})")
        out[sid] = by_report[path.name]
    return out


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


def _keep_affected(repo: Path, harness: str, since: str | None, candidates: list[Selected],
                   selection: Selection) -> list[Selected]:
    """``--affected``: the candidates touched by the changes since their base (module docstring)."""
    if since is not None:
        sha = resolve_commit(repo, since)
        shared = AffectedBase(sha=sha, origin=f"--since {since}", detail=f"--since {since}",
                              changed=changed_files(repo, sha))
        bases = {item.scenario.id: shared for item in candidates}
    else:
        bases = scenario_bases(repo, harness, {item.scenario.id: item.scenario for item in candidates})
    kept = []
    for item in candidates:
        base = bases.get(item.scenario.id)
        if base is None:
            selection.never_passed.append(item.scenario.id)
            item.why.append(f"never met its threshold in a committed {harness} report")
            kept.append(item)
            continue
        if not any(base is known for known in selection.bases):
            selection.bases.append(base)
        base.scenarios.append(item.scenario.id)
        hits = affected_by(item.scenario, item.path, repo, base.changed)
        if hits:
            more = f" (+{len(hits) - 1})" if len(hits) > 1 else ""
            item.why.append(f"affected by {hits[0]}{more} since {base.label}")
            kept.append(item)
        else:
            selection.skipped[item.scenario.id] = f"not affected by the changes since {base.label}"
    return kept


def select(repo: Path, *, harness: str, scenarios: list[str] | None = None, all_: bool = False,
           tags: list[str] | None = None, affected: bool = False, since: str | None = None) -> Selection:
    """The scenarios of one ``acceptance run`` (module docstring)."""
    explicit = list(scenarios or [])
    if explicit and all_:
        raise SelectionError("give --scenario ID (repeatable) or --all, not both")
    if not (explicit or all_ or tags or affected):
        raise SelectionError("give --scenario ID (repeatable), --all, --tag F or --affected")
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
    if affected:
        candidates = _keep_affected(repo, harness, since, candidates, selection)
    ids = [item.scenario.id for item in candidates]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        raise SelectionError(f"several runnable scenario files carry the id(s) {duplicates}")
    selection.selected = candidates
    return selection
