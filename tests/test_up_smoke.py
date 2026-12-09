"""End-to-end smoke test: `omnissiah up` boots, takes one turn and shuts down cleanly.

`run_up` runs local mode in this process against an in-memory tracker and a scripted
runtime. The real Standupless poller talks to a stub API on the loopback interface, so the
test needs no network. The operator commands run through the Typer CLI beside it, the way
an operator would run them in a second terminal.
"""

import asyncio
import itertools
import json
import os
import signal
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Self

import anyio
import pytest
from typer.testing import CliRunner

from omnissiah.adapters.linear import LinearClient
from omnissiah.cli import app
from omnissiah.core import Runtime, Tracker
from omnissiah.core.models import Actor, ActorKind, AgentId
from omnissiah.core.registry import TrackerProject
from omnissiah.local.app import KeychainCredentials, RuntimeInputs, log_path, run_up
from omnissiah.local.config import LocalConfig, load_config
from omnissiah.local.lock_queue import SqliteLockQueue
from omnissiah.local.supervisor import SupervisorConfig
from tests.fakes import InMemoryTracker, ManualClock, ScriptedRuntime

pytestmark = pytest.mark.anyio

CORE = AgentId("project-OMNI")
NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
BOT = Actor("app-1", "omnissiah", ActorKind.APP)
BUDGET_SECONDS = 30
ENVIRON = {"CLAUDE_CODE_OAUTH_TOKEN": "smoke-oauth", "STANDUPLESS_API_TOKEN": "smoke-token"}
MANIFEST = """\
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
"""
CONFIG = """\
manifest = "manifest.yaml"
data_dir = "data"

[tracker]
kind = "standupless"
workspace_id = "ws-smoke"
api_url = "{api_url}"
"""
ME_PATH = "/api/users/me"
ME = json.dumps({"id": "user-bot", "display_name": "omnissiah"}).encode()
EMPTY_PAGE = json.dumps(
    {"issues": [], "removed_ids": [], "synced_at": NOW.isoformat(), "next_cursor": None}
).encode()


class EmptyKeychain:
    """A keychain with nothing stored, so credentials come from the environment."""

    def get_password(self, service: str, username: str) -> str | None:
        """Find nothing.

        Args:
            service: The service name.
            username: The account name.

        Returns:
            None, always.
        """
        del service, username
        return None


class StubStanduplessApi:
    """A loopback HTTP server that answers as a Standupless workspace with no open issues."""

    def __init__(self) -> None:
        """Create the stub, not yet listening."""
        self.paths: list[str] = []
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

    async def _answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Answer one request with the bot's user or an empty page, and close the connection.

        Args:
            reader: The request stream.
            writer: The response stream.
        """
        head = await reader.readuntil(b"\r\n\r\n")
        path = head.split(b" ", 2)[1].decode().split("?", 1)[0]
        self.paths.append(path)
        body = ME if path == ME_PATH else EMPTY_PAGE
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()


def _write_config(tmp_path: Path, api_url: str) -> LocalConfig:
    """Write a Standupless config and manifest, and load the config.

    Args:
        tmp_path: The directory to write into.
        api_url: The Standupless API's base URL.

    Returns:
        The loaded config.
    """
    (tmp_path / "manifest.yaml").write_text(MANIFEST)
    path = tmp_path / "config.toml"
    path.write_text(CONFIG.format(api_url=api_url))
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


async def _until(condition: Callable[[], Awaitable[bool]]) -> None:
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


async def test_up_boots_takes_one_turn_and_shuts_down_cleanly(tmp_path: Path) -> None:
    """`up` registers the SME, runs one turn for a CLI wake, and stops cleanly on SIGTERM."""
    tracker = InMemoryTracker(BOT, clock=ManualClock(NOW))
    tracker.add_project(TrackerProject(project_id="OMNI", name="Omnissiah"))
    runtimes: list[ScriptedRuntime] = []

    async def opener(
        _config: LocalConfig, _token: KeychainCredentials, _stack: AsyncExitStack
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

    async def one_turn() -> bool:
        """Check whether the runtime has taken a turn.

        Returns:
            True once a turn has run.
        """
        return any(runtime.turns for runtime in runtimes)

    before = asyncio.all_tasks()
    async with StubStanduplessApi() as api:
        config = _write_config(tmp_path, api.url)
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
                    ENVIRON,
                    EmptyKeychain(),
                    runtime_factory=factory,
                    tracker_opener=opener,
                    supervisor_config=scheduling,
                    echo=None,
                )
            )
            try:
                await _until(lambda: _logged(config, "supervisor started"))
                assert CORE in await _cli("status", "-c", config_file)
                assert await _cli("wake", CORE, "-c", config_file, "-m", "smoke") == (
                    f"Queued a wake for {CORE}.\n"
                )
                await _until(one_turn)
                await _until(lambda: _stub_polled(api))
                os.kill(os.getpid(), signal.SIGTERM)
                await up
            finally:
                up.cancel()

    (runtime,) = runtimes
    ((wake, _session),) = runtime.turns
    assert wake.agent_id == CORE
    assert [event.subject for event in wake.events] == ["smoke"]
    secret = runtime.envs[0].secret
    assert secret is not None
    assert secret.reveal() == ENVIRON["CLAUDE_CODE_OAUTH_TOKEN"]
    assert set(api.paths) == {ME_PATH, "/api/workspaces/ws-smoke/issues"}

    await _assert_nothing_left(config, before)
    log = log_path(config.data_dir).read_text()
    lines = [json.loads(line) for line in log.splitlines()]
    assert "supervisor stopped" in [line["message"] for line in lines]
    assert [line for line in lines if line["level"] in {"WARNING", "ERROR", "CRITICAL"}] == []
    assert secret.reveal() not in log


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


async def _stub_polled(api: StubStanduplessApi) -> bool:
    """Check whether the Standupless poller has reached the stub API.

    Args:
        api: The stub.

    Returns:
        True once the stub has answered a request.
    """
    return any(path.endswith("/issues") for path in api.paths)
