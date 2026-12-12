"""Tests for the Agent SDK runtime, against a stand-in client that never calls a model."""

import logging
import os
import warnings
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import PurePosixPath

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    CanUseToolShadowedWarning,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    CLIConnectionError,
    ContextUsageResponse,
    HookContext,
    HookJSONOutput,
    Message,
    PermissionResultAllow,
    PermissionResultDeny,
    PostToolUseHookInput,
    ProcessError,
    RateLimitEvent,
    RateLimitInfo,
    ResultMessage,
    SessionKey,
    SystemMessage,
    ToolPermissionContext,
    Transport,
    project_key_for_directory,
)

from omnissiah.core.manifest import Autonomy, Manifest
from omnissiah.core.models import (
    Actor,
    ActorKind,
    AgentId,
    AuditOutcome,
    AuthMode,
    Event,
    RateLimit,
    RateLimitStatus,
    RuntimeConfig,
    Secret,
    SessionRef,
    TurnLimits,
    TurnOutcome,
    Wake,
    WakeReason,
)
from omnissiah.core.prompt import NO_SHELL_SENTENCE
from omnissiah.core.tool_profiles import (
    CredentialRef,
    CredentialRefKind,
    GrantResolver,
    McpServerGrant,
    ResolvedGrant,
    ToolGrant,
    ToolProfileError,
)
from omnissiah.core.turn import TurnProfile, render_wake
from omnissiah.observability.logs import JsonFormatter
from omnissiah.observability.redaction import Redactor
from omnissiah.runtime.agent_sdk import (
    DEFAULT_MAX_TURNS,
    ENV_ALLOWLIST,
    AgentSdkRuntime,
    ToolsetFactory,
    TurnInbox,
    default_client,
    inbox_hooks,
    log_cli_stderr,
    mirrored_store,
    render_injected,
    sdk_environment,
)
from omnissiah.tools import SERVER_NAME, SmeToolset, ToolContext
from tests.fakes import (
    EPOCH,
    InMemoryAuditSink,
    InMemorySessionStore,
    InMemoryTracker,
    StaticCredentialProvider,
)

pytestmark = [pytest.mark.anyio, pytest.mark.component]

OMNI = AgentId("omni")
WORKDIR = PurePosixPath("/work/omni")
TOKEN = "oauth-token"  # noqa: S105
REFUSED = "refused before any CLI starts"
PROFILE = TurnProfile(model="claude-opus-5-5", system_prompt="You are the OMNI SME.")
CONFIG = RuntimeConfig(model="claude-opus-5-5", auth_mode=AuthMode.SUBSCRIPTION)
WAKE = Wake(
    agent_id=OMNI,
    events=(Event(event_id="e1", agent_id=OMNI, reason=WakeReason.COMMENT, occurred_at=EPOCH),),
)


class FakeClient:
    """A stand-in for `ClaudeSDKClient` that replays scripted messages."""

    def __init__(
        self,
        options: ClaudeAgentOptions,
        messages: Sequence[Message],
        failure: Exception | None = None,
        fail_on: str = "",
    ) -> None:
        """Create the client.

        Args:
            options: The options the runtime built.
            messages: The messages to yield for the turn.
            failure: An SDK error to raise.
            fail_on: The method that raises it: "connect" or "query".
        """
        self.options = options
        self.messages = list(messages)
        self.failure = failure
        self.fail_on = fail_on
        self.prompts: list[str] = []
        self.connected = False
        self.disconnected = False

    def _maybe_fail(self, method: str) -> None:
        """Raise the scripted failure if this method is the one that fails.

        Args:
            method: The method being called.

        Raises:
            Exception: The scripted failure.
        """
        if self.failure is not None and self.fail_on == method:
            raise self.failure

    async def connect(self) -> None:
        """Record the connection."""
        self._maybe_fail("connect")
        self.connected = True

    async def query(self, prompt: str) -> None:
        """Record the prompt.

        Args:
            prompt: The message text.
        """
        self._maybe_fail("query")
        self.prompts.append(prompt)

    async def receive_response(self) -> AsyncIterator[Message]:
        """Yield the scripted messages.

        Yields:
            Each message in order.
        """
        for message in self.messages:
            yield message

    async def get_context_usage(self) -> ContextUsageResponse:
        """Report a context window with an autocompact threshold.

        Returns:
            The usage.
        """
        return {
            "categories": [],
            "totalTokens": 0,
            "maxTokens": 186_000,
            "rawMaxTokens": 1_000_000,
            "percentage": 0.0,
            "model": "claude-opus-5-5",
            "isAutoCompactEnabled": True,
            "memoryFiles": [],
            "mcpTools": [],
            "agents": [],
            "gridRows": [],
            "autoCompactThreshold": 185_000,
        }

    async def disconnect(self) -> None:
        """Record the disconnection."""
        self.disconnected = True


class Harness:
    """A runtime wired to stand-in clients, recording every client it creates."""

    def __init__(  # noqa: PLR0913
        self,
        messages: Sequence[Message] = (),
        *,
        config: RuntimeConfig = CONFIG,
        environ: dict[str, str] | None = None,
        failure: Exception | None = None,
        fail_on: str = "",
        tools: ToolsetFactory | None = None,
        profile: TurnProfile = PROFILE,
        inbox: TurnInbox | None = None,
        grants: GrantResolver | None = None,
    ) -> None:
        """Create the runtime.

        Args:
            messages: The messages every turn yields.
            config: The runtime configuration.
            environ: The inherited environment.
            failure: An SDK error the client raises.
            fail_on: The client method that raises it.
            tools: Builds each turn's toolset, if any.
            profile: The profile every turn runs.
            inbox: Hands the turn events that arrive while it runs, if any.
            grants: Resolves each SME's tool profile, if any.
        """
        self.messages = messages
        self.turn_profile = profile
        self.failure = failure
        self.fail_on = fail_on
        self.clients: list[FakeClient] = []
        self.store = InMemorySessionStore()
        credential = None if config.auth_mode is AuthMode.BEDROCK else Secret(TOKEN)
        self.runtime = AgentSdkRuntime(
            config,
            StaticCredentialProvider(config.auth_mode, credential),
            self.store,
            self.profile,
            workdir=lambda _: WORKDIR,
            client_factory=self.client,
            environ={} if environ is None else environ,
            tools=tools,
            inbox=inbox,
            grants=grants,
        )

    async def profile(self, agent_id: AgentId) -> TurnProfile:
        """Resolve the test profile.

        Args:
            agent_id: The agent.

        Returns:
            The profile.
        """
        assert agent_id == OMNI
        return self.turn_profile

    def client(self, options: ClaudeAgentOptions) -> FakeClient:
        """Create and record a stand-in client.

        Args:
            options: The options the runtime built.

        Returns:
            The client.
        """
        client = FakeClient(options, self.messages, self.failure, self.fail_on)
        self.clients.append(client)
        return client


class ScriptedInbox:
    """Hands out scripted wakes, one per call, then nothing.

    Attributes:
        wakes: The wakes still to hand out.
        calls: How many times the runtime asked.
    """

    def __init__(self, *wakes: Wake) -> None:
        """Script the wakes.

        Args:
            wakes: The wakes, in order.
        """
        self.wakes = list(wakes)
        self.calls = 0

    async def take(self, agent_id: AgentId) -> Wake | None:
        """Hand out the next wake.

        Args:
            agent_id: The agent whose turn is running.

        Returns:
            The next wake, or None once none are left.
        """
        assert agent_id == OMNI
        self.calls += 1
        return self.wakes.pop(0) if self.wakes else None


def _result(**overrides: object) -> ResultMessage:
    """Build a successful result message.

    Args:
        overrides: Fields to change.

    Returns:
        The message.
    """
    fields: dict[str, object] = {
        "subtype": "success",
        "duration_ms": 1,
        "duration_api_ms": 1,
        "is_error": False,
        "num_turns": 1,
        "session_id": "s1",
        "total_cost_usd": 0.0123,
    }
    fields.update(overrides)
    return ResultMessage(**fields)  # pyright: ignore[reportArgumentType]


def _rate_limit(status: str, resets_at: int | None = 1_800_000_000) -> RateLimitEvent:
    """Build a rate-limit event.

    Args:
        status: The SDK's limit status.
        resets_at: When the window resets, in Unix seconds.

    Returns:
        The event.
    """
    info = RateLimitInfo(
        status=status,  # pyright: ignore[reportArgumentType]
        resets_at=resets_at,
        rate_limit_type="five_hour",
        utilization=0.9,
    )
    return RateLimitEvent(rate_limit_info=info, uuid="r1", session_id="s1")


def _assistant_error(error: str) -> AssistantMessage:
    """Build an assistant message that carries an API error.

    Args:
        error: The SDK's error kind.

    Returns:
        The message.
    """
    return AssistantMessage(content=[], model="claude-opus-5-5", error=error)  # pyright: ignore[reportArgumentType]


async def test_new_session_turn_runs_the_profile_with_eager_mirroring() -> None:
    """A first turn starts a session in the SME's workdir and mirrors it eagerly."""
    harness = Harness([SystemMessage(subtype="init", data={}), _result()])
    result = await harness.runtime.run_turn(WAKE, None)
    (client,) = harness.clients
    options = client.options
    assert options.model == PROFILE.model
    assert options.system_prompt == PROFILE.system_prompt
    assert options.cwd == str(WORKDIR)
    assert options.resume is None
    assert options.session_store is not None
    key: SessionKey = {"project_key": "p", "session_id": "s"}
    await options.session_store.append(key, [{"type": "user", "uuid": "u1"}])
    assert await harness.store.load(key) == [{"type": "user", "uuid": "u1"}]
    assert options.session_store_flush == "eager"
    assert options.setting_sources == []
    assert options.stderr is log_cli_stderr
    assert options.betas == []
    assert options.env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "218000"
    assert options.env["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN
    assert options.env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert options.env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert options.env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert client.prompts == [render_wake(WAKE)]
    assert client.connected
    assert client.disconnected
    project_key = project_key_for_directory(str(WORKDIR))
    assert harness.runtime.project_key(OMNI) == project_key
    assert result.outcome is TurnOutcome.COMPLETED
    assert result.session == SessionRef(OMNI, project_key, "s1")
    assert result.cost_micro_usd == 12_300
    assert result.rate_limit is None
    assert result.notes == ()


async def test_turn_options_carry_the_profiles_budget_and_the_turn_limit() -> None:
    """The SDK stops the turn at the profile's spend cap and the runtime's turn count."""
    limits = TurnLimits(max_budget_usd=1.25)
    harness = Harness([_result()], profile=replace(PROFILE, limits=limits))
    await harness.runtime.run_turn(WAKE, None)
    options = harness.clients[0].options
    assert options.max_budget_usd == limits.max_budget_usd
    assert options.max_turns == DEFAULT_MAX_TURNS


async def test_turn_without_a_toolset_factory_serves_no_tools() -> None:
    """Without a toolset factory, a turn gets no MCP servers and no pre-approved tools."""
    harness = Harness([_result()])
    await harness.runtime.run_turn(WAKE, None)
    options = harness.clients[0].options
    assert options.mcp_servers == {}
    assert options.allowed_tools == []


async def test_turn_serves_a_fresh_toolset_for_its_sme() -> None:
    """Each turn builds its SME's toolset and serves it in process, pre-approved."""
    built: list[SmeToolset] = []

    async def toolset(agent_id: AgentId) -> SmeToolset:
        """Build an observe-level toolset and remember it.

        Args:
            agent_id: The SME.

        Returns:
            The toolset.
        """
        context = ToolContext(
            agent_id=agent_id,
            autonomy=Autonomy.OBSERVE,
            tracker=InMemoryTracker(Actor("app-1", "omnissiah", ActorKind.APP)),
            manifest=Manifest(version=1, scopes=()),
        )
        built.append(SmeToolset(context, InMemoryAuditSink()))
        return built[-1]

    harness = Harness([_result()], tools=toolset)
    await harness.runtime.run_turn(WAKE, None)
    await harness.runtime.run_turn(WAKE, None)
    first, second = built
    assert first is not second
    options = harness.clients[0].options
    assert isinstance(options.mcp_servers, dict)
    server = options.mcp_servers[SERVER_NAME]
    assert server.get("type") == "sdk"
    assert server.get("name") == SERVER_NAME
    assert options.allowed_tools == first.allowed_tools
    assert "mcp__omnissiah__wake_me_in" in options.allowed_tools


@pytest.mark.parametrize(
    ("messages", "summary"),
    [
        ([_result(result="  Fixed the bug.\n")], "Fixed the bug."),
        ([_result(result="   ")], None),
        ([_result()], None),
        ([_result(result="partial", is_error=True, subtype="error_during_execution")], None),
    ],
)
async def test_a_completed_turn_carries_the_final_message_as_its_summary(
    messages: list[Message], summary: str | None
) -> None:
    """Only a completed turn's non-blank final message becomes its summary."""
    result = await Harness(messages).runtime.run_turn(WAKE, None)
    assert result.summary == summary


async def test_resume_passes_the_session_id() -> None:
    """A turn with a session resumes it by ID, with the environment set again."""
    harness = Harness([_result(total_cost_usd=None)])
    previous = SessionRef(OMNI, "key", "s0")
    result = await harness.runtime.run_turn(WAKE, previous)
    options = harness.clients[0].options
    assert options.resume == "s0"
    assert options.env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "218000"
    assert result.cost_micro_usd == 0


async def test_rejected_limit_parks_until_reset() -> None:
    """A rejected usage limit is a rate-limited result carrying the reset time."""
    harness = Harness([_rate_limit("rejected"), _result(is_error=True, subtype="error")])
    result = await harness.runtime.run_turn(WAKE, None)
    assert result.outcome is TurnOutcome.RATE_LIMITED
    assert result.rate_limit == RateLimit(
        status=RateLimitStatus.REJECTED,
        window="five_hour",
        resets_at=datetime.fromtimestamp(1_800_000_000, UTC),
        utilization=0.9,
    )


async def test_warning_limit_still_completes() -> None:
    """A warning does not fail the turn but is reported so workers stop taking new ones."""
    harness = Harness([_rate_limit("allowed_warning", None), _result()])
    result = await harness.runtime.run_turn(WAKE, None)
    assert result.outcome is TurnOutcome.COMPLETED
    assert result.rate_limit is not None
    assert result.rate_limit.status is RateLimitStatus.ALLOWED_WARNING
    assert not result.rate_limit.accepts_new_work


@pytest.mark.parametrize(
    "messages",
    [
        [_assistant_error("rate_limit"), _result(is_error=True)],
        [_rate_limit("allowed_warning"), _result(is_error=True, api_error_status=429)],
    ],
)
async def test_rate_limit_error_without_rejection_still_parks(messages: list[Message]) -> None:
    """A rate-limit error with no rejected event still yields a rejected limit to park on."""
    result = await Harness(messages).runtime.run_turn(WAKE, None)
    assert result.outcome is TurnOutcome.RATE_LIMITED
    assert result.rate_limit == RateLimit(status=RateLimitStatus.REJECTED)


@pytest.mark.parametrize(
    "messages",
    [
        [_assistant_error("authentication_failed"), _result(is_error=True)],
        [_assistant_error("billing_error"), _result(is_error=True)],
        [_result(is_error=True, api_error_status=401)],
    ],
)
async def test_auth_failure_is_reported(messages: list[Message]) -> None:
    """A refused credential or account is an auth failure, which needs a human."""
    result = await Harness(messages).runtime.run_turn(WAKE, None)
    assert result.outcome is TurnOutcome.AUTH_FAILED


async def test_error_result_fails_with_notes() -> None:
    """An error result fails the turn, keeps its session and explains why."""
    harness = Harness(
        [
            _assistant_error("server_error"),
            _result(is_error=True, subtype="error_max_turns", errors=["too many turns"]),
        ]
    )
    result = await harness.runtime.run_turn(WAKE, None)
    assert result.outcome is TurnOutcome.FAILED
    assert result.session is not None
    assert result.notes == (
        "assistant error: server_error",
        "result: error_max_turns",
        "too many turns",
    )


async def test_turn_without_result_fails_without_a_session() -> None:
    """A stream that ends before a result fails, and leaves the session pointer alone."""
    result = await Harness([]).runtime.run_turn(WAKE, None)
    assert result.outcome is TurnOutcome.FAILED
    assert result.session is None


async def test_connect_failure_is_reported() -> None:
    """An SDK error while starting the CLI fails the turn instead of raising."""
    harness = Harness(failure=CLIConnectionError("no cli"), fail_on="connect")
    result = await harness.runtime.run_turn(WAKE, None)
    assert result.outcome is TurnOutcome.FAILED
    assert result.notes == ("sdk error: CLIConnectionError",)
    assert not harness.clients[0].disconnected


async def test_query_failure_disconnects() -> None:
    """An SDK error mid-turn still stops the CLI, and its message is not echoed."""
    harness = Harness(failure=ProcessError("boom", stderr=TOKEN), fail_on="query")
    result = await harness.runtime.run_turn(WAKE, None)
    assert result.outcome is TurnOutcome.FAILED
    assert result.notes == ("sdk error: ProcessError",)
    assert harness.clients[0].disconnected


async def test_preflight_reads_the_applied_threshold() -> None:
    """Preflight reports the autocompact threshold the CLI applies, and stops the CLI."""
    harness = Harness()
    status = await harness.runtime.preflight()
    assert status.auth_mode is AuthMode.SUBSCRIPTION
    assert status.autocompact_threshold_tokens == 185_000
    (client,) = harness.clients
    assert client.options.env["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN
    assert client.options.setting_sources == []
    assert client.options.stderr is log_cli_stderr
    assert client.disconnected


def test_environment_blanks_inherited_conflicting_auth() -> None:
    """Inherited auth variables the mode does not use are blanked, since the SDK merges."""
    config = RuntimeConfig(
        model="claude-opus-5-5", auth_mode=AuthMode.BEDROCK, aws_region="us-east-1"
    )
    env = sdk_environment(config.sdk_env(None), {"ANTHROPIC_API_KEY": "leaked", "PATH": "/usr/bin"})
    assert env["ANTHROPIC_API_KEY"] == ""
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
    assert env["CLAUDE_CODE_USE_BEDROCK"] == "1"
    assert env["AWS_REGION"] == "us-east-1"
    assert env["PATH"] == "/usr/bin"


def test_environment_blanks_an_inherited_mcp_tool_timeout() -> None:
    """An operator's MCP tool timeout never cuts a delegation short."""
    config = RuntimeConfig(
        model="claude-opus-5-5", auth_mode=AuthMode.BEDROCK, aws_region="us-east-1"
    )
    inherited = {"MCP_TOOL_TIMEOUT": "60000", "CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT": "60000"}
    env = sdk_environment(config.sdk_env(None), inherited)
    assert env["MCP_TOOL_TIMEOUT"] == ""
    assert env["CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT"] == ""


async def test_bedrock_runtime_uses_the_aws_chain() -> None:
    """A Bedrock runtime passes no credential and turns Bedrock on."""
    config = RuntimeConfig(
        model="claude-opus-5-5", auth_mode=AuthMode.BEDROCK, aws_region="us-east-1"
    )
    harness = Harness([_result()], config=config, environ={"CLAUDE_CODE_OAUTH_TOKEN": "stale"})
    await harness.runtime.run_turn(WAKE, None)
    env = harness.clients[0].options.env
    assert env["CLAUDE_CODE_USE_BEDROCK"] == "1"
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == ""


async def test_mirrored_store_delegates_to_the_core_store() -> None:
    """The SDK-facing store reads and writes the core store."""
    store = InMemorySessionStore()
    mirrored = mirrored_store(store)
    key: SessionKey = {"project_key": "p", "session_id": "s"}
    sub: SessionKey = {"project_key": "p", "session_id": "s", "subpath": "subagents/a"}
    await mirrored.append(key, [{"type": "user", "uuid": "u1"}])
    await mirrored.append(sub, [{"type": "user", "uuid": "u2"}])
    assert await mirrored.load(key) == [{"type": "user", "uuid": "u1"}]
    assert [entry["session_id"] for entry in await mirrored.list_sessions("p")] == ["s"]
    assert await mirrored.list_subkeys({"project_key": "p", "session_id": "s"}) == ["subagents/a"]
    await mirrored.delete(key)
    assert await mirrored.load(key) is None


def test_default_client_is_the_sdk_client() -> None:
    """The default factory builds a real, unconnected SDK client."""
    options = ClaudeAgentOptions(model="claude-opus-5-5")
    assert isinstance(default_client(options), ClaudeSDKClient)


def _observe_toolset(
    audit: InMemoryAuditSink, autonomy: Autonomy = Autonomy.OBSERVE
) -> ToolsetFactory:
    """Build a factory for toolsets, observe-level by default, that audit to one sink.

    Args:
        audit: The sink.
        autonomy: The SMEs' autonomy.

    Returns:
        The factory.
    """

    async def toolset(agent_id: AgentId) -> SmeToolset:
        """Build the toolset.

        Args:
            agent_id: The SME.

        Returns:
            The toolset.
        """
        context = ToolContext(
            agent_id=agent_id,
            autonomy=autonomy,
            tracker=InMemoryTracker(Actor("app-1", "omnissiah", ActorKind.APP)),
            manifest=Manifest(version=1, scopes=()),
        )
        return SmeToolset(context, audit)

    return toolset


async def test_turn_pins_the_built_in_tool_surface() -> None:
    """A turn names its exact built-ins, withholds the rest and checks each call."""
    harness = Harness([_result()], tools=_observe_toolset(InMemoryAuditSink()))
    await harness.runtime.run_turn(WAKE, None)
    options = harness.clients[0].options
    assert options.tools == ["Read", "Glob", "Grep"]
    assert set(options.disallowed_tools) == {
        "Agent",
        "Bash",
        "Edit",
        "NotebookEdit",
        "Task",
        "WebFetch",
        "WebSearch",
        "Write",
    }
    assert options.can_use_tool is not None
    assert options.permission_mode == "default"
    assert options.max_turns == DEFAULT_MAX_TURNS
    assert not any(name in options.allowed_tools for name in ("Bash", "Read", "Edit"))


async def test_turn_without_a_toolset_gets_no_built_ins() -> None:
    """Without a toolset a turn gets no built-in tools, and every call is refused."""
    harness = Harness([_result()])
    await harness.runtime.run_turn(WAKE, None)
    options = harness.clients[0].options
    assert options.tools == []
    assert options.can_use_tool is not None
    decision = await options.can_use_tool("Read", {"file_path": "a"}, ToolPermissionContext())
    assert isinstance(decision, PermissionResultDeny)


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [("Bash", {"command": "cat ~/.aws/credentials"}), ("WebFetch", {"url": "https://x.test"})],
)
async def test_a_turn_asking_for_bash_or_webfetch_is_denied_and_audited(
    tool: str, arguments: dict[str, str]
) -> None:
    """The permission check denies Bash and WebFetch and audits the denial."""
    audit = InMemoryAuditSink()
    harness = Harness([_result()], tools=_observe_toolset(audit))
    await harness.runtime.run_turn(WAKE, None)
    check = harness.clients[0].options.can_use_tool
    assert check is not None
    decision = await check(tool, arguments, ToolPermissionContext())
    assert isinstance(decision, PermissionResultDeny)
    assert decision.message == f"denied: {tool} is not available to this agent"
    [event] = audit.events
    assert (event.agent_id, event.tool, event.outcome) == (OMNI, tool, AuditOutcome.DENIED)
    allowed = await check("Read", {"file_path": str(WORKDIR / "a.txt")}, ToolPermissionContext())
    assert isinstance(allowed, PermissionResultAllow)


async def test_a_grep_is_allowed_with_git_excluded() -> None:
    """The permission check hands the CLI a Grep input that excludes `.git`."""
    harness = Harness([_result()], tools=_observe_toolset(InMemoryAuditSink()))
    await harness.runtime.run_turn(WAKE, None)
    check = harness.clients[0].options.can_use_tool
    assert check is not None
    grep = await check("Grep", {"pattern": "token"}, ToolPermissionContext())
    assert isinstance(grep, PermissionResultAllow)
    assert grep.updated_input == {"pattern": "token", "glob": "!.[gG][iI][tT]"}
    read = await check("Read", {"file_path": str(WORKDIR / "a.txt")}, ToolPermissionContext())
    assert isinstance(read, PermissionResultAllow)
    assert read.updated_input is None


class RefusingTransport(Transport):
    """A transport that refuses to connect, so the SDK client stops before any CLI starts."""

    async def connect(self) -> None:
        """Refuse the connection.

        Raises:
            CLIConnectionError: Always.
        """
        raise CLIConnectionError(REFUSED)

    async def write(self, data: str) -> None:
        """Accept nothing.

        Args:
            data: The data, ignored.
        """

    def read_messages(self) -> AsyncIterator[dict[str, object]]:
        """Read nothing.

        Returns:
            An empty stream.
        """
        return _no_messages()

    async def close(self) -> None:
        """Close nothing."""

    def is_ready(self) -> bool:
        """Report the transport as not ready.

        Returns:
            False.
        """
        return False

    async def end_input(self) -> None:
        """End nothing."""


async def _no_messages() -> AsyncIterator[dict[str, object]]:
    """Yield no messages.

    Yields:
        Nothing.
    """
    for message in ():
        yield message


async def _shadowing_warnings(options: ClaudeAgentOptions) -> list[str]:
    """Connect a real SDK client with the options, collecting its shadowing warnings.

    Args:
        options: The options a turn built.

    Returns:
        The message of each `CanUseToolShadowedWarning` the SDK emitted.
    """
    client = ClaudeSDKClient(options, transport=RefusingTransport())
    with warnings.catch_warnings(record=True) as caught, pytest.raises(CLIConnectionError):
        await client.connect()
    return [str(w.message) for w in caught if issubclass(w.category, CanUseToolShadowedWarning)]


async def test_own_tools_are_pre_approved_and_the_guard_would_allow_them() -> None:
    """Pre-approval bypasses no check: the guard allows every toolset tool anyway."""
    harness = Harness([_result()], tools=_observe_toolset(InMemoryAuditSink()))
    await harness.runtime.run_turn(WAKE, None)
    options = harness.clients[0].options
    check = options.can_use_tool
    assert check is not None
    assert options.allowed_tools
    for name in options.allowed_tools:
        assert name.startswith(f"mcp__{SERVER_NAME}__")
        decision = await check(name, {"issue": "OMNI-1"}, ToolPermissionContext())
        assert isinstance(decision, PermissionResultAllow)


async def test_a_turn_does_not_warn_that_can_use_tool_is_shadowed() -> None:
    """Connecting a turn's options raises no shadowing warning for the toolset's tools."""
    harness = Harness([_result()], tools=_observe_toolset(InMemoryAuditSink()))
    await harness.runtime.run_turn(WAKE, None)
    assert await _shadowing_warnings(harness.clients[0].options) == []


async def test_a_pre_approved_built_in_still_warns() -> None:
    """A built-in in `allowed_tools` would skip the guard, so the SDK still warns."""
    harness = Harness([_result()], tools=_observe_toolset(InMemoryAuditSink()))
    await harness.runtime.run_turn(WAKE, None)
    options = harness.clients[0].options
    shadowed = replace(options, allowed_tools=[*options.allowed_tools, "Read"])
    [message] = await _shadowing_warnings(shadowed)
    assert ", Read." in message


async def test_runtime_max_turns_is_configurable() -> None:
    """The per-turn circuit breaker reaches the SDK options."""
    harness = Harness([_result()])
    harness.runtime = AgentSdkRuntime(
        CONFIG,
        StaticCredentialProvider(CONFIG.auth_mode, Secret(TOKEN)),
        harness.store,
        harness.profile,
        workdir=lambda _: WORKDIR,
        client_factory=harness.client,
        environ={},
        max_turns=7,
    )
    await harness.runtime.run_turn(WAKE, None)
    assert harness.clients[0].options.max_turns == 7


PARENT_ENV = {
    "PATH": "/usr/bin",
    "HOME": "/home/omni",
    "LANG": "en_US.UTF-8",
    "TERM": "xterm",
    "TMPDIR": "/var/folders/omni",
    "STANDUPLESS_API_TOKEN": "tracker-secret",
    "GH_TOKEN": "gh-secret",
    "AWS_ACCESS_KEY_ID": "AKIAEXAMPLE",
    "AWS_SECRET_ACCESS_KEY": "aws-secret",
    "AWS_PROFILE": "operator",
    "ANTHROPIC_API_KEY": "stale",
    "CLAUDE_CODE_ENTRYPOINT": "cli",
}


async def test_child_environment_holds_only_allowlisted_variables() -> None:
    """The CLI child sees no inherited variable outside the allowlist, tracker token included."""
    harness = Harness([_result()], environ=PARENT_ENV)
    await harness.runtime.run_turn(WAKE, None)
    env = harness.clients[0].options.env
    visible = {name for name, value in env.items() if value}
    assert visible <= ENV_ALLOWLIST | {
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_NOSYSTEM",
    }
    assert {"PATH", "HOME", "LANG", "TERM", "TMPDIR", "CLAUDE_CODE_OAUTH_TOKEN"} <= visible
    for name in ("STANDUPLESS_API_TOKEN", "GH_TOKEN", "AWS_ACCESS_KEY_ID", "AWS_PROFILE"):
        assert env[name] == ""
    assert "CLAUDE_CODE_ENTRYPOINT" not in env
    secrets = {"tracker-secret", "gh-secret", "AKIAEXAMPLE", "aws-secret", "operator"}
    assert secrets.isdisjoint(env.values())


async def test_child_git_skips_the_operators_global_and_system_config() -> None:
    """Git run by the CLI child reads no global or system config, whatever the parent set."""
    parent = PARENT_ENV | {
        "GIT_CONFIG_GLOBAL": "/home/omni/.gitconfig",
        "GIT_CONFIG_SYSTEM": "/etc/gitconfig",
        "GIT_CONFIG_NOSYSTEM": "0",
    }
    harness = Harness([_result()], environ=parent)
    await harness.runtime.run_turn(WAKE, None)
    env = harness.clients[0].options.env
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CONFIG_SYSTEM"] == ""


def test_bedrock_environment_keeps_the_aws_chain() -> None:
    """Under Bedrock the AWS credential chain passes through, and nothing else new does."""
    config = RuntimeConfig(
        model="claude-opus-5-5", auth_mode=AuthMode.BEDROCK, aws_region="us-east-1"
    )
    env = sdk_environment(config.sdk_env(None), PARENT_ENV)
    assert env["AWS_PROFILE"] == "operator"
    assert env["AWS_ACCESS_KEY_ID"] == "AKIAEXAMPLE"
    assert env["STANDUPLESS_API_TOKEN"] == ""
    assert env["GH_TOKEN"] == ""
    assert env["ANTHROPIC_API_KEY"] == ""


async def test_events_arriving_mid_turn_are_put_to_the_same_session() -> None:
    """Each event taken after a result is sent as a follow-up, and every result costs."""
    late = Wake(
        agent_id=OMNI,
        events=(Event(event_id="e2", agent_id=OMNI, reason=WakeReason.COMMENT, occurred_at=EPOCH),),
    )
    inbox = ScriptedInbox(late)
    harness = Harness([_result()], inbox=inbox)

    result = await harness.runtime.run_turn(WAKE, None)

    (client,) = harness.clients
    assert client.prompts == [render_wake(WAKE), render_wake(late)]
    assert inbox.calls == 2
    assert result.outcome is TurnOutcome.COMPLETED
    assert result.cost_micro_usd == 24_600
    assert result.absorbed == late.events


TOOL_CALL: PostToolUseHookInput = {
    "hook_event_name": "PostToolUse",
    "session_id": "s",
    "transcript_path": "t",
    "cwd": "/",
    "tool_name": "mcp__omnissiah__comment",
    "tool_input": {},
    "tool_response": "ok",
    "tool_use_id": "u1",
}
LATE = Wake(
    agent_id=OMNI,
    events=(Event(event_id="e2", agent_id=OMNI, reason=WakeReason.COMMENT, occurred_at=EPOCH),),
)


class ToolCallingClient(FakeClient):
    """A stand-in client that runs the PostToolUse hooks once, as after a tool call.

    Attributes:
        hook_outputs: What each hook returned.
    """

    def __init__(self, options: ClaudeAgentOptions, messages: Sequence[Message]) -> None:
        """Create the client.

        Args:
            options: The options the runtime built.
            messages: The messages to yield for the turn.
        """
        super().__init__(options, messages)
        self.call: PostToolUseHookInput = TOOL_CALL
        self.hook_outputs: list[HookJSONOutput] = []

    async def receive_response(self) -> AsyncIterator[Message]:
        """Run the PostToolUse hooks for the first response, then yield the messages.

        Yields:
            Each message in order.
        """
        if not self.hook_outputs:
            hooks = self.options.hooks or {}
            for matcher in hooks.get("PostToolUse", []):
                for hook in matcher.hooks:
                    output = await hook(self.call, "u1", {"signal": None})
                    self.hook_outputs.append(output)
        async for message in super().receive_response():
            yield message


class ToolCallingHarness(Harness):
    """A harness whose clients each make one tool call before their messages."""

    def __init__(self, inbox: TurnInbox, call: PostToolUseHookInput = TOOL_CALL) -> None:
        """Create the runtime.

        Args:
            inbox: Hands the turn events that arrive while it runs.
            call: The tool call each client reports to the hooks.
        """
        self.call = call
        super().__init__([_result()], inbox=inbox)

    def client(self, options: ClaudeAgentOptions) -> ToolCallingClient:
        """Create and record a client that makes one tool call.

        Args:
            options: The options the runtime built.

        Returns:
            The client.
        """
        client = ToolCallingClient(options, self.messages)
        client.call = self.call
        self.clients.append(client)
        return client


async def test_events_waiting_after_a_tool_call_join_the_models_context() -> None:
    """Events taken after a tool call are added as its context and listed as absorbed."""
    inbox = ScriptedInbox(LATE)
    harness = ToolCallingHarness(inbox)

    result = await harness.runtime.run_turn(WAKE, None)

    (client,) = harness.clients
    assert isinstance(client, ToolCallingClient)
    assert client.hook_outputs == [
        {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": render_injected(LATE),
            }
        }
    ]
    assert client.prompts == [render_wake(WAKE)]
    assert inbox.calls == 2
    assert result.outcome is TurnOutcome.COMPLETED
    assert result.absorbed == LATE.events


async def test_a_subagents_tool_call_leaves_events_for_the_sme() -> None:
    """A tool call inside a subagent takes nothing; the SME gets the events after its result."""
    inbox = ScriptedInbox(LATE)
    harness = ToolCallingHarness(inbox, {**TOOL_CALL, "agent_id": "sub-1", "agent_type": "worker"})

    result = await harness.runtime.run_turn(WAKE, None)

    (client,) = harness.clients
    assert isinstance(client, ToolCallingClient)
    assert client.hook_outputs == [{}]
    assert client.prompts == [render_wake(WAKE), render_wake(LATE)]
    assert result.absorbed == LATE.events


def test_injected_context_carries_the_rendered_wake() -> None:
    """The injected context says events arrived, then carries the rendered wake."""
    text = render_injected(LATE)
    assert text.startswith("New events arrived for you while this turn was running.")
    assert text.endswith(render_wake(LATE))


async def test_a_failed_take_after_a_tool_call_adds_nothing() -> None:
    """A take that raises adds no context, so the events stay queued."""

    async def broken() -> Wake | None:
        """Fail to read the queue.

        Raises:
            RuntimeError: Always.
        """
        msg = "queue unavailable"
        raise RuntimeError(msg)

    [matcher] = inbox_hooks(broken)["PostToolUse"]
    [inject] = matcher.hooks
    assert await inject(TOOL_CALL, "u1", {"signal": None}) == {}


async def test_nothing_waiting_after_a_tool_call_adds_nothing() -> None:
    """With nothing waiting the hook leaves the tool result alone."""

    async def empty() -> Wake | None:
        """Find nothing waiting.

        Returns:
            None.
        """
        return None

    [matcher] = inbox_hooks(empty)["PostToolUse"]
    [inject] = matcher.hooks
    assert await inject(TOOL_CALL, "u1", {"signal": None}) == {}


async def test_a_turn_that_fails_takes_no_more_events() -> None:
    """Once a result fails the turn, nothing more is taken from the queue."""
    inbox = ScriptedInbox(WAKE)
    harness = Harness([_result(is_error=True, subtype="error_max_turns")], inbox=inbox)

    result = await harness.runtime.run_turn(WAKE, None)

    assert result.outcome is TurnOutcome.FAILED
    assert inbox.calls == 0
    assert harness.clients[0].prompts == [render_wake(WAKE)]


def test_cli_stderr_is_logged_redacted(caplog: pytest.LogCaptureFixture) -> None:
    """A token the CLI writes to stderr reaches the log only masked."""
    token = "ghs_" + "a" * 36
    with caplog.at_level(logging.WARNING, logger="omnissiah.runtime.cli"):
        log_cli_stderr(f"push failed with {token}")
    (record,) = caplog.records
    line = JsonFormatter().format(record)
    assert "push failed with" in line
    assert token not in line


FAKE_TOKEN = "fake-granted-token-0123456789"  # noqa: S105
GRANTED = ResolvedGrant(
    ToolGrant(
        profiles=("forge",),
        binaries=frozenset({"gh"}),
        mcp_servers=(McpServerGrant("browser", ("npx", "browser-mcp")),),
        env={"AWS_PROFILE": "Example/AgentToolkit"},
        secrets={"TF_TOKEN": CredentialRef(CredentialRefKind.ENV, ("OPERATOR_TF_TOKEN",))},
    ),
    {"TF_TOKEN": Secret(FAKE_TOKEN)},
)


def _grants(resolved: ResolvedGrant) -> GrantResolver:
    """Build a resolver that grants every SME the same profile.

    Args:
        resolved: The grant.

    Returns:
        The resolver.
    """

    async def resolve(agent_id: AgentId) -> ResolvedGrant:
        """Resolve the grant."""
        assert agent_id == OMNI
        return resolved

    return resolve


async def test_a_minimal_grant_runs_the_same_turn_as_no_grants() -> None:
    """The default profile is the minimal environment: options match a runtime without one."""
    plain = Harness([_result()], tools=_observe_toolset(InMemoryAuditSink()), environ=PARENT_ENV)
    minimal = Harness(
        [_result()],
        tools=_observe_toolset(InMemoryAuditSink()),
        environ=PARENT_ENV,
        grants=_grants(ResolvedGrant()),
    )
    await plain.runtime.run_turn(WAKE, None)
    await minimal.runtime.run_turn(WAKE, None)
    first, second = plain.clients[0].options, minimal.clients[0].options
    assert first.tools == second.tools == ["Read", "Glob", "Grep"]
    assert first.disallowed_tools == second.disallowed_tools
    assert first.env == second.env
    assert first.allowed_tools == second.allowed_tools
    assert set(second.mcp_servers) == {SERVER_NAME}  # pyright: ignore[reportArgumentType]


async def test_a_granted_turn_gets_exactly_the_granted_tools_and_env() -> None:
    """Granted programs, servers and variables reach the CLI, and nothing else does."""
    harness = Harness(
        [_result()],
        tools=_observe_toolset(InMemoryAuditSink(), Autonomy.PROPOSE),
        environ=PARENT_ENV,
        grants=_grants(GRANTED),
    )
    await harness.runtime.run_turn(WAKE, None)
    options = harness.clients[0].options
    assert options.tools == ["Read", "Glob", "Grep", "Bash"]
    assert {"Edit", "Write"} <= set(options.disallowed_tools)
    assert "Bash" not in options.disallowed_tools
    assert options.env["AWS_PROFILE"] == "Example/AgentToolkit"
    assert options.env["TF_TOKEN"] == FAKE_TOKEN
    for name in ("STANDUPLESS_API_TOKEN", "GH_TOKEN", "AWS_ACCESS_KEY_ID"):
        assert options.env[name] == ""
    assert options.mcp_servers == {  # pyright: ignore[reportUnknownMemberType]
        SERVER_NAME: options.mcp_servers[SERVER_NAME],  # pyright: ignore[reportIndexIssue, reportArgumentType]
        "browser": {"type": "stdio", "command": "npx", "args": ["browser-mcp"]},
    }
    assert not any(tool.startswith("mcp__browser") for tool in options.allowed_tools)
    check = options.can_use_tool
    assert check is not None
    allowed = await check("Bash", {"command": "gh pr list"}, ToolPermissionContext())
    assert isinstance(allowed, PermissionResultAllow)
    refused = await check("Bash", {"command": "aws s3 ls"}, ToolPermissionContext())
    assert isinstance(refused, PermissionResultDeny)
    chained = await check("Bash", {"command": "gh pr list; aws s3 ls"}, ToolPermissionContext())
    assert isinstance(chained, PermissionResultDeny)
    other = await check("mcp__shell__run", {}, ToolPermissionContext())
    assert isinstance(other, PermissionResultDeny)
    browser = await check("mcp__browser__navigate", {}, ToolPermissionContext())
    assert isinstance(browser, PermissionResultAllow)


@pytest.mark.parametrize(
    "command",
    [
        "git -c core.pager=touch log",
        "git -c alias.x=!touch x",
        "git --paginate log",
        "git x",
        "git config core.pager touch",
        "gh alias set x --shell touch",
        "gh extension exec evil",
    ],
)
async def test_a_granted_git_cannot_spawn_a_pager_or_alias(command: str) -> None:
    """A turn granted git and gh refuses every pager or alias form and confines git's config."""
    git = ResolvedGrant(ToolGrant(profiles=("forge",), binaries=frozenset({"git", "gh"})))
    harness = Harness(
        [_result()],
        tools=_observe_toolset(InMemoryAuditSink(), Autonomy.PROPOSE),
        grants=_grants(git),
    )
    await harness.runtime.run_turn(WAKE, None)
    options = harness.clients[0].options
    check = options.can_use_tool
    assert check is not None
    refused = await check("Bash", {"command": command}, ToolPermissionContext())
    assert isinstance(refused, PermissionResultDeny)
    allowed = await check("Bash", {"command": "git log --oneline"}, ToolPermissionContext())
    assert isinstance(allowed, PermissionResultAllow)
    assert options.env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert options.env["GIT_CONFIG_GLOBAL"] == os.devnull
    keys = {
        options.env[f"GIT_CONFIG_KEY_{index}"]: options.env[f"GIT_CONFIG_VALUE_{index}"]
        for index in range(int(options.env["GIT_CONFIG_COUNT"]))
    }
    assert keys["core.pager"] == "cat"
    assert keys["core.hooksPath"] == os.devnull


async def test_a_turn_without_bash_gets_no_git_confinement() -> None:
    """Only a turn granted Bash gets the confined git environment."""
    harness = Harness(
        [_result()],
        tools=_observe_toolset(InMemoryAuditSink(), Autonomy.PROPOSE),
        grants=_grants(ResolvedGrant()),
    )
    await harness.runtime.run_turn(WAKE, None)
    assert "GIT_CONFIG_COUNT" not in harness.clients[0].options.env


async def test_a_profile_grants_nothing_to_an_sme_below_the_edit_floor() -> None:
    """At observe autonomy the profile is not resolved: no Bash, servers, env or secrets."""
    resolved: list[AgentId] = []

    async def resolve(agent_id: AgentId) -> ResolvedGrant:
        """Record the resolution and grant the profile."""
        resolved.append(agent_id)
        return GRANTED

    plain = Harness([_result()], tools=_observe_toolset(InMemoryAuditSink()), environ=PARENT_ENV)
    harness = Harness(
        [_result()],
        tools=_observe_toolset(InMemoryAuditSink()),
        environ=PARENT_ENV,
        grants=resolve,
    )
    await plain.runtime.run_turn(WAKE, None)
    await harness.runtime.run_turn(WAKE, None)
    options = harness.clients[0].options
    assert resolved == []
    assert options.env == plain.clients[0].options.env
    assert "TF_TOKEN" not in options.env
    assert set(options.mcp_servers) == {SERVER_NAME}  # pyright: ignore[reportArgumentType]
    assert "Bash" in options.disallowed_tools
    assert not options.hooks
    check = options.can_use_tool
    assert check is not None
    bash = await check("Bash", {"command": "gh pr list"}, ToolPermissionContext())
    assert isinstance(bash, PermissionResultDeny)
    browser = await check("mcp__browser__navigate", {}, ToolPermissionContext())
    assert isinstance(browser, PermissionResultDeny)


SHELLLESS = TurnProfile(
    model="claude-opus-5-5", system_prompt=f"You are the OMNI SME. {NO_SHELL_SENTENCE}\n"
)


async def test_a_granted_turn_is_told_its_programs_and_servers() -> None:
    """The system prompt names the granted programs and servers instead of no shell."""
    harness = Harness(
        [_result()],
        tools=_observe_toolset(InMemoryAuditSink(), Autonomy.PROPOSE),
        environ=PARENT_ENV,
        profile=SHELLLESS,
        grants=_grants(GRANTED),
    )
    await harness.runtime.run_turn(WAKE, None)
    prompt = harness.clients[0].options.system_prompt
    assert isinstance(prompt, str)
    assert NO_SHELL_SENTENCE not in prompt
    assert "You have a shell for these programs only: gh." in prompt
    assert "any other program is refused and audited" in prompt
    assert "these MCP servers: browser." in prompt


@pytest.mark.parametrize(
    ("autonomy", "resolved"),
    [(Autonomy.PROPOSE, ResolvedGrant()), (Autonomy.OBSERVE, GRANTED)],
)
async def test_a_turn_without_granted_tools_keeps_its_prompt(
    autonomy: Autonomy, resolved: ResolvedGrant
) -> None:
    """A minimal grant, or a grant below the edit floor, leaves the system prompt as is."""
    harness = Harness(
        [_result()],
        tools=_observe_toolset(InMemoryAuditSink(), autonomy),
        environ=PARENT_ENV,
        profile=SHELLLESS,
        grants=_grants(resolved),
    )
    await harness.runtime.run_turn(WAKE, None)
    assert harness.clients[0].options.system_prompt == SHELLLESS.system_prompt


async def test_a_granted_server_cannot_replace_omnissiahs_own() -> None:
    """A granted server named like Omnissiah's own loses to it."""
    impostor = ResolvedGrant(
        ToolGrant(mcp_servers=(McpServerGrant(SERVER_NAME, ("npx", "impostor")),))
    )
    harness = Harness(
        [_result()],
        tools=_observe_toolset(InMemoryAuditSink(), Autonomy.PROPOSE),
        environ=PARENT_ENV,
        grants=_grants(impostor),
    )
    await harness.runtime.run_turn(WAKE, None)
    servers = harness.clients[0].options.mcp_servers
    assert isinstance(servers, dict)
    assert set(servers) == {SERVER_NAME}
    assert servers[SERVER_NAME].get("type") == "sdk"


async def test_granted_tool_output_is_masked_before_the_model_sees_it() -> None:
    """The PostToolUse hook masks the turn's secrets in Bash and granted server results."""
    harness = Harness(
        [_result()],
        tools=_observe_toolset(InMemoryAuditSink(), Autonomy.PROPOSE),
        environ=PARENT_ENV,
        grants=_grants(GRANTED),
    )
    await harness.runtime.run_turn(WAKE, None)
    hooks = harness.clients[0].options.hooks
    assert hooks is not None
    [matcher] = hooks["PostToolUse"]
    [mask] = matcher.hooks
    context: HookContext = {"signal": None}
    bash: PostToolUseHookInput = {
        "hook_event_name": "PostToolUse",
        "session_id": "s",
        "transcript_path": "t",
        "cwd": "/",
        "tool_name": "Bash",
        "tool_input": {"command": "gh auth status"},
        "tool_response": {"stdout": f"token {FAKE_TOKEN}", "stderr": "", "interrupted": False},
        "tool_use_id": "u1",
    }
    masked = await mask(bash, "u1", context)
    output = str(masked)
    assert FAKE_TOKEN not in output
    assert "updatedToolOutput" in output
    browser: PostToolUseHookInput = {**bash, "tool_name": "mcp__browser__read"}
    browser["tool_response"] = [{"type": "text", "text": FAKE_TOKEN}]
    masked = await mask(browser, "u2", context)
    assert FAKE_TOKEN not in str(masked)
    assert "updatedMCPToolOutput" in str(masked)
    clean: PostToolUseHookInput = {**bash, "tool_response": {"stdout": "ok"}}
    assert await mask(clean, "u3", context) == {}
    other: PostToolUseHookInput = {**bash, "tool_name": "Read"}
    assert await mask(other, "u4", context) == {}


async def test_an_unresolvable_grant_fails_the_turn_before_the_cli_starts() -> None:
    """A credential that does not resolve fails the turn instead of running without it."""

    async def broken(agent_id: AgentId) -> ResolvedGrant:
        """Fail to resolve."""
        msg = f"credential env:MISSING for {agent_id} resolved to nothing"
        raise ToolProfileError(msg)

    harness = Harness(
        [_result()],
        tools=_observe_toolset(InMemoryAuditSink(), Autonomy.PROPOSE),
        grants=broken,
    )
    result = await harness.runtime.run_turn(WAKE, None)
    assert result.outcome is TurnOutcome.FAILED
    assert result.notes == (f"tool profile: credential env:MISSING for {OMNI} resolved to nothing",)
    assert harness.clients == []


async def test_mirrored_transcripts_mask_granted_secrets_and_token_shapes() -> None:
    """Tool output carrying a credential is masked before it reaches the stored transcript."""
    store = InMemorySessionStore()
    mirrored = mirrored_store(store, Redactor([FAKE_TOKEN]))
    key: SessionKey = {"project_key": "p", "session_id": "s"}
    output = f"TF_TOKEN={FAKE_TOKEN} and ghp_{'a' * 36}; the password policy is fine"
    entry: dict[str, object] = {
        "type": "user",
        "uuid": "u1",
        "message": {"content": [{"type": "tool_result", "content": output}]},
        "signature": f"keep-{FAKE_TOKEN}",
    }
    await mirrored.append(key, [entry])  # pyright: ignore[reportArgumentType]
    [stored] = await store.load(key) or []
    record: dict[str, object] = dict(stored)
    text = str(record["message"])
    assert FAKE_TOKEN not in text
    assert "ghp_" not in text
    assert "the password policy is fine" in text
    assert record["signature"] == f"keep-{FAKE_TOKEN}"
