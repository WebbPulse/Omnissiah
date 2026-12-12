"""The MCP server that lets an interactive Claude Code session drive Omnissiah.

Each tool hands off to a `ControlBackend`, so the server is the same whichever
deployment the backend speaks to. A backend's `ControlError` becomes a tool error the
model reads, not a protocol failure.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from omnissiah.mcp.backend import (
    AskReport,
    AttachReport,
    AutonomyLevel,
    AutonomyReport,
    ConfigReport,
    ControlError,
    LogsReport,
    PauseReport,
    PlanReport,
    ScopeEnabledReport,
    StatusReport,
    WakeReport,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from omnissiah.mcp.backend import ControlBackend

SERVER_NAME = "omnissiah"
INSTRUCTIONS = (
    "Operate an Omnissiah deployment: list its SMEs, wake one with a message, ask one "
    "something and read its reply, pause or "
    "resume them, override a scope's autonomy, opt a scope in or out, read the structured "
    "log, find how to resume an SME's session, check the config and rehearse `omnissiah up`. "
    "Start with `status`."
)
MAX_LOG_LINES = 1000
DEFAULT_ASK_TIMEOUT_SECONDS = 600
MAX_ASK_TIMEOUT_SECONDS = 3600
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
WRITES = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
PLAN_ANNOTATIONS = ToolAnnotations(read_only_hint=True, open_world_hint=True)

SmeParam = Annotated[str, Field(description="The SME's agent ID, as `status` lists it.")]
TargetParam = Annotated[str, Field(description="The SME's agent ID, or `all` for every SME.")]


async def _run[T](call: Awaitable[T]) -> T:
    """Await a backend call, turning its refusal into a tool error.

    Args:
        call: The backend call.

    Returns:
        Its result.

    Raises:
        ToolError: If the backend refuses the operation.
    """
    try:
        return await call
    except ControlError as error:
        raise ToolError(str(error)) from None


def build_server(backend: ControlBackend) -> MCPServer:
    """Build the MCP server over a backend.

    Args:
        backend: The deployment's controls.

    Returns:
        The server, ready to run over stdio or to connect to in-process.
    """
    server = MCPServer(name=SERVER_NAME, instructions=INSTRUCTIONS)

    @server.tool(
        description="List every SME with its state, autonomy, queue depth, lease and last "
        "wake, whether the global kill switch is engaged, and the hot-reload state: a "
        "refused config or manifest edit with its reason, or a rebuild waiting for running "
        "turns to finish.",
        annotations=READ_ONLY,
    )
    async def status() -> StatusReport:
        """List every SME.

        Returns:
            The status.
        """
        return await _run(backend.status())

    @server.tool(
        description="Queue a manual wake for an SME. The note is the message the SME sees "
        "as the reason it woke. A paused SME's wake waits until it is resumed.",
        annotations=WRITES,
    )
    async def wake(
        sme: SmeParam,
        note: Annotated[str, Field(description="The message the SME sees.")] = "",
    ) -> WakeReport:
        """Queue a manual wake.

        Args:
            sme: The SME's agent ID.
            note: The message the SME sees.

        Returns:
            The wake queued.
        """
        return await _run(backend.wake(sme, note))

    @server.tool(
        description="Ask an SME something and return its reply. The turn runs through the "
        "running `omnissiah up` in the SME's own session, under its tool profile, budget, "
        "pause state and the kill switch, and both the message and the reply land in the "
        "audit trail. Refuses when the SME is paused, out of budget or stopped by the kill "
        "switch, or when `up` is not running.",
        annotations=WRITES,
    )
    async def ask(
        sme: SmeParam,
        message: Annotated[str, Field(description="What to ask.", min_length=1)],
        timeout_seconds: Annotated[
            int,
            Field(description="How long to wait for the reply.", ge=1, le=MAX_ASK_TIMEOUT_SECONDS),
        ] = DEFAULT_ASK_TIMEOUT_SECONDS,
        thread_id: Annotated[
            str | None,
            Field(
                description="The `thread_id` of an earlier reply, to continue that thread.",
                min_length=1,
                max_length=200,
            ),
        ] = None,
    ) -> AskReport:
        """Ask an SME and wait for its reply.

        Args:
            sme: The SME's agent ID.
            message: What to ask.
            timeout_seconds: How long to wait for the reply.
            thread_id: The thread to continue, if any.

        Returns:
            The reply.
        """
        return await _run(backend.ask(sme, message, timeout_seconds, thread_id))

    @server.tool(
        description="Pause an SME, or `all`, so it takes no new turns. Wakes stay queued and "
        "replay on resume; a running turn finishes.",
        annotations=WRITES,
    )
    async def pause(target: TargetParam) -> PauseReport:
        """Pause SMEs.

        Args:
            target: An agent ID, or `all`.

        Returns:
            The SMEs paused.
        """
        return await _run(backend.set_paused(target, paused=True))

    @server.tool(description="Resume a paused SME, or `all`.", annotations=WRITES)
    async def resume(target: TargetParam) -> PauseReport:
        """Resume SMEs.

        Args:
            target: An agent ID, or `all`.

        Returns:
            The SMEs resumed.
        """
        return await _run(backend.set_paused(target, paused=False))

    @server.tool(
        description="Override a manifest scope's autonomy from its SME's next turn, or pass "
        "`manifest` to clear the override.",
        annotations=WRITES,
    )
    async def autonomy(
        scope: Annotated[str, Field(description="The manifest scope id.")],
        level: Annotated[AutonomyLevel, Field(description="The level, or `manifest`.")],
    ) -> AutonomyReport:
        """Override a scope's autonomy.

        Args:
            scope: The manifest scope id.
            level: The level, or `manifest`.

        Returns:
            The level the scope now runs at.
        """
        return await _run(backend.set_autonomy(scope, level))

    @server.tool(
        description="Opt a manifest scope in (`enabled: true`) or out (`enabled: false`) by "
        "writing its `enabled` flag to the manifest. An opted-out scope gets no SME; a "
        "running `up` picks up the edit within seconds and rebuilds once its running turns "
        "finish; `status` reports a refused edit and its reason.",
        annotations=WRITES,
    )
    async def scope_enabled(
        scope: Annotated[str, Field(description="The manifest scope id.")],
        enabled: Annotated[bool, Field(description="True to opt in, False to opt out.")],
    ) -> ScopeEnabledReport:
        """Opt a manifest scope in or out.

        Args:
            scope: The manifest scope id.
            enabled: True to opt in, False to opt out.

        Returns:
            The scope's flag afterwards, and whether the manifest changed.
        """
        return await _run(backend.set_scope_enabled(scope, enabled=enabled))

    @server.tool(
        description="Read the last lines of the structured log, the record of recent turns "
        "and audited actions, optionally for one SME.",
        annotations=READ_ONLY,
    )
    async def logs(
        sme: Annotated[str | None, Field(description="Only this SME's lines.")] = None,
        lines: Annotated[
            int, Field(ge=1, le=MAX_LOG_LINES, description="How many lines to return.")
        ] = 50,
    ) -> LogsReport:
        """Read the log.

        Args:
            sme: Only this SME's lines, if given.
            lines: How many lines to return.

        Returns:
            The lines.
        """
        return await _run(backend.logs(sme, lines))

    @server.tool(
        description="Show the shell command that resumes an SME's latest session in an "
        "interactive Claude Code, and its transcript file.",
        annotations=READ_ONLY,
    )
    async def attach(sme: SmeParam) -> AttachReport:
        """Find an SME's latest session.

        Args:
            sme: The SME's agent ID.

        Returns:
            The resume command.
        """
        return await _run(backend.attach(sme))

    @server.tool(
        name="config_check",
        description="Validate the config, the manifest it names and the credentials it "
        "needs. Reports problems without revealing any secret.",
        annotations=READ_ONLY,
    )
    async def config_check() -> ConfigReport:
        """Check the config.

        Returns:
            The result.
        """
        return await _run(backend.config_check())

    @server.tool(
        description="Rehearse `omnissiah up` without running anything: read the tracker's "
        "scopes, show the SME each manifest scope attaches to, and check that the GitHub App "
        "reaches every manifest repository. Writes nothing.",
        annotations=PLAN_ANNOTATIONS,
    )
    async def plan() -> PlanReport:
        """Rehearse `up`.

        Returns:
            The plan.
        """
        return await _run(backend.plan())

    return server
