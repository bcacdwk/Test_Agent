"""``b1500 config`` (CLI only, no MCP tool): ``check`` validates the configuration (rule R-CFG-01) and names each
file's source; ``init`` and ``adopt`` are guarded: the actor (``core.actor``: ``human`` in the human's own terminal,
else ``agent``) and ``--by`` go into the report, an agent without ``--by NAME`` (whose review it acts on) is refused
before anything is written, and each call appends one ``tool_call`` event (tool ``config_init``/``config_adopt``:
kind, source, target, backup, actor, by) to the day's audit (``record_audit``). ``init`` copies the missing core
examples into ``config/local/`` and never overwrites; ``adopt`` validates one file, shows the diff, keeps the old file
as ``.bak`` and copies it in. With ``$B1500_CONFIG_DIR`` set they write there instead.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Any, get_args

import typer

from b1500_test_agent.adapters.cli.core import actor
from b1500_test_agent.config import ConfigLoader, adopt, init_local
from b1500_test_agent.errors import InvalidConfigError
from b1500_test_agent.models.audit import AuditEvent
from b1500_test_agent.models.bringup import ConfigAdoptReport, ConfigInitReport, ConfigKind
from b1500_test_agent.models.common import Backend, ConfigReport
from b1500_test_agent.paths import Paths
from b1500_test_agent.service import ENV_SESSION_TAG
from b1500_test_agent.session import state_audit_sink

config_app = typer.Typer(help="Configuration (config/local/ over committed examples).", no_args_is_help=True)

JsonOption = Annotated[bool, typer.Option("--json", help="Print the result model as JSON.")]
KINDS: tuple[str, ...] = get_args(ConfigKind)


def format_config_report(report: ConfigReport) -> str:
    """Human-readable `b1500 config check` output: verdict, backend reason, files used, paths, problems."""
    lines = [f"config: {'valid' if report.ok else 'INVALID (invalid_config)'}"]
    if report.backend is not None:
        lines.append(f"backend: {report.backend_reason}")
    if report.files:
        lines.append("files used:")
        width = max(len(f.key) for f in report.files)
        lines += [f"  {f.key:<{width}}  {f.source:<8}  {f.path}  sha256:{f.sha256[:12]}" for f in report.files]
    if report.paths:
        lines.append("paths:")
        lines += [f"  {name}: {value}" for name, value in report.paths.items()]
    if report.warnings:
        lines.append("warnings:")
        lines += [f"  - {warning}" for warning in report.warnings]
    if report.problems:
        lines.append("problems:")
        for problem in report.problems:
            where = problem.file or "config"
            if problem.location:
                where += f" [{problem.location}]"
            lines.append(f"  - {where}: {problem.message}")
    return "\n".join(lines)


def _check_tail(check: ConfigReport | None) -> list[str]:
    if check is None:
        return []
    return ["", "config check:", *[f"  {line}" for line in format_config_report(check).splitlines()]]


def _audit_place() -> tuple[Path, Backend]:
    """The state folder and backend of the configuration as it is now (after the change): the valid one, else the
    settings that still load (``shutdown_config``), else the default paths on ``sim``."""
    paths = Paths.from_env()
    loader = ConfigLoader(paths)
    try:
        bundle = loader.get()
    except InvalidConfigError:
        emergency = loader.shutdown_config()
        if emergency is None:
            return paths.state_dir, "sim"
        return emergency.paths.state_dir, emergency.backend
    return bundle.paths.state_dir, bundle.backend


def record_audit(tool: str, ok: bool, fields: dict[str, Any]) -> None:
    """Append one ``tool_call`` event for ``config init``/``adopt`` (``tool``) to the day's audit of the state folder
    (the session's sink): adapter, tool, session tag, status and ``fields``. Never fails the command."""
    try:
        state_dir, backend = _audit_place()
        tag = (os.environ.get(ENV_SESSION_TAG) or "").strip()[:100] or None
        data = {"adapter": "cli", "tool": tool, "session_tag": tag, "status": "ok" if ok else "refused",
                **{key: None if value is None else str(value)[:300] for key, value in fields.items()}}
        state_audit_sink(state_dir).emit(AuditEvent.now("tool_call", backend, intent=f"cli:{tool}", data=data))
    except Exception:  # noqa: BLE001, S110 - auditing must never turn the command's result into an error
        pass


def format_init_report(report: ConfigInitReport) -> str:
    """Human-readable `b1500 config init` output."""
    lines = [f"config init: {'ok' if report.ok else 'PROBLEMS'} (into {report.target_dir}; by {report.actor}"
             + (f" for {report.by}" if report.by else "") + ")"]
    lines += [f"  copied  {path}" for path in report.copied]
    lines += [f"  kept    {path} (exists; never overwritten)" for path in report.kept]
    lines += [f"  note    {note}" for note in report.notes]
    lines += [f"  problem {problem}" for problem in report.problems]
    return "\n".join(lines + _check_tail(report.check))


def format_adopt_report(report: ConfigAdoptReport) -> str:
    """Human-readable `b1500 config adopt` output: verdict, diff, backup and the check afterwards."""
    if report.problems and not report.adopted and not report.unchanged:
        lines = [f"config adopt: REFUSED, nothing written ({report.source} as {report.kind})"]
        lines += [f"  problem {problem}" for problem in report.problems]
        return "\n".join(lines)
    who = f"by {report.actor}" + (f" for {report.by}" if report.by else "")
    if report.unchanged:
        lines = [f"config adopt: unchanged, {report.target} already has this content ({who})"]
    else:
        lines = [f"config adopt: {report.source} -> {report.target} (as {report.kind}; {who})"]
        if report.backup:
            lines.append(f"previous file kept as {report.backup}")
        lines += ["diff:", *[f"  {line}" for line in report.diff]]
    lines += [f"problem: {problem}" for problem in report.problems]
    return "\n".join(lines + _check_tail(report.check))


@config_app.command("check")
def config_check(as_json: JsonOption = False) -> None:
    """Validate the configuration (rule R-CFG-01) and show which file is used for each item and why.

    Exit code 0 when valid, 1 with structured problems (error code invalid_config) otherwise.
    """
    report = ConfigLoader().check()
    typer.echo(report.model_dump_json(indent=2) if as_json else format_config_report(report))
    if not report.ok:
        raise typer.Exit(code=1)


ByOption = Annotated[str | None, typer.Option("--by", help="Whose review this acts on (required for an agent: station "
                                                           "facts come from the human).")]


@config_app.command("init")
def config_init(
    visa: Annotated[bool, typer.Option("--visa", help="Write backend: visa into the settings file it creates.")] =
    False,
    by: ByOption = None,
    as_json: JsonOption = False,
) -> None:
    """Copy the missing config/{settings,station,policy}.example.yaml into config/local/ (never overwrites); then
    check the configuration. Exit 1 on a problem or an invalid configuration. The report and the day's audit name
    the actor; an agent must give --by (refused with nothing written otherwise)."""
    report = init_local(visa=visa, actor=actor(), by=by)
    record_audit("config_init", report.ok, {"kind": "core", "source": "config/*.example.yaml",
                                            "target": report.target_dir, "backup": None,
                                            "copied": " ".join(report.copied) or None, "actor": report.actor,
                                            "by": report.by})
    typer.echo(report.model_dump_json(indent=2) if as_json else format_init_report(report))
    if not report.ok or (report.check is not None and not report.check.ok):
        raise typer.Exit(code=1)


@config_app.command("adopt")
def config_adopt(
    file: Annotated[Path, typer.Argument(help="The YAML file to adopt (e.g. work/bringup/station.proposed.yaml).")],
    kind: Annotated[str, typer.Option("--as", help=f"What the file is: {', '.join(KINDS)}.")],
    by: ByOption = None,
    as_json: JsonOption = False,
) -> None:
    """Validate FILE against the schema, show the diff, keep the previous local file as .bak and copy FILE into
    config/local/; then check the configuration. Exit 1 when refused or the configuration is invalid. The report and
    the day's audit name the actor; an agent must give --by (refused with nothing written otherwise)."""
    if kind not in KINDS:
        raise typer.BadParameter(f"--as must be one of {', '.join(KINDS)}", param_hint="--as")
    report = adopt(file, kind, actor=actor(), by=by)  # type: ignore[arg-type]  # checked against KINDS above
    record_audit("config_adopt", report.adopted or report.unchanged, {
        "kind": report.kind, "source": report.source, "target": report.target, "backup": report.backup,
        "actor": report.actor, "by": report.by})
    typer.echo(report.model_dump_json(indent=2) if as_json else format_adopt_report(report))
    if not report.ok:
        raise typer.Exit(code=1)
