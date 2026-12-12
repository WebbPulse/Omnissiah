"""The `omnissiah chat` command group: talk to the root SME the way the local UI's chat does.

Every command drives the `ChatService` and chat store the UI server uses, so a thread
started here shows in the UI and the other way round. A message goes through the ask path
every turn takes: the running `omnissiah up` claims the root's turn and runs it under its
supervisor, budget, pause state and the kill switch. This process only relays the turn's
progress into the thread while it watches it, under the same watch lease the UI server
takes, so the two never relay one turn twice. `show` relays what the turn streamed so far
before it prints, and `show --follow` keeps relaying until the thread settles.
"""

import asyncio
import os
from collections.abc import Awaitable, Callable, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Final

import typer

from omnissiah.cli.config import CONFIG_OPTION_HELP
from omnissiah.core.manifest import ManifestError
from omnissiah.local.ask import DEFAULT_REPLY_TIMEOUT
from omnissiah.local.chat import ChatError, ChatService
from omnissiah.local.chat_store import (
    ChatMessage,
    ChatThread,
    DelegationRecord,
    ThreadList,
    ToolRecord,
)
from omnissiah.local.config import ConfigError
from omnissiah.local.config_service import LocalConfigService, View

chat_app = typer.Typer(name="chat", no_args_is_help=True, add_completion=False)

CHAT_HELP = (
    "Talk to the workspace's root SME from the command line, in the same threads the local "
    "UI's chat shows. Each message runs as a turn of the running `omnissiah up`, under its "
    "budgets, pause state and the kill switch."
)
NEW_HELP = "Start a thread with the root SME, send it a message and print the thread's ID."
SEND_HELP = "Send a follow-up message on a thread and print the ID of the turn it starts."
SHOW_HELP = (
    "Print a thread's transcript: your messages, the root's replies, each tool call with the "
    "policy's decision and its result, and each delegation with its state. With `--follow`, "
    "keep printing until the running turn settles and no delegation from the thread is still "
    "open, or until `--timeout`."
)
LIST_HELP = "List every chat thread, most recently updated first."
TEXT_HELP = "The message to send."
THREAD_HELP = "The thread's ID, as `new` prints it and `list` shows it."
TITLE_HELP = "The thread's title; without one it is named after its first message."
JSON_HELP = "Print JSON instead of text; with `--follow`, one JSON object per line."
FOLLOW_HELP = (
    "Keep printing new messages and changes until the running turn settles and every "
    "delegation from the thread is answered."
)
TIMEOUT_HELP = "Seconds `--follow` waits for the thread to settle before exiting with code 1."
FOLLOW_POLL: Final = timedelta(milliseconds=500)
INDENT: Final = "  "
DEFAULT_TIMEOUT: Final = int(DEFAULT_REPLY_TIMEOUT.total_seconds())

ConfigOption = Annotated[Path | None, typer.Option("--config", "-c", help=CONFIG_OPTION_HELP)]
ThreadArgument = Annotated[str, typer.Argument(help=THREAD_HELP)]
TextArgument = Annotated[str, typer.Argument(help=TEXT_HELP)]
JsonOption = Annotated[bool, typer.Option("--json", help=JSON_HELP)]


class Transcript(View):
    """A thread's history and where it stands, as `show --json` prints it.

    Attributes:
        thread: The thread.
        messages: Its history, oldest first.
        running_turn_id: The turn still running on it, or None.
        open_delegations: The delegations from it whose reply is still to come.
    """

    thread: ChatThread
    messages: tuple[ChatMessage, ...]
    running_turn_id: str | None
    open_delegations: tuple[str, ...]


class FollowLine(View):
    """One line `show --follow --json` prints.

    Attributes:
        type: `message` for a new or changed message, then `settled` or `timeout` last.
        message: The message, on a `message` line.
        running_turn_id: The turn still running, on a `timeout` line.
        open_delegations: The delegations still open, on a `timeout` line.
    """

    type: str
    message: ChatMessage | None = None
    running_turn_id: str | None = None
    open_delegations: tuple[str, ...] = ()


def build_chat(config: Path | None) -> ChatService:
    """Build the chat over the local install.

    Args:
        config: The config file, if not the default.

    Returns:
        The chat.
    """
    return ChatService(LocalConfigService(config, os.environ))


def _fail(message: str) -> typer.Exit:
    """Print an error and build the exit to raise.

    Args:
        message: The error.

    Returns:
        An exit with code 1.
    """
    typer.echo(f"error: {message}", err=True)
    return typer.Exit(code=1)


def _run[T](config: Path | None, work: Callable[[ChatService], Awaitable[T]]) -> T:
    """Run one piece of chat work and close the chat after it.

    Args:
        config: The config file, if not the default.
        work: The work, given the chat.

    Returns:
        What the work returns.

    Raises:
        typer.Exit: With exit code 1 if the chat refuses or the config is invalid.
    """

    async def run() -> T:
        chat = build_chat(config)
        try:
            return await work(chat)
        finally:
            await chat.aclose()

    try:
        return asyncio.run(run())
    except ChatError as error:
        message = f"{error.problem.title}: {error.problem.detail}"
        raise _fail(message) from None
    except ConfigError as error:
        message = "; ".join(error.problems)
        raise _fail(message) from None
    except ManifestError as error:
        message = str(error)
        raise _fail(message) from None


def _open_delegations(messages: Sequence[ChatMessage]) -> tuple[str, ...]:
    """Name the delegations in a history whose reply is still to come.

    Args:
        messages: The history.

    Returns:
        Their IDs, oldest first.
    """
    return tuple(
        message.delegation.delegation_id
        for message in messages
        if message.delegation is not None and message.delegation.status == "open"
    )


def _block(label: str, text: str) -> str:
    """Label a text, indenting its continuation lines.

    Args:
        label: The label.
        text: The text.

    Returns:
        The labelled text.
    """
    lines = text.splitlines() or [""]
    return "\n".join([f"{label}: {lines[0]}", *(INDENT + line for line in lines[1:])])


def _tool_line(tool: ToolRecord) -> str:
    """Render a tool call with the policy's decision and its result.

    Args:
        tool: The call.

    Returns:
        The rendered call.
    """
    decision = tool.decision or "pending"
    reason = f" ({tool.reason})" if tool.reason else ""
    head = f"tool {tool.name} {tool.input_summary}".rstrip() + f" [{decision}{reason}]"
    if tool.result_summary is None:
        return head
    arrow = "error" if tool.is_error else "result"
    return head + "\n" + _block(INDENT + arrow, tool.result_summary)


def _delegation_state(delegation: DelegationRecord) -> str:
    """Name where a delegation stands.

    Args:
        delegation: The delegation.

    Returns:
        `open`, `answered`, `failed` or `running`.
    """
    if delegation.status == "open":
        return "open"
    if delegation.result_summary is None:
        return "running"
    return "failed" if delegation.is_error else "answered"


def _delegation_line(delegation: DelegationRecord) -> str:
    """Render a delegation card with its state.

    Args:
        delegation: The delegation.

    Returns:
        The rendered card.
    """
    sme = delegation.sme
    state = _delegation_state(delegation)
    head = _block(f"delegation to {sme.name} ({sme.kind}) [{state}]", delegation.task)
    if delegation.result_summary is None:
        return head
    return head + "\n" + _block(INDENT + "reply", delegation.result_summary)


def render(message: ChatMessage) -> str:
    """Render one history entry as transcript text.

    Args:
        message: The entry.

    Returns:
        The text, indented when it happened inside a delegation.
    """
    if message.tool is not None:
        text = _tool_line(message.tool)
    elif message.delegation is not None:
        text = _delegation_line(message.delegation)
    else:
        text = _block(message.role, message.text)
    if message.delegation_id is None:
        return text
    return "\n".join(INDENT + line for line in text.splitlines())


def _settled(message: ChatMessage) -> bool:
    """Say whether a tool call is worth printing yet while following.

    Args:
        message: The entry.

    Returns:
        False for a tool call still waiting on its result, True for anything else.
    """
    tool = message.tool
    return tool is None or tool.decision == "denied" or tool.result_summary is not None


class _Printer:
    """Prints each history entry once, and again whenever it changes."""

    def __init__(self, *, as_json: bool) -> None:
        """Choose the output.

        Args:
            as_json: Whether to print JSON lines instead of text.
        """
        self._as_json = as_json
        self._shown: dict[str, str] = {}

    def update(self, messages: Sequence[ChatMessage], *, final: bool = False) -> None:
        """Print the entries that are new or changed since the last update.

        Args:
            messages: The history, oldest first.
            final: Whether the thread settled, so tool calls still waiting print too.
        """
        for message in messages:
            if not (self._as_json or final or _settled(message)):
                continue
            if self._as_json:
                shown = FollowLine(type="message", message=message).model_dump_json()
            else:
                shown = render(message)
            if self._shown.get(message.id) == shown:
                continue
            self._shown[message.id] = shown
            typer.echo(shown)

    def end(self, running: str | None, open_delegations: tuple[str, ...]) -> None:
        """Print how following ended when the output is JSON.

        Args:
            running: The turn still running, or None.
            open_delegations: The delegations still open.
        """
        if not self._as_json:
            return
        settled = running is None and not open_delegations
        line = FollowLine(
            type="settled" if settled else "timeout",
            running_turn_id=running,
            open_delegations=open_delegations,
        )
        typer.echo(line.model_dump_json())


async def follow_thread(
    chat: ChatService, thread_id: str, *, as_json: bool, within: timedelta
) -> tuple[str | None, tuple[str, ...]]:
    """Print a thread's history, then its changes until it settles or the time runs out.

    Reading the history watches the thread's running turn, so this process relays it
    whenever no other process holds its watch lease.

    Args:
        chat: The chat.
        thread_id: The thread.
        as_json: Whether to print JSON lines instead of text.
        within: How long to wait for the thread to settle.

    Returns:
        The turn still running and the delegations still open; both empty once settled.
    """
    printer = _Printer(as_json=as_json)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + within.total_seconds()
    while True:
        running = await chat.running(thread_id)
        messages = (await chat.messages(thread_id)).messages
        waiting = _open_delegations(messages)
        settled = running is None and not waiting
        if settled or loop.time() >= deadline:
            printer.update(messages, final=True)
            printer.end(running, waiting)
            return running, waiting
        printer.update(messages)
        await asyncio.sleep(FOLLOW_POLL.total_seconds())


async def transcript(chat: ChatService, thread_id: str) -> Transcript:
    """Relay what the thread's running turn streamed so far, then read its history.

    Args:
        chat: The chat.
        thread_id: The thread.

    Returns:
        The transcript.
    """
    await chat.catch_up(thread_id)
    thread = await chat.thread(thread_id)
    running = await chat.running(thread_id)
    messages = (await chat.messages(thread_id)).messages
    return Transcript(
        thread=thread,
        messages=messages,
        running_turn_id=running,
        open_delegations=_open_delegations(messages),
    )


@chat_app.command(name="new", help=NEW_HELP)
def new_command(
    text: TextArgument,
    *,
    title: Annotated[str | None, typer.Option("--title", help=TITLE_HELP)] = None,
    config: ConfigOption = None,
) -> None:
    """Start a thread, send its first message and print the thread's ID.

    Args:
        text: The message.
        title: The thread's title, if not named after the message.
        config: The config file, if not the default.

    Raises:
        typer.Exit: With exit code 1 for an empty message, or when the message is refused;
            a thread whose message was refused is kept and named in the error.
    """
    if not text.strip():
        message = "the message is empty"
        raise _fail(message)

    async def start(chat: ChatService) -> tuple[str, ChatError | None]:
        thread = await chat.create_thread(title)
        try:
            await chat.post(thread.id, text)
        except ChatError as error:
            return thread.id, error
        return thread.id, None

    thread_id, refused = _run(config, start)
    if refused is not None:
        problem = refused.problem
        message = f"{problem.title}: {problem.detail} (thread {thread_id})"
        raise _fail(message)
    typer.echo(thread_id)


@chat_app.command(name="send", help=SEND_HELP)
def send_command(
    thread: ThreadArgument, text: TextArgument, *, config: ConfigOption = None
) -> None:
    """Send a follow-up message on a thread and print the turn it starts.

    The thread's last turn is caught up first, so a reply that arrived since it was last
    watched ends that turn instead of refusing the message as still running.

    Args:
        thread: The thread.
        text: The message.
        config: The config file, if not the default.
    """

    async def send(chat: ChatService) -> str:
        await chat.catch_up(thread)
        return (await chat.post(thread, text)).turn_id

    typer.echo(_run(config, send))


@chat_app.command(name="show", help=SHOW_HELP)
def show_command(
    thread: ThreadArgument,
    *,
    follow: Annotated[bool, typer.Option("--follow", "-f", help=FOLLOW_HELP)] = False,
    as_json: JsonOption = False,
    timeout: Annotated[int, typer.Option("--timeout", min=1, help=TIMEOUT_HELP)] = DEFAULT_TIMEOUT,
    config: ConfigOption = None,
) -> None:
    """Print a thread's transcript, optionally following it until it settles.

    Args:
        thread: The thread.
        follow: Whether to keep printing until the thread settles.
        as_json: Whether to print JSON.
        timeout: Seconds to follow before giving up.
        config: The config file, if not the default.

    Raises:
        typer.Exit: With exit code 1 if the thread does not settle within the timeout.
    """
    if follow:

        async def follow_it(chat: ChatService) -> tuple[str | None, tuple[str, ...]]:
            return await follow_thread(
                chat, thread, as_json=as_json, within=timedelta(seconds=timeout)
            )

        running, waiting = _run(config, follow_it)
        if running is None and not waiting:
            return
        pending = [f"turn {running} is still running"] if running else []
        pending += [f"delegation {delegation} is still open" for delegation in waiting]
        message = f"thread {thread} did not settle within {timeout}s: {'; '.join(pending)}"
        raise _fail(message)

    async def read(chat: ChatService) -> Transcript:
        return await transcript(chat, thread)

    found = _run(config, read)
    if as_json:
        typer.echo(found.model_dump_json(indent=2))
        return
    for message in found.messages:
        typer.echo(render(message))
    if found.running_turn_id is not None:
        typer.echo(f"(turn {found.running_turn_id} is still running)")
    for delegation in found.open_delegations:
        typer.echo(f"(delegation {delegation} is still open)")


@chat_app.command(name="list", help=LIST_HELP)
def list_command(*, as_json: JsonOption = False, config: ConfigOption = None) -> None:
    """List every chat thread, most recently updated first.

    Args:
        as_json: Whether to print JSON.
        config: The config file, if not the default.
    """

    async def threads(chat: ChatService) -> tuple[ChatThread, ...]:
        return (await chat.threads()).threads

    found = _run(config, threads)
    if as_json:
        typer.echo(_thread_list_json(found))
        return
    for item in found:
        updated = item.updated_at.isoformat(timespec="seconds")
        typer.echo(f"{item.id}  {updated}  {item.title}")


def _thread_list_json(threads: tuple[ChatThread, ...]) -> str:
    """Render threads as the JSON `list --json` prints.

    Args:
        threads: The threads.

    Returns:
        The JSON, as the UI's `listChatThreads` route answers.
    """
    return ThreadList(threads=threads).model_dump_json(indent=2)
