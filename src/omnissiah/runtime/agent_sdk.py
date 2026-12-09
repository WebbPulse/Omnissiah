"""The Claude Agent SDK runtime: runs one SME turn per wake, resuming its session.

Each turn opens a `ClaudeSDKClient` in the SME's working directory, resumes the session
the turn loop chose, sends the rendered wake and reads messages up to the result. The
transcript is mirrored into the core `SessionStore` entry by entry as the turn runs, so a
crash mid-turn loses nothing the SDK had written.

The model runs with its full 1M-token context, which Opus 5.5 and Fable 5.2 have by
default, so no beta is set. Autocompaction follows `RuntimeConfig.autocompact_window_tokens`
through the environment passed on every query, resumes included, and `preflight` reads
back the threshold the SDK actually applies.

When the runtime is given a toolset factory, each turn gets a fresh `SmeToolset` for its
SME, served in process under `mcp_servers` and pre-approved through `allowed_tools`. The
factory's caller keeps the toolset to collect the re-wakes and requests made in the turn.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ClaudeSDKError,
    RateLimitEvent,
    ResultMessage,
    project_key_for_directory,
)
from claude_agent_sdk import SessionStore as SdkSessionStore

from omnissiah.core.models import (
    RateLimit,
    RateLimitStatus,
    RuntimeStatus,
    SessionRef,
    TurnOutcome,
    TurnResult,
)
from omnissiah.core.sessions import agent_workdir
from omnissiah.core.turn import render_wake
from omnissiah.tools import SERVER_NAME

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
    from pathlib import PurePath

    from claude_agent_sdk import (
        ContextUsageResponse,
        Message,
        SessionKey,
        SessionListSubkeysKey,
        SessionStoreEntry,
        SessionStoreListEntry,
    )

    from omnissiah.core.interfaces import CredentialProvider, SessionStore
    from omnissiah.core.models import AgentId, RuntimeConfig, SdkEnv, Wake
    from omnissiah.core.turn import ProfileResolver
    from omnissiah.tools import SmeToolset

MICRO_USD_PER_USD = 1_000_000
AUTH_ERRORS = frozenset({"authentication_failed", "billing_error"})
AUTH_STATUSES = frozenset({401, 403})
RATE_LIMIT_STATUS = 429
AGENT_ENV = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}


class SdkClient(Protocol):
    """The part of `ClaudeSDKClient` the runtime uses, so tests can stand in for it."""

    async def connect(self) -> None:
        """Start the CLI subprocess."""
        ...

    async def query(self, prompt: str) -> None:
        """Send a user message.

        Args:
            prompt: The message text.
        """
        ...

    def receive_response(self) -> AsyncIterator[Message]:
        """Yield messages up to and including the turn's result.

        Returns:
            The messages, in order.
        """
        ...

    async def get_context_usage(self) -> ContextUsageResponse:
        """Report the context window the CLI applies.

        Returns:
            The context usage, including the maximum after the autocompact buffer.
        """
        ...

    async def disconnect(self) -> None:
        """Stop the CLI subprocess."""
        ...


type ClientFactory = Callable[[ClaudeAgentOptions], SdkClient]
type WorkdirResolver = Callable[[AgentId], PurePath]
type ToolsetFactory = Callable[[AgentId], Awaitable[SmeToolset]]


def default_client(options: ClaudeAgentOptions) -> SdkClient:
    """Create a real SDK client.

    Args:
        options: The options for the client.

    Returns:
        A client that is not yet connected.
    """
    return ClaudeSDKClient(options=options)


def sdk_environment(env: SdkEnv, inherited: Mapping[str, str]) -> dict[str, str]:
    """Build the `env` option for the SDK.

    The SDK lays its `env` option over the process environment and cannot remove an
    inherited variable, so each conflicting auth variable the process has is overridden
    with an empty value, which the CLI treats as unset.

    Args:
        env: The environment the configuration asks for.
        inherited: The environment the SDK will inherit, normally `os.environ`.

    Returns:
        The plaintext environment. Never log it.
    """
    blanked = dict.fromkeys(env.unset & inherited.keys(), "")
    return blanked | env.materialize(inherited)


class _MirroredSessionStore(SdkSessionStore):
    """Presents a core `SessionStore` to the SDK as its own store type.

    The SDK's Protocol has optional methods that it probes for by checking whether a class
    overrides them. Subclassing it leaves those the core store lacks, such as
    `list_session_summaries`, as the defaults the SDK treats as unimplemented.
    """

    def __init__(self, store: SessionStore) -> None:
        """Wrap a core store.

        Args:
            store: The store to delegate to.
        """
        self._store = store

    async def append(self, key: SessionKey, entries: list[SessionStoreEntry]) -> None:
        """Append transcript entries.

        Args:
            key: The transcript.
            entries: The entries, in order.
        """
        await self._store.append(key, entries)

    async def load(self, key: SessionKey) -> list[SessionStoreEntry] | None:
        """Load a transcript.

        Args:
            key: The transcript.

        Returns:
            Its entries, or None if the store has none.
        """
        return await self._store.load(key)

    async def list_sessions(self, project_key: str) -> list[SessionStoreListEntry]:
        """List the sessions in a project.

        Args:
            project_key: The project.

        Returns:
            Each session's ID and modification time.
        """
        return await self._store.list_sessions(project_key)

    async def delete(self, key: SessionKey) -> None:
        """Delete a transcript.

        Args:
            key: The transcript.
        """
        await self._store.delete(key)

    async def list_subkeys(self, key: SessionListSubkeysKey) -> list[str]:
        """List a session's subagent transcripts.

        Args:
            key: The session.

        Returns:
            The subpaths.
        """
        return await self._store.list_subkeys(key)


def mirrored_store(store: SessionStore) -> SdkSessionStore:
    """Present a core session store to the SDK.

    Args:
        store: The core store.

    Returns:
        A store the SDK mirrors transcripts into and resumes from, backed by `store`.
    """
    return _MirroredSessionStore(store)  # pyright: ignore[reportAbstractUsage]


@dataclass(slots=True)
class _TurnState:
    """What the runtime has learned from a turn's messages so far.

    Attributes:
        result: The turn's result message, once it arrives.
        rate_limit: The latest usage-limit state the SDK reported.
        auth_failed: Whether the API refused the credential or the account.
        rate_limited: Whether the API refused the request for usage limits.
        notes: Why the turn did not complete, for the operator.
    """

    result: ResultMessage | None = None
    rate_limit: RateLimit | None = None
    auth_failed: bool = False
    rate_limited: bool = False
    notes: list[str] = field(default_factory=list[str])

    def observe(self, message: Message) -> None:
        """Update the state from one SDK message.

        Args:
            message: The message.
        """
        if isinstance(message, RateLimitEvent):
            info = message.rate_limit_info
            self.rate_limit = RateLimit.from_epoch(
                RateLimitStatus(info.status),
                info.resets_at,
                window=info.rate_limit_type,
                utilization=info.utilization,
            )
        elif isinstance(message, AssistantMessage) and message.error is not None:
            self.notes.append(f"assistant error: {message.error}")
            self.auth_failed |= message.error in AUTH_ERRORS
            self.rate_limited |= message.error == "rate_limit"
        elif isinstance(message, ResultMessage):
            self.result = message
            self.auth_failed |= message.api_error_status in AUTH_STATUSES
            self.rate_limited |= message.api_error_status == RATE_LIMIT_STATUS
            if message.is_error:
                self.notes.append(f"result: {message.subtype}")
                self.notes.extend(message.errors or ())

    def outcome(self) -> TurnOutcome:
        """Classify the turn.

        Returns:
            AUTH_FAILED before RATE_LIMITED before FAILED, and COMPLETED only for a result
            without an error.
        """
        if self.auth_failed:
            return TurnOutcome.AUTH_FAILED
        if self.rate_limited or (
            self.rate_limit is not None and self.rate_limit.status is RateLimitStatus.REJECTED
        ):
            return TurnOutcome.RATE_LIMITED
        if self.result is None or self.result.is_error:
            return TurnOutcome.FAILED
        return TurnOutcome.COMPLETED

    def turn_result(self, agent_id: AgentId, project_key: str) -> TurnResult:
        """Build the turn's result.

        Args:
            agent_id: The agent the turn ran for.
            project_key: The store scope the agent's sessions live under.

        Returns:
            The result. A rate-limited turn always carries a rejected `RateLimit`, even
            when the SDK reported none, so the caller can park.
        """
        outcome = self.outcome()
        rate_limit = self.rate_limit
        if outcome is TurnOutcome.RATE_LIMITED and (
            rate_limit is None or rate_limit.status is not RateLimitStatus.REJECTED
        ):
            rate_limit = RateLimit(status=RateLimitStatus.REJECTED)
        session = None
        cost = 0
        if self.result is not None:
            session = SessionRef(
                agent_id=agent_id, project_key=project_key, session_id=self.result.session_id
            )
            cost = round((self.result.total_cost_usd or 0.0) * MICRO_USD_PER_USD)
        return TurnResult(
            agent_id=agent_id,
            outcome=outcome,
            session=session,
            cost_micro_usd=cost,
            rate_limit=rate_limit,
            notes=tuple(self.notes),
        )


class AgentSdkRuntime:
    """A `Runtime` on the Claude Agent SDK."""

    def __init__(  # noqa: PLR0913
        self,
        config: RuntimeConfig,
        credentials: CredentialProvider,
        sessions: SessionStore,
        profiles: ProfileResolver,
        *,
        workdir: WorkdirResolver = agent_workdir,
        client_factory: ClientFactory = default_client,
        environ: Mapping[str, str] | None = None,
        tools: ToolsetFactory | None = None,
    ) -> None:
        """Create the runtime.

        Args:
            config: The model, auth mode and autocompact window.
            credentials: Resolves the OAuth token or API key before each query.
            sessions: The store the SDK mirrors transcripts into and resumes from.
            profiles: Resolves each SME's model and system prompt.
            workdir: Maps an agent to the directory its turns run in.
            client_factory: Creates SDK clients. Tests pass a stand-in.
            environ: The environment the SDK inherits. Defaults to `os.environ`.
            tools: Builds the toolset for each turn of an SME, or None to run turns
                without Omnissiah's tools.
        """
        self._config = config
        self._credentials = credentials
        self._sessions = sessions
        self._profiles = profiles
        self._workdir = workdir
        self._client_factory = client_factory
        self._environ = os.environ if environ is None else environ
        self._tools = tools

    def project_key(self, agent_id: AgentId) -> str:
        """Name the store scope an agent's sessions live under.

        Pass this to `run_sme_turn` so the turn loop resumes from the same scope the SDK
        writes to.

        Args:
            agent_id: The agent.

        Returns:
            The SDK's project key for the agent's working directory.
        """
        return project_key_for_directory(str(self._workdir(agent_id)))

    async def _env(self) -> dict[str, str]:
        """Resolve the credential and build the SDK environment.

        Returns:
            The plaintext environment for one query, with the CLI's auto-memory off so
            durable facts go to the tracker rather than memory files.
        """
        credential = await self._credentials.resolve()
        env = sdk_environment(self._config.sdk_env(credential), self._environ)
        return env | AGENT_ENV

    async def preflight(self) -> RuntimeStatus:
        """Start the CLI with the configured environment and read its context window.

        Returns:
            The auth mode and the autocompact threshold the SDK reports, or its effective
            context maximum where it reports no threshold. The usage-limit state is unknown
            until a turn runs.

        Raises:
            ClaudeSDKError: If the CLI cannot start.
        """
        options = ClaudeAgentOptions(
            model=self._config.model, env=await self._env(), setting_sources=[]
        )
        client = self._client_factory(options)
        await client.connect()
        try:
            usage = await client.get_context_usage()
        finally:
            await client.disconnect()
        threshold = usage.get("autoCompactThreshold", usage["maxTokens"])
        return RuntimeStatus(
            auth_mode=self._config.auth_mode, autocompact_threshold_tokens=threshold
        )

    async def run_turn(self, wake: Wake, session: SessionRef | None) -> TurnResult:
        """Run one SME turn in response to a wake.

        Args:
            wake: The wake that triggered the turn.
            session: The session to resume, or None to start a new one.

        Returns:
            The outcome. An SDK failure is reported as FAILED with its type in the notes,
            and the session is None unless the turn reached a result.
        """
        agent_id = wake.agent_id
        profile = await self._profiles(agent_id)
        workdir = str(self._workdir(agent_id))
        toolset = None if self._tools is None else await self._tools(agent_id)
        options = ClaudeAgentOptions(
            model=profile.model,
            system_prompt=profile.system_prompt,
            cwd=workdir,
            resume=None if session is None else session.session_id,
            env=await self._env(),
            session_store=mirrored_store(self._sessions),
            session_store_flush="eager",
            setting_sources=[],
            mcp_servers={} if toolset is None else {SERVER_NAME: toolset.server()},
            allowed_tools=[] if toolset is None else toolset.allowed_tools,
        )
        state = _TurnState()
        client = self._client_factory(options)
        try:
            await client.connect()
            try:
                await client.query(render_wake(wake))
                async for message in client.receive_response():
                    state.observe(message)
            finally:
                await client.disconnect()
        except ClaudeSDKError as error:
            state.notes.append(f"sdk error: {type(error).__name__}")
        return state.turn_result(agent_id, project_key_for_directory(workdir))
