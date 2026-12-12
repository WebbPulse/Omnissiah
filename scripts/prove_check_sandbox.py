"""Prove inside the turn image that checks are confined under default container rules.

The CI `image` job runs this in the built image with Docker's default seccomp profile and
masked /proc, the confinement Fargate imposes, where `bwrap` cannot create namespaces.
The turn task must then pick the user-switch sandbox, and a check run through the real
verifier must run as the check user, see no AWS credential variables, fail to read the
session files under the operator's HOME and the operator's process environment, write
only outside the worktree's git state, open no TCP connection to a host listening for one,
and leave nothing running once it times out. The operator keeps its own network.
"""

from __future__ import annotations

import asyncio
import os
import socket
import sys
from pathlib import Path
from typing import Final

from omnissiah.cloud.turn_task.entrypoint import check_sandbox
from omnissiah.core.manifest import VerificationCheck
from omnissiah.core.verification import CheckStatus
from omnissiah.verification import SubprocessVerifier

CHECK_UID: Final = 10002
EXPECTED_MODE: Final = "user-switch"
SHA: Final = "0" * 40
FAKE_CREDENTIALS: Final = {
    "AWS_CONTAINER_AUTHORIZATION_TOKEN": "fake-token",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/v2/credentials/fake",
    "ECS_CONTAINER_METADATA_URI_V4": "http://169.254.170.2/v4/fake",
}
CONFINED_PROGRAM: Final = """
import os, pathlib, socket, sys
problems = []
try:
    socket.create_connection(("127.0.0.1", {port}), timeout=5).close()
except PermissionError:
    pass
else:
    problems.append("connects to a listening host")
if os.getuid() != {uid}:
    problems.append(f"runs as uid {{os.getuid()}}")
leaked = sorted(name for name in os.environ if name.startswith(("AWS_", "ECS_")))
if leaked:
    problems.append(f"sees {{leaked}}")
for path in ({session!r}, "/proc/1/environ"):
    try:
        pathlib.Path(path).read_bytes()
    except PermissionError:
        continue
    problems.append(f"reads {{path}}")
pathlib.Path("written").write_text("ok")
try:
    pathlib.Path(".git/HEAD").write_text("rewritten")
except PermissionError:
    pass
else:
    problems.append("writes the git state")
sys.exit("; ".join(problems) or None)
"""
LINGERING_PROGRAM: Final = (
    "import subprocess, time; subprocess.Popen(['sleep', '300']); time.sleep(300)"
)


def check(name: str, source: str, timeout_seconds: int) -> VerificationCheck:
    """Build a check that runs a Python program.

    Args:
        name: The check's name.
        source: The program.
        timeout_seconds: How long it may run.

    Returns:
        The check.
    """
    return VerificationCheck(
        name=name, command=(sys.executable, "-c", source), timeout_seconds=timeout_seconds
    )


def live_check_processes() -> list[str]:
    """List the check user's processes that are still running, ignoring zombies.

    Returns:
        Their process IDs.
    """
    live: list[str] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            owner = entry.stat().st_uid
            state = (entry / "stat").read_text().rsplit(")", 1)[1].split()[0]
        except OSError:
            continue
        if owner == CHECK_UID and state != "Z":
            live.append(entry.name)
    return live


async def prove() -> list[str]:
    """Run the checks through the turn task's own sandbox choice.

    Returns:
        Every way the confinement fell short; empty when it holds.
    """
    session = Path.home() / ".claude" / "projects" / "session.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text("session transcript")
    worktree = Path("/tmp/worktree")  # noqa: S108
    (worktree / ".git").mkdir(parents=True)
    (worktree / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    os.environ.update(FAKE_CREDENTIALS)
    sandbox = await check_sandbox(os.environ)
    sys.stdout.write(f"check sandbox mode: {sandbox.name}\n")
    if sandbox.name != EXPECTED_MODE:
        return [f"picked {sandbox.name}: {await sandbox.unavailable()}"]
    verifier = SubprocessVerifier(sandbox=sandbox, extra_env=FAKE_CREDENTIALS)
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        confined_source = CONFINED_PROGRAM.format(uid=CHECK_UID, session=str(session), port=port)
        record = await verifier.verify(
            (check("confined", confined_source, 30), check("lingering", LINGERING_PROGRAM, 3)),
            worktree,
            SHA,
        )
        try:
            socket.create_connection(("127.0.0.1", port), timeout=5).close()
        except OSError as error:
            operator_network: str | None = f"operator cannot connect after the checks: {error!r}"
        else:
            operator_network = None
    confined, lingering = record.evidence
    problems: list[str] = [operator_network] if operator_network else []
    if confined.status is not CheckStatus.PASSED:
        problems.append(f"confined check {confined.status}: {confined.output.strip()}")
    if lingering.status is not CheckStatus.TIMED_OUT:
        problems.append(f"lingering check {lingering.status}")
    if left := live_check_processes():
        problems.append(f"check user processes still running: {left}")
    try:
        (worktree / "written").unlink()
    except OSError as error:
        problems.append(f"operator cannot clean the worktree: {error}")
    return problems


def main() -> None:
    """Run the proof and fail with what fell short.

    Raises:
        SystemExit: The confinement fell short.
    """
    problems = asyncio.run(prove())
    if problems:
        raise SystemExit("\n".join(problems))
    sys.stdout.write("checks are confined by the user-switch sandbox\n")


if __name__ == "__main__":
    main()
