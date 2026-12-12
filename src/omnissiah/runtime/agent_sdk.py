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

Pre-approving those tools means the SDK never consults `can_use_tool` for them, which it
reports as a `CanUseToolShadowedWarning` on every turn. That is intended: the callback only
gates the CLI's built-in tools, and each toolset tool checks autonomy and audits its own
calls in its handler. The runtime silences the warning only when every tool it names is
one of Omnissiah's own, so a built-in pre-approved by mistake still warns.

When the runtime is given a grant resolver, each turn of an SME at or above the edit
autonomy floor, outside shadow, also gets what its scopes' tool profile grants: Bash
confined to the granted programs, the granted MCP servers, and the granted variables and
credentials laid over the minimal environment, plus, when Bash is granted, a git
environment that loads no program from any configuration. Without one, below the floor,
or for a scope with no profile, the turn runs in the minimal environment. Granted servers are never
pre-approved, so the guard decides each call, and Omnissiah's own server always wins its
name. A PostToolUse hook masks the turn's credential values and known token shapes in
every Bash and granted server result before the model sees it, and every transcript entry
is mirrored with the same masking. The SME's system prompt names the granted programs and
servers in place of its no-shell sentence, so it uses what it was given.

When the runtime is given turn observers, a turn whose observer opens also streams the
model's text as it is written, each tool call, the policy's decision on it and each tool
result, all masked like the transcript. Built-in calls report the guard's own decision;
Omnissiah's own and pre-approved tools report as allowed, since their handlers check
autonomy themselves and a refusal comes back as an error result.

When the runtime is given an inbox, events that arrive for an SME while its turn runs reach
that turn rather than waiting for the next wake. After each of the SME's own tool calls,
not a subagent's, a PostToolUse hook takes them and hands them to the model as additional
context, so it can react mid-turn, such as by spawning or messaging subagents; after each
result, events still waiting are sent to the same session as a follow-up message. Every
event delivered this way is listed in the result's `absorbed`. A failed take delivers
nothing and leaves the events queued.
"""

from __future__ import annotations

import json
import logging
import os
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

from claude_agent_sdk import (
    AssistantMessage,
    CanUseToolShadowedWarning,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ClaudeSDKError,
    HookMatcher,
    PermissionResultAllow,
    PermissionResultDeny,
    RateLimitEvent,
    ResultMessage,
    StreamEvent,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    project_key_for_directory,
)
from claude_agent_sdk import SessionStore as SdkSessionStore

from omnissiah.core.ask import TurnEvent, TurnEventKind, emit_safely
from omnissiah.core.models import (
    Event,
    RateLimit,
    RateLimitStatus,
    RuntimeStatus,
    SessionRef,
    TurnOutcome,
    TurnResult,
)
from omnissiah.core.prompt import describe_grant
from omnissiah.core.sessions import agent_workdir
from omnissiah.core.tool_profiles import ResolvedGrant, ToolProfileError
from omnissiah.core.turn import render_wake
from omnissiah.observability.redaction import Redactor, redact_text, redact_tokens_deep
from omnissiah.tools import SERVER_NAME, BuiltinGuard, no_builtins
from omnissiah.tools.builtins import SHELL_TOOL
from omnissiah.tools.program_arguments import confined_git_environment

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
    from pathlib import PurePath

    from claude_agent_sdk import (
        CanUseTool,
        ContextUsageResponse,
        HookContext,
        HookInput,
        HookJSONOutput,
        McpServerConfig,
        Message,
        PermissionResult,
        SessionKey,
        SessionListSubkeysKey,
        SessionStoreEntry,
        SessionStoreListEntry,
        ToolPermissionContext,
    )
    from claude_agent_sdk.types import HookEvent

    from omnissiah.core.ask import TurnObserver, TurnObservers
    from omnissiah.core.interfaces import CredentialProvider, SessionStore
    from omnissiah.core.models import AgentId, RuntimeConfig, SdkEnv, Wake
    from omnissiah.core.tool_profiles import GrantResolver, ToolGrant
    from omnissiah.core.turn import ProfileResolver
    from omnissiah.tools import SmeToolset

MICRO_USD_PER_USD = 1_000_000
AUTH_ERRORS = frozenset({"authentication_failed", "billing_error"})
AUTH_STATUSES = frozenset({401, 403})
RATE_LIMIT_STATUS = 429
AGENT_ENV = {
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}
DEFAULT_MAX_TURNS = 100
STREAMED_TEXT_LIMIT = 4_000
PREAPPROVED_REASON = "pre-approved; the tool checks the SME's autonomy itself"
ENV_ALLOWLIST = frozenset(
    {
        "HOME",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "NODE_EXTRA_CA_CERTS",
        "NO_PROXY",
        "PATH",
        "SSL_CERT_FILE",
        "TERM",
        "TMPDIR",
    }
)
BEDROCK_FLAG = "CLAUDE_CODE_USE_BEDROCK"
BEDROCK_ENV = frozenset(
    {
        "AWS_ACCESS_KEY_ID",
        "AWS_CONFIG_FILE",
        "AWS_CONTAINER_AUTHORIZATION_TOKEN",
        "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE",
        "AWS_CONTAINER_CREDENTIALS_FULL_URI",
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
        "AWS_DEFAULT_REGION",
        "AWS_PROFILE",
        "AWS_ROLE_ARN",
        "AWS_ROLE_SESSION_NAME",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_SHARED_CREDENTIALS_FILE",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
    }
)
TRANSCRIPT_OPAQUE_KEYS = frozenset({"data", "signature"})
SDK_MANAGED_ENV = frozenset(
    {
        "CLAUDECODE",
        "CLAUDE_AGENT_SDK_CLIENT_APP",
        "CLAUDE_AGENT_SDK_DERIVED_CLIENT_APP",
        "CLAUDE_AGENT_SDK_VERSION",
        "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_CODE_SDK_READS_SESSION_STATE",
    }
)

CLI_STDERR_LOGGER = logging.getLogger("omnissiah.runtime.cli")
logger = logging.getLogger(__name__)
INJECTED_PREAMBLE = (
    "New events arrived for you while this turn was running. Take them into account "
    "before you finish: answer them, or hand them to a subagent you spawn or one already "
    "running."
)


def log_cli_stderr(line: str) -> None:
    """Log one line the Claude Code CLI wrote to stderr, through the redacting formatter.

    Without this callback the SDK lets the CLI inherit the process's stderr, so its output
    reaches the container log, and CloudWatch, without passing the redactor.

    Args:
        line: The line, without its newline.
    """
    CLI_STDERR_LOGGER.warning("claude code cli stderr: %s", line)


OWN_TOOLS_SHADOWED = (
    r"can_use_tool will not be invoked for: "
    rf"mcp__{SERVER_NAME}__\w+(, mcp__{SERVER_NAME}__\w+)*\. "
)


def silence_own_tools_shadowing() -> None:
    """Stop the SDK warning that `can_use_tool` is shadowed for the toolset's own tools.

    The filter matches only a warning whose every tool is served by Omnissiah's MCP
    server, so a built-in pre-approved in `allowed_tools` still warns. Adding it again
    replaces the earlier copy rather than stacking.
    """
    warnings.filterwarnings(
        "ignore", message=OWN_TOOLS_SHADOWED, category=CanUseToolShadowedWarning
    )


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


class TurnInbox(Protocol):
    """Where events that arrive while a turn runs reach that turn."""

    async def take(self, agent_id: AgentId) -> Wake | None:
        """Take the events that arrived for an agent since the last take.

        Args:
            agent_id: The agent whose turn is running.

        Returns:
            A wake carrying them, or None if none arrived.
        """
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
    """Build the `env` option for the SDK from an allowlist of inherited variables.

    The CLI child, and any tool it runs, sees only `ENV_ALLOWLIST`, the AWS credential
    chain under Bedrock, and what the configuration sets. The SDK lays its `env` option
    over the process environment and cannot remove an inherited variable, so every other
    inherited variable, such as the tracker token, is overridden with an empty value,
    which the CLI treats as unset. Variables the SDK manages itself are left to it.

    Args:
        env: The environment the configuration asks for.
        inherited: The environment the SDK will inherit, normally `os.environ`.

    Returns:
        The plaintext environment. Never log it.
    """
    allowed = ENV_ALLOWLIST | (BEDROCK_ENV if BEDROCK_FLAG in env.public else frozenset[str]())
    kept = {name: value for name, value in inherited.items() if name in allowed}
    blanked = dict.fromkeys(inherited.keys() - allowed - SDK_MANAGED_ENV, "")
    return blanked | env.materialize(kept)


async def query_environment(
    config: RuntimeConfig, credentials: CredentialProvider, inherited: Mapping[str, str]
) -> dict[str, str]:
    """Resolve the credential and build the `env` option for one SDK client.

    Args:
        config: The auth mode and autocompact window.
        credentials: Resolves the OAuth token or API key.
        inherited: The environment the SDK will inherit, normally `os.environ`.

    Returns:
        The plaintext environment, with the CLI's auto-memory off so durable facts go to
        the tracker rather than memory files, and git cut off from the operator's global
        and system config. Never log it.
    """
    credential = await credentials.resolve()
    return sdk_environment(config.sdk_env(credential), inherited) | AGENT_ENV


def permission_check(guard: BuiltinGuard) -> CanUseTool:
    """Adapt a built-in tool guard to the SDK's `can_use_tool` callback.

    Args:
        guard: The guard that decides and audits each call.

    Returns:
        A callback that allows what the guard allows, scoped by its policy, and denies
        the rest with its reason.
    """

    async def can_use_tool(
        tool: str, arguments: dict[str, Any], _context: ToolPermissionContext
    ) -> PermissionResult:
        """Decide one tool call the CLI asks about.

        Args:
            tool: The tool's name.
            arguments: The call's input.
            _context: The CLI's suggestions, unused.

        Returns:
            Allow, with the input rewritten where the policy scopes it, or deny with
            the reason.
        """
        reason = await guard.check(tool, arguments)
        if reason is None:
            return PermissionResultAllow(updated_input=guard.policy.scoped_input(tool, arguments))
        return PermissionResultDeny(message=f"denied: {reason}")

    return can_use_tool


def guarded_options(guard: BuiltinGuard, max_turns: int | None) -> dict[str, Any]:
    """Build the `ClaudeAgentOptions` fields that pin an agent's built-in tools.

    Args:
        guard: The guard over the agent's built-in tools.
        max_turns: The most agentic turns per query, as a circuit breaker.

    Returns:
        `tools`, `disallowed_tools`, `can_use_tool`, `permission_mode` and `max_turns`.
    """
    return {
        "tools": list(guard.policy.tools),
        "disallowed_tools": list(guard.policy.disallowed),
        "can_use_tool": permission_check(guard),
        "permission_mode": "default",
        "max_turns": max_turns,
    }


class _MirroredSessionStore(SdkSessionStore):
    """Presents a core `SessionStore` to the SDK as its own store type.

    The SDK's Protocol has optional methods that it probes for by checking whether a class
    overrides them. Subclassing it leaves those the core store lacks, such as
    `list_session_summaries`, as the defaults the SDK treats as unimplemented.
    """

    def __init__(self, store: SessionStore, known: Redactor | None = None) -> None:
        """Wrap a core store.

        Args:
            store: The store to delegate to.
            known: Secret values to mask in every entry, or None.
        """
        self._store = store
        self._known = known

    async def append(self, key: SessionKey, entries: list[SessionStoreEntry]) -> None:
        """Append transcript entries, with secrets masked.

        Args:
            key: The transcript.
            entries: The entries, in order. Token shapes and the known secret values in
                any string are replaced; opaque signatures are kept as they are.
        """
        cleaned = [
            cast(
                "SessionStoreEntry", redact_tokens_deep(entry, self._known, TRANSCRIPT_OPAQUE_KEYS)
            )
            for entry in entries
        ]
        await self._store.append(key, cleaned)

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


def granted_servers(grant: ToolGrant) -> dict[str, McpServerConfig]:
    """Build the SDK's configuration for the MCP servers a tool profile grants.

    Args:
        grant: The SME's merged tool profile.

    Returns:
        Each granted server by name, started over stdio.
    """
    return {
        server.name: {
            "type": "stdio",
            "command": server.command[0],
            "args": list(server.command[1:]),
        }
        for server in grant.mcp_servers
    }


def shell_environment(guard: BuiltinGuard) -> dict[str, str]:
    """Build the variables a turn's Bash runs under.

    Args:
        guard: The turn's guard.

    Returns:
        The confined git environment when the guard grants Bash, so a granted git never
        loads a hook, pager, editor or helper from any configuration, or nothing.
    """
    return confined_git_environment() if SHELL_TOOL in guard.policy.tools else {}


def _streamed(text: str, known: Redactor) -> str:
    """Mask and clip text a turn streams to its observer.

    Args:
        text: The text.
        known: The turn's credential values.

    Returns:
        The masked text, cut to `STREAMED_TEXT_LIMIT` characters.
    """
    masked = redact_text(text, known)
    if len(masked) <= STREAMED_TEXT_LIMIT:
        return masked
    return masked[:STREAMED_TEXT_LIMIT] + "..."


def _result_text(block: ToolResultBlock) -> str:
    """Flatten a tool result's content to text.

    Args:
        block: The result block.

    Returns:
        Its text, with any non-text parts named by type.
    """
    if block.content is None or isinstance(block.content, str):
        return block.content or ""
    parts = [
        str(part.get("text", "")) if part.get("type") == "text" else f"[{part.get('type')}]"
        for part in block.content
    ]
    return "\n".join(parts)


def _text_delta(message: StreamEvent) -> str:
    """Read the text a partial-message event adds to the model's reply.

    Args:
        message: The stream event.

    Returns:
        The added text, or an empty string for any other event or a subagent's text.
    """
    if message.parent_tool_use_id is not None:
        return ""
    event = message.event
    delta = event.get("delta")
    if event.get("type") != "content_block_delta" or not isinstance(delta, dict):
        return ""
    fields = cast("dict[str, Any]", delta)
    if fields.get("type") != "text_delta":
        return ""
    return str(fields.get("text", ""))


def turn_events(
    message: Message, known: Redactor, preapproved: frozenset[str] = frozenset()
) -> list[TurnEvent]:
    """Translate one SDK message into the events a turn streams.

    Args:
        message: The message.
        known: The turn's credential values, masked in every event.
        preapproved: Tools the SDK never asks about, reported as allowed when called.

    Returns:
        The events, in order; empty for a message that streams nothing.
    """
    if isinstance(message, StreamEvent):
        text = _text_delta(message)
        return [TurnEvent(kind=TurnEventKind.TEXT, text=redact_text(text, known))] if text else []
    events: list[TurnEvent] = []
    if isinstance(message, AssistantMessage):
        for block in message.content:
            if not isinstance(block, ToolUseBlock):
                continue
            events.append(
                TurnEvent(
                    kind=TurnEventKind.TOOL_CALL,
                    text=_streamed(json.dumps(block.input, ensure_ascii=False), known),
                    tool=block.name,
                    tool_use_id=block.id,
                )
            )
            if block.name in preapproved:
                events.append(
                    TurnEvent(
                        kind=TurnEventKind.TOOL_DECISION,
                        text=PREAPPROVED_REASON,
                        tool=block.name,
                        tool_use_id=block.id,
                        allowed=True,
                    )
                )
    elif isinstance(message, UserMessage) and not isinstance(message.content, str):
        events.extend(
            TurnEvent(
                kind=TurnEventKind.TOOL_RESULT,
                text=_streamed(_result_text(block), known),
                tool_use_id=block.tool_use_id,
                is_error=bool(block.is_error),
            )
            for block in message.content
            if isinstance(block, ToolResultBlock)
        )
    return events


def observed_check(check: CanUseTool, observer: TurnObserver, known: Redactor) -> CanUseTool:
    """Wrap a `can_use_tool` callback so the observer sees each decision.

    Args:
        check: The callback that decides.
        observer: The turn's observer.
        known: The turn's credential values.

    Returns:
        A callback that decides as `check` does and streams the decision.
    """

    async def can_use_tool(
        tool: str, arguments: dict[str, Any], context: ToolPermissionContext
    ) -> PermissionResult:
        """Decide one tool call, then stream the decision.

        Args:
            tool: The tool's name.
            arguments: The call's input.
            context: The CLI's context for the call.

        Returns:
            What `check` decided.
        """
        decision = await check(tool, arguments, context)
        denied = isinstance(decision, PermissionResultDeny)
        await emit_safely(
            observer,
            TurnEvent(
                kind=TurnEventKind.TOOL_DECISION,
                text=redact_text(decision.message, known) if denied else "",
                tool=tool,
                tool_use_id=context.tool_use_id or "",
                allowed=not denied,
            ),
        )
        return decision

    return can_use_tool


def masking_hooks(guard: BuiltinGuard, known: Redactor) -> dict[HookEvent, list[HookMatcher]]:
    """Build the PostToolUse hook that masks credentials in granted tools' results.

    Args:
        guard: The turn's guard, whose policy names Bash and the granted servers.
        known: The turn's credential values.

    Returns:
        A PostToolUse hook over every tool, acting only on Bash and the granted servers'
        tools, or no hooks when the policy grants neither.
    """
    policy = guard.policy
    if SHELL_TOOL not in policy.tools and not policy.granted_prefixes:
        return {}

    async def mask(
        hook_input: HookInput, _tool_use_id: str | None, _context: HookContext
    ) -> HookJSONOutput:
        """Replace a granted tool's result with its credentials masked.

        Args:
            hook_input: The hook's input.
            _tool_use_id: The call's id, unused.
            _context: The hook context, unused.

        Returns:
            The masked result, or nothing when the result holds nothing to mask.
        """
        if hook_input["hook_event_name"] != "PostToolUse":
            return {}
        tool = hook_input["tool_name"]
        if tool != SHELL_TOOL and not tool.startswith(policy.granted_prefixes):
            return {}
        response = hook_input["tool_response"]
        masked = redact_tokens_deep(response, known)
        if masked == response:
            return {}
        if tool == SHELL_TOOL:
            return {
                "hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": masked}
            }
        return {
            "hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedMCPToolOutput": masked}
        }

    return {"PostToolUse": [HookMatcher(hooks=[mask])]}


def render_injected(wake: Wake) -> str:
    """Render events that arrived mid-turn as context added after a tool result.

    Args:
        wake: The events.

    Returns:
        A short preamble, then the wake as `render_wake` renders it.
    """
    return f"{INJECTED_PREAMBLE}\n\n{render_wake(wake)}"


def inbox_hooks(take: Callable[[], Awaitable[Wake | None]]) -> dict[HookEvent, list[HookMatcher]]:
    """Build the PostToolUse hook that delivers events waiting for a running turn.

    Args:
        take: Takes the events waiting for the turn's SME, if any.

    Returns:
        A PostToolUse hook over every tool that adds the waiting events as context.
    """

    async def inject(
        hook_input: HookInput, _tool_use_id: str | None, _context: HookContext
    ) -> HookJSONOutput:
        """Add the events waiting for the turn to the model's context.

        Args:
            hook_input: The hook's input.
            _tool_use_id: The call's id, unused.
            _context: The hook context, unused.

        Returns:
            The events as additional context, or nothing when none are waiting, the
            call ran inside a subagent, or the take failed, which leaves them queued.
        """
        if hook_input["hook_event_name"] != "PostToolUse" or "agent_id" in hook_input:
            return {}
        try:
            wake = await take()
        except Exception:
            logger.exception("taking events for a running turn failed")
            return {}
        if wake is None:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": render_injected(wake),
            }
        }

    return {"PostToolUse": [HookMatcher(hooks=[inject])]}


def merged_hooks(
    *groups: dict[HookEvent, list[HookMatcher]],
) -> dict[HookEvent, list[HookMatcher]]:
    """Combine hook maps, keeping every matcher of each event in order.

    Args:
        groups: The hook maps.

    Returns:
        One map holding all their matchers.
    """
    merged: dict[HookEvent, list[HookMatcher]] = {}
    for group in groups:
        for event, matchers in group.items():
            merged.setdefault(event, []).extend(matchers)
    return merged


def mirrored_store(store: SessionStore, known: Redactor | None = None) -> SdkSessionStore:
    """Present a core session store to the SDK.

    Args:
        store: The core store.
        known: Secret values to mask in every entry mirrored, on top of the known token
            shapes, or None for the shapes only.

    Returns:
        A store the SDK mirrors transcripts into and resumes from, backed by `store`.
    """
    return _MirroredSessionStore(store, known)  # pyright: ignore[reportAbstractUsage]


@dataclass(slots=True)
class _TurnState:
    """What the runtime has learned from a turn's messages so far.

    Attributes:
        result: The turn's latest result message, once one arrives.
        spent_usd: What every result so far reported spending, summed.
        rate_limit: The latest usage-limit state the SDK reported.
        auth_failed: Whether the API refused the credential or the account.
        rate_limited: Whether the API refused the request for usage limits.
        notes: Why the turn did not complete, for the operator.
        absorbed: Events delivered into the turn after its wake, in delivery order.
    """

    result: ResultMessage | None = None
    spent_usd: float = 0.0
    rate_limit: RateLimit | None = None
    auth_failed: bool = False
    rate_limited: bool = False
    notes: list[str] = field(default_factory=list[str])
    absorbed: list[Event] = field(default_factory=list[Event])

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
            self.spent_usd += message.total_cost_usd or 0.0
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
            cost = round(self.spent_usd * MICRO_USD_PER_USD)
        return TurnResult(
            agent_id=agent_id,
            outcome=outcome,
            session=session,
            cost_micro_usd=cost,
            rate_limit=rate_limit,
            notes=tuple(self.notes),
            summary=self._summary(outcome),
            absorbed=tuple(self.absorbed),
        )

    def _summary(self, outcome: TurnOutcome) -> str | None:
        """Take the model's final message as the turn's summary.

        Args:
            outcome: How the turn ended.

        Returns:
            The result message's text for a completed turn, or None.
        """
        if outcome is not TurnOutcome.COMPLETED or self.result is None:
            return None
        return (self.result.result or "").strip() or None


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
        max_turns: int | None = DEFAULT_MAX_TURNS,
        inbox: TurnInbox | None = None,
        grants: GrantResolver | None = None,
        observers: TurnObservers | None = None,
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
            max_turns: The most agentic turns in one SME turn, or None for no limit.
            inbox: Where events that arrive during a turn come from. After each tool call
                the runtime takes them into the model's context, and after each result
                it sends them to the same session, so the SME answers them in this turn.
                None ends the turn at its first result.
            grants: Resolves what each SME's tool profile grants at the start of its
                turn, or None to run every turn in the minimal environment.
            observers: Opens an observer for each turn that streams what it does, or
                None to stream nothing.
        """
        self._config = config
        self._credentials = credentials
        self._sessions = sessions
        self._profiles = profiles
        self._workdir = workdir
        self._client_factory = client_factory
        self._environ = os.environ if environ is None else environ
        self._tools = tools
        self._max_turns = max_turns
        silence_own_tools_shadowing()
        self._inbox = inbox
        self._grants = grants
        self._observers = observers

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
            The plaintext environment for one query.
        """
        return await query_environment(self._config, self._credentials, self._environ)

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
            model=self._config.model,
            env=await self._env(),
            setting_sources=[],
            stderr=log_cli_stderr,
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
        state = _TurnState()
        toolset = None if self._tools is None else await self._tools(agent_id)
        base = (
            BuiltinGuard(no_builtins(Path(workdir)), agent_id, None)
            if toolset is None
            else toolset.builtin_guard(Path(workdir))
        )
        try:
            granted = (
                await self._grants(agent_id)
                if self._grants is not None and base.policy.widenable
                else ResolvedGrant()
            )
        except ToolProfileError as error:
            state.notes.append(f"tool profile: {error}")
            return state.turn_result(agent_id, project_key_for_directory(workdir))
        known = Redactor(granted.secret_values())
        guard = base.granted(granted.grant, known)
        own = {} if toolset is None else {SERVER_NAME: toolset.server()}
        observer = None if self._observers is None else await self._observers(wake)
        guarded = guarded_options(guard, self._max_turns)
        if observer is not None:
            guarded["can_use_tool"] = observed_check(guarded["can_use_tool"], observer, known)
        preapproved = frozenset[str]() if toolset is None else frozenset(toolset.allowed_tools)
        options = ClaudeAgentOptions(
            model=profile.model,
            system_prompt=describe_grant(
                profile.system_prompt,
                guard.policy.commands if SHELL_TOOL in guard.policy.tools else (),
                (server.name for server in granted.grant.mcp_servers if server.name != SERVER_NAME),
            ),
            cwd=workdir,
            resume=None if session is None else session.session_id,
            env=await self._env() | granted.environment() | shell_environment(guard),
            session_store=mirrored_store(self._sessions, known),
            session_store_flush="eager",
            setting_sources=[],
            mcp_servers=granted_servers(granted.grant) | own,
            allowed_tools=[] if toolset is None else list(toolset.allowed_tools),
            hooks=merged_hooks(
                masking_hooks(guard, known), self._inbox_hooks(agent_id, state)
            ),
            **guarded,
            max_budget_usd=profile.limits.max_budget_usd,
            include_partial_messages=observer is not None,
            stderr=log_cli_stderr,
        )
        client = self._client_factory(options)
        try:
            await client.connect()
            try:
                prompt: Wake | None = wake
                while prompt is not None:
                    await client.query(render_wake(prompt))
                    async for message in client.receive_response():
                        state.observe(message)
                        if observer is not None:
                            for event in turn_events(message, known, preapproved):
                                await emit_safely(observer, event)
                    prompt = await self._follow_up(agent_id, state)
            finally:
                await client.disconnect()
        except ClaudeSDKError as error:
            state.notes.append(f"sdk error: {type(error).__name__}")
        return state.turn_result(agent_id, project_key_for_directory(workdir))

    async def _follow_up(self, agent_id: AgentId, state: _TurnState) -> Wake | None:
        """Take the events that arrived while the turn ran, if it can answer them.

        Args:
            agent_id: The agent whose turn is running.
            state: What the turn has reported so far.

        Returns:
            The wake to send next, or None to end the turn.
        """
        if self._inbox is None or state.outcome() is not TurnOutcome.COMPLETED:
            return None
        wake = await self._inbox.take(agent_id)
        if wake is not None:
            state.absorbed.extend(wake.events)
        return wake

    def _inbox_hooks(
        self, agent_id: AgentId, state: _TurnState
    ) -> dict[HookEvent, list[HookMatcher]]:
        """Build the hook that delivers waiting events into the turn after each tool call.

        Args:
            agent_id: The agent whose turn is running.
            state: The turn's state, which records each delivered event.

        Returns:
            The hook, or no hooks without an inbox.
        """
        inbox = self._inbox
        if inbox is None:
            return {}

        async def take() -> Wake | None:
            """Take the agent's waiting events and record them as delivered.

            Returns:
                The events, or None if none are waiting.
            """
            wake = await inbox.take(agent_id)
            if wake is not None:
                state.absorbed.extend(wake.events)
            return wake

        return inbox_hooks(take)
