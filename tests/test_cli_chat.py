"""Tests for `omnissiah chat`: threads with the root SME driven from the command line."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

import pytest
from typer.testing import CliRunner, Result

from omnissiah.cli import chat as chat_cli
from omnissiah.cli.app import app
from omnissiah.core.ask import TurnEvent
from omnissiah.core.delegation import (
    DelegationAnswer,
    DelegationChain,
    DelegationEnd,
    DelegationKind,
    DelegationOutcome,
    completed_event,
    started_event,
)
from omnissiah.core.models import AgentId
from omnissiah.local.chat import ChatService
from omnissiah.local.chat_store import SqliteChatStore, ThreadList
from omnissiah.local.config_service import LocalConfigService
from omnissiah.local.delegation_store import DelegationEntry, SqliteDelegationStore
from omnissiah.local.journal_store import JournalKind, SqliteJournal
from tests.test_local_chat import ROOT, STREAMED, TEAM, TEAM_ASK, fast_chat, install, serve

pytestmark = pytest.mark.component

SENT: Final = (
    started_event(ROOT, TEAM, TEAM_ASK, "When can we ship?"),
    completed_event(ROOT, TEAM, TEAM_ASK, timedelta(0), DelegationEnd(DelegationOutcome.SENT, "")),
)
PROJECT: Final = AgentId("project-core")
PROJECT_ASK: Final = "ask-project"
FURTHER: Final = "reply-further"
SENT_AT: Final = datetime(2026, 12, 11, 12, tzinfo=UTC)


def fast_build(config: Path | None) -> ChatService:
    """Build a chat over the test install that polls quickly.

    Args:
        config: The config file the command was given.

    Returns:
        The chat.
    """
    assert config is not None
    return fast_chat(LocalConfigService(config))


@pytest.fixture(autouse=True)
def quick_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every chat command poll quickly."""
    monkeypatch.setattr(chat_cli, "build_chat", fast_build)
    monkeypatch.setattr(chat_cli, "FOLLOW_POLL", timedelta(milliseconds=10))


def setup(tmp_path: Path, *, running: bool = True) -> str:
    """Install a workspace with a root SME.

    Args:
        tmp_path: The directory to install into.
        running: Whether `omnissiah up` reads as running.

    Returns:
        The config file's path.
    """
    asyncio.run(install(tmp_path, running=running))
    return str(tmp_path / "config.toml")


def invoke(*args: str) -> Result:
    """Run the CLI.

    Args:
        *args: The command line.

    Returns:
        The result.
    """
    return CliRunner().invoke(app, list(args))


def answer(
    tmp_path: Path, events: tuple[TurnEvent, ...] = STREAMED, reply: str = "All clear."
) -> None:
    """Act as `omnissiah up` for the pending message.

    Args:
        tmp_path: The install directory.
        events: What the turn streams.
        reply: The root's reply.
    """
    asyncio.run(serve(tmp_path / "data", events, reply))


def start(config: str, text: str = "what changed?") -> str:
    """Start a thread from the command line.

    Args:
        config: The config file.
        text: The first message.

    Returns:
        The thread's ID.
    """
    result = invoke("chat", "new", text, "-c", config)
    assert result.exit_code == 0, result.output
    return result.stdout.strip()


def test_new_starts_a_thread_that_lists(tmp_path: Path) -> None:
    """`new` prints the thread's ID, and `list` shows the thread in text and JSON."""
    config = setup(tmp_path)
    thread_id = start(config)
    assert thread_id
    listed = invoke("chat", "list", "-c", config)
    assert listed.exit_code == 0, listed.output
    assert listed.stdout.startswith(thread_id)
    assert "what changed?" in listed.stdout
    as_json = invoke("chat", "list", "--json", "-c", config)
    assert as_json.exit_code == 0, as_json.output
    [thread] = ThreadList.model_validate_json(as_json.stdout).threads
    assert (thread.id, thread.title) == (thread_id, "what changed?")


def test_new_refuses_an_empty_message(tmp_path: Path) -> None:
    """An empty message starts no thread."""
    config = setup(tmp_path)
    result = invoke("chat", "new", "  ", "-c", config)
    assert result.exit_code == 1
    assert "the message is empty" in result.output
    assert invoke("chat", "list", "-c", config).stdout == ""


def test_new_without_up_names_the_refused_thread(tmp_path: Path) -> None:
    """With `omnissiah up` stopped, `new` fails and names the thread holding the refusal."""
    config = setup(tmp_path, running=False)
    result = invoke("chat", "new", "hello", "-c", config)
    assert result.exit_code == 1
    listed = invoke("chat", "list", "--json", "-c", config)
    [thread] = ThreadList.model_validate_json(listed.stdout).threads
    assert f"(thread {thread.id})" in result.output


def test_show_prints_the_transcript_after_up_answers(tmp_path: Path) -> None:
    """`show` relays the finished turn and prints messages and tool calls with decisions."""
    config = setup(tmp_path)
    thread_id = start(config)
    answer(tmp_path)
    result = invoke("chat", "show", thread_id, "-c", config)
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0] == "user: what changed?"
    assert lines[-1] == "assistant: All clear."
    assert any(line.startswith("tool Read") and "[allowed]" in line for line in lines)
    assert "  result: file body" in lines
    assert any(line.endswith("[denied (rm is not allowed)]") for line in lines)
    assert "still running" not in result.stdout


def test_show_json_reports_a_running_turn(tmp_path: Path) -> None:
    """`show --json` prints the transcript, naming the turn still running."""
    config = setup(tmp_path)
    thread_id = start(config)
    result = invoke("chat", "show", thread_id, "--json", "-c", config)
    assert result.exit_code == 0, result.output
    found = chat_cli.Transcript.model_validate_json(result.stdout)
    assert found.thread.id == thread_id
    assert [message.role for message in found.messages] == ["user"]
    assert found.running_turn_id is not None
    assert found.open_delegations == ()
    text = invoke("chat", "show", thread_id, "-c", config)
    assert f"(turn {found.running_turn_id} is still running)" in text.stdout


def test_send_queues_behind_the_running_turn_then_follows_up(tmp_path: Path) -> None:
    """`send` queues while a turn runs and prints the queued ID; it runs once the turn ends."""
    config = setup(tmp_path)
    thread_id = start(config)
    busy = invoke("chat", "send", thread_id, "again", "-c", config)
    assert busy.exit_code == 0, busy.output
    queued_id = busy.stdout.strip()
    assert queued_id
    assert "queued" in busy.stderr
    waiting = chat_cli.Transcript.model_validate_json(
        invoke("chat", "show", thread_id, "--json", "-c", config).stdout
    )
    assert waiting.queued == (queued_id,)
    assert f"(message {queued_id} is still queued)" in (
        invoke("chat", "show", thread_id, "-c", config).stdout
    )
    answer(tmp_path)
    delivered = chat_cli.Transcript.model_validate_json(
        invoke("chat", "show", thread_id, "--json", "-c", config).stdout
    )
    assert delivered.queued == ()
    assert delivered.running_turn_id is not None
    assert [message.text for message in delivered.messages if message.role == "user"] == [
        "what changed?",
        "again",
    ]
    answer(tmp_path, (), "Again, all clear.")
    sent = invoke("chat", "send", thread_id, "and now?", "-c", config)
    assert sent.exit_code == 0, sent.output
    found = chat_cli.Transcript.model_validate_json(
        invoke("chat", "show", thread_id, "--json", "-c", config).stdout
    )
    assert found.running_turn_id == sent.stdout.strip()
    assert found.running_turn_id != delivered.running_turn_id
    assert [message.text for message in found.messages if message.role == "user"] == [
        "what changed?",
        "again",
        "and now?",
    ]


def test_send_to_an_unknown_thread_fails(tmp_path: Path) -> None:
    """A message to a thread that does not exist exits 1."""
    config = setup(tmp_path)
    result = invoke("chat", "send", "nope", "hi", "-c", config)
    assert result.exit_code == 1
    assert "Thread not found" in result.output


def test_show_follow_prints_until_the_turn_settles(tmp_path: Path) -> None:
    """`show --follow` relays the turn and exits 0 once it settles."""
    config = setup(tmp_path)
    thread_id = start(config)
    answer(tmp_path)
    result = invoke("chat", "show", thread_id, "--follow", "-c", config)
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[-1] == "assistant: All clear."


def test_show_follow_json_ends_on_a_settled_line(tmp_path: Path) -> None:
    """`show --follow --json` prints one JSON object per line, the last one `settled`."""
    config = setup(tmp_path)
    thread_id = start(config)
    answer(tmp_path)
    result = invoke("chat", "show", thread_id, "--follow", "--json", "-c", config)
    assert result.exit_code == 0, result.output
    lines = [chat_cli.FollowLine.model_validate_json(line) for line in result.stdout.splitlines()]
    assert lines[-1].type == "settled"
    messages = [line.message for line in lines if line.message is not None]
    assert messages[0].text == "what changed?"
    assert messages[-1].text == "All clear."


def test_show_follow_times_out_on_an_open_delegation(tmp_path: Path) -> None:
    """A delegation still waiting on its reply keeps `--follow` going until the timeout."""
    config = setup(tmp_path)
    thread_id = start(config, "ship date?")
    answer(tmp_path, SENT, "Asked the team.")
    result = invoke("chat", "show", thread_id, "--follow", "--json", "--timeout", "1", "-c", config)
    assert result.exit_code == 1
    lines = [chat_cli.FollowLine.model_validate_json(line) for line in result.stdout.splitlines()]
    assert (lines[-1].type, lines[-1].running_turn_id) == ("timeout", None)
    assert lines[-1].open_delegations == (TEAM_ASK,)
    assert f"delegation {TEAM_ASK} is still open" in result.output
    shown = invoke("chat", "show", thread_id, "-c", config)
    assert "delegation to Core team (team) [open]: When can we ship?" in shown.stdout
    assert f"(delegation {TEAM_ASK} is still open)" in shown.stdout


async def delegate_onward(data_dir: Path, turn_id: str) -> None:
    """Record the team answering the root's ask while the project it asked has not.

    Args:
        data_dir: The install's data directory.
        turn_id: The thread's ask, which woke the root.
    """
    chat = SqliteChatStore(data_dir)
    store = SqliteDelegationStore(data_dir)
    try:
        await store.open(
            DelegationEntry(
                delegation_id=TEAM_ASK,
                caller=ROOT,
                target=TEAM.agent_id,
                kind=DelegationKind.ASK,
                request="When can we ship?",
                chain=DelegationChain((ROOT,)),
                sent_at=SENT_AT,
                cause=(turn_id,),
            )
        )
        await store.open(
            DelegationEntry(
                delegation_id=PROJECT_ASK,
                caller=TEAM.agent_id,
                target=PROJECT,
                kind=DelegationKind.ASK,
                request="Is the build green?",
                chain=DelegationChain((ROOT, TEAM.agent_id)),
                sent_at=SENT_AT,
                parents=(TEAM_ASK,),
            )
        )
        await store.answer(TEAM_ASK, DelegationAnswer(ok=True, text="Friday, pending CI."), SENT_AT)
        await chat.answer_delegation(TEAM_ASK, "Friday, pending CI.", is_error=False)
    finally:
        chat.close()
        store.close()


async def answer_onward(data_dir: Path) -> None:
    """Record the project's reply and the team sending it on as a further reply to the root.

    Args:
        data_dir: The install's data directory.
    """
    store = SqliteDelegationStore(data_dir)
    journal = SqliteJournal(data_dir)
    try:
        await store.answer(PROJECT_ASK, DelegationAnswer(ok=True, text="Green."), SENT_AT)
        await store.link_reply(FURTHER, TEAM_ASK)
        await journal.record(JournalKind.WAKE_QUEUED, ROOT, (FURTHER,))
    finally:
        store.close()
        journal.close()


async def relay_onward(data_dir: Path) -> None:
    """Record the root's turn that took the further reply settling.

    Args:
        data_dir: The install's data directory.
    """
    journal = SqliteJournal(data_dir)
    try:
        await journal.record(
            JournalKind.TURN_SETTLED, ROOT, (FURTHER,), detail={"outcome": "completed"}
        )
    finally:
        journal.close()


def follow(config: str, thread_id: str) -> tuple[Result, chat_cli.FollowLine]:
    """Follow a thread for at most a second.

    Args:
        config: The config file.
        thread_id: The thread.

    Returns:
        The result and the last line it printed.
    """
    result = invoke("chat", "show", thread_id, "--follow", "--json", "--timeout", "1", "-c", config)
    last = result.stdout.splitlines()[-1]
    return result, chat_cli.FollowLine.model_validate_json(last)


def test_show_follow_waits_for_the_whole_delegation_chain(tmp_path: Path) -> None:
    """`--follow` waits on delegations further down the chain and on relaying further replies."""
    config = setup(tmp_path)
    thread_id = start(config, "ship date?")
    answer(tmp_path, SENT, "Asked the team.")
    shown = chat_cli.Transcript.model_validate_json(
        invoke("chat", "show", thread_id, "--json", "-c", config).stdout
    )
    data_dir = tmp_path / "data"
    asyncio.run(delegate_onward(data_dir, shown.messages[0].turn_id))
    result, last = follow(config, thread_id)
    assert result.exit_code == 1
    assert (last.type, last.open_delegations, last.pending_replies) == (
        "timeout",
        (PROJECT_ASK,),
        (),
    )
    asyncio.run(answer_onward(data_dir))
    result, last = follow(config, thread_id)
    assert result.exit_code == 1
    assert (last.type, last.open_delegations, last.pending_replies) == ("timeout", (), (FURTHER,))
    text = invoke("chat", "show", thread_id, "-c", config)
    assert f"(reply {FURTHER} is still being handled)" in text.stdout
    asyncio.run(relay_onward(data_dir))
    result, last = follow(config, thread_id)
    assert result.exit_code == 0, result.output
    assert last.type == "settled"


def test_every_chat_command_has_help() -> None:
    """Each command's help comes from its `help=`, not its docstring."""
    for command in ("new", "send", "show", "list"):
        result = invoke("chat", command, "--help")
        assert result.exit_code == 0
        assert "Args:" not in result.stdout
