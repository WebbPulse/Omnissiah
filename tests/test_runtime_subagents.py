"""Tests for SDK subagents, against a stand-in streaming client that never calls a model."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import pytest
from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKClient,
    Message,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    ToolPermissionContext,
)

from omnissiah.core.manifest import parse_manifest
from omnissiah.core.models import AgentId, AuditOutcome, AuthMode, RuntimeConfig, Secret
from omnissiah.core.prompt import (
    REPO_CONVENTIONS_HEADING,
    ConventionsFile,
    build_subagent_prompt,
    with_repo_conventions,
)
from omnissiah.core.subagents import SubagentLauncher, SubagentReply, SubagentSpec
from omnissiah.core.worktrees import Worktree
from omnissiah.runtime.agent_sdk import DEFAULT_MAX_TURNS, log_cli_stderr
from omnissiah.runtime.subagents import (
    AgentSdkSubagentLauncher,
    SdkSubagentSession,
    StreamingClient,
    SubagentSessionEndedError,
    default_streaming_client,
)
from tests.fakes import InMemoryAuditSink, StaticCredentialProvider

if TYPE_CHECKING:
    from collections.abc import AsyncIterable, AsyncIterator
    from pathlib import Path

pytestmark = [pytest.mark.anyio, pytest.mark.component]

OMNI = AgentId("omni")
TOKEN = "oauth-token"  # noqa: S105
CONFIG = RuntimeConfig(model="claude-opus-5-5", auth_mode=AuthMode.SUBSCRIPTION)
MANIFEST = parse_manifest(
    """\
version: 1
scopes:
  - id: omnissiah
    tracker: {kind: project, id: OMNI}
    repos:
      - repo: WebbPulse/omnissiah
        paths: ["**"]
    checks: [ruff]
    autonomy: propose
    model: claude-opus-5-5
"""
)


class StreamEndedSignal:
    """Marks the end of a stand-in client's stream."""


class FakeStreamingClient:
    """A stand-in for `ClaudeSDKClient` that answers or holds each message."""

    def __init__(self, options: ClaudeAgentOptions, *, answer: bool = True) -> None:
        """Create the client.

        Args:
            options: The options the launcher built.
            answer: Whether each message gets its own result as soon as it is sent.
        """
        self.options = options
        self.answer = answer
        self.sent: list[dict[str, object]] = []
        self.connected = False
        self.disconnects = 0
        self.stream: asyncio.Queue[Message | StreamEndedSignal | Exception] = asyncio.Queue()

    async def connect(self) -> None:
        """Record the connection."""
        self.connected = True

    async def query(self, prompt: AsyncIterable[dict[str, object]]) -> None:
        """Record each message, answering it if the client is set to.

        Args:
            prompt: The messages.
        """
        async for message in prompt:
            self.sent.append(message)
            if self.answer:
                self.reply(f"did {len(self.sent)}", [str(message["uuid"])])

    def reply(self, text: str, uuids: list[str] | None, cost: float = 0.5) -> None:
        """Queue a result for the messages a turn took in.

        Args:
            text: The result text.
            uuids: The uuids the result lists, or None to list none.
            cost: The turn's cost in USD.
        """
        self.stream.put_nowait(
            ResultMessage(
                subtype="success",
                duration_ms=1,
                duration_api_ms=1,
                is_error=False,
                num_turns=1,
                session_id="s1",
                total_cost_usd=cost,
                result=text,
                user_message_uuids=uuids,
            )
        )

    def end(self, failure: Exception | None = None) -> None:
        """End the stream, optionally with a failure.

        Args:
            failure: An error the stream raises instead of ending cleanly.
        """
        self.stream.put_nowait(StreamEndedSignal() if failure is None else failure)

    async def receive_messages(self) -> AsyncIterator[Message]:
        """Yield queued messages until the stream ends.

        Yields:
            Each message.

        Raises:
            Exception: The failure the stream was ended with.
        """
        while True:
            item = await self.stream.get()
            if isinstance(item, StreamEndedSignal):
                return
            if isinstance(item, Exception):
                raise item
            yield item

    async def disconnect(self) -> None:
        """Record the disconnection."""
        self.disconnects += 1


class Harness:
    """A launcher over stand-in clients, with the audit sink it records into."""

    def __init__(self, *, answer: bool = True, environ: dict[str, str] | None = None) -> None:
        """Build the launcher.

        Args:
            answer: Whether the clients answer each message at once.
            environ: The parent environment the SDK would inherit.
        """
        self.answer = answer
        self.audit = InMemoryAuditSink()
        self.clients: list[FakeStreamingClient] = []
        self.launcher = AgentSdkSubagentLauncher(
            CONFIG,
            StaticCredentialProvider(CONFIG.auth_mode, Secret(TOKEN)),
            agent_id=OMNI,
            manifest=MANIFEST,
            scope_id="omnissiah",
            audit=self.audit,
            client_factory=self.client,
            environ={} if environ is None else environ,
        )

    def client(self, options: ClaudeAgentOptions) -> FakeStreamingClient:
        """Create and remember a stand-in client.

        Args:
            options: The options the launcher built.

        Returns:
            The client.
        """
        created = FakeStreamingClient(options, answer=self.answer)
        self.clients.append(created)
        return created


def _worktree(tmp_path: Path) -> Worktree:
    """Build a worktree record over a real directory.

    Args:
        tmp_path: The test's temporary directory.

    Returns:
        The worktree.
    """
    path = (tmp_path / "omni-1").resolve()
    path.mkdir()
    return Worktree(owner=OMNI, name="omni-1", path=path, branch="omnissiah/omni/omni-1", base=None)


async def _settle() -> None:
    """Let the session's reader task run."""
    for _ in range(5):
        await asyncio.sleep(0)


def test_stand_ins_satisfy_the_protocols() -> None:
    """Pyright checks the launcher and the stand-in client against their Protocols."""
    launcher: SubagentLauncher = Harness().launcher
    client: StreamingClient = FakeStreamingClient(ClaudeAgentOptions())
    assert launcher is not None
    assert client is not None


def test_default_client_is_the_sdk_client() -> None:
    """The default factory builds a real SDK client."""
    assert isinstance(default_streaming_client(ClaudeAgentOptions()), ClaudeSDKClient)


async def test_launch_pins_the_subagents_tools_to_its_worktree(tmp_path: Path) -> None:
    """Options carry the worktree, the exact tool list, the denials and the guard."""
    harness = Harness(environ={"PATH": "/usr/bin", "OMNI_TRACKER_TOKEN": "secret"})
    worktree = _worktree(tmp_path)

    session = await harness.launcher.launch(SubagentSpec(name="omni-1", prompt="go"), worktree)
    await session.stop()

    [client] = harness.clients
    options = client.options
    assert client.connected
    assert options.cwd == str(worktree.path)
    assert options.system_prompt == build_subagent_prompt(MANIFEST, "omnissiah")
    assert options.tools == ["Read", "Glob", "Grep", "Edit", "Write"]
    assert options.stderr is log_cli_stderr
    assert "Bash" in options.disallowed_tools
    assert "WebFetch" in options.disallowed_tools
    assert options.allowed_tools == []
    assert options.setting_sources == []
    assert options.permission_mode == "default"
    assert options.max_turns == DEFAULT_MAX_TURNS
    assert options.can_use_tool is not None
    assert options.env["PATH"] == "/usr/bin"
    assert options.env["OMNI_TRACKER_TOKEN"] == ""


@pytest.mark.parametrize(
    ("tool", "arguments", "reason"),
    [
        ("Bash", {"command": "git push"}, "Bash is not available to this agent"),
        ("WebFetch", {"url": "https://x.test"}, "WebFetch is not available to this agent"),
        ("Write", {"file_path": "/etc/passwd"}, "Write may not reach /etc/passwd"),
    ],
)
async def test_the_guard_denies_and_audits_calls_outside_the_policy(
    tmp_path: Path, tool: str, arguments: dict[str, str], reason: str
) -> None:
    """Shell, web and writes outside the worktree are denied and audited."""
    harness = Harness()
    worktree = _worktree(tmp_path)
    session = await harness.launcher.launch(SubagentSpec(name="omni-1", prompt="go"), worktree)
    await session.stop()
    check = harness.clients[0].options.can_use_tool
    assert check is not None

    denied = await check(tool, arguments, ToolPermissionContext())
    allowed = await check(
        "Edit", {"file_path": str(worktree.path / "a.py")}, ToolPermissionContext()
    )

    assert isinstance(denied, PermissionResultDeny)
    assert denied.message.startswith("denied: ")
    assert reason.split(" ", 1)[0] in denied.message
    [event] = harness.audit.events
    assert (event.agent_id, event.tool, event.outcome) == (OMNI, tool, AuditOutcome.DENIED)
    assert isinstance(allowed, PermissionResultAllow)


async def test_launch_appends_the_worktrees_claude_md_to_the_prompt(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A worktree's CLAUDE.md files follow the subagent rules, and the launch is logged."""
    harness = Harness()
    worktree = _worktree(tmp_path)
    (worktree.path / "CLAUDE.md").write_text("Use uv.\n")
    (worktree.path / ".claude").mkdir()
    (worktree.path / ".claude" / "CLAUDE.md").write_text("No comments.\n")

    with caplog.at_level(logging.INFO, logger="omnissiah.runtime.subagents"):
        session = await harness.launcher.launch(SubagentSpec(name="omni-1", prompt="go"), worktree)
    await session.stop()

    options = harness.clients[0].options
    assert options.system_prompt == with_repo_conventions(
        build_subagent_prompt(MANIFEST, "omnissiah"),
        [
            ConventionsFile("CLAUDE.md", "Use uv.\n", 8),
            ConventionsFile(".claude/CLAUDE.md", "No comments.\n", 13),
        ],
    )
    assert options.setting_sources == []
    assert f"{worktree.path / 'CLAUDE.md'} (8 bytes)" in caplog.text


async def test_the_prompt_is_composed_per_launch(tmp_path: Path) -> None:
    """Each launch reads its own worktree, so one without CLAUDE.md gets the plain prompt."""
    harness = Harness()
    with_file = _worktree(tmp_path)
    (with_file.path / "CLAUDE.md").write_text("Use uv.\n")
    plain = (tmp_path / "omni-2").resolve()
    plain.mkdir()
    without_file = Worktree(
        owner=OMNI, name="omni-2", path=plain, branch="omnissiah/omni/omni-2", base=None
    )

    first = await harness.launcher.launch(SubagentSpec(name="omni-1", prompt="go"), with_file)
    second = await harness.launcher.launch(SubagentSpec(name="omni-2", prompt="go"), without_file)
    await first.stop()
    await second.stop()

    assert isinstance(harness.clients[0].options.system_prompt, str)
    assert REPO_CONVENTIONS_HEADING in harness.clients[0].options.system_prompt
    assert harness.clients[1].options.system_prompt == build_subagent_prompt(MANIFEST, "omnissiah")


async def test_launch_sends_the_task_and_wait_returns_the_reply(tmp_path: Path) -> None:
    """The task goes out with a uuid, and its result becomes the reply."""
    harness = Harness()
    session = await harness.launcher.launch(
        SubagentSpec(name="omni-1", prompt="fix OMNI-1"), _worktree(tmp_path)
    )

    reply = await session.wait()
    await session.stop()

    [message] = harness.clients[0].sent
    assert message["type"] == "user"
    assert message["message"] == {"role": "user", "content": "fix OMNI-1"}
    assert isinstance(message["uuid"], str)
    assert reply == SubagentReply(text="did 1", failed=False, cost_micro_usd=500_000)


async def test_a_message_mid_run_is_answered_by_the_turn_that_takes_it_in() -> None:
    """A result listing both uuids answers the task and the message sent during it."""
    client = FakeStreamingClient(ClaudeAgentOptions(), answer=False)
    session = SdkSubagentSession(client)
    await session.send("task")
    await session.send("also do this")
    waiting = asyncio.create_task(session.wait())

    client.reply("first", [str(client.sent[0]["uuid"])])
    await _settle()
    partial = waiting.done()
    client.reply("both", [str(item["uuid"]) for item in client.sent])
    reply = await waiting
    await session.stop()

    assert not partial
    assert reply.text == "both"


async def test_a_result_without_uuids_answers_the_oldest_message() -> None:
    """A CLI that echoes no uuids still settles messages in order."""
    client = FakeStreamingClient(ClaudeAgentOptions(), answer=False)
    session = SdkSubagentSession(client)
    await session.send("one")
    await session.send("two")
    waiting = asyncio.create_task(session.wait())

    client.reply("a", None)
    await _settle()
    partial = waiting.done()
    client.reply("b", None)
    reply = await waiting
    await session.stop()

    assert not partial
    assert reply.text == "b"


async def test_a_stream_that_ends_with_messages_unanswered_raises() -> None:
    """Wait raises when the CLI stops before answering."""
    client = FakeStreamingClient(ClaudeAgentOptions(), answer=False)
    session = SdkSubagentSession(client)
    await session.send("task")
    client.end()

    with pytest.raises(SubagentSessionEndedError, match="1 message"):
        await session.wait()
    await session.stop()


async def test_a_stream_failure_reaches_the_waiter() -> None:
    """An error reading the stream is raised from wait."""
    client = FakeStreamingClient(ClaudeAgentOptions(), answer=False)
    session = SdkSubagentSession(client)
    await session.send("task")
    client.end(RuntimeError("cli crashed"))

    with pytest.raises(RuntimeError, match="cli crashed"):
        await session.wait()
    await session.stop()


async def test_stop_disconnects_once() -> None:
    """Stopping twice disconnects the client once."""
    client = FakeStreamingClient(ClaudeAgentOptions())
    session = SdkSubagentSession(client)

    await session.stop()
    await session.stop()

    assert client.disconnects == 1


async def test_a_launch_whose_first_send_fails_disconnects(tmp_path: Path) -> None:
    """If the task cannot be sent, the client is stopped before the error propagates."""

    class FailingClient(FakeStreamingClient):
        """A client whose sends fail."""

        async def query(self, prompt: AsyncIterable[dict[str, object]]) -> None:
            """Fail to send.

            Args:
                prompt: The messages.

            Raises:
                ConnectionError: Always.
            """
            del prompt
            msg = "pipe closed"
            raise ConnectionError(msg)

    failing: list[FailingClient] = []

    def factory(options: ClaudeAgentOptions) -> FailingClient:
        """Create a failing client.

        Args:
            options: The launcher's options.

        Returns:
            The client.
        """
        failing.append(FailingClient(options))
        return failing[-1]

    launcher = AgentSdkSubagentLauncher(
        CONFIG,
        StaticCredentialProvider(CONFIG.auth_mode, Secret(TOKEN)),
        agent_id=OMNI,
        manifest=MANIFEST,
        scope_id="omnissiah",
        audit=None,
        client_factory=factory,
        environ={},
    )

    with pytest.raises(ConnectionError):
        await launcher.launch(SubagentSpec(name="omni-1", prompt="go"), _worktree(tmp_path))

    assert failing[0].disconnects == 1
