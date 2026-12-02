"""The operator path stays lean: importing the CLI or the MCP server loads neither matplotlib (``analysis/plots.py``
imports it when the first figure is made) nor any maintainer tooling of ``devtools/`` (``b1500 dev`` is a ``LazyGroup``
that imports its module when a ``dev`` command is looked up), and both still work when they are needed."""

from __future__ import annotations

import subprocess
import sys

import pytest
from typer.testing import CliRunner

from b1500_test_agent.adapters.cli import DevGroup, app
from b1500_test_agent.devtools.skills.commands import resolve

LOADED = """
import importlib, sys
for name in sys.argv[1:]:
    importlib.import_module(name)
print("\\n".join(sorted(m for m in sys.modules if m.split(".")[0] == "matplotlib"
                        or m.startswith("b1500_test_agent.devtools"))))
"""


def loaded_after(*modules: str) -> list[str]:
    """The matplotlib and ``devtools`` modules a fresh interpreter holds after importing ``modules``."""
    result = subprocess.run([sys.executable, "-B", "-c", LOADED, *modules], capture_output=True, text=True,
                            encoding="utf-8", check=False, timeout=120)
    assert result.returncode == 0, result.stderr
    return result.stdout.split()


@pytest.mark.parametrize("entry", ["b1500_test_agent.adapters.cli", "b1500_test_agent.adapters.mcp_server",
                                   "b1500_test_agent.service", "b1500_test_agent.analysis"])
def test_the_operator_entry_points_load_no_matplotlib_and_no_devtools(entry: str) -> None:
    assert loaded_after(entry) == []


def test_a_figure_loads_matplotlib_when_it_is_made() -> None:
    code = ("import sys; from b1500_test_agent.analysis.plots import figure_png, new_figure; "
            "assert 'matplotlib' not in sys.modules; png = figure_png(new_figure()); "
            "assert 'matplotlib' in sys.modules and png[:4] == bytes([137, 80, 78, 71])")
    result = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, encoding="utf-8",
                            check=False, timeout=120)
    assert result.returncode == 0, result.stderr


def test_the_dev_group_lists_and_runs_its_commands_once_looked_up() -> None:
    code = ("import sys; from typer.testing import CliRunner; from b1500_test_agent.adapters.cli import app; "
            "assert not any(m.startswith('b1500_test_agent.devtools') for m in sys.modules); "
            "out = CliRunner().invoke(app, ['dev', '--help']); assert out.exit_code == 0, out.output; "
            "assert 'recipe-check' in out.output and 'acceptance' in out.output; "
            "assert 'b1500_test_agent.devtools.acceptance.cli' in sys.modules")
    result = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, encoding="utf-8",
                            check=False, timeout=120)
    assert result.returncode == 0, result.stderr


def test_the_dev_group_keeps_its_help_typo_hints_and_command_tree() -> None:
    runner = CliRunner()
    root = runner.invoke(app, ["--help"])
    assert root.exit_code == 0 and "Developer tools (never needed for lab operation)." in root.output
    bare = runner.invoke(app, ["dev"])
    assert bare.exit_code == 2 and "recipe-check" in bare.output  # no_args_is_help: the group's help
    typo = runner.invoke(app, ["dev", "recipe-chek"])
    assert typo.exit_code == 2 and "recipe-check" in typo.output  # the suggestion sees the loaded commands
    path, command, _options, problem = resolve(["dev", "acceptance", "run", "--dry-run"])
    assert problem is None and path == ["dev", "acceptance", "run"] and command.name == "run"
    assert DevGroup.target.endswith("adapters.cli.dev:dev_app")
