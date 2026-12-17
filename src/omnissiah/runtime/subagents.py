"""Subagents on the Claude Agent SDK: one streaming client per subagent, in its worktree.

Each subagent is its own `ClaudeSDKClient` session whose working directory is the
worktree the `SubagentPool` leased for it, so the pool, not the CLI, decides where it
works and how many run at once. The client stays connected while the subagent runs, so
the SME can send it more messages mid-run.

A subagent has no shell and no web access: it reads and edits files only inside its
worktree, through the same guard that pins the SME's built-in tools, and every refusal
is audited. Its system prompt, from `build_subagent_prompt`, says so, and that the pool
commits its work. The worktree's own CLAUDE.md files, read at each launch, are appended
after those rules as the repository's conventions; the SDK still loads no setting
sources, so a repository's settings, hooks and permissions never reach the subagent.

Every message is sent with its own uuid. The CLI lists, on each result, the uuids of
the user messages that turn took in, whether they started it or arrived while it ran,
so the session knows exactly when every message sent so far has been answered.

A subagent runs with no cap on its agentic turns. A `StallGuard` stops it instead once it
goes nowhere: the session feeds the guard each tool call it streams, with a fingerprint of
the worktree's files, and a stall answers every outstanding message with a failed reply
whose stop reason is `stalled`. A failed result carries its subtype and errors the same way.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ResultMessage,
    ToolUseBlock,
)

from omnissiah.core.prompt import build_subagent_prompt, with_repo_conventions
from omnissiah.core.stall import STALL_STOP_REASON, StallGuard, StallLimits, ToolCall
from omnissiah.core.subagents import SubagentReply
from omnissiah.runtime.agent_sdk import (
    MICRO_USD_PER_USD,
    guarded_options,
    log_cli_stderr,
    query_environment,
)
from omnissiah.runtime.conventions import describe_conventions, read_repo_conventions
from omnissiah.tools.builtins import BuiltinGuard, subagent_policy

if TYPE_CHECKING:
    from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Mapping

    from claude_agent_sdk import Message

    from omnissiah.core.interfaces import AuditSink, CredentialProvider
    from omnissiah.core.manifest import Manifest
    from omnissiah.core.models import AgentId, RuntimeConfig
    from omnissiah.core.stall import Stall
    from omnissiah.core.subagents import SubagentSpec
    from omnissiah.core.worktrees import Worktree

logger = logging.getLogger(__name__)

GIT_ENTRY = ".git"
DEFAULT_STALL_LIMITS = StallLimits()


def worktree_fingerprint(root: Path) -> str:
    """Fingerprint a worktree's files by path, size and modification time.

    It stands in for `git status` and `git diff` without running git in a directory the
    subagent controls: any edit, new or deleted file changes it. The `.git` entry is
    skipped, symlinks are not followed, and a file that vanishes mid-walk is left out.

    Args:
        root: The worktree.

    Returns:
        A hex digest.
    """
    digest = hashlib.blake2b(digest_size=16)
    for directory, subdirectories, files in os.walk(root):
        subdirectories[:] = sorted(set(subdirectories) - {GIT_ENTRY})
        for name in sorted(set(files) - {GIT_ENTRY}):
            path = Path(directory, name)
            with contextlib.suppress(OSError):
                stat = path.lstat()
                entry = f"{path.relative_to(root)}\0{stat.st_size}\0{stat.st_mtime_ns}\n"
                digest.update(entry.encode())
    return digest.hexdigest()


@dataclass(slots=True)
class StallWatch:
    """Feeds a subagent's streamed tool calls to its stall guard.

    Attributes:
        guard: The guard.
        fingerprint: Fingerprints the subagent's worktree.
    """

    guard: StallGuard
    fingerprint: Callable[[], Awaitable[str]]

    async def check(self, message: AssistantMessage) -> Stall | None:
        """Note the tool calls in one assistant message.

        Args:
            message: The message.

        Returns:
            The stall its calls reach, or None.
        """
        calls = [
            ToolCall.of(block.name, block.input)
            for block in message.content
            if isinstance(block, ToolUseBlock)
        ]
        if not calls:
            return None
        fingerprint = await self.fingerprint()
        for call in calls:
            stall = self.guard.observe(call, fingerprint)
            if stall is not None:
                return stall
        return None


def watch_worktree(path: Path, limits: StallLimits) -> StallWatch:
    """Build the stall watch over a subagent's worktree.

    Args:
        path: The worktree.
        limits: When to report a stall.

    Returns:
        A watch that fingerprints the worktree off the event loop.
    """

    async def fingerprint() -> str:
        """Fingerprint the worktree in a thread.

        Returns:
            The fingerprint.
        """
        return await asyncio.to_thread(worktree_fingerprint, path)

    return StallWatch(StallGuard(limits), fingerprint)


class SubagentSessionEndedError(RuntimeError):
    """The CLI's stream ended while messages were still waiting for an answer."""


class StreamingClient(Protocol):
    """The part of `ClaudeSDKClient` a subagent uses, so tests can stand in for it."""

    async def connect(self) -> None:
        """Start the CLI subprocess."""
        ...

    async def query(self, prompt: AsyncIterable[dict[str, object]]) -> None:
        """Send user messages.

        Args:
            prompt: The messages, as the CLI's user message dictionaries.
        """
        ...

    def receive_messages(self) -> AsyncIterator[Message]:
        """Yield every message the CLI sends until it disconnects.

        Returns:
            The messages, in order.
        """
        ...

    async def disconnect(self) -> None:
        """Stop the CLI subprocess."""
        ...


type StreamingClientFactory = Callable[[ClaudeAgentOptions], StreamingClient]


def default_streaming_client(options: ClaudeAgentOptions) -> StreamingClient:
    """Create a real SDK client.

    Args:
        options: The options for the client.

    Returns:
        A client that is not yet connected.
    """
    return ClaudeSDKClient(options=options)


def user_message(text: str, message_id: str) -> dict[str, object]:
    """Build the CLI's user message for a prompt.

    Args:
        text: The prompt.
        message_id: A uuid unique to this message, echoed back on the result.

    Returns:
        The message dictionary.
    """
    return {
        "type": "user",
        "message": {"role": "user", "content": text},
        "parent_tool_use_id": None,
        "uuid": message_id,
    }


async def _single(message: dict[str, object]) -> AsyncIterator[dict[str, object]]:
    """Stream one message.

    Args:
        message: The message.

    Yields:
        The message.
    """
    yield message


class SdkSubagentSession:
    """A running subagent on a connected streaming client."""

    def __init__(self, client: StreamingClient, watch: StallWatch | None = None) -> None:
        """Wrap a connected client and start reading its messages.

        Args:
            client: The client, already connected.
            watch: Stops the subagent when it stalls, or None to never stop it.
        """
        self._client = client
        self._watch = watch
        self._outstanding: list[str] = []
        self._reply = SubagentReply(text="")
        self._changed = asyncio.Condition()
        self._ended = False
        self._failure: BaseException | None = None
        self._stopped = False
        self._reader = asyncio.create_task(self._read(), name="subagent-reader")

    async def send(self, message: str) -> None:
        """Send the subagent a message, counted as outstanding from the start of the call.

        Args:
            message: The message text.
        """
        message_id = str(uuid.uuid4())
        self._outstanding.append(message_id)
        await self._client.query(_single(user_message(message, message_id)))

    async def wait(self) -> SubagentReply:
        """Wait until every message sent so far has been answered.

        Returns:
            The subagent's last reply.

        Raises:
            SubagentSessionEndedError: If the CLI's stream ended first.
            BaseException: Whatever failed while reading the stream.
        """
        async with self._changed:
            await self._changed.wait_for(lambda: not self._outstanding or self._ended)
        if self._failure is not None:
            raise self._failure
        if self._outstanding:
            msg = f"the CLI stopped with {len(self._outstanding)} message(s) unanswered"
            raise SubagentSessionEndedError(msg)
        return self._reply

    async def stop(self) -> None:
        """Stop reading and disconnect the client. Safe to call more than once."""
        if self._stopped:
            return
        self._stopped = True
        self._reader.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._reader
        await self._client.disconnect()

    async def _read(self) -> None:
        """Read the stream, settling messages as their results arrive, until a stall."""
        try:
            async for message in self._client.receive_messages():
                if isinstance(message, ResultMessage):
                    await self._settle(message)
                elif isinstance(message, AssistantMessage) and self._watch is not None:
                    stall = await self._watch.check(message)
                    if stall is not None:
                        await self._stalled(stall)
                        return
        except Exception as error:  # noqa: BLE001
            self._failure = error
        finally:
            async with self._changed:
                self._ended = True
                self._changed.notify_all()

    async def _settle(self, result: ResultMessage) -> None:
        """Record a result and mark the messages its turn took in as answered.

        A CLI that reports no uuids answers the oldest outstanding message.

        Args:
            result: The result.
        """
        taken = result.user_message_uuids or (
            [result.user_message_uuid] if result.user_message_uuid else []
        )
        async with self._changed:
            if taken:
                self._outstanding = [item for item in self._outstanding if item not in taken]
            elif self._outstanding:
                self._outstanding.pop(0)
            self._reply = SubagentReply(
                text=result.result or "",
                failed=result.is_error,
                cost_micro_usd=round((result.total_cost_usd or 0.0) * MICRO_USD_PER_USD),
                stop_reason=result.subtype if result.is_error else None,
                errors=tuple(result.errors or ()) if result.is_error else (),
            )
            self._changed.notify_all()

    async def _stalled(self, stall: Stall) -> None:
        """Answer every outstanding message with a failed reply naming the stall.

        Args:
            stall: The stall the guard reported.
        """
        logger.warning("subagent stalled: %s", stall.reason)
        async with self._changed:
            self._outstanding.clear()
            self._reply = SubagentReply(
                text=self._reply.text,
                failed=True,
                cost_micro_usd=self._reply.cost_micro_usd,
                stop_reason=STALL_STOP_REASON,
                errors=stall.errors,
            )
            self._changed.notify_all()


class AgentSdkSubagentLauncher:
    """A `SubagentLauncher` that runs each subagent as its own SDK client."""

    def __init__(  # noqa: PLR0913
        self,
        config: RuntimeConfig,
        credentials: CredentialProvider,
        *,
        agent_id: AgentId,
        manifest: Manifest,
        scope_id: str,
        audit: AuditSink | None,
        model: str | None = None,
        max_turns: int | None = None,
        stall: StallLimits | None = DEFAULT_STALL_LIMITS,
        client_factory: StreamingClientFactory = default_streaming_client,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        """Configure the launcher for one SME's subagents.

        Args:
            config: The model, auth mode and autocompact window.
            credentials: Resolves the OAuth token or API key for each subagent.
            agent_id: The SME that owns the subagents, for the audit trail.
            manifest: The validated scope manifest.
            scope_id: The SME's scope, which the subagents' system prompt describes.
            audit: Where refused tool calls are recorded, or None to record nothing.
            model: The subagents' model, or None for `config.model`.
            max_turns: The most agentic turns per message, or None, the default, for no
                cap: the stall guard stops a subagent that goes nowhere instead.
            stall: When the stall guard stops a subagent, or None to never stop one.
            client_factory: Creates SDK clients. Tests pass a stand-in.
            environ: The environment the SDK inherits. Defaults to `os.environ`.

        Raises:
            KeyError: If no scope in the manifest has that id.
        """
        self._config = config
        self._credentials = credentials
        self._agent_id = agent_id
        self._system_prompt = build_subagent_prompt(manifest, scope_id)
        self._audit = audit
        self._model = config.model if model is None else model
        self._max_turns = max_turns
        self._stall = stall
        self._client_factory = client_factory
        self._environ = os.environ if environ is None else environ

    async def launch(self, spec: SubagentSpec, worktree: Worktree) -> SdkSubagentSession:
        """Start a subagent in its worktree and send it its task.

        The worktree's CLAUDE.md files, if any, are appended to the system prompt as the
        repository's conventions, and each launch that carries them is logged.

        Args:
            spec: The subagent's task.
            worktree: Its worktree, its working directory.

        Returns:
            The running subagent.
        """
        guard = BuiltinGuard(subagent_policy(worktree.path), self._agent_id, self._audit)
        conventions = await asyncio.to_thread(read_repo_conventions, worktree.path)
        if conventions:
            logger.info(
                "subagent %s of %s carries repository conventions from %s",
                spec.name,
                self._agent_id,
                describe_conventions(worktree.path, conventions),
            )
        options = ClaudeAgentOptions(
            model=self._model,
            system_prompt=with_repo_conventions(self._system_prompt, conventions),
            cwd=str(worktree.path),
            env=await query_environment(self._config, self._credentials, self._environ),
            setting_sources=[],
            allowed_tools=[],
            **guarded_options(guard, self._max_turns),
            stderr=log_cli_stderr,
        )
        client = self._client_factory(options)
        await client.connect()
        watch = None if self._stall is None else watch_worktree(worktree.path, self._stall)
        session = SdkSubagentSession(client, watch)
        try:
            await session.send(spec.prompt)
        except BaseException:
            await session.stop()
            raise
        return session
