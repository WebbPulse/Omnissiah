"""End-to-end smoke tests: `omnissiah up` boots, takes one turn and shuts down cleanly.

`run_up` runs local mode in this process against an in-memory tracker and a scripted
runtime, once with a Standupless tracker and once with a Linear one. The real tracker
poller for each kind talks to a stub API on the loopback interface, so the tests need no
network and no tracker credentials. The operator commands run through the Typer CLI
beside it, the way an operator would run them in a second terminal.
"""

import asyncio
import itertools
import json
import logging
import os
import signal
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Self

import anyio
import pytest
from typer.testing import CliRunner

from omnissiah.adapters.linear import LinearClient, LinearTokenKind, LinearTracker
from omnissiah.cli import app
from omnissiah.core import Runtime, Tracker
from omnissiah.core.models import Actor, ActorKind, AgentId, WakeReason
from omnissiah.core.progress import ACKNOWLEDGEMENT, DONE_RESPONSE
from omnissiah.core.registry import TrackerProject
from omnissiah.local.app import KeychainCredentials, RuntimeInputs, log_path, run_up
from omnissiah.local.config import LocalConfig, load_config
from omnissiah.local.lock_queue import SqliteLockQueue
from omnissiah.local.supervisor import SupervisorConfig
from omnissiah.observability import Redactor
from tests.fakes import InMemoryKeychain, InMemoryTracker, ManualClock, ScriptedRuntime

pytestmark = [pytest.mark.anyio, pytest.mark.functional]

logger = logging.getLogger(__name__)

CORE: Final = AgentId("project-OMNI")
NOW: Final = datetime(2026, 12, 8, 12, tzinfo=UTC)
BOT: Final = Actor("app-1", "omnissiah", ActorKind.APP)
BUDGET_SECONDS: Final = 30
OAUTH_TOKEN: Final = "smoke-oauth"  # noqa: S105
MANIFEST: Final = """\
version: 1
scopes:
  - id: omnissiah
    tracker: {kind: project, id: OMNI}
    repos:
      - repo: WebbPulse/Omnissiah
        paths: ["**"]
    checks: [pytest]
    autonomy: observe
    model: claude-opus-5-5
    traffic: {debounce_seconds: 0}
"""
CONFIG_HEAD: Final = """\
manifest = "manifest.yaml"
data_dir = "data"

"""

STANDUPLESS_ENVIRON: Final = {
    "CLAUDE_CODE_OAUTH_TOKEN": OAUTH_TOKEN,
    "STANDUPLESS_API_TOKEN": "smoke-token",
}
STANDUPLESS_TRACKER: Final = """\
[tracker]
kind = "standupless"
workspace_id = "ws-smoke"
api_url = "{api_url}"
"""
ME_PATH: Final = "/api/users/me"
ME: Final = json.dumps({"id": "user-bot", "display_name": "omnissiah"}).encode()
EMPTY_PAGE: Final = json.dumps(
    {
        "issues": [],
        "items": [],
        "notifications": [],
        "removed_ids": [],
        "synced_at": NOW.isoformat(),
        "next_cursor": None,
    }
).encode()

LINEAR_TOKEN: Final = "smoke-linear"  # noqa: S105
LINEAR_ENVIRON: Final = {"CLAUDE_CODE_OAUTH_TOKEN": OAUTH_TOKEN, "LINEAR_API_KEY": LINEAR_TOKEN}
LINEAR_TRACKER: Final = """\
[tracker]
kind = "linear"
linear_auth = "oauth"
"""
LINEAR_SUBJECT: Final = "Smoke the Linear path"
LINEAR_SESSION: Final = "session-smoke"
LINEAR_POLLED: Final = frozenset({"Viewer", "UpdatedAgentSessions", "PromptActivities"})
LINEAR_STARTUP: Final = frozenset({"Projects", "Initiatives"})
LINEAR_PROJECT: Final[dict[str, object]] = {
    "id": "OMNI",
    "name": "Omnissiah",
    "archivedAt": None,
    "status": {"type": "started"},
}


class LoopbackApi(ABC):
    """A loopback HTTP server that answers every request with a JSON body.

    Attributes:
        requests: Each request's path, headers and body, in arrival order.
    """

    def __init__(self) -> None:
        """Create the stub, not yet listening."""
        self.requests: list[tuple[str, Mapping[str, str], bytes]] = []
        self._server: asyncio.Server | None = None

    @property
    def url(self) -> str:
        """The base URL the stub listens on.

        Raises:
            RuntimeError: If the stub is not listening.
        """
        if self._server is None:
            msg = "the stub API is not listening"
            raise RuntimeError(msg)
        host, port = self._server.sockets[0].getsockname()[:2]
        return f"http://{host}:{port}"

    async def __aenter__(self) -> Self:
        """Start listening on a free loopback port.

        Returns:
            The stub.
        """
        self._server = await asyncio.start_server(self._answer, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *_: object) -> None:
        """Stop listening and wait for open connections to close."""
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    @abstractmethod
    def respond(self, path: str, body: bytes) -> bytes:
        """Build the response body for one request.

        Args:
            path: The request path, without its query string.
            body: The request body.

        Returns:
            The JSON response body.
        """

    async def _answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Read one request, answer it with `respond`, and close the connection.

        Args:
            reader: The request stream.
            writer: The response stream.
        """
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        request_line, *header_lines = head.strip().split("\r\n")
        headers = {
            name.strip().lower(): value.strip()
            for name, _, value in (line.partition(":") for line in header_lines)
        }
        body = await reader.readexactly(int(headers.get("content-length", "0")))
        path = request_line.split(" ", 2)[1].split("?", 1)[0]
        self.requests.append((path, headers, body))
        answer = self.respond(path, body)
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
            + f"Content-Length: {len(answer)}\r\n\r\n".encode()
            + answer
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()


class StubStanduplessApi(LoopbackApi):
    """A Standupless workspace with no open issues and an empty inbox."""

    @property
    def paths(self) -> set[str]:
        """The paths requested so far."""
        return {path for path, _, _ in self.requests}

    def respond(self, path: str, body: bytes) -> bytes:
        """Answer with the bot's user or an empty page of issues or notifications.

        Args:
            path: The request path.
            body: The request body, unused.

        Returns:
            The bot's user for the `me` path, otherwise an empty page.
        """
        del body
        return ME if path == ME_PATH else EMPTY_PAGE


class StubLinearApi(LoopbackApi):
    """A Linear GraphQL API where a person has just delegated one OMNI issue to the app.

    Operations the stub does not know get a GraphQL error, so a poller that starts sending
    a new operation fails the smoke test until the stub learns it.
    """

    def __init__(self) -> None:
        """Create the stub with its delegated session stamped now."""
        super().__init__()
        self._stamp = datetime.now(UTC).isoformat()

    @property
    def activities(self) -> list[tuple[str, str, str]]:
        """Each activity posted so far, as its session, type and body."""
        posted: list[tuple[str, str, str]] = []
        for _, _, body in self.requests:
            payload = json.loads(body)
            if payload["operationName"] == "AgentActivityCreate":
                activity = payload["variables"]["input"]
                content = activity["content"]
                posted.append(
                    (activity["agentSessionId"], content["type"], content.get("body", ""))
                )
        return posted

    @property
    def operations(self) -> set[str]:
        """The GraphQL operation names requested so far."""
        return {_operation(body) for _, _, body in self.requests}

    @property
    def authorizations(self) -> set[str]:
        """The Authorization headers sent so far."""
        return {headers.get("authorization", "") for _, headers, _ in self.requests}

    def respond(self, path: str, body: bytes) -> bytes:
        """Answer one GraphQL operation.

        Args:
            path: The request path, unused.
            body: The GraphQL request.

        Returns:
            The operation's data, or a GraphQL error for an unknown operation.
        """
        del path
        operation = _operation(body)
        data: dict[str, object]
        match operation:
            case "Viewer":
                data = {"viewer": {"id": BOT.actor_id, "displayName": BOT.name, "app": True}}
            case "UpdatedAgentSessions":
                data = {"agentSessions": _connection([self._session()])}
            case "PromptActivities":
                data = {"agentActivities": _connection([])}
            case "Projects":
                data = {"projects": _connection([LINEAR_PROJECT])}
            case "Initiatives":
                data = {"initiatives": _connection([])}
            case "AgentActivityCreate":
                data = {"agentActivityCreate": {"success": True}}
            case "Issues" | "UpdatedIssues":
                data = {"issues": _connection([])}
            case "NewComments":
                data = {"comments": _connection([])}
            case _:
                error = {"message": f"the stub does not answer {operation}"}
                return json.dumps({"errors": [error]}).encode()
        return json.dumps({"data": data}).encode()

    def _session(self) -> dict[str, object]:
        """Build the delegated session's node.

        Returns:
            The session node, with the fields the poller's queries select.
        """
        person = {"id": "user-1", "displayName": "Operator", "app": False}
        return {
            "id": LINEAR_SESSION,
            "createdAt": self._stamp,
            "updatedAt": self._stamp,
            "appUser": {"id": BOT.actor_id},
            "creator": person,
            "comment": None,
            "issue": {
                "id": "issue-1",
                "identifier": "OMNI-1",
                "title": LINEAR_SUBJECT,
                "description": "",
                "url": "",
                "state": {"name": "Todo", "type": "unstarted"},
                "assignee": None,
                "delegate": {"id": BOT.actor_id, "displayName": BOT.name, "app": True},
                "labels": {"nodes": []},
                "project": {"id": "OMNI"},
                "parent": None,
            },
        }


def _operation(body: bytes) -> str:
    """Read a GraphQL request's operation name.

    Args:
        body: The request body.

    Returns:
        The operation name.
    """
    payload: dict[str, object] = json.loads(body)
    return str(payload["operationName"])


def _connection(nodes: list[dict[str, object]]) -> dict[str, object]:
    """Wrap nodes in a single-page GraphQL connection.

    Args:
        nodes: The nodes.

    Returns:
        The connection.
    """
    return {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}


type LinearOpener = Callable[[KeychainCredentials, AsyncExitStack], Awaitable[LinearClient | None]]
type Operate = Callable[[str], Awaitable[None]]
type Check = Callable[[], Awaitable[bool]]


async def _no_linear(_token: KeychainCredentials, _stack: AsyncExitStack) -> LinearClient | None:
    """Open no Linear client, for a Standupless tracker.

    Returns:
        None.
    """
    return None


async def _up_once(  # noqa: PLR0913, PLR0917
    config_file: Path,
    config: LocalConfig,
    environ: Mapping[str, str],
    linear: LinearOpener,
    operate: Operate,
    polled: Check,
) -> ScriptedRuntime:
    """Run `up` until one turn has run and the tracker poller has polled, then stop it.

    Args:
        config_file: The config file the operator commands read.
        config: The local configuration.
        environ: The process environment.
        linear: Opens the Linear client the tracker poller uses, if any.
        operate: Runs the operator commands against the config file once `up` started.
        polled: Checks whether the tracker poller has reached its stub API.

    Returns:
        The one runtime `up` built.
    """
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    tracker.add_project(TrackerProject(project_id="OMNI", name="Omnissiah"))
    runtimes: list[ScriptedRuntime] = []

    async def opener(
        _config: LocalConfig,
        token: KeychainCredentials,
        stack: AsyncExitStack,
        _redactor: Redactor,
    ) -> tuple[Tracker, LinearClient | None]:
        """Log the loaded token, then hand over the in-memory tracker and Linear client.

        The token is logged so the shutdown check proves redaction masks it.

        Args:
            token: The tracker token's provider.
            stack: Closes the Linear client when `up` exits.

        Returns:
            The tracker, and the Linear client.
        """
        secret = token.lookup()
        assert secret is not None
        logger.info("tracker opened with %s", secret.reveal())
        client = await linear(token, stack)
        return (tracker if client is None else LinearTracker(client)), client

    def factory(inputs: RuntimeInputs) -> Runtime:
        """Run turns on a scripted runtime the test can inspect.

        Args:
            inputs: What the runtime is built from.

        Returns:
            The scripted runtime.
        """
        runtime = ScriptedRuntime(inputs.config, inputs.credentials)
        runtimes.append(runtime)
        return runtime

    async def one_turn() -> bool:
        """Check whether the runtime has taken a turn.

        Returns:
            True once a turn has run.
        """
        return any(runtime.turns for runtime in runtimes)

    scheduling = SupervisorConfig(
        idle_interval=timedelta(milliseconds=20),
        shutdown_grace=timedelta(seconds=5),
        holder="smoke",
    )
    with anyio.fail_after(BUDGET_SECONDS):
        up = asyncio.create_task(
            run_up(
                config,
                environ,
                InMemoryKeychain(),
                runtime_factory=factory,
                tracker_opener=opener,
                supervisor_config=scheduling,
                echo=None,
            )
        )
        try:
            await _until(lambda: _logged(config, "supervisor started"))
            await operate(str(config_file))
            await _until(one_turn)
            await _until(polled)
            os.kill(os.getpid(), signal.SIGTERM)
            await up
        finally:
            up.cancel()
    (runtime,) = runtimes
    return runtime


async def test_up_boots_takes_one_turn_and_shuts_down_cleanly(tmp_path: Path) -> None:
    """With Standupless, `up` runs one turn for a CLI wake and stops cleanly on SIGTERM."""

    async def operate(config_file: str) -> None:
        """Check the SME is registered and wake it from the CLI.

        Args:
            config_file: The config file the CLI reads.
        """
        assert CORE in await _cli("status", "-c", config_file)
        assert await _cli("wake", CORE, "-c", config_file, "-m", "smoke") == (
            f"Queued a wake for {CORE}.\n"
        )

    before = asyncio.all_tasks()
    async with StubStanduplessApi() as api:
        config = _write_config(tmp_path, STANDUPLESS_TRACKER.format(api_url=api.url))

        async def polled() -> bool:
            """Check whether the Standupless poller has reached the stub.

            Returns:
                True once the stub has served an issues page.
            """
            return any(path.endswith("/issues") for path in api.paths)

        runtime = await _up_once(
            tmp_path / "config.toml", config, STANDUPLESS_ENVIRON, _no_linear, operate, polled
        )

    ((wake, _session),) = runtime.turns
    assert wake.agent_id == CORE
    assert [event.subject for event in wake.events] == ["smoke"]
    polled_paths = {ME_PATH, "/api/workspaces/ws-smoke/issues"}
    optional_paths = {"/api/workspaces/ws-smoke/inbox", "/api/workspaces/ws-smoke/agent-sessions"}
    assert polled_paths <= api.paths <= {*polled_paths, *optional_paths}
    await _assert_clean_shutdown(config, runtime, before, STANDUPLESS_ENVIRON)


async def test_up_on_linear_wakes_for_a_delegated_session_and_shuts_down_cleanly(
    tmp_path: Path,
) -> None:
    """With Linear, `up` runs one turn for a delegated session and stops cleanly on SIGTERM."""

    async def operate(config_file: str) -> None:
        """Check the SME is registered.

        Args:
            config_file: The config file the CLI reads.
        """
        assert CORE in await _cli("status", "-c", config_file)

    before = asyncio.all_tasks()
    async with StubLinearApi() as api:

        async def linear(token: KeychainCredentials, stack: AsyncExitStack) -> LinearClient:
            """Open a Linear client on the configured token, pointed at the stub.

            Args:
                token: The tracker token's provider.
                stack: Closes the client when `up` exits.

            Returns:
                The client.
            """
            secret = await token.resolve()
            assert secret is not None
            client = LinearClient(secret, token_kind=LinearTokenKind.OAUTH, endpoint=api.url)
            stack.push_async_callback(client.aclose)
            return client

        async def polled() -> bool:
            """Check whether the Linear poller has read both streams.

            Returns:
                True once the stub has served every operation a poll sends.
            """
            return api.operations >= LINEAR_POLLED

        config = _write_config(tmp_path, LINEAR_TRACKER)
        runtime = await _up_once(
            tmp_path / "config.toml", config, LINEAR_ENVIRON, linear, operate, polled
        )

    ((wake, _session),) = runtime.turns
    assert wake.agent_id == CORE
    assert [(e.reason, e.subject, e.agent_session_id) for e in wake.events] == [
        (WakeReason.DELEGATION, LINEAR_SUBJECT, LINEAR_SESSION)
    ]
    assert api.operations <= LINEAR_POLLED | LINEAR_STARTUP | {
        "Issues",
        "UpdatedIssues",
        "NewComments",
        "AgentActivityCreate",
    }
    assert api.activities == [
        (LINEAR_SESSION, "thought", ACKNOWLEDGEMENT),
        (LINEAR_SESSION, "response", DONE_RESPONSE),
    ]
    assert api.authorizations == {f"Bearer {LINEAR_TOKEN}"}
    await _assert_clean_shutdown(config, runtime, before, LINEAR_ENVIRON)


def _write_config(tmp_path: Path, tracker: str) -> LocalConfig:
    """Write a config with this tracker table and the manifest, and load the config.

    Args:
        tmp_path: The directory to write into.
        tracker: The config's `[tracker]` table.

    Returns:
        The loaded config.
    """
    (tmp_path / "manifest.yaml").write_text(MANIFEST)
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_HEAD + tracker)
    return load_config(path, {})


async def _cli(*args: str) -> str:
    """Run an operator command in a worker thread, as a second terminal would.

    Args:
        *args: The command line.

    Returns:
        The command's output.
    """
    result = await asyncio.to_thread(CliRunner().invoke, app, list(args))
    assert result.exit_code == 0, result.output
    return result.output


async def _until(condition: Check) -> None:
    """Wait until a condition holds, checking every 20 ms.

    Args:
        condition: Checks the condition.
    """
    for _ in itertools.count():
        if await condition():
            return
        await asyncio.sleep(0.02)


def _live_children() -> bool:
    """Tell whether this process has a child that is still running, reaping exited ones.

    Returns:
        True if a child process is still running.
    """
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return False
        if pid == 0:
            return True


async def _assert_clean_shutdown(
    config: LocalConfig,
    runtime: ScriptedRuntime,
    before: set[asyncio.Task[object]],
    environ: Mapping[str, str],
) -> None:
    """Assert the turn got the Claude token, and shutdown left nothing behind or leaked.

    Args:
        config: The local configuration.
        runtime: The runtime `up` built.
        before: The tasks that were running before local mode started.
        environ: The process environment `up` ran with, whose values are all secrets.
    """
    secret = runtime.envs[0].secret
    assert secret is not None
    assert secret.reveal() == OAUTH_TOKEN
    await _assert_nothing_left(config, before)
    log = log_path(config.data_dir).read_text()
    lines = [json.loads(line) for line in log.splitlines()]
    assert "supervisor stopped" in [line["message"] for line in lines]
    assert [line for line in lines if line["level"] in {"WARNING", "ERROR", "CRITICAL"}] == []
    assert [value for value in environ.values() if value in log] == []
    assert "tracker opened with [REDACTED]" in [line["message"] for line in lines]


async def _assert_nothing_left(config: LocalConfig, before: set[asyncio.Task[object]]) -> None:
    """Assert that shutdown left no lease, queued event, task or child process behind.

    Args:
        config: The local configuration.
        before: The tasks that were running before local mode started.
    """
    queue = SqliteLockQueue(config.data_dir)
    try:
        entries = await queue.snapshot()
    finally:
        queue.close()
    assert [(e.agent_id, e.pending_events, e.leased_events, e.holder) for e in entries] == [
        (CORE, 0, 0, None)
    ]
    assert {task for task in asyncio.all_tasks() if not task.done()} <= before
    assert not _live_children()


async def _logged(config: LocalConfig, message: str) -> bool:
    """Check whether local mode's log file has a line with this message yet.

    Args:
        config: The local configuration.
        message: The log message.

    Returns:
        True once a complete line carries the message.
    """
    path = log_path(config.data_dir)
    if not path.exists():
        return False
    return any(
        line.endswith("}") and json.loads(line)["message"] == message
        for line in path.read_text().splitlines()
    )


REBUILT: Final = "config reloaded: local mode rebuilt from the changed settings"
SECOND_SCOPE: Final = """\
  - id: standupless
    tracker: {kind: project, id: STUP}
    repos:
      - repo: WebbPulse/Standupless
        paths: ["**"]
    checks: [pytest]
    autonomy: observe
    model: claude-opus-5-5
    traffic: {debounce_seconds: 0}
    enabled: false
"""
STUP: Final = AgentId("project-STUP")


async def _rebuilds(config: LocalConfig) -> int:
    """Count how many times local mode has rebuilt from changed settings.

    Args:
        config: The local configuration.

    Returns:
        The number of complete rebuild lines in the log.
    """
    path = log_path(config.data_dir)
    if not path.exists():
        return 0
    return sum(
        line.endswith("}") and json.loads(line)["message"] == REBUILT
        for line in path.read_text().splitlines()
    )


async def test_up_applies_an_opt_in_and_an_opt_out_without_a_restart(tmp_path: Path) -> None:
    """Opting a scope in gives it an SME that takes turns, and opting out removes it, live."""
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    tracker.add_project(TrackerProject(project_id="OMNI", name="Omnissiah"))
    tracker.add_project(TrackerProject(project_id="STUP", name="Standupless"))
    runtimes: list[ScriptedRuntime] = []

    async def opener(
        _config: LocalConfig,
        _token: KeychainCredentials,
        _stack: AsyncExitStack,
        _redactor: Redactor,
    ) -> tuple[Tracker, LinearClient | None]:
        """Hand over the in-memory tracker.

        Returns:
            The tracker, and no Linear client.
        """
        return tracker, None

    def factory(inputs: RuntimeInputs) -> Runtime:
        """Run turns on a scripted runtime the test can inspect.

        Args:
            inputs: What the runtime is built from.

        Returns:
            The scripted runtime.
        """
        runtime = ScriptedRuntime(inputs.config, inputs.credentials)
        runtimes.append(runtime)
        return runtime

    async def stup_turn() -> bool:
        """Check whether the opted-in scope's SME has taken a turn.

        Returns:
            True once it has.
        """
        return any(wake.agent_id == STUP for runtime in runtimes for wake, _ in runtime.turns)

    async with StubStanduplessApi() as api:
        config = _write_config(tmp_path, STANDUPLESS_TRACKER.format(api_url=api.url))
        (tmp_path / "manifest.yaml").write_text(MANIFEST + SECOND_SCOPE)
        config_file = str(tmp_path / "config.toml")
        scheduling = SupervisorConfig(
            idle_interval=timedelta(milliseconds=20),
            shutdown_grace=timedelta(seconds=5),
            holder="smoke",
        )
        with anyio.fail_after(BUDGET_SECONDS):
            up = asyncio.create_task(
                run_up(
                    config,
                    STANDUPLESS_ENVIRON,
                    InMemoryKeychain(),
                    runtime_factory=factory,
                    tracker_opener=opener,
                    supervisor_config=scheduling,
                    echo=None,
                    reload_interval=timedelta(milliseconds=20),
                )
            )
            try:
                await _until(lambda: _logged(config, "supervisor started"))
                assert "unlisted" in await _stup_row(config_file)
                await _cli("scope", "enable", "standupless", "-c", config_file)
                await _until(lambda: _until_count(config, 1))
                await _until(lambda: _logged(config, "supervisor paused for a reload"))
                assert "unlisted" not in await _stup_row(config_file)
                await _cli("wake", STUP, "-c", config_file, "-m", "hot")
                await _until(stup_turn)
                await _cli("scope", "disable", "standupless", "-c", config_file)
                await _until(lambda: _until_count(config, 2))
                assert "unlisted" in await _stup_row(config_file)
                os.kill(os.getpid(), signal.SIGTERM)
                await up
            finally:
                up.cancel()

    assert len(runtimes) == 3
    log = log_path(config.data_dir).read_text()
    lines = [json.loads(line) for line in log.splitlines()]
    assert [line for line in lines if line["level"] in {"WARNING", "ERROR", "CRITICAL"}] == []
    assert not (config.data_dir / "reload.json").exists()


async def _until_count(config: LocalConfig, count: int) -> bool:
    """Check whether local mode has rebuilt at least this many times.

    Args:
        config: The local configuration.
        count: The rebuilds to wait for.

    Returns:
        True once it has.
    """
    return await _rebuilds(config) >= count


async def _stup_row(config_file: str) -> str:
    """Read the opt-in scope's row from `omnissiah status`.

    Args:
        config_file: The config file the CLI reads.

    Returns:
        The status line for its SME.
    """
    output = await _cli("status", "-c", config_file)
    (row,) = [line for line in output.splitlines() if line.startswith(STUP)]
    return row
