"""Agent instruction files (blueprint §5.2, §6.6–6.7): size limits, import shape, the driver-map isolation rule,
the skill frontmatter and the always-loaded budget (AGENTS.md + CLAUDE.md + every skill's frontmatter description
≤ 2,500 tokens, counted by ``always_loaded_budget`` of ``devtools/skills/budgets.py`` with the
``deploy/budget.py`` counter).
"""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest
import yaml

from b1500_test_agent.devtools.budget import load_counter
from b1500_test_agent.devtools.skills.budgets import ALWAYS_LOADED_LIMIT, always_loaded_budget

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "src" / "b1500_test_agent"

MAX_AGENTS_LINES = 80
MAX_AGENTS_TOKENS = 1200
MAX_DEVELOPER_LINES = 25
MAX_CLAUDE_SPECIFIC_LINES = 10
MAX_NESTED_AGENTS_LINES = 30
MAX_SKILL_NAME_CHARS = 64
MAX_SKILL_DESCRIPTION_CHARS = 300
MAX_ALWAYS_LOADED_TOKENS = 2500


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_root_agents_md_line_budget() -> None:
    assert len(_read(ROOT / "AGENTS.md").splitlines()) <= MAX_AGENTS_LINES


def test_root_agents_md_token_budget() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        counter = load_counter()
    if counter.warning:
        # The chars/3.5 fallback overestimates prose; only the real encoding can decide a hard limit.
        pytest.skip(counter.warning)
    tokens = counter.count(_read(ROOT / "AGENTS.md"))
    assert tokens <= MAX_AGENTS_TOKENS, f"AGENTS.md has {tokens} tokens ({counter.method})"


def test_root_agents_md_developer_section_budget() -> None:
    lines = _read(ROOT / "AGENTS.md").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("## Developer"))
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    assert end - start - 1 <= MAX_DEVELOPER_LINES


def test_root_claude_md_imports_agents_md() -> None:
    lines = [line for line in _read(ROOT / "CLAUDE.md").splitlines() if line.strip()]
    assert lines[0] == "@AGENTS.md"
    assert len(lines) - 1 <= MAX_CLAUDE_SPECIFIC_LINES


@pytest.mark.parametrize("layer", ["driver", "analysis", "transport/wgfmu"])
def test_nested_instructions(layer: str) -> None:
    folder = PACKAGE / layer
    assert len(_read(folder / "AGENTS.md").splitlines()) <= MAX_NESTED_AGENTS_LINES
    assert _read(folder / "CLAUDE.md").strip() == "@AGENTS.md"


def test_driver_map_is_never_auto_loaded() -> None:
    """Always-loaded instructions and skills must not point at `references/driver-map/` (developer-only)."""
    candidates = [ROOT / "AGENTS.md", ROOT / "CLAUDE.md"]
    for skills_root in (ROOT / ".agents", ROOT / ".claude" / "skills"):
        if skills_root.is_dir():
            candidates.extend(p for p in skills_root.rglob("*") if p.is_file())
    offenders = [p.relative_to(ROOT).as_posix() for p in candidates if b"driver-map" in p.read_bytes()]
    assert offenders == []


def test_skill_frontmatter() -> None:
    """Every canonical skill has frontmatter with ``name`` = its folder (≤64 chars) and a ≤300-char description."""
    skills = sorted((ROOT / ".agents" / "skills").glob("*/SKILL.md"))
    assert "b1500-test" in [p.parent.name for p in skills]
    for path in skills:
        text = _read(path)
        assert text.startswith("---\n"), path
        front = yaml.safe_load(text.split("---\n", 2)[1])
        assert front["name"] == path.parent.name and len(front["name"]) <= MAX_SKILL_NAME_CHARS
        assert 0 < len(front["description"]) <= MAX_SKILL_DESCRIPTION_CHARS


def test_routing_names_every_skill_and_the_manual_lookup() -> None:
    """AGENTS.md routes measurements, debugging, bring-up (WP5.10) and manual facts; CLAUDE.md names the three
    skills."""
    text = _read(ROOT / "AGENTS.md")
    routing = text[text.index("## Routing"):text.index("## Developer")]
    for needle in ("`b1500-test`", "`b1500-debug`", "`b1500-bringup`", "uv run b1500 manual search",
                   "`PG p433 (4-115)`"):
        assert needle in routing, needle
    claude = _read(ROOT / "CLAUDE.md")
    assert all(f"`{skill}`" in claude for skill in ("b1500-test", "b1500-debug", "b1500-bringup"))


def test_always_loaded_token_budget() -> None:
    """AGENTS.md + CLAUDE.md + the three skills' descriptions stay within 2,500 tokens (tiktoken o200k_base)."""
    assert ALWAYS_LOADED_LIMIT == MAX_ALWAYS_LOADED_TOKENS
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        counter = load_counter()
    budget = always_loaded_budget(ROOT, counter)
    assert {"AGENTS.md", "CLAUDE.md"} | {f".agents/skills/{skill}/SKILL.md#description" for skill in
                                         ("b1500-test", "b1500-debug", "b1500-bringup")} <= set(budget.parts)
    if counter.warning and budget.total > MAX_ALWAYS_LOADED_TOKENS:
        pytest.skip(f"only the chars/3.5 estimate is available ({budget.total} tokens): {counter.warning}")
    assert budget.total <= MAX_ALWAYS_LOADED_TOKENS, f"always-loaded text has {budget.total} tokens: {budget.parts}"


def test_developer_section_names_the_layering_the_gate_and_the_generated_files() -> None:
    """The developer section points to the plans (``docs/design/README.md``) and ``docs/maintainer.md``, names the
    layering of the import test (its line is checked in ``tests/unit/test_import_layering.py``), the confinement rules
    of the guardrail tests, the hardware evidence rule, the one gate command CI runs (``devtools/gate.py``: its core
    tier on a push, ``--tier full`` on a tag) and the regeneration with the files it writes (each named command
    exists: the doc-command test)."""
    from b1500_test_agent.devtools.gate import GENERATORS
    from b1500_test_agent.devtools.skills.commands import alternatives, named_commands

    text = _read(ROOT / "AGENTS.md")
    dev = text[text.index("## Developer"):]
    for needle in ("`docs/design/README.md`", "`docs/maintainer.md`", "`docs/architecture.md`",
                   "`fsio`", ("`adapters/mcp_server.py` imports `fastmcp` (and the token counters of `deploy/`, "
                              "`devtools/`)"), "`transport/wgfmu/dll.py` `ctypes`", "`WGFMU_`", "`transport/wgfmu/`",
                   "`validation/hw/`", "(M12)"):
        assert needle in " ".join(dev.split()), needle
    assert "blueprint.md" not in text  # the v2 plan is frozen history in docs/design/, not the plan of record
    named = {" ".join(variant) for tokens in named_commands(dev) for variant in alternatives(tokens)}
    assert {"dev gate", "dev regen"} <= named and "`--tier full`" in dev
    assert "pytest" not in dev and "ruff" not in dev  # one gate command: its steps live in devtools/gate.py only
    assert [name for name, _ in GENERATORS] == ["gen-index", "coverage", "sync-harness", "harness examples"]
    for generated in ("`.claude/skills/`", "`cards/README.md`", "the knowledge index", "`docs/coverage.md`",
                      "`docs/open-questions.md`"):  # the fourth generator writes only the harness config examples
        assert generated in " ".join(dev.split()), generated
