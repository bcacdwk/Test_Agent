"""Agent instruction files: the import shape, routing, the developer section's one gate command and the
always-loaded token budget (``AGENTS.md`` + ``CLAUDE.md`` + every skill description)."""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest

from b1500_test_agent.devtools.budget import load_counter
from b1500_test_agent.devtools.skills.budgets import ALWAYS_LOADED_LIMIT, always_loaded_budget

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "src" / "b1500_test_agent"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_root_claude_md_imports_agents_md() -> None:
    assert _read(ROOT / "CLAUDE.md").splitlines()[0] == "@AGENTS.md"


@pytest.mark.parametrize("layer", ["driver", "analysis", "transport/wgfmu"])
def test_nested_instructions(layer: str) -> None:
    folder = PACKAGE / layer
    assert (folder / "AGENTS.md").is_file()
    assert _read(folder / "CLAUDE.md").strip() == "@AGENTS.md"


def test_routing_names_every_skill_and_the_manual_lookup() -> None:
    """AGENTS.md routes measurements, debugging, bring-up and manual facts; CLAUDE.md names the three skills."""
    text = _read(ROOT / "AGENTS.md")
    routing = text[text.index("## Routing"):text.index("## Developer")]
    for needle in ("`b1500-test`", "`b1500-debug`", "`b1500-bringup`", "uv run b1500 manual search",
                   "`PG p433 (4-115)`"):
        assert needle in routing, needle
    claude = _read(ROOT / "CLAUDE.md")
    assert all(f"`{skill}`" in claude for skill in ("b1500-test", "b1500-debug", "b1500-bringup"))


def test_always_loaded_token_budget() -> None:
    """AGENTS.md + CLAUDE.md + the three skills' descriptions stay within ``ALWAYS_LOADED_LIMIT`` tokens (tiktoken
    o200k_base; the lint applies the same limit)."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        counter = load_counter()
    budget = always_loaded_budget(ROOT, counter)
    assert {"AGENTS.md", "CLAUDE.md"} | {f".agents/skills/{skill}/SKILL.md#description" for skill in
                                         ("b1500-test", "b1500-debug", "b1500-bringup")} <= set(budget.parts)
    if counter.warning and budget.total > ALWAYS_LOADED_LIMIT:
        pytest.skip(f"only the chars/3.5 estimate is available ({budget.total} tokens): {counter.warning}")
    assert budget.total <= ALWAYS_LOADED_LIMIT, f"always-loaded text has {budget.total} tokens: {budget.parts}"


def test_developer_section_names_the_one_gate_command_and_the_regeneration() -> None:
    """The developer section names ``dev gate`` (its steps live in ``devtools/gate.py`` only) and ``dev regen``."""
    from b1500_test_agent.devtools.skills.commands import alternatives, named_commands

    text = _read(ROOT / "AGENTS.md")
    dev = text[text.index("## Developer"):]
    named = {" ".join(variant) for tokens in named_commands(dev) for variant in alternatives(tokens)}
    assert {"dev gate", "dev regen"} <= named and "`--tier full`" in dev
    assert "pytest" not in dev and "ruff" not in dev
