"""The ``b1500`` command line (Typer) over the same ``B1500Service`` as the MCP server: one operator command per tool
(``core.TOOL_COMMANDS``), the human-only, installation and server commands of ``core``, and the CLI-only groups
``config``, ``bringup``, ``manual`` and ``dev`` (one module each). A command prints a short summary or, with
``--json``, the result model; exit 0 when ok, 1 otherwise, 2 on a usage error. ``dev`` is a ``LazyGroup``: the
operator commands and the MCP server never import ``devtools/``."""

from __future__ import annotations

import importlib
from typing import Any, ClassVar

import typer
from typer.core import TyperGroup

from b1500_test_agent.adapters.cli.bringup import bringup_app
from b1500_test_agent.adapters.cli.config import config_app
from b1500_test_agent.adapters.cli.core import TOOL_COMMANDS, app
from b1500_test_agent.adapters.cli.manual import manual_app
from b1500_test_agent.adapters.streams import safe_streams


class LazyGroup(TyperGroup):
    """A command group whose subcommands are those of the Typer app ``target`` (``"module:attribute"``), imported
    the first time a subcommand is looked up or listed (running one, ``--help``, a typo's suggestions). The group's
    own help and ``no_args_is_help`` come from the Typer that registers it."""

    target: ClassVar[str] = ""
    _loaded = False

    def _load(self) -> None:
        if not self._loaded:
            module, attribute = self.target.split(":")
            self.commands.update(typer.main.get_group(getattr(importlib.import_module(module), attribute)).commands)
            self._loaded = True

    def list_commands(self, ctx: Any) -> list[str]:
        self._load()
        return super().list_commands(ctx)

    def get_command(self, ctx: Any, cmd_name: str) -> Any:
        self._load()
        return super().get_command(ctx, cmd_name)


class DevGroup(LazyGroup):
    """``b1500 dev``: the commands of ``adapters/cli/dev.py``."""

    target = "b1500_test_agent.adapters.cli.dev:dev_app"


app.add_typer(config_app, name="config")
app.add_typer(bringup_app, name="bringup")
app.add_typer(typer.Typer(cls=DevGroup, help="Developer tools (never needed for lab operation).", no_args_is_help=True),
              name="dev")
app.add_typer(manual_app, name="manual")

__all__ = ["TOOL_COMMANDS", "app", "main"]


def main() -> None:
    """Entry point of the ``b1500`` console script."""
    safe_streams()
    app(prog_name="b1500")
