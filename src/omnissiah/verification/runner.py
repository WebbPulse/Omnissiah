"""The `Verifier` that runs each check as a subprocess in the SME's worktree.

Checks run one at a time, without a shell, in their own process group so that a timeout
kills everything the command started. The code under test is the SME's own change, so it
gets only an allowlisted environment scrubbed of AWS credential variables, a throwaway
HOME, and an operating-system sandbox
that keeps it from the operator's credentials and the network. When the sandbox cannot be
set up, no check runs and every one is recorded as an error, so the gate stays closed.
Output is kept bounded while it streams, then redacted and truncated before it becomes
evidence.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import signal
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

from omnissiah.core.verification import CheckEvidence, CheckStatus, VerificationRecord
from omnissiah.observability.redaction import redact_text
from omnissiah.verification.sandbox import (
    SandboxLayout,
    SandboxPolicy,
    default_sandbox,
    scrub_environment,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from omnissiah.core.manifest import VerificationCheck
    from omnissiah.observability.redaction import Redactor
    from omnissiah.verification.sandbox import Sandbox

DEFAULT_ENV_ALLOWLIST: Final = frozenset(
    {
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "PATH",
        "TERM",
    }
)
DEFAULT_MAX_OUTPUT_CHARS: Final = 4000
CAPTURE_FACTOR: Final = 4
READ_CHUNK_BYTES: Final = 65536
OMISSION: Final = "\n[... {} omitted ...]\n"


class _Capture:
    """Keeps the start and end of a stream, and counts what falls between them."""

    def __init__(self, limit: int) -> None:
        """Create an empty capture.

        Args:
            limit: How many bytes to keep from each end.
        """
        self.limit = limit
        self.head = bytearray()
        self.tail = bytearray()
        self.dropped = 0

    def feed(self, chunk: bytes) -> None:
        """Add the next chunk of the stream.

        Args:
            chunk: The bytes read.
        """
        room = self.limit - len(self.head)
        if room > 0:
            self.head += chunk[:room]
            chunk = chunk[room:]
        self.tail += chunk
        excess = len(self.tail) - self.limit
        if excess > 0:
            del self.tail[:excess]
            self.dropped += excess

    def text(self) -> str:
        """Decode what was kept.

        Returns:
            The kept bytes as text, with a marker where bytes were dropped.
        """
        head = self.head.decode("utf-8", errors="replace")
        tail = self.tail.decode("utf-8", errors="replace")
        if self.dropped:
            return head + OMISSION.format(f"{self.dropped} bytes") + tail
        return head + tail


@dataclass(frozen=True, slots=True)
class _Outcome:
    """How a check run ended, before redaction and truncation.

    Attributes:
        status: How it ended.
        exit_code: Its exit status, if it exited.
        duration: How long it took, in seconds.
        output: What it printed, or why it could not start.
        dropped: Whether output was already dropped while it streamed.
    """

    status: CheckStatus
    exit_code: int | None
    duration: float
    output: str
    dropped: bool = False


class SubprocessVerifier:
    """Runs checks as local subprocesses.

    Attributes:
        max_output_chars: The most output characters kept per check.
    """

    def __init__(  # noqa: PLR0913
        self,
        *,
        max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
        env_allowlist: Iterable[str] = DEFAULT_ENV_ALLOWLIST,
        extra_env: Mapping[str, str] | None = None,
        environ: Mapping[str, str] | None = None,
        redactor: Redactor | None = None,
        sandbox: Sandbox | None = None,
    ) -> None:
        """Create a verifier.

        Args:
            max_output_chars: The most output characters kept per check. Longer output
                keeps its start and end.
            env_allowlist: The variables passed through from `environ`.
            extra_env: Variables set for every check, after the allowlisted ones.
            environ: The environment to pass variables through from. Defaults to the
                process environment.
            redactor: Exact secret values to mask in output, besides the known shapes.
            sandbox: Confines each check. Defaults to this host's sandbox under a policy
                derived from `environ`; where none works, every check is refused.
        """
        self.max_output_chars = max_output_chars
        source = os.environ if environ is None else environ
        allowed = frozenset(env_allowlist)
        self._env = {name: value for name, value in source.items() if name in allowed}
        self._env.update(extra_env or {})
        self._redactor = redactor
        self._sandbox = sandbox or default_sandbox(SandboxPolicy.from_environment(source))

    async def verify(
        self, checks: Sequence[VerificationCheck], worktree: Path, sha: str
    ) -> VerificationRecord:
        """Run each check in turn and record what it produced.

        Args:
            checks: The checks to run.
            worktree: The root of the worktree to run them in.
            sha: The commit checked out in the worktree.

        Returns:
            One piece of evidence per check, in the order given.
        """
        evidence: list[CheckEvidence] = []
        refusal = await self._sandbox.unavailable() if checks else None
        for check in checks:
            if refusal is not None:
                reason = f"sandbox unavailable, check not run: {refusal}"
                evidence.append(
                    self._evidence(check, _Outcome(CheckStatus.ERROR, None, 0.0, reason))
                )
                continue
            outcome = await self._run(check, worktree)
            evidence.append(self._evidence(check, outcome))
        return VerificationRecord(sha=sha, evidence=tuple(evidence))

    async def _run(self, check: VerificationCheck, worktree: Path) -> _Outcome:
        """Run one check.

        Args:
            check: The check.
            worktree: The worktree root.

        Returns:
            How it ended. A command that cannot start, or whose directory is missing or
            outside the worktree, ends with status `ERROR`.
        """
        directory = await asyncio.to_thread(_directory, worktree, check.cwd)
        if isinstance(directory, str):
            return _Outcome(CheckStatus.ERROR, None, 0.0, directory)
        program = _program(check.command[0], directory, self._env.get("PATH", os.defpath))
        if program is None:
            reason = f"cannot start: {check.command[0]!r} is not an executable program"
            return _Outcome(CheckStatus.ERROR, None, 0.0, reason)
        root = await asyncio.to_thread(worktree.resolve)
        layout = await asyncio.to_thread(SandboxLayout.create)
        try:
            try:
                await asyncio.to_thread(self._sandbox.prepare, root, layout)
            except OSError as error:
                return _Outcome(CheckStatus.ERROR, None, 0.0, f"cannot prepare: {error}")
            return await self._confined(
                (program, *check.command[1:]), check, root, directory, layout
            )
        finally:
            await _reap(self._sandbox.reap_command())
            await asyncio.to_thread(layout.remove)

    async def _confined(
        self,
        command: tuple[str, ...],
        check: VerificationCheck,
        worktree: Path,
        directory: Path,
        layout: SandboxLayout,
    ) -> _Outcome:
        """Run one check's command inside the sandbox.

        Args:
            command: The command, its program resolved to an absolute path.
            check: The check, for its timeout.
            worktree: The resolved worktree root.
            directory: The directory to run in.
            layout: The run's throwaway directories.

        Returns:
            How it ended.
        """
        argv = self._sandbox.wrap(command, worktree=worktree, directory=directory, layout=layout)
        environment = scrub_environment(
            {**self._env, **self._sandbox.environment(), **layout.environment()}
        )
        started = time.monotonic()
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=directory,
                env=environment,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as error:
            return _Outcome(
                CheckStatus.ERROR, None, time.monotonic() - started, f"cannot start: {error}"
            )
        capture = _Capture(self.max_output_chars * CAPTURE_FACTOR)
        try:
            async with asyncio.timeout(check.timeout_seconds):
                await _drain(process, capture)
                exit_code = await process.wait()
        except TimeoutError:
            await _kill(process)
            status, exit_code = CheckStatus.TIMED_OUT, None
        else:
            status = CheckStatus.PASSED if exit_code == 0 else CheckStatus.FAILED
        return _Outcome(
            status,
            exit_code,
            time.monotonic() - started,
            capture.text(),
            dropped=capture.dropped > 0,
        )

    def _evidence(self, check: VerificationCheck, outcome: _Outcome) -> CheckEvidence:
        """Build evidence with the command and output redacted and the output truncated.

        Args:
            check: The check that ran.
            outcome: How it ended.

        Returns:
            The evidence.
        """
        cleaned = redact_text(outcome.output, self._redactor)
        truncated = outcome.dropped
        if len(cleaned) > self.max_output_chars:
            keep = self.max_output_chars // 2
            omitted = len(cleaned) - 2 * keep
            cleaned = cleaned[:keep] + OMISSION.format(f"{omitted} characters") + cleaned[-keep:]
            truncated = True
        return CheckEvidence(
            name=check.name,
            command=tuple(redact_text(part, self._redactor) for part in check.command),
            cwd=check.cwd,
            status=outcome.status,
            exit_code=outcome.exit_code,
            duration_seconds=max(outcome.duration, 0.0),
            output=cleaned,
            output_truncated=truncated,
        )


def _program(name: str, directory: Path, search_path: str) -> str | None:
    """Resolve a check's program to an absolute path before it is sandboxed.

    Args:
        name: The program as the check declares it.
        directory: The check's directory, for a program given as a relative path.
        search_path: The `PATH` to search for a bare name.

    Returns:
        The program's absolute path, or None if it is not an executable file.
    """
    if os.sep in name:
        candidate = directory / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        return None
    found = shutil.which(name, path=search_path)
    return str(Path(found).absolute()) if found else None


def _directory(worktree: Path, cwd: str) -> Path | str:
    """Resolve a check's directory inside the worktree.

    Args:
        worktree: The worktree root.
        cwd: The repository-relative directory, or an empty string for the root.

    Returns:
        The resolved directory, or why it cannot be used.
    """
    root = worktree.resolve()
    directory = (root / cwd).resolve()
    if not directory.is_relative_to(root):
        return f"cwd {cwd!r} leaves the worktree"
    if not directory.is_dir():
        return f"cwd {cwd!r} is not a directory in the worktree"
    return directory


async def _drain(process: asyncio.subprocess.Process, capture: _Capture) -> None:
    """Read a process's output to the end into a capture.

    Args:
        process: The process, started with stdout piped.
        capture: Where to keep the output.
    """
    stream = process.stdout
    if stream is None:
        return
    while chunk := await stream.read(READ_CHUNK_BYTES):
        capture.feed(chunk)


async def _reap(command: Sequence[str]) -> None:
    """Run a sandbox's reap command, if it has one, and ignore how it ends.

    Args:
        command: The command, or an empty sequence for none.
    """
    if not command:
        return
    with contextlib.suppress(OSError):
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await process.wait()


async def _kill(process: asyncio.subprocess.Process) -> None:
    """Kill a process's whole process group and reap it.

    Args:
        process: The process, started in its own session.
    """
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    await process.wait()
