"""The Omnissiah Typer application and its commands.

Each command parses its arguments and hands off to a typed function in `omnissiah.local.app`
or `omnissiah.local.control`, or, for operator settings and state, to the
`LocalConfigService` the MCP server and the local UI share.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

from omnissiah.cli.chat import CHAT_HELP, chat_app
from omnissiah.cli.config import CONFIG_OPTION_HELP, config_app
from omnissiah.cli.constraints import CONSTRAINTS_HELP, constraints_app
from omnissiah.cli.manifest import manifest_app
from omnissiah.cli.mcp import MCP_HELP, mcp_command
from omnissiah.cli.ownership import OWNERSHIP_HELP, ownership_app
from omnissiah.cli.routing import ROUTING_TABLE_HELP, routing_table_command
from omnissiah.cli.service import SERVICE_HELP, service_app
from omnissiah.cli.trace import TRACE_HELP, trace_command
from omnissiah.cli.ui import UI_HELP, ui_command
from omnissiah.cli.validate import VALIDATE_HELP, validate_command
from omnissiah.core.ask import EXIT_COMMAND, TurnEventKind
from omnissiah.core.manifest import Autonomy, ManifestError
from omnissiah.core.models import AgentId
from omnissiah.core.registry import PauseOrigin
from omnissiah.local import control
from omnissiah.local.app import UpError, local_workdir, log_path, run_up
from omnissiah.local.ask import (
    DEFAULT_REPLY_TIMEOUT,
    AskOptions,
    AskRefusedError,
    OperatorChannel,
    ReplyTimeoutError,
)
from omnissiah.local.audit_store import AuditEntry, AuditReader
from omnissiah.local.config import (
    ConfigError,
    LocalConfig,
    SystemKeychain,
    check,
    load_config,
    resolve_credentials,
)
from omnissiah.local.config_service import (
    BudgetsView,
    LocalConfigService,
    ScopeView,
)
from omnissiah.local.headless_keychain import headless_keychain
from omnissiah.local.plan import UpPlan, run_plan
from omnissiah.local.registry_store import SqliteRegistryStore
from omnissiah.local.reload import reload_lines
from omnissiah.local.session_store import LocalSessionStore
from omnissiah.local.supervisor import CloudRuntimeError
from omnissiah.local.watchdog import Watchdog, watched

if TYPE_CHECKING:
    from collections.abc import Coroutine, Sequence

    from omnissiah.local.config import Credentials, Keychain
    from omnissiah.local.turn_stream import StreamedEvent

app = typer.Typer(name="omnissiah", no_args_is_help=True, add_completion=False)
app.add_typer(config_app, help="Inspect and validate the local configuration.")
app.add_typer(manifest_app, help="Work with the scope manifest format.")
app.add_typer(ownership_app, help=OWNERSHIP_HELP)
app.add_typer(constraints_app, help=CONSTRAINTS_HELP)
app.add_typer(service_app, help=SERVICE_HELP)
app.add_typer(chat_app, help=CHAT_HELP)
app.command(name="validate", help=VALIDATE_HELP)(validate_command)
app.command(name="mcp", help=MCP_HELP)(mcp_command)
app.command(name="ui", help=UI_HELP)(ui_command)
app.command(name="routing-table", help=ROUTING_TABLE_HELP)(routing_table_command)
app.command(name="trace", help=TRACE_HELP)(trace_command)

ConfigOption = Annotated[Path | None, typer.Option("--config", "-c", help=CONFIG_OPTION_HELP)]
SmeArgument = Annotated[str, typer.Argument(help="The SME's agent ID, as `status` lists it.")]
TargetArgument = Annotated[str, typer.Argument(help="The SME's agent ID, or `all` for every SME.")]
ScopeArgument = Annotated[str, typer.Argument(help="The manifest scope id.")]

UP_HELP = (
    "Run the supervisor, pollers and SME turns in the foreground until Ctrl-C. "
    "Run `plan` first to see which SMEs it will run."
)
UNATTENDED_HELP = (
    "Run as a service: read secrets without ever waiting on a keychain prompt, failing fast "
    "with how to grant access instead, and exit for a restart if the process hangs. "
    "`omnissiah service install` runs `up` this way."
)
PLAN_HELP = (
    "Rehearse `up` without running anything: check the config, read the tracker's projects "
    "and initiatives, show the SME each manifest scope attaches to, and check that the "
    "GitHub App can reach every manifest repository with every permission Omnissiah needs, "
    "naming each one missing. Writes nothing and starts no turn."
)
STATUS_HELP = (
    "List every SME with its state, autonomy, queue depth, lease and last wake, then count "
    "the swarm: SMEs and the subagents they spawned, by state."
)
WAKE_HELP = "Queue a manual wake for an SME."
WAKE_NOW_HELP = "Clear the SME's hold (backoff, rate limit, re-wake) so the wake runs now."
ASK_HELP = (
    "Ask an SME something and print its reply. The turn runs through the running `omnissiah "
    "up` in the SME's own session, under its tool profile, budget, pause state and the kill "
    "switch. On a terminal, the turn's tool calls and policy decisions show on stderr as it "
    "runs, and Ctrl-C stops it. With `--follow`, keep asking in the same session and thread, "
    "one line at a time, until end of input or `/exit`."
)
FOLLOW_ASK_HELP = f"Keep asking, a line at a time, until end of input or `{EXIT_COMMAND}`."
ATTACH_HELP = "Print how to resume an SME's latest session in an interactive Claude Code."
LOGS_HELP = (
    "Show the structured log, optionally for one SME, optionally following it. With "
    "`--audit`, show the audit trail the local UI shows instead: every tool action each SME "
    "attempted, filterable by issue and turn."
)
RUNBOOK = "the Standupless document 'Omnissiah oncall runbooks' (01M9CVEE2BTJJPTCMA7628WXTM)"
PAUSE_HELP = (
    "Pause an SME, or all of them, so they take no new turns. Wakes stay queued and replay "
    "on resume. A turn already running finishes; to stop it now, use `kill-switch on`. "
    f"Runbooks: {RUNBOOK}."
)
RESUME_HELP = "Resume a paused SME, or all of them."
SCOPES_HELP = (
    "List every manifest scope with whether it is opted in, the autonomy its SME runs at, "
    "whether that comes from the manifest or an override, and whether the SME is paused."
)
SCOPE_HELP = "Opt a manifest scope in or out by setting its `enabled` flag in the manifest."
SCOPE_ENABLE_HELP = (
    "Opt a manifest scope in: write `enabled: true` so `up` gives it an SME. A running `up` "
    "applies it within seconds, once its running turns finish."
)
SCOPE_BUDGET_HELP = (
    "Set a manifest scope's daily budget in US dollars, or `off` to remove it. Its SME pauses "
    "when the scope reaches it and resumes at midnight UTC. Only that line of the manifest "
    "changes, and a running `omnissiah up` enforces it from the next turn."
)
BUDGETS_HELP = (
    "Show the global daily ceiling, each scope's daily budget and today's spend against each."
)
BUDGET_OFF = "off"
SCOPE_DISABLE_HELP = (
    "Opt a manifest scope out without deleting it: write `enabled: false` so `up` gives it "
    "no SME. A running `up` applies it within seconds, once its running turns finish."
)
KILL_SWITCH_HELP = (
    f"The global kill switch: stop every SME at once and cancel running turns. Runbooks: {RUNBOOK}."
)
KILL_ON_HELP = (
    "Engage the kill switch. Running supervisors claim nothing more and cancel running "
    "turns within seconds, releasing their wakes. It survives restarts until `off`."
)
KILL_OFF_HELP = "Release the kill switch. Queued and cancelled wakes run again."
KILL_STATUS_HELP = "Show whether the kill switch is engaged, since when and why."
AUTONOMY_HELP = (
    "Override a manifest scope's autonomy (shadow, observe, propose or act) from its "
    "SME's next turn, or `manifest` to clear the override."
)
MANIFEST_LEVEL = "manifest"
FOLLOW_INTERVAL_SECONDS = 1.0

kill_switch_app = typer.Typer(no_args_is_help=True)
app.add_typer(kill_switch_app, name="kill-switch", help=KILL_SWITCH_HELP)
scope_app = typer.Typer(no_args_is_help=True)
app.add_typer(scope_app, name="scope", help=SCOPE_HELP)


def _fail(message: str) -> None:
    """Print an error and exit.

    Args:
        message: The error.

    Raises:
        typer.Exit: Always, with exit code 1.
    """
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(code=1)


def _load(config: Path | None) -> LocalConfig:
    """Load the local config, exiting on any problem.

    Args:
        config: The config file, if not the default.

    Returns:
        The config.

    Raises:
        typer.Exit: With exit code 1 if the config is invalid.
    """
    try:
        return load_config(config, os.environ)
    except ConfigError as error:
        for problem in error.problems:
            typer.echo(f"error: {problem}", err=True)
        raise typer.Exit(code=1) from None


def _credentials(loaded: LocalConfig, keychain: Keychain) -> Credentials:
    """Resolve the configured credentials, exiting when the keychain backend cannot load.

    Args:
        loaded: The validated local configuration.
        keychain: The keychain to read.

    Returns:
        The resolved credentials.

    Raises:
        typer.Exit: With exit code 1 if the keyring backend cannot be loaded.
    """
    try:
        return resolve_credentials(loaded, os.environ, keychain)
    except ConfigError as error:
        for problem in error.problems:
            typer.echo(f"error: {problem}", err=True)
        raise typer.Exit(code=1) from None


def _service(config: Path | None) -> LocalConfigService:
    """Bind the local config service to a config file.

    Args:
        config: The config file, if not the default.

    Returns:
        The service.
    """
    return LocalConfigService(config, os.environ)


def _call[T](call: Coroutine[None, None, T]) -> T:
    """Run one service call, exiting on an invalid config or manifest.

    Args:
        call: The service call.

    Returns:
        What the call returns.

    Raises:
        typer.Exit: With exit code 1 if the config or the manifest is invalid.
    """
    try:
        return asyncio.run(call)
    except ConfigError as error:
        for problem in error.problems:
            typer.echo(f"error: {problem}", err=True)
        raise typer.Exit(code=1) from None
    except ManifestError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(code=1) from None


@app.command(help=UP_HELP)
def up(
    config: ConfigOption = None,
    *,
    unattended: Annotated[bool, typer.Option("--unattended", help=UNATTENDED_HELP)] = False,
) -> None:
    """Run local mode in the foreground until interrupted.

    Args:
        config: The config file, if not the default.
        unattended: Read secrets without prompts and watch for hangs, as a service does.

    Raises:
        typer.Exit: With exit code 1 if the config, manifest or credentials are not ready.
    """
    loaded = _load(config)
    keychain = headless_keychain() if unattended else SystemKeychain()
    problems = check(loaded, os.environ, _credentials(loaded, keychain))
    for problem in problems:
        typer.echo(f"error: {problem}", err=True)
    if problems:
        raise typer.Exit(code=1)
    running = run_up(loaded, os.environ, keychain)
    try:
        asyncio.run(watched(running, Watchdog()) if unattended else running)
    except (UpError, CloudRuntimeError) as error:
        _fail(str(error))


def _plan_lines(plan: UpPlan) -> list[str]:
    """Render a plan for the terminal.

    Args:
        plan: The plan.

    Returns:
        One line per manifest scope, marking each opted-out one, one per repository, the
        count of unlisted tracker scopes, then the ad-hoc SME with its autonomy.
    """
    lines: list[str] = []
    for scope in plan.scopes:
        target = f"{scope.tracker.kind} {scope.tracker.id}"
        if not scope.enabled:
            lines.append(
                f"scope {scope.scope_id}: {target} OPTED OUT, no SME "
                f"(`omnissiah scope enable {scope.scope_id}` opts it in)"
            )
        elif scope.agent_id is None:
            lines.append(f"scope {scope.scope_id}: {target} NOT OPEN on the tracker")
        else:
            lines.append(
                f"scope {scope.scope_id}: {scope.agent_id} {scope.name!r} ({scope.autonomy})"
            )
    for repo in plan.repos:
        state = repo.problem or "GitHub App installed"
        lines.append(f"repo {repo.repo}: {state}")
    lines.append(f"{plan.unlisted} other tracker scopes start paused (unlisted)")
    adhoc = plan.adhoc
    lines.append(
        f"ad-hoc SME {adhoc.agent_id}: summoned outside every scope ({adhoc.autonomy}, "
        f"{adhoc.model})"
    )
    return lines


@app.command(help=PLAN_HELP)
def plan(config: ConfigOption = None) -> None:
    """Rehearse `up` against the live tracker and GitHub, read only.

    Args:
        config: The config file, if not the default.

    Raises:
        typer.Exit: With exit code 1 if the config is not ready, the tracker cannot be
            read, a manifest scope is not open on the tracker, or a repository is out of
            the GitHub App's reach.
    """
    loaded = _load(config)
    keychain = SystemKeychain()
    problems = check(loaded, os.environ, _credentials(loaded, keychain))
    for problem in problems:
        typer.echo(f"error: {problem}", err=True)
    if problems:
        raise typer.Exit(code=1)
    try:
        result = asyncio.run(run_plan(loaded, os.environ, keychain))
    except UpError as error:
        _fail(str(error))
        return
    for line in _plan_lines(result):
        typer.echo(line)
    for problem in result.problems:
        typer.echo(f"error: {problem}", err=True)
    if result.problems:
        raise typer.Exit(code=1)


@app.command(help=STATUS_HELP)
def status(config: ConfigOption = None) -> None:
    """Print a table of every SME.

    Args:
        config: The config file, if not the default.
    """
    view = _call(_service(config).status())
    rows, killed = view.rows, view.kill_switch
    now = datetime.now(UTC)
    if killed is not None:
        typer.echo(control.kill_switch_line(killed, now))
    for line in reload_lines(view.reload):
        typer.echo(line)
    if not rows:
        typer.echo("No SMEs yet: `omnissiah up` creates them from the manifest.")
        return
    for line in control.format_rows(rows, now):
        typer.echo(line)
    for line in control.swarm_lines(rows, view.subagents):
        typer.echo(line)
    if any(row.overridden for row in rows):
        typer.echo("* autonomy overridden with `omnissiah autonomy`")
    if any(row.paused_by is PauseOrigin.MANIFEST for row in rows):
        typer.echo("(unlisted): not in the manifest; `omnissiah resume <sme>` runs it anyway")


@app.command(help=WAKE_HELP)
def wake(
    sme: SmeArgument,
    note: Annotated[str, typer.Option("--note", "-m", help="Why, as the SME will see it.")] = "",
    config: ConfigOption = None,
    *,
    now: Annotated[bool, typer.Option("--now", help=WAKE_NOW_HELP)] = False,
) -> None:
    """Queue a manual wake.

    Args:
        sme: The SME to wake.
        note: Why, which the SME sees.
        config: The config file, if not the default.
        now: Clear the SME's hold so the wake is claimable at once.
    """
    try:
        _call(_service(config).wake(AgentId(sme), note, now=now))
    except (control.UnknownSmeError, ValueError) as error:
        _fail(str(error))
    typer.echo(f"Queued a wake for {sme}, claimable now." if now else f"Queued a wake for {sme}.")


async def _show_activity(item: StreamedEvent) -> None:
    """Print one streamed tool call, policy decision or tool result on stderr.

    Args:
        item: The streamed event. Text deltas are skipped; the reply prints whole.
    """
    event = item.event
    if event.kind is TurnEventKind.TOOL_CALL:
        typer.echo(f"  tool {event.tool}: {event.text}", err=True)
    elif event.kind is TurnEventKind.TOOL_DECISION:
        verdict = "allowed" if event.allowed else "denied"
        reason = f" ({event.text})" if event.text else ""
        typer.echo(f"  {verdict} {event.tool}{reason}", err=True)
    elif event.kind is TurnEventKind.TOOL_RESULT and event.is_error:
        typer.echo(f"  tool error: {event.text}", err=True)


def _ask_once(
    channel: OperatorChannel, sme: str, message: str, timeout: timedelta, thread_id: str
) -> bool:
    """Ask once and print the reply, or why there is none; Ctrl-C stops the turn.

    Args:
        channel: The operator channel.
        sme: The SME to ask.
        message: What to ask.
        timeout: How long to wait for the reply.
        thread_id: The conversation thread the ask belongs to.

    Returns:
        True if the SME replied from a completed turn.
    """
    on_event = _show_activity if sys.stderr.isatty() else None
    try:
        reply = _call(
            channel.ask(
                AgentId(sme),
                message,
                AskOptions(thread_id=thread_id, on_event=on_event, wait=timeout),
            )
        )
    except (control.UnknownSmeError, AskRefusedError, ReplyTimeoutError, ValueError) as error:
        typer.echo(f"error: {error}", err=True)
        return False
    except KeyboardInterrupt:
        try:
            _call(channel.interrupt(AgentId(sme)))
        except (control.UnknownSmeError, AskRefusedError) as error:
            typer.echo(f"error: {error}", err=True)
            return False
        typer.echo(f"Asked {sme} to stop its running turn.", err=True)
        return False
    if not reply.ok:
        typer.echo(f"error: {reply.text}", err=True)
        return False
    typer.echo(reply.text)
    return True


@app.command(help=ASK_HELP)
def ask(
    sme: SmeArgument,
    message: Annotated[
        str | None,
        typer.Argument(help="What to ask. Optional with `--follow`, which reads from input."),
    ] = None,
    *,
    follow: Annotated[
        bool,
        typer.Option("--follow", "-f", help=FOLLOW_ASK_HELP),
    ] = False,
    timeout: Annotated[
        int, typer.Option("--timeout", min=1, help="Seconds to wait for each reply.")
    ] = int(DEFAULT_REPLY_TIMEOUT.total_seconds()),
    config: ConfigOption = None,
) -> None:
    """Ask an SME and print its reply, or hold a conversation with it.

    Args:
        sme: The SME to ask.
        message: What to ask first.
        follow: Whether to keep reading messages from input.
        timeout: Seconds to wait for each reply.
        config: The config file, if not the default.

    Raises:
        typer.Exit: With exit code 1 if a single ask gets no reply from a completed turn.
    """
    if message is None and not follow:
        _fail("give a message, or `--follow` to read messages from input")
    channel = OperatorChannel(_service(config))
    wait = timedelta(seconds=timeout)
    thread_id = uuid.uuid4().hex
    if not follow:
        if not _ask_once(channel, sme, message or "", wait, thread_id):
            raise typer.Exit(code=1)
        return
    if message is not None and message.strip():
        _ask_once(channel, sme, message, wait, thread_id)
    interactive = sys.stdin.isatty()
    while True:
        if interactive:
            typer.echo(f"{sme}> ", nl=False, err=True)
        line = sys.stdin.readline()
        if not line or line.strip() == EXIT_COMMAND:
            return
        if line.strip():
            _ask_once(channel, sme, line, wait, thread_id)


@app.command(help=ATTACH_HELP)
def attach(sme: SmeArgument, config: ConfigOption = None) -> None:
    """Print the command that resumes an SME's latest session.

    Args:
        sme: The SME.
        config: The config file, if not the default.
    """
    loaded = _load(config)
    store = SqliteRegistryStore(loaded.data_dir)
    try:
        found = asyncio.run(
            control.attach(
                store,
                LocalSessionStore(loaded.data_dir),
                local_workdir(loaded.data_dir),
                AgentId(sme),
            )
        )
    except control.UnknownSmeError as error:
        _fail(str(error))
        return
    finally:
        store.close()
    if found is None:
        _fail(f"{sme} has no session yet")
        return
    typer.echo(found.command)
    typer.echo(f"transcript: {found.transcript}")


@app.command(help=LOGS_HELP)
def logs(  # noqa: PLR0913
    *,
    sme: Annotated[str | None, typer.Option("--sme", help="Only this SME's lines.")] = None,
    lines: Annotated[int, typer.Option("--lines", "-n", help="How many lines to show.")] = 50,
    follow: Annotated[
        bool, typer.Option("--follow", "-f", help="Keep printing new lines until Ctrl-C.")
    ] = False,
    audit: Annotated[
        bool, typer.Option("--audit", help="Show the audit trail instead of the log.")
    ] = False,
    issue: Annotated[
        str | None, typer.Option("--issue", help="With --audit, only actions on this issue.")
    ] = None,
    turn: Annotated[
        str | None, typer.Option("--turn", help="With --audit, only this turn's actions.")
    ] = None,
    config: ConfigOption = None,
) -> None:
    """Print the structured log's last lines, or the audit trail's last actions.

    Args:
        sme: Keep only this SME's lines, if given.
        lines: The most lines to print.
        follow: Whether to keep printing lines as they are written.
        audit: Whether to print the audit trail rather than the structured log.
        issue: With `audit`, keep only actions naming this issue, if given.
        turn: With `audit`, keep only this turn's actions, if given.
        config: The config file, if not the default.
    """
    data_dir = _load(config).data_dir
    if audit:
        _audit_log(AuditReader(data_dir), AuditFilter(sme, issue, turn), lines, follow=follow)
        return
    if issue is not None or turn is not None:
        _fail("--issue and --turn apply only with --audit")
    path = log_path(data_dir)
    for line in control.tail(path, lines, sme):
        typer.echo(line)
    if follow:
        _follow(path, sme)


@dataclass(frozen=True, slots=True)
class AuditFilter:
    """Which actions `logs --audit` prints.

    Attributes:
        agent: Only this SME's actions, or None for every SME.
        issue: Only actions naming this issue, or None for any.
        turn: Only this turn's actions, or None for any.
    """

    agent: str | None
    issue: str | None
    turn: str | None


def audit_line(entry: AuditEntry) -> str:
    """Render one audited action as one line, as `logs --audit` prints it.

    Args:
        entry: The action.

    Returns:
        The line.
    """
    flags = [flag for flag, on in (("writes", entry.writes), ("shadow", entry.shadow)) if on]
    parts = [
        entry.at.isoformat(),
        f"turn={entry.turn or '-'}",
        entry.agent_id,
        entry.tool,
        entry.outcome.value,
        *flags,
        *([entry.issue] if entry.issue else []),
        *([entry.target] if entry.target else []),
        *([f"({entry.detail})"] if entry.detail else []),
    ]
    return " ".join(parts)


def _audit_log(reader: AuditReader, where: AuditFilter, lines: int, *, follow: bool) -> None:
    """Print the audit trail's last actions, oldest first, then follow it if asked.

    Args:
        reader: The audit trail.
        where: Which actions to print.
        lines: The most actions to print before following.
        follow: Whether to keep printing actions as they are stored, until Ctrl-C.
    """
    page = (
        asyncio.run(reader.page(agent=where.agent, issue=where.issue, turn=where.turn, limit=lines))
        if lines > 0
        else None
    )
    entries = () if page is None else tuple(reversed(page.entries))
    for entry in entries:
        typer.echo(audit_line(entry))
    if not follow:
        return
    last = entries[-1].seq if entries else _newest_seq(reader)
    try:
        while True:
            for entry in asyncio.run(
                reader.since(last, agent=where.agent, issue=where.issue, turn=where.turn)
            ):
                typer.echo(audit_line(entry))
                last = entry.seq
            time.sleep(FOLLOW_INTERVAL_SECONDS)
    except KeyboardInterrupt:
        return


def _newest_seq(reader: AuditReader) -> int:
    """Read the sequence number of the newest stored action, so following starts after it.

    Args:
        reader: The audit trail.

    Returns:
        The number, or 0 when nothing is stored.
    """
    page = asyncio.run(reader.page(limit=1))
    return page.entries[0].seq if page.entries else 0


def _follow(path: Path, sme: str | None) -> None:
    """Print lines appended to the log until interrupted.

    Args:
        path: The log file.
        sme: Keep only this SME's lines, or None for all.
    """
    position = path.stat().st_size if path.exists() else 0
    try:
        while True:
            if path.exists():
                with path.open(encoding="utf-8", errors="replace") as handle:
                    handle.seek(position if path.stat().st_size >= position else 0)
                    for line in handle:
                        if control.matches(line, sme):
                            typer.echo(line.rstrip("\n"))
                    position = handle.tell()
            time.sleep(FOLLOW_INTERVAL_SECONDS)
    except KeyboardInterrupt:
        return


def _set_paused(target: str, config: Path | None, *, paused: bool) -> None:
    """Pause or resume SMEs and report which changed.

    Args:
        target: An agent ID, or `all`.
        config: The config file, if not the default.
        paused: True to pause, False to resume.
    """
    try:
        change = _call(_service(config).set_paused(target, paused=paused))
    except (control.UnknownSmeError, ValueError) as error:
        _fail(str(error))
        return
    verb = "Paused" if paused else "Resumed"
    if not change.changed:
        typer.echo(f"Nothing to change: {target} is already {'paused' if paused else 'live'}.")
    for agent_id in change.changed:
        typer.echo(f"{verb} {agent_id}.")


@app.command(help=PAUSE_HELP)
def pause(target: TargetArgument, config: ConfigOption = None) -> None:
    """Pause one SME or all of them.

    Args:
        target: An agent ID, or `all`.
        config: The config file, if not the default.
    """
    _set_paused(target, config, paused=True)


@app.command(help=RESUME_HELP)
def resume(target: TargetArgument, config: ConfigOption = None) -> None:
    """Resume one SME or all of them.

    Args:
        target: An agent ID, or `all`.
        config: The config file, if not the default.
    """
    _set_paused(target, config, paused=False)


@app.command(help=AUTONOMY_HELP)
def autonomy(
    scope: Annotated[str, typer.Argument(help="The manifest scope id.")],
    level: Annotated[
        str, typer.Argument(help="shadow, observe, propose, act, or manifest to clear.")
    ],
    config: ConfigOption = None,
) -> None:
    """Override a scope's autonomy, or clear the override.

    Args:
        scope: The manifest scope id.
        level: The autonomy level, or `manifest`.
        config: The config file, if not the default.
    """
    choices = [choice.value for choice in Autonomy]
    if level != MANIFEST_LEVEL and level not in choices:
        _fail(f"autonomy must be one of {', '.join(choices)} or {MANIFEST_LEVEL}")
    override = None if level == MANIFEST_LEVEL else Autonomy(level)
    try:
        setting = _call(_service(config).set_autonomy(scope, override))
    except control.UnknownScopeError as error:
        _fail(str(error))
        return
    source = "its manifest level" if override is None else "an override"
    typer.echo(f"{scope} runs at {setting.autonomy.value} ({source}) from its SME's next turn.")


def scope_lines(views: Sequence[ScopeView]) -> list[str]:
    """Render manifest scopes as an aligned table.

    Args:
        views: The scopes.

    Returns:
        The table's lines, header first.
    """
    table: list[tuple[str, ...]] = [("SCOPE", "ENABLED", "AUTONOMY", "SOURCE", "PAUSED", "SME")]
    table.extend(
        (
            view.scope_id,
            "yes" if view.enabled else "no",
            view.autonomy.value,
            view.source,
            "yes" if view.paused else "no",
            view.agent_id or "- (created by `omnissiah up`)",
        )
        for view in views
    )
    widths = [max(len(line[column]) for line in table) for column in range(len(table[0]) - 1)]
    return [
        "  ".join(
            [*(cell.ljust(width) for cell, width in zip(line, widths, strict=False)), line[-1]]
        )
        for line in table
    ]


@app.command(help=SCOPES_HELP)
def scopes(config: ConfigOption = None) -> None:
    """Print every manifest scope with its opt-in flag, effective autonomy and pause state.

    Args:
        config: The config file, if not the default.
    """
    views = _call(_service(config).scopes())
    if not views:
        typer.echo("The manifest has no scopes.")
        return
    for line in scope_lines(views):
        typer.echo(line)


def _set_scope_enabled(scope: str, config: Path | None, *, enabled: bool) -> None:
    """Opt a manifest scope in or out and report whether the manifest changed.

    Args:
        scope: The manifest scope id.
        config: The config file, if not the default.
        enabled: True to opt it in, False to opt it out.

    Raises:
        typer.Exit: With exit code 1 if the config or the manifest is invalid, the
            manifest has no such scope, or the manifest cannot be edited safely.
    """
    try:
        result = _service(config).set_scope_enabled(scope, enabled=enabled)
    except ConfigError as error:
        for problem in error.problems:
            typer.echo(f"error: {problem}", err=True)
        raise typer.Exit(code=1) from None
    except (ManifestError, control.UnknownScopeError) as error:
        _fail(str(error))
        return
    state = "in" if enabled else "out"
    if not result.changed:
        typer.echo(f"Nothing to change: {scope} is already opted {state}.")
        return
    typer.echo(
        f"Opted {scope} {state}. The next `omnissiah up` or `plan` applies it; a running "
        "`up` applies it within seconds, once its running turns finish."
    )


@scope_app.command("enable", help=SCOPE_ENABLE_HELP)
def scope_enable(scope: ScopeArgument, config: ConfigOption = None) -> None:
    """Opt a manifest scope in.

    Args:
        scope: The manifest scope id.
        config: The config file, if not the default.
    """
    _set_scope_enabled(scope, config, enabled=True)


@scope_app.command("disable", help=SCOPE_DISABLE_HELP)
def scope_disable(scope: ScopeArgument, config: ConfigOption = None) -> None:
    """Opt a manifest scope out without deleting it.

    Args:
        scope: The manifest scope id.
        config: The config file, if not the default.
    """
    _set_scope_enabled(scope, config, enabled=False)


@scope_app.command("budget", help=SCOPE_BUDGET_HELP)
def scope_budget(
    scope: ScopeArgument,
    usd: Annotated[str, typer.Argument(help="The daily budget in US dollars, or `off`.")],
    config: ConfigOption = None,
) -> None:
    """Set or remove a manifest scope's daily budget.

    Args:
        scope: The manifest scope id.
        usd: The daily budget in US dollars, or `off`.
        config: The config file, if not the default.

    Raises:
        typer.Exit: With exit code 1 if the value, the config or the manifest is invalid,
            the manifest has no such scope, or the manifest cannot be edited safely.
    """
    value: float | None = None
    if usd != BUDGET_OFF:
        try:
            value = float(usd)
        except ValueError:
            _fail(f"daily_budget_usd: must be a positive number of US dollars or {BUDGET_OFF}")
    try:
        result = _service(config).set_scope_budget(scope, value)
    except ConfigError as error:
        for problem in error.problems:
            typer.echo(f"error: {problem}", err=True)
        raise typer.Exit(code=1) from None
    except (ManifestError, control.UnknownScopeError) as error:
        _fail(str(error))
        return
    budget = "no daily budget" if value is None else f"a daily budget of ${value:,.2f}"
    if not result.changed:
        typer.echo(f"Nothing to change: {scope} already has {budget}.")
        return
    typer.echo(f"{scope} now has {budget}. The next `omnissiah up` enforces it.")


def budget_lines(view: BudgetsView) -> list[str]:
    """Render the daily budgets for the terminal.

    Args:
        view: The budgets and today's use of them.

    Returns:
        One line for the ceiling, one per scope, then one per warning.
    """
    resets = view.resets_at.strftime("%Y-%m-%d %H:%M UTC")
    ceiling = view.ceiling.daily_budget_usd
    usage = _usage_text(view.committed_usd, ceiling, at_cap=view.at_cap)
    lines = [f"global: {usage} on {view.day.isoformat()}, resets {resets}"]
    lines.extend(
        f"  {scope.scope_id}: "
        f"{_usage_text(scope.committed_usd, scope.daily_budget_usd, at_cap=scope.at_cap)}"
        f"{'' if scope.enabled else ' (opted out)'}"
        for scope in view.scopes
    )
    lines.extend(f"warning: {warning}" for warning in view.warnings)
    return lines


def _usage_text(committed_usd: float, budget_usd: float | None, *, at_cap: bool) -> str:
    """Describe what is committed against one budget.

    Args:
        committed_usd: What is settled or held today, in US dollars.
        budget_usd: The budget, or None for none.
        at_cap: Whether the budget is used up.

    Returns:
        Such as `$1.20 of $10.00`, `$1.20 of $10.00, at cap` or `$1.20, no budget`.
    """
    if budget_usd is None:
        return f"${committed_usd:,.2f}, no budget"
    return f"${committed_usd:,.2f} of ${budget_usd:,.2f}{', at cap' if at_cap else ''}"


@app.command(help=BUDGETS_HELP)
def budgets(config: ConfigOption = None) -> None:
    """Print every daily budget and today's spend against it.

    Args:
        config: The config file, if not the default.
    """
    for line in budget_lines(_call(_service(config).budgets())):
        typer.echo(line)


@kill_switch_app.command("on", help=KILL_ON_HELP)
def kill_switch_on(
    reason: Annotated[
        str, typer.Option("--reason", "-m", help="Why, for the log and `status`.")
    ] = "",
    config: ConfigOption = None,
) -> None:
    """Engage the global kill switch.

    Args:
        reason: Why.
        config: The config file, if not the default.
    """
    change = _call(_service(config).engage_kill_switch(reason))
    if change.already_engaged:
        typer.echo("The kill switch was already on.")
    typer.echo(control.kill_switch_line(change.state, datetime.now(UTC)))


@kill_switch_app.command("off", help=KILL_OFF_HELP)
def kill_switch_off(config: ConfigOption = None) -> None:
    """Release the global kill switch.

    Args:
        config: The config file, if not the default.
    """
    released = _call(_service(config).release_kill_switch())
    if released is None:
        typer.echo("Nothing to change: the kill switch is already off.")
        return
    typer.echo("Released the kill switch. Queued wakes run again; paused SMEs stay paused.")


@kill_switch_app.command("status", help=KILL_STATUS_HELP)
def kill_switch_status(config: ConfigOption = None) -> None:
    """Print the global kill switch's state.

    Args:
        config: The config file, if not the default.
    """
    state = _call(_service(config).kill_switch())
    typer.echo(control.kill_switch_line(state, datetime.now(UTC)))


def main() -> None:
    """Run the Omnissiah CLI."""
    app()
