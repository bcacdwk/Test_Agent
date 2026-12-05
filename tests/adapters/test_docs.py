"""Invariants of the current docs: no history tags, the paths, links and ``b1500`` commands they name resolve, and
what they state about the code (safety rules, one-segment kinds, the bring-up stages, the deployment steps) is true.
``b1500 dev lint-skills`` applies the same command walk to the scope below, repository-wide."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from b1500_test_agent.bringup.ledger import load_steps
from b1500_test_agent.catalog.kinds import default_kinds
from b1500_test_agent.devtools.skills import commands
from b1500_test_agent.devtools.skills import index as card_index
from b1500_test_agent.models.validation import STAGES, stage_file_name
from b1500_test_agent.rules.engine import registered_rules
from tests.support.global_matrix import BODIES

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "src" / "b1500_test_agent"
BRINGUP = ROOT / "docs" / "hardware-bringup.md"
DEPLOYMENT = ROOT / "docs" / "deployment-windows.md"

WORK_PACKAGE_TAG = re.compile(r"\bWP\d+\.\d+")
EXEMPT = {card_index.QUESTIONS_REL}
"""Generated pages are written from their sources."""
PATH = re.compile(r"`([A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+/?)`")
"""A path in backticks: two or more parts, no placeholder, wildcard, space or URL."""
RUNTIME = ("config/local/", "data/", "work/", ".venv/", ".codex/config.toml", "tests/fixtures/hw/")
"""Folders that exist only at run time (gitignored), the per-machine harness config and the hardware fixtures folder
the human creates with the first reviewed fixture."""
GUIDES = ("docs/architecture.md", "docs/maintainer.md", "docs/operator.md", *commands.SIGNPOSTS)
LINK = re.compile(r"\]\(([^)\s]+)\)")
OPERATOR_MAX_LINES = 90


def _rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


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


def sections(text: str, level: int) -> dict[str, str]:
    """Body of every heading of exactly ``level`` hashes, keyed by the heading text."""
    pattern = re.compile(rf"^{'#' * level} (.+)$", re.MULTILINE)
    matches = list(pattern.finditer(text))
    result: dict[str, str] = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        if level > 1:
            parent = re.compile(rf"^#{{1,{level - 1}}} ", re.MULTILINE).search(text, match.end(), end)
            end = parent.start() if parent else end
        result[match.group(1).strip()] = text[match.end():end]
    return result


def section(rel: str, heading: str) -> str:
    """Body of the one ``## `` section of ``rel`` whose heading starts with ``heading``."""
    bodies = [body for name, body in sections(_read(rel), 2).items() if name.startswith(heading)]
    assert len(bodies) == 1, f"{rel}: {len(bodies)} sections '{heading}'"
    return bodies[0]


# -- no history tags, the paths and links the docs name ---------------------------------------------------------------


def test_the_checks_find_what_they_look_for() -> None:
    text = "Kind `smu_spot` (WP7.1) runs.\nThe plan `WP30.n` ids and WPx are no tags.\n`driver/guard.py`, `no/such.py`"
    assert tags(text) == ["1: WP7.1"]
    assert missing_paths(text) == ["no/such.py"]
    assert missing_paths("`config/local/station.yaml`, `catalog/kinds/<family>.py`, `docs/*.md`") == []


@pytest.mark.parametrize("rel", current_docs())
def test_no_current_doc_carries_a_work_package_tag(rel: str) -> None:
    assert tags(_read(rel)) == [], f"{rel}: history goes to docs/design/ (maintainer.md, Conventions)"


@pytest.mark.parametrize("rel", GUIDES)
def test_every_path_a_guide_names_exists(rel: str) -> None:
    assert missing_paths(_read(rel), (ROOT / rel).parent) == [], rel


@pytest.mark.parametrize("rel", ["README.md", "docs/roadmap.md"])
def test_the_links_of_the_readme_and_the_roadmap_resolve(rel: str) -> None:
    path = ROOT / rel
    targets = [t for t in LINK.findall(_read(rel)) if "://" not in t and not t.startswith("#")]
    assert targets
    assert [t for t in targets if not (path.parent / t.split("#", 1)[0]).exists()] == []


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


# -- safety-model.md --------------------------------------------------------------------------------------------------


def test_every_registered_rule_has_a_row_in_the_safety_model() -> None:
    import b1500_test_agent.rules.builtin  # noqa: F401 - registers the built-in rules

    table = section("docs/safety-model.md", "Implemented rules")
    ids = [spec.rule_id for spec in registered_rules()]
    assert len(ids) >= 30
    assert [rule for rule in ids if f"`{rule}`" not in table and f"| {rule} " not in table] == []


def test_the_residual_risk_section_names_every_handed_over_residual() -> None:
    residuals = " ".join(section("docs/safety-model.md", "Residual risks").split())
    for needle in ("`ERSSP?` reports the commanded selector state", "Sources without compliance",
                   "SPGU `high_z` residual (OD-3)", "`Isc<=X A residual`", "WGFMU (no compliance)", "R-GNDU-01",
                   "Cancel latency", "Codex headless turn end", "`aborted`", "SIGTERM", "`cancelled`",
                   "Session end on Windows", "hard kill", "Locked bus", "latches the fault", "R-FAULT-01", "`busy`",
                   "EasyEXPERT", "Harness built-ins outside the guard hook (owner decision OD21-5 = c)", "`Monitor`",
                   "pulse peaks", "the blocks are the stricter side",
                   "`harness contract` WARN", "Interactive-only facts"):
        assert needle in residuals, needle


def test_the_admin_commands_are_guarded_and_their_residuals_named() -> None:
    """``fault clear``, ``run --confirm``, ``config init|adopt`` and ``update`` run under code guards, whoever runs
    them: hard rule 4 hands them to the agent with their guards, the safety model names each guard, the harness rules
    and the residual risks, and no current doc calls them human-only or names the retired forbid list."""
    rule4 = " ".join(_read("AGENTS.md").split("\n4. ", 1)[1].split("\n5. ", 1)[0].split())
    for needle in ("`b1500 fault clear`", "`--by`", "`--reason`", "`config init|adopt`", "`update`",
                   "`--with-fault`", "report each in chat", "`run --confirm`: rule 3"):
        assert needle in rule4, needle
    admin = " ".join(section("docs/safety-model.md", "Admin commands").split())
    for needle in ("`b1500 fault clear`", "`b1500 run --confirm`", "`b1500 config init|adopt`", "`b1500 update`",
                   "`--summary`", "`<file>.bak`", "`harness.PROMPT_PREFIXES`", "Neither prompt is the consent",
                   "An agent clears a fault the human has not seen", "An agent adopts wrong facts",
                   "that no prefix rule names"):
        assert needle in admin, needle
    for rel in ("AGENTS.md", "CLAUDE.md", *current_docs()):
        text = " ".join(_read(rel).split()).lower()
        assert not [stale for stale in ("human-only", "forbidden_prefixes") if stale in text], rel


def test_the_kinds_without_a_cancel_point_are_the_matrix_kinds_without_a_boundary() -> None:
    """The table of one-segment kinds lists exactly the kinds none of whose safety-matrix bodies honours a cancel
    request inside the body, each with a bound."""
    without = {b.kind for b in BODIES} - {b.kind for b in BODIES if "boundary" in b.features}
    assert {b.kind for b in BODIES} == set(default_kinds())
    rows = re.findall(r"^\| `([a-z_]+)` \| [^|]+ \| ([^|]+) \|$", section("docs/safety-model.md", "Residual risks"),
                      re.MULTILINE)
    assert {kind for kind, _bound in rows} == without == {"smu_staircase", "smu_search", "smu_qscv",
                                                          "cmu_correction", "system"}
    assert all(re.search(r"\d+ s", bound) for _kind, bound in rows), rows


# -- the b1500 commands the docs name ---------------------------------------------------------------------------------

SCOPE = commands.command_files(ROOT)
"""The files ``b1500 dev lint-skills`` checks too (``devtools/skills/commands.py``; the design pages and the dated
acceptance reports are history and excluded)."""


def test_extraction_reads_code_only_and_stops_at_placeholders() -> None:
    text = (
        "Prose b1500 status is not code; `mcp__b1500__run_plan` and `b1500-mcp` are not commands.\n"
        "Run `uv run b1500 run --confirm PLAN_ID` or `b1500 dev`.\n"
        "```powershell\n"
        "uv run b1500 plan basic.contact_resistor -p v_start=0 --pin-map x  # comment --bogus\n"
        "```\n"
    )
    assert commands.named_commands(text) == [["run", "--confirm", "PLAN_ID"], ["dev"],
                                             ["plan", "basic.contact_resistor", "-p", "v_start=0", "--pin-map", "x"]]


def test_a_command_wrapped_inside_one_code_span_is_read_whole() -> None:
    """Markdown turns a line end inside a code span into a space: a command wrapped across two lines of a paragraph
    is one command, reported at the line it starts on."""
    text = ("Run `uv run b1500 bringup record L7 --run H... --operator\n  NAME` first, then\n`b1500 status`.\n\n"
            "| `b1500 doctor` | a table cell ends at its line `\n| `b1500 lock status` |\n\n"
            "An odd `backtick\n\nnever pairs across a blank line: `b1500 shutdown`.\n")
    assert commands.named_commands_at(text) == [(1, ["bringup", "record", "L7", "--run", "H...", "--operator",
                                                     "NAME"]),
                                                (3, ["status"]), (5, ["doctor"]), (6, ["lock", "status"]),
                                                (10, ["shutdown"])]


def test_resolve_rejects_unknown_commands_and_options() -> None:
    assert commands.resolve(["harness", "init", "--codex", "--check"])[3] is None
    assert commands.resolve(["dev"])[3] is None
    assert commands.resolve(["status", "--no-refresh"])[3] is None
    assert "no command `b1500 stauts`" in (commands.resolve(["stauts"])[3] or "")
    assert "no option --yolo" in (commands.resolve(["doctor", "--yolo"])[3] or "")
    assert "no command `b1500 harness setup`" in (commands.resolve(["harness", "setup"])[3] or "")
    # a permission rule's JSON line (docs/deployment-windows.md): the option name ends where the rule's text goes on
    assert commands.resolve(["doctor", "--probe", '--json)",'])[3] is None
    assert commands.resolve(["doctor", '--probe)"'])[3] is None
    assert "no option --nope" in (commands.resolve(["doctor", '--nope)",'])[3] or "")
    assert "no option --wgfmu-sessions" in (commands.resolve(["doctor", "--probe", "--wgfmu-sessions=1"])[3] or "")


def test_the_lint_walks_every_alternative_of_a_command() -> None:
    """``a|b`` in a command word is one command per alternative; an option alternative stays one command."""
    assert list(commands.alternatives(["status|recipes", "--json"])) == [["status", "--json"], ["recipes", "--json"]]
    assert list(commands.alternatives(["harness", "init", "--codex|--claude"])) == [["harness", "init",
                                                                                     "--codex|--claude"]]
    assert commands.command_problems(["status|recipes|plan|runs|show|analyze|note|shutdown", "--json"]) == []
    assert commands.command_problems(["manual", "search", "<terms>", "--doc", "PG"]) == []
    assert commands.command_problems(["status|stauts"]) == ["no command `b1500 stauts`"]
    assert commands.command_problems(["manual", "page", "--printed", "4-115", "--bogus"]) == [
        "`b1500 manual page` has no option --bogus"]


def test_the_command_scope_is_readme_agents_docs_skills_and_stages() -> None:
    scope = {_rel(p) for p in SCOPE}
    assert {"README.md", "AGENTS.md", "CLAUDE.md", "docs/acceptance/README.md"} <= scope
    assert {"tests/README.md", "recipes/README.md", "config/README.md", "scripts/README.md"} <= scope  # signposts
    assert {_rel(p) for p in (ROOT / "docs").glob("*.md")} <= scope  # every doc
    assert {_rel(p) for p in (ROOT / ".agents" / "skills").rglob("*.md")} <= scope  # skills, cards, stages
    assert {_rel(p) for p in (ROOT / "src").rglob("*.md")} <= scope  # nested AGENTS.md
    assert {f".agents/skills/b1500-bringup/stages/{stage_file_name(stage)}" for stage in STAGES} <= scope
    assert not any(r.startswith(("docs/design/", ".claude/")) or re.match(r"docs/acceptance/\d{4}-", r) for r in scope)


# -- hardware-bringup.md ----------------------------------------------------------------------------------------------


def test_bringup_overview_points_to_every_stage_file() -> None:
    text = BRINGUP.read_text(encoding="utf-8")
    rows = [line for line in text.splitlines() if line.startswith("| ") and not line.startswith("| Stage")]
    assert [row.split("|")[1].strip() for row in rows] == list(STAGES)
    for stage in STAGES:
        link = f"../.agents/skills/b1500-bringup/stages/{stage_file_name(stage)}"
        assert f"]({link})" in text, stage
        assert (BRINGUP.parent / link).resolve().is_file(), stage
    assert "](../validation/hw/README.md)" in text and (ROOT / "validation" / "hw" / "README.md").is_file()


# -- deployment-windows.md --------------------------------------------------------------------------------------------

REQUIRED_FACTS = ("GPIB adapter", "VISA vendor", "Internet", "wheelhouse", "EasyEXPERT", "versions", "Backup")
PROCEDURE_ORDER = (  # Python + uv + VISA -> clone -> sync -> config init -> probe -> proposal -> adoption ->
    # harness -> Codex (session 0: the human runs them)
    "uv python install", "VISA stack", "git clone", "uv sync --frozen", "uv run b1500 config init --visa",
    "uv run b1500 doctor --probe", "uv run b1500 bringup propose-station",
    "uv run b1500 config adopt work\\bringup\\station.proposed.yaml --as station", "b1500 harness init --codex",
    "```powershell\ncodex\n```",
)
BRINGUP_PROMPT = "Use skill b1500-bringup and continue the hardware bring-up from the current stage."
FIRST_SESSION = (  # session 0 = the deployment steps D1-D12 in order with their key commands, then the sessions
    "**D1**", "winget install astral-sh.uv", "uv python install 3.12", "**D2**", "**D3**", "**D4**", "**D5**",
    "setx PYTHONUTF8 1", "**D6**", "git clone", "**D7**", "uv sync --frozen", "uv run b1500 manual status",
    "uv run b1500 con" + "fig init --visa", "uv run b1500 doctor", "**D8**", "uv run b1500 harness init --codex",
    "**D9**", "codex doctor --summary", "**D10**", "uv run b1500 update", "uv run b1500 dev harness qualify --windows",
    "**D11**", "/hooks", "**D12**", BRINGUP_PROMPT, "uv run b1500 bringup next", "uv run b1500 bringup done",
    "uv run b1500 doctor --probe --wgfmu-session", "uv run b1500 bringup propose-station",
    "uv run b1500 con" + "fig adopt work\\bringup\\station.proposed.yaml --as station", "uv run b1500 config check",
    "$env:B1500_HW = \"1\"; uv run pytest -m hardware",
)
"""Commands and step ids only: the prose around them (who installs what, where files go) may be reworded freely."""
WHEELHOUSE = (  # the commands of the procedure checked on the Mac, in order (Mac, then the lab PC)
    "uv export --frozen --no-hashes --no-emit-project",
    ("uv pip compile requirements.txt --no-deps --python-platform x86_64-pc-windows-msvc --python-version 3.12"),
    "--platform win_amd64 --python-version 3.12",
    '"setuptools>=69" wheel', "--target wheelhouse-check",
    "setx UV_OFFLINE 1", "--no-index --find-links ..\\wheelhouse -r ..\\requirements-win.txt", "--no-deps -e .",
    "uv sync --frozen",
)


def deployment_sections() -> dict[str, str]:
    return sections(DEPLOYMENT.read_text(encoding="utf-8"), 2)


def table_rows(body: str) -> list[list[str]]:
    rows = [line.strip().strip("|").split("|") for line in body.splitlines() if line.startswith("|")]
    return [[cell.strip() for cell in row] for row in rows if not set("".join(row)) <= set("-: ")]


def _ordered(body: str, markers: tuple[str, ...]) -> dict[str, int]:
    """Position of each marker, each searched after the previous one (-1 = missing or out of order)."""
    positions, start = {}, 0
    for marker in markers:
        found = body.find(marker, start)
        positions[marker] = found
        if found >= 0:
            start = found + len(marker)
    return positions


def test_deployment_facts_each_have_a_default() -> None:
    header, *rows = table_rows(section("docs/deployment-windows.md", "Facts to collect"))
    column = header.index("Default if unknown")
    assert rows, "no facts listed"
    for row in rows:
        assert len(row) == len(header) and row[column], f"fact without a default: {row[0]}"
    for fact in REQUIRED_FACTS:
        assert any(fact in row[0] for row in rows), f"fact missing: {fact}"


def test_deployment_procedure_is_ordered() -> None:
    procedure = deployment_sections()["Procedure"]
    steps = [int(n) for n in re.findall(r"^### Step (\d+) ", procedure, re.MULTILINE)]
    assert steps == list(range(1, len(steps) + 1)) and len(steps) >= 7
    positions = [procedure.find(marker) for marker in PROCEDURE_ORDER]
    assert all(position >= 0 for position in positions), dict(zip(PROCEDURE_ORDER, positions, strict=True))
    assert positions == sorted(positions), dict(zip(PROCEDURE_ORDER, positions, strict=True))


def test_deployment_checks_sandbox_risks_and_one_hardening_note() -> None:
    text = DEPLOYMENT.read_text(encoding="utf-8")
    headings = list(deployment_sections())
    assert "codex doctor --summary" in text and "workspace-write" in text and "danger-full-access" in text
    assert "--yolo" in text and "approve the project MCP server `b1500` once" in text.replace("**", "")
    assert any(h.startswith("Residual risks") for h in headings)
    hardening = [h for h in headings if h.startswith("Optional future hardening")]
    assert len(hardening) == 1 and "administrator-managed" in deployment_sections()[hardening[0]]


def test_deployment_first_session_is_the_deployment_step_sequence() -> None:
    """The First session is session 0 = the deployment steps D1-D12 of ``steps.yaml`` in their order (each list item
    names one step, bold), each with its key commands, then the bring-up sessions."""
    raw = deployment_sections()["First session"]
    items = re.findall(r"^(\d+)\. ", raw, re.MULTILINE)
    assert [int(n) for n in items] == list(range(1, len(items) + 1)) and len(items) == 16
    assert re.findall(r"^\d+\. \*\*(D\d+)\*\*", raw, re.MULTILINE) == [s.id for s in load_steps(ROOT).deployment]
    positions = _ordered(" ".join(raw.split()), FIRST_SESSION)  # markers may wrap across lines
    assert all(p >= 0 for p in positions.values()), {m: p for m, p in positions.items() if p < 0}
    procedure = deployment_sections()["Procedure"]
    assert "### Step 10 — Bring the instrument up with the agent" in procedure
    assert "### Step 11 — End of the measurement day" in procedure


def test_deployment_offline_wheelhouse_is_the_checked_procedure() -> None:
    """The commands in order; the sizes of one dated check are not pinned (``.gitignore`` keeps the wheels out)."""
    body = " ".join(deployment_sections()["Offline wheelhouse"].replace("\\\n", " ").split())
    positions = _ordered(body, WHEELHOUSE)
    assert all(p >= 0 for p in positions.values()), {m: p for m, p in positions.items() if p < 0}
