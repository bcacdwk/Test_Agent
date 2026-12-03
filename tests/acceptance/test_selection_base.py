"""``acceptance run --since REF`` through the CLI, and the ``touches`` globs: each matches a tracked file, a renamed
touched file is caught, no scenario touches the generated card index (its generator stands in)."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from b1500_test_agent.adapters.cli import app
from b1500_test_agent.devtools.acceptance import selection
from b1500_test_agent.devtools.acceptance.scenario import load_scenario, scenario_files
from tests.support.acceptance import REPO_ROOT, commit_all, git, make_repo, write_scenario

CARD = ".agents/skills/b1500-test/cards/smu/mosfet-idvg.md"
RECIPE = "recipes/basic/contact_resistor.yaml"
CARD_INDEX = ".agents/skills/b1500-test/cards/README.md"
INDEX_GENERATOR = "src/b1500_test_agent/devtools/skills/index.py"


def test_the_dry_run_names_the_ref_and_what_changed(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    write_scenario(repo, "S01-a", touches=[RECIPE])
    write_scenario(repo, "S02-b", touches=[CARD])
    git(repo, "init", "-q")
    sha = commit_all(repo, "base")
    git(repo, "tag", "v0")
    (repo / RECIPE).write_text("changed\n", encoding="utf-8")
    cli = CliRunner()
    dry = cli.invoke(app, ["dev", "acceptance", "run", "--harness", "codex", "--since", "v0", "--dry-run",
                           "--repo", str(repo)])
    assert dry.exit_code == 0, dry.output
    lines = dry.stdout.splitlines()
    assert lines[0].startswith("S1 ") and lines[0].endswith(f"suite; changed {RECIPE}")
    assert "planned: 1 scenario(s), 1 session(s) without re-runs" in lines
    assert f"--since v0 ({sha[:12]}): 1 changed file(s)" in lines and "not run (unchanged since v0): S2" in lines
    bad = cli.invoke(app, ["dev", "acceptance", "run", "--harness", "codex", "--since", "v9", "--dry-run",
                           "--repo", str(repo)])
    assert bad.exit_code == 2 and "--since v9: no such commit" in bad.output


def test_every_touches_glob_and_global_touch_matches_a_tracked_file() -> None:
    assert selection.dead_touches(REPO_ROOT) == {}


def test_a_renamed_touched_file_leaves_a_dead_glob(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    write_scenario(repo, "S01-a", touches=[RECIPE, "recipes/mosfet/*.yaml"])
    git(repo, "init", "-q")
    commit_all(repo, "base")
    own = "tests/acceptance/scenarios/S01-a.yaml"
    dead = selection.dead_touches(repo)
    assert own not in dead and "AGENTS.md" in dead["GLOBAL_TOUCHES"]  # this bare repository has no AGENTS.md
    git(repo, "mv", RECIPE, "recipes/basic/contact_renamed.yaml")  # staged: the index no longer has the old path
    assert selection.dead_touches(repo)[own] == [RECIPE]
    (repo / RECIPE).write_text("untracked\n", encoding="utf-8")  # an untracked file does not count
    assert selection.dead_touches(repo)[own] == [RECIPE]
    (repo / "AGENTS.md").write_text("x\n", encoding="utf-8")
    commit_all(repo, "agents")
    assert "AGENTS.md" not in selection.dead_touches(repo)["GLOBAL_TOUCHES"]


def test_no_scenario_touches_the_generated_card_index() -> None:
    """The card index is generated from every card and recipe: a touch on it would select a scenario for any card
    change; its generator stands in for a change of the index's format."""
    for path in scenario_files(REPO_ROOT):
        touches = load_scenario(path).touches
        assert not any(selection.glob_matches(CARD_INDEX, glob) for glob in touches), path.name
    assert (REPO_ROOT / INDEX_GENERATOR).is_file()
