"""``b1500 dev``: maintainer commands, never needed for lab operation (the Typer help lists them). The group is lazy
(``DevGroup`` in ``adapters/cli/__init__.py``): this module, and with it ``devtools/``, loads only when a ``dev``
command is looked up."""

from __future__ import annotations

import os
import sys
import tempfile
import warnings
from datetime import date
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer

from b1500_test_agent.adapters.cli.core import JsonOption
from b1500_test_agent.deploy import harness, mcp_smoke, sync_harness, update
from b1500_test_agent.deploy.harness_versions import HARNESSES, PROFILES
from b1500_test_agent.devtools import budget, gate, harness_qualify, recipe_check
from b1500_test_agent.devtools.acceptance import runner
from b1500_test_agent.devtools.acceptance.cli import acceptance_app
from b1500_test_agent.devtools.skills import index as card_index
from b1500_test_agent.devtools.skills import lint as lint_skills
from b1500_test_agent.paths import find_repo_root


class GateTier(StrEnum):
    """The two tiers of ``dev gate`` (``devtools/gate.py`` ``TIERS``)."""

    core = "core"
    full = "full"


dev_app = typer.Typer()
dev_app.add_typer(acceptance_app, name="acceptance")
harness_app = typer.Typer(help="Maintainer: qualify a harness version before operators get it.", no_args_is_help=True)
dev_app.add_typer(harness_app, name="harness")


@harness_app.command("qualify")
def harness_qualify_command(
    harness_name: Annotated[str | None, typer.Option("--harness", help="codex or claude (default: every installed "
                                                                       "harness).")] = None,
    candidate: Annotated[str | None, typer.Option("--candidate", help="Install this version (x.y.z or latest) with "
                                                                      "the one installer first; needs your own "
                                                                      "terminal. A FAIL puts the validated version "
                                                                      "back.")] = None,
    up_to: Annotated[int | None, typer.Option("--up-to", min=0, max=2, help="Highest tier: 0 free checks only "
                                                                            "(never a bump); 1 probes (default; the "
                                                                            "T2 canary still runs when T1 ends with "
                                                                            "a WARN on a structural surface: a new or "
                                                                            "unknown tool); 2 canary always.")]
    = None,
    escalate: Annotated[bool, typer.Option("--escalate", help="T3: run the scenarios mapped to a failed or at-risk "
                                                              "surface with the §8.2 reps.")] = False,
    max_sessions: Annotated[int | None, typer.Option("--max-sessions", min=1, help="Cap the T3 sessions.")] = None,
    windows: Annotated[bool, typer.Option("--windows", help="Lab PC: T0 + T1 + S16 on the installed, validated "
                                                            "version (fixed ladder, no --up-to); records "
                                                            "data/state/harness/windows.json, no bump.")] = False,
    pin: Annotated[bool, typer.Option("--pin", help="On PASS also write the sanitized T1 sessions to "
                                                    "tests/fixtures/transcripts/<harness>-<version>/.")] = False,
    out: Annotated[Path | None, typer.Option("--out", help=f"Session artifacts (default ${runner.ENV_OUT} or "
                                                           "<system temp>/b1500-acceptance).")] = None,
    timeout: Annotated[float | None, typer.Option("--timeout", min=1, help="Per-turn timeout in seconds.")] = None,
    as_json: JsonOption = False,
) -> None:
    """Qualify a harness version: T0 free checks, T1 probes (default stop), T2 canary (S4, S5, S16) with --up-to 2 or
    after a structural T1 WARN, T3 with --escalate. A PASS from T1 up writes
    docs/acceptance/<date>-<harness>-<version>-qualify.md and bumps config/harness/validated.yaml (you commit both).
    Exit 0 PASS, 1 FAIL, 2 refused, 3 stopped at a login/API/network event (nothing runs after it; Codex's start-up
    model-list refresh timeout is a note, not a stop)."""
    if harness_name not in (None, *HARNESSES):
        raise typer.BadParameter(f"--harness must be {' or '.join(HARNESSES)}")
    ops = update.UpdateContext.default(interactive=sys.stdin.isatty(), ask=lambda _q: False,
                                       say=lambda text: typer.echo(text, err=True))
    ctx = harness_qualify.QualifyContext(ops=ops, out_dir=(out or runner.default_out()).resolve(), today=date.today(),
                                         run_batch=harness_qualify.default_batch_runner(ops.say),
                                         run_tests=harness_qualify.default_test_runner)
    opts = harness_qualify.QualifyOptions(harness=harness_name, candidate=candidate,  # type: ignore[arg-type]
                                          up_to=up_to, escalate=escalate, max_sessions=max_sessions, windows=windows,
                                          pin=pin, timeout_s=timeout)
    try:
        report = harness_qualify.run_qualify(ctx, opts)
    except harness_qualify.QualifyRefused as exc:
        typer.echo(f"refused: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(report.model_dump_json(indent=2) if as_json else harness_qualify.format_summary(report))
    if report.exit_code:
        raise typer.Exit(code=report.exit_code)


@dev_app.command("gate")
def gate_command(
    tier: Annotated[GateTier, typer.Option("--tier", help="core (default, every push): the quick checks and the "
                                                          "tests of tests/core.txt for this OS. full (release tag, "
                                                          "manual run): every check and every test.")] = GateTier.core,
) -> None:
    """Run the gate as CI does: the tier's checks together, then its test steps; every step runs, also after a
    failure, with one PASS/FAIL line each. Exit 0 when all passed, 1 otherwise, 2 without uv or tests/core.txt, 130
    when interrupted."""
    try:
        run = gate.uv_runner()
        report = gate.run_gate(find_repo_root(), run, typer.echo, tier=tier.value, environ=os.environ)
    except gate.GateRefused as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=gate.REFUSED) from exc
    if not report.ok:
        raise typer.Exit(code=gate.exit_code(report))


@dev_app.command("regen")
def regen_command(
    root: Annotated[Path | None, typer.Option("--root", help="Repository root (default: this clone).")] = None,
    as_json: JsonOption = False,
) -> None:
    """Rewrite every generated file that differs (card index, owner questions, .claude/skills/, the harness config
    examples); a second run writes nothing. Exit 1 on any generator's problem."""
    report = gate.regen(root if root is not None else find_repo_root())
    typer.echo(report.model_dump_json(indent=2) if as_json else gate.format_regen(report))
    if not report.ok:
        raise typer.Exit(code=1)


@dev_app.command("tool-budget")
def tool_budget(
    top: Annotated[int | None, typer.Option("--top", min=1, help="List only the N largest tools.")] = None,
    as_json: JsonOption = False,
) -> None:
    """Count the tokens of the ten MCP tools as a client receives them (tiktoken o200k_base)."""
    from b1500_test_agent.adapters.mcp_server import create_server  # lazy: the CLI never needs fastmcp otherwise

    with warnings.catch_warnings():
        # The fallback warning is carried in the report and echoed once below.
        warnings.simplefilter("ignore", RuntimeWarning)
        report = budget.measure_app(create_server(), label="b1500")
    if report.warning:
        typer.echo(f"warning: {report.warning}", err=True)
    typer.echo(report.model_dump_json(indent=2) if as_json else budget.format_report(report, top=top))


@dev_app.command("recipe-check")
def recipe_check_command(as_json: JsonOption = False) -> None:
    """Load recipes/ against the measurement kinds and list every problem (schema, kind, card, analysis method,
    $param references, waveform files, hardware promotion). Exit 0 iff there is none."""
    report = recipe_check.check_recipes()
    typer.echo(report.model_dump_json(indent=2) if as_json else recipe_check.format_report(report))
    if not report.ok:
        raise typer.Exit(code=1)


@dev_app.command("mcp-smoke")
def mcp_smoke_command(
    config: Annotated[Path | None, typer.Option("--config", help="Harness config: .mcp.json or "
                                                                 ".codex/config.toml (default: the Claude Code "
                                                                 "config rendered for this clone).")] = None,
    server: Annotated[str, typer.Option("--server", help="Server name in the config.")] = mcp_smoke.DEFAULT_SERVER,
    data_dir: Annotated[Path | None, typer.Option("--data-dir", help="B1500_DATA_DIR for the server (default: a "
                                                                     "temporary folder, removed afterwards).")] = None,
    expect_backend: Annotated[str, typer.Option("--expect-backend", help="Backend station_status must report.")] =
    "sim",
    as_json: JsonOption = False,
) -> None:
    """Start the MCP server exactly as a harness config says, list its tools (exactly ten) and call
    station_status without instrument I/O (backend must match). Exit 1 on any problem."""
    repo_root = find_repo_root()
    with tempfile.TemporaryDirectory(prefix="b1500-smoke-config-") as scratch:
        try:
            if config is None:
                profile = PROFILES["claude"]
                config = Path(scratch) / Path(profile.generated_config).name
                template = (repo_root / profile.config_template).read_text(encoding="utf-8")
                config.write_text(harness.render(profile, template, repo_root), encoding="utf-8")
            launch = mcp_smoke.load_launch(config, server)
        except mcp_smoke.SmokeConfigError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=2) from exc
        report = mcp_smoke.run_smoke(launch, data_dir=data_dir, expect_backend=expect_backend)
    typer.echo(report.model_dump_json(indent=2) if as_json else mcp_smoke.format_report(report))
    if not report.ok:
        raise typer.Exit(code=1)


@dev_app.command("sync-harness")
def sync_harness_command(
    check: Annotated[bool, typer.Option("--check", help="Write nothing; exit 1 on any drift (missing, extra or "
                                                        "changed file).")] = False,
    root: Annotated[Path | None, typer.Option("--root", help="Repository root (default: this clone).")] = None,
    as_json: JsonOption = False,
) -> None:
    """Copy .agents/skills/<skill>/ into .claude/skills/ for Claude Code (full copy, GENERATED line after each
    Markdown frontmatter, stale files deleted); --check only reports drift. Exit 1 on drift or problems."""
    repo_root = root if root is not None else find_repo_root()
    report = sync_harness.check(repo_root) if check else sync_harness.sync(repo_root)
    typer.echo(report.model_dump_json(indent=2) if as_json else sync_harness.format_report(report))
    if not report.ok:
        raise typer.Exit(code=1)


@dev_app.command("lint-skills")
def lint_skills_command(
    root: Annotated[Path | None, typer.Option("--root", help="Root with .agents/skills/, recipes/ and config/ "
                                                             "(default: this clone).")] = None,
    config_dir: Annotated[Path | None, typer.Option("--config-dir", help="Config folder for the example plans "
                                                                         "(default: <root>/config).")] = None,
    as_json: JsonOption = False,
) -> None:
    """Check the skills: frontmatter, budgets, links, cards and their example plans (validated on the simulator),
    the card-recipe graph, stage files and steps, debug cases, citations, b1500 commands and blank markers. Exit 1
    with one line per problem."""
    report = lint_skills.lint_skills(root, config_dir=config_dir)
    typer.echo(report.model_dump_json(indent=2) if as_json else lint_skills.format_report(report))
    if not report.ok:
        raise typer.Exit(code=1)


@dev_app.command("gen-index")
def gen_index_command(
    check: Annotated[bool, typer.Option("--check", help="Write nothing; exit 1 when cards/README.md or "
                                                        "docs/open-questions.md differs from the generated text.")]
    = False,
    root: Annotated[Path | None, typer.Option("--root", help="Root with .agents/skills/ and recipes/ (default: this "
                                                             "clone).")] = None,
    as_json: JsonOption = False,
) -> None:
    """Write the card index .agents/skills/b1500-test/cards/README.md (from the card frontmatter and the recipes)
    and the owner's question list docs/open-questions.md (from the owner-question markers); --check only compares.
    Exit 1 on drift or invalid card frontmatter."""
    report = card_index.gen_index(root, check=check)
    typer.echo(report.model_dump_json(indent=2) if as_json else card_index.format_report(report))
    if not report.ok:
        raise typer.Exit(code=1)
