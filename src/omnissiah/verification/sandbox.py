"""Confinement for verification checks, which run code an agent wrote.

Every check gets a throwaway directory holding its HOME, TMPDIR and caches, removed when
it ends, so it never sees the operator's real HOME. A `Sandbox` then wraps the command so
the operating system enforces the rest:

- `SeatbeltSandbox` (macOS, `sandbox-exec`) denies every network operation, DNS lookups
  and keychain services, denies reading file contents under the real HOME except the
  toolchain, and denies writes outside the worktree and the throwaway directory.
- `BubblewrapSandbox` (Linux, `bwrap`) runs the check in fresh namespaces with no network
  interface, a read-only root, an empty HOME with the toolchain mounted back read-only,
  and writes only to the worktree and the throwaway directory.
- `UserSwitchSandbox` (Linux, `sudo`) is the fallback where `bwrap` cannot confine, as on
  Fargate, which grants no user namespaces: the check runs as a dedicated unprivileged
  user that cannot read the operator's HOME, the session files under it, or another
  user's process environment, which is where the task's credentials endpoint lives, and
  under a seccomp filter (`no_network`) that refuses it every Internet socket.

Both keep the worktree's `.git`, and the git directories it points at, read-only, so a
check cannot rewrite the git state Omnissiah later acts on. Credential paths are denied
last, so no allowed path can expose them. Every check's environment is scrubbed of the
AWS and ECS credential variables, whichever sandbox runs it. When no sandbox works on a host,
`UnavailableSandbox` makes the verifier refuse every check, closing the gate.
`UnconfinedSandbox` is the explicit degraded mode: scrubbed environment and throwaway
HOME, but no operating-system confinement.
"""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

logger = logging.getLogger(__name__)

CREDENTIAL_PATHS: Final = (
    ".aws",
    ".azure",
    ".claude",
    ".claude.json",
    ".config/gcloud",
    ".config/gh",
    ".config/op",
    ".docker",
    ".git-credentials",
    ".gnupg",
    ".granted",
    ".kube",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".ssh",
    ".terraform.d",
    "Library/Keychains",
)
UV_DATA_DIR: Final = ".local/share/uv"
DENIED_SERVICES: Final = (
    "com.apple.SecurityServer",
    "com.apple.dnssd.service",
    "com.apple.securityd",
    "com.apple.securityd.xpc",
)
DEVICE_WRITES: Final = ("/dev/null", "/dev/tty", "/dev/dtracehelper")
PROBE_TIMEOUT_SECONDS: Final = 30
PROBE_OUTPUT_CHARS: Final = 500
LAYOUT_PREFIX: Final = "omnissiah-check-"
SYSTEM_TMP: Final = "/tmp"  # noqa: S108 # nosec B108
CHECK_USER: Final = "omnissiah-check"
SCRUBBED_ENV_PREFIXES: Final = ("AWS_", "ECS_")
SCRUBBED_ENV_NAMES: Final = frozenset(
    {
        "AWS_CONTAINER_AUTHORIZATION_TOKEN",
        "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE",
        "AWS_CONTAINER_CREDENTIALS_FULL_URI",
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
        "ECS_CONTAINER_METADATA_URI",
        "ECS_CONTAINER_METADATA_URI_V4",
    }
)
SHARED_DIR_BITS: Final = 0o2070
SHARED_FILE_BITS: Final = 0o060
READ_ONLY_DIR_BITS: Final = 0o050
READ_ONLY_FILE_BITS: Final = 0o040
GROUP_WRITE: Final = 0o020
OWNER_EXECUTE: Final = 0o100
GROUP_EXECUTE: Final = 0o010
NETWORK_BLOCK_PROGRAM: Final = Path(__file__).with_name("no_network.py")
REAP_PROGRAM: Final = (
    "import os, signal\n"
    "try:\n"
    "    os.kill(-1, signal.SIGKILL)\n"
    "except ProcessLookupError:\n"
    "    pass\n"
)


@dataclass(frozen=True, slots=True)
class SandboxLayout:
    """The throwaway directories one check run uses in place of the operator's own.

    Attributes:
        root: The directory holding the rest; removing it removes the run's state.
        home: The check's HOME.
        tmp: The check's TMPDIR.
        cache: The check's cache directory.
    """

    root: Path
    home: Path
    tmp: Path
    cache: Path

    @classmethod
    def create(cls) -> SandboxLayout:
        """Create a fresh layout in the system temporary directory.

        Returns:
            The layout, with every directory created and private to the user.
        """
        root = Path(tempfile.mkdtemp(prefix=LAYOUT_PREFIX)).resolve()
        layout = cls(root, root / "home", root / "tmp", root / "cache")
        for directory in (layout.home, layout.tmp, layout.cache):
            directory.mkdir(mode=0o700)
        return layout

    def remove(self) -> None:
        """Delete the layout and everything the check left in it."""
        shutil.rmtree(self.root, ignore_errors=True)

    def environment(self) -> dict[str, str]:
        """Build the variables that point a check at this layout.

        Returns:
            The variables, which replace any of the same name from elsewhere.
        """
        home = str(self.home)
        return {
            "HOME": home,
            "TMPDIR": str(self.tmp),
            "TMP": str(self.tmp),
            "TEMP": str(self.tmp),
            "XDG_CACHE_HOME": str(self.cache),
            "XDG_CONFIG_HOME": f"{home}/.config",
            "XDG_DATA_HOME": f"{home}/.local/share",
            "XDG_STATE_HOME": f"{home}/.local/state",
            "UV_CACHE_DIR": str(self.cache / "uv"),
            "UV_OFFLINE": "1",
            "UV_PYTHON_DOWNLOADS": "never",
            "PIP_NO_INDEX": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
        }


@dataclass(frozen=True, slots=True)
class SandboxPolicy:
    """What a confined check may read, and what it may never read.

    Attributes:
        home: The operator's real HOME, hidden from the check.
        read_paths: Paths under HOME the check may still read, such as the toolchain.
        denied_paths: Paths the check may never read, even inside an allowed path.
        toolchain_env: Variables that point tools at the toolchain under the real HOME.
    """

    home: Path
    read_paths: tuple[Path, ...] = ()
    denied_paths: tuple[Path, ...] = ()
    toolchain_env: Mapping[str, str] = field(default_factory=dict[str, str])

    @classmethod
    def from_environment(
        cls,
        environ: Mapping[str, str],
        *,
        read_paths: Iterable[Path] = (),
        denied_paths: Iterable[Path] = (),
    ) -> SandboxPolicy:
        """Derive a policy from the operator's environment and interpreter.

        The readable toolchain is the uv data directory, the `PATH` directories under
        HOME, and the interpreter running Omnissiah. The denied paths are the usual
        credential stores under HOME, plus any given.

        Args:
            environ: The operator's environment.
            read_paths: More paths the check may read, such as another toolchain.
            denied_paths: More paths the check may never read, such as the GitHub App
                private key file and the data directory.

        Returns:
            The policy.
        """
        home = Path(environ.get("HOME") or Path.home()).resolve()
        uv_python = environ.get("UV_PYTHON_INSTALL_DIR")
        candidates = [
            home / UV_DATA_DIR,
            *(Path(entry) for entry in environ.get("PATH", "").split(os.pathsep) if entry),
            Path(sys.prefix),
            Path(sys.base_prefix),
            *read_paths,
        ]
        if uv_python:
            candidates.append(Path(uv_python))
        readable = _unique(
            path for path in (_absolute(candidate) for candidate in candidates) if path
        )
        toolchain = {"UV_PYTHON_INSTALL_DIR": uv_python or str(home / UV_DATA_DIR / "python")}
        denied = _unique(
            path
            for path in (
                _absolute(candidate)
                for candidate in (*(home / name for name in CREDENTIAL_PATHS), *denied_paths)
            )
            if path
        )
        return cls(home, _under(readable, home), denied, toolchain)


class Sandbox(Protocol):
    """Wraps a check's command so the operating system confines it."""

    @property
    def name(self) -> str:
        """A short name for the mechanism, for evidence and logs."""
        ...

    async def unavailable(self) -> str | None:
        """Find out whether this sandbox works on this host.

        Returns:
            None if it works, otherwise why it cannot be used.
        """
        ...

    def wrap(
        self, command: Sequence[str], *, worktree: Path, directory: Path, layout: SandboxLayout
    ) -> tuple[str, ...]:
        """Build the command line that runs a check inside the sandbox.

        Args:
            command: The check's command, its program already an absolute path.
            worktree: The worktree root, which the check may read and write.
            directory: The directory inside the worktree to run in.
            layout: The run's throwaway directories, which the check may read and write.

        Returns:
            The program and arguments to execute.
        """
        ...

    def environment(self) -> Mapping[str, str]:
        """Variables the sandbox needs set for every check.

        Returns:
            The variables.
        """
        ...

    def prepare(self, worktree: Path, layout: SandboxLayout) -> None:
        """Make the worktree and the run's directories usable from inside the sandbox.

        Args:
            worktree: The worktree root.
            layout: The run's throwaway directories.

        Raises:
            OSError: The paths cannot be prepared.
        """
        ...

    def reap_command(self) -> tuple[str, ...]:
        """Build the command that kills whatever a check left running.

        Returns:
            The program and arguments, or an empty tuple where the verifier's own kill of
            the process group reaches everything the check started.
        """
        ...


class _Unshared:
    """For sandboxes whose checks run as the operator and need no preparation or reaping."""

    def prepare(self, worktree: Path, layout: SandboxLayout) -> None:
        """Leave the paths as they are.

        Args:
            worktree: Unused.
            layout: Unused.
        """
        del worktree, layout

    def reap_command(self) -> tuple[str, ...]:
        """Report that the verifier's own kill is enough.

        Returns:
            An empty tuple.
        """
        return ()


class _Probed(_Unshared):
    """Runs a wrapped no-op once and remembers whether the sandbox worked."""

    def __init__(self) -> None:
        """Start unprobed."""
        self._result: tuple[str | None] | None = None
        self._lock = asyncio.Lock()

    async def probe(self, sandbox: Sandbox) -> str | None:
        """Run `true` inside the sandbox, once per instance.

        Args:
            sandbox: The sandbox to try.

        Returns:
            None if `true` ran and exited zero, otherwise why it did not.
        """
        async with self._lock:
            if self._result is None:
                self._result = (await _try(sandbox),)
            return self._result[0]


class SeatbeltSandbox(_Probed):
    """Confines checks with macOS `sandbox-exec` and a generated Seatbelt profile.

    Attributes:
        policy: What the check may and may not read.
        executable: The `sandbox-exec` program.
    """

    def __init__(self, policy: SandboxPolicy, executable: str = "/usr/bin/sandbox-exec") -> None:
        """Create the sandbox.

        Args:
            policy: What the check may and may not read.
            executable: The `sandbox-exec` program.
        """
        super().__init__()
        self.policy = policy
        self.executable = executable

    @property
    def name(self) -> str:
        """The mechanism's name."""
        return "seatbelt"

    async def unavailable(self) -> str | None:
        """Probe `sandbox-exec` once.

        Returns:
            None if it confines a no-op, otherwise why not.
        """
        if shutil.which(self.executable) is None:
            return f"{self.executable} not found"
        return await self.probe(self)

    def environment(self) -> Mapping[str, str]:
        """Point tools at the toolchain under the real HOME.

        Returns:
            The variables.
        """
        return self.policy.toolchain_env

    def wrap(
        self, command: Sequence[str], *, worktree: Path, directory: Path, layout: SandboxLayout
    ) -> tuple[str, ...]:
        """Run the command under a profile built for this worktree and layout.

        Args:
            command: The check's command.
            worktree: The worktree root.
            directory: Unused: `sandbox-exec` keeps the working directory it is given.
            layout: The run's throwaway directories.

        Returns:
            The `sandbox-exec` command line.
        """
        del directory
        return (self.executable, "-p", self.profile(worktree, layout), *command)

    def profile(self, worktree: Path, layout: SandboxLayout) -> str:
        """Build the Seatbelt profile for one run.

        Later rules override earlier ones for the same operation, so the denials of
        git state and credential paths come after the writable paths.

        Args:
            worktree: The worktree root.
            layout: The run's throwaway directories.

        Returns:
            The profile source.
        """
        system_tmp = Path(tempfile.gettempdir()).resolve()
        readable = (*self.policy.read_paths, *_git_dirs(worktree), worktree, layout.root)
        writable = (worktree, layout.root)
        services = " ".join(f"(global-name {_quote(name)})" for name in DENIED_SERVICES)
        lines = [
            "(version 1)",
            "(allow default)",
            "(deny network*)",
            f"(deny mach-lookup {services})",
            f"(deny file-read-data {_subpaths((self.policy.home, system_tmp))})",
            f"(allow file-read-data {_subpaths(readable)})",
            '(deny file-write* (subpath "/"))',
            f"(allow file-write* {_subpaths(writable)} {_literals(DEVICE_WRITES)})",
            f"(deny file-write* {_subpaths(_git_state(worktree))})",
        ]
        if self.policy.denied_paths:
            denied = _subpaths(self.policy.denied_paths)
            lines += [f"(deny file-read-data {denied})", f"(deny file-write* {denied})"]
        return "\n".join(lines) + "\n"


class BubblewrapSandbox(_Probed):
    """Confines checks with Linux `bwrap` in fresh namespaces with no network.

    Attributes:
        policy: What the check may and may not read.
        executable: The `bwrap` program.
    """

    def __init__(self, policy: SandboxPolicy, executable: str = "bwrap") -> None:
        """Create the sandbox.

        Args:
            policy: What the check may and may not read.
            executable: The `bwrap` program, by name or path.
        """
        super().__init__()
        self.policy = policy
        self.executable = executable

    @property
    def name(self) -> str:
        """The mechanism's name."""
        return "bubblewrap"

    async def unavailable(self) -> str | None:
        """Probe `bwrap` once; it fails where unprivileged user namespaces are blocked.

        Returns:
            None if it confines a no-op, otherwise why not.
        """
        if shutil.which(self.executable) is None:
            return f"{self.executable} not found"
        return await self.probe(self)

    def environment(self) -> Mapping[str, str]:
        """Point tools at the toolchain under the real HOME.

        Returns:
            The variables.
        """
        return self.policy.toolchain_env

    def wrap(
        self, command: Sequence[str], *, worktree: Path, directory: Path, layout: SandboxLayout
    ) -> tuple[str, ...]:
        """Run the command in new namespaces with the real HOME replaced by an empty one.

        Mounts apply in order, so the read-only git state and the credential masks come
        after the writable binds.

        Args:
            command: The check's command.
            worktree: The worktree root.
            directory: The directory to start in.
            layout: The run's throwaway directories.

        Returns:
            The `bwrap` command line.
        """
        args = [
            self.executable,
            "--die-with-parent",
            "--new-session",
            "--unshare-all",
            "--ro-bind",
            "/",
            "/",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--tmpfs",
            SYSTEM_TMP,
            "--tmpfs",
            str(self.policy.home),
        ]
        for path in self.policy.read_paths:
            if path.exists():
                args += ["--ro-bind", str(path), str(path)]
        for path in (layout.root, worktree):
            args += ["--bind", str(path), str(path)]
        for path in _git_state(worktree):
            if path.exists():
                args += ["--ro-bind", str(path), str(path)]
        for path in self.policy.denied_paths:
            if path.is_dir():
                args += ["--tmpfs", str(path)]
            elif path.exists():
                args += ["--ro-bind", "/dev/null", str(path)]
        return (*args, "--chdir", str(directory), "--", *command)


class UserSwitchSandbox(_Probed):
    """Runs checks through `sudo` as a dedicated unprivileged user, where `bwrap` cannot.

    The turn image creates the user, puts it in the operator's group, and lets the
    operator run any command as it, and nothing else, without a password. The operator's
    HOME is mode 0700, so the check user cannot read it or the session files under it, and
    Linux shows a process's environment only to its own user, so the check cannot read the
    task's credentials endpoint token from the operator's processes. Its own environment is
    scrubbed of those variables by the verifier. The worktree and the run's directories are
    shared with it through the operator's group, and the worktree's git state only for
    reading. Every process it runs as the check user starts under the `no_network`
    seccomp filter, which refuses Internet sockets, so a check cannot send what it reads
    to any host; the probe runs through it too, so a host where the filter cannot be
    installed, or does not hold, fails the probe and closes the gate. Unlike `bwrap` this
    gives no read-only root, and since the verifier cannot signal another user's
    processes, it reaps them through `sudo` after every check, so only one check may run
    at a time per host.

    Attributes:
        policy: What the check may and may not read.
        user: The user checks run as.
        executable: The `sudo` program.
    """

    def __init__(
        self, policy: SandboxPolicy, user: str = CHECK_USER, executable: str = "sudo"
    ) -> None:
        """Create the sandbox.

        Args:
            policy: What the check may and may not read.
            user: The user checks run as.
            executable: The `sudo` program, by name or path.
        """
        super().__init__()
        self.policy = policy
        self.user = user
        self.executable = executable

    @property
    def name(self) -> str:
        """The mechanism's name."""
        return "user-switch"

    async def unavailable(self) -> str | None:
        """Probe `sudo` once; it fails where the user or the sudoers rule is missing.

        Returns:
            None if it runs a no-op as the check user, otherwise why not.
        """
        if shutil.which(self.executable) is None:
            return f"{self.executable} not found"
        return await self.probe(self)

    def environment(self) -> Mapping[str, str]:
        """Point tools at the toolchain, and let git read a worktree another user owns.

        Returns:
            The variables.
        """
        return {
            **self.policy.toolchain_env,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "safe.directory",
            "GIT_CONFIG_VALUE_0": "*",
        }

    def prepare(self, worktree: Path, layout: SandboxLayout) -> None:
        """Share the run's directories and the worktree with the check user's group.

        Args:
            worktree: The worktree root.
            layout: The run's throwaway directories.

        Raises:
            OSError: A path cannot be shared.
        """
        share_with_group(layout.root, ())
        share_with_group(worktree, _git_state(worktree))

    def wrap(
        self, command: Sequence[str], *, worktree: Path, directory: Path, layout: SandboxLayout
    ) -> tuple[str, ...]:
        """Run the command as the check user with no network, keeping the verifier's environment.

        Args:
            command: The check's command.
            worktree: Unused: `prepare` shared it.
            directory: Unused: `sudo` keeps the working directory it is given.
            layout: Unused: `prepare` shared it.

        Returns:
            The `sudo` command line.
        """
        del worktree, directory, layout
        return (
            self.executable,
            "--non-interactive",
            "--preserve-env",
            "--user",
            self.user,
            "--",
            *_without_network(command),
        )

    def reap_command(self) -> tuple[str, ...]:
        """Kill every process the check user has left, from a process running as it.

        The reaper runs under the network block too, so no check-user process is ever
        without it.

        Returns:
            The `sudo` command line.
        """
        return (
            self.executable,
            "--non-interactive",
            "--user",
            self.user,
            "--",
            *_without_network((sys.executable, "-I", "-c", REAP_PROGRAM)),
        )


class UnconfinedSandbox(_Unshared):
    """The degraded mode: a scrubbed environment and throwaway HOME, but no confinement.

    A check run this way can still read any file the operator can, and reach the network.
    Use it only where checks run on a host that holds no credentials.
    """

    @property
    def name(self) -> str:
        """The mechanism's name."""
        return "unconfined"

    async def unavailable(self) -> str | None:
        """Report that this mode always works.

        Returns:
            None.
        """
        return None

    def environment(self) -> Mapping[str, str]:
        """Set nothing extra.

        Returns:
            An empty mapping.
        """
        return {}

    def wrap(
        self, command: Sequence[str], *, worktree: Path, directory: Path, layout: SandboxLayout
    ) -> tuple[str, ...]:
        """Return the command unchanged.

        Args:
            command: The check's command.
            worktree: Unused.
            directory: Unused.
            layout: Unused.

        Returns:
            The command.
        """
        del worktree, directory, layout
        return tuple(command)


@dataclass(frozen=True, slots=True)
class UnavailableSandbox(_Unshared):
    """Stands in where no sandbox works, so every check is refused.

    Attributes:
        reason: Why no sandbox is available.
    """

    reason: str

    @property
    def name(self) -> str:
        """The mechanism's name."""
        return "none"

    async def unavailable(self) -> str | None:
        """Report the reason.

        Returns:
            Why no sandbox is available.
        """
        return self.reason

    def environment(self) -> Mapping[str, str]:
        """Set nothing.

        Returns:
            An empty mapping.
        """
        return {}

    def wrap(
        self, command: Sequence[str], *, worktree: Path, directory: Path, layout: SandboxLayout
    ) -> tuple[str, ...]:
        """Refuse to build a command line.

        Args:
            command: Unused.
            worktree: Unused.
            directory: Unused.
            layout: Unused.

        Raises:
            RuntimeError: Always; callers check `unavailable` first.
        """
        del command, worktree, directory, layout
        raise RuntimeError(self.reason)


def default_sandbox(policy: SandboxPolicy, system: str | None = None) -> Sandbox:
    """Choose the sandbox for this host.

    Args:
        policy: What checks may and may not read.
        system: The operating system name, as `platform.system()` reports it. Defaults
            to this host's.

    Returns:
        Seatbelt on macOS, Bubblewrap on Linux, otherwise a sandbox that refuses.
    """
    name = platform.system() if system is None else system
    if name == "Darwin":
        return SeatbeltSandbox(policy)
    if name == "Linux":
        return BubblewrapSandbox(policy)
    return UnavailableSandbox(f"no check sandbox for {name}")


def linux_sandboxes(policy: SandboxPolicy) -> tuple[Sandbox, ...]:
    """List the sandboxes a Linux host can confine checks with, strongest first.

    Args:
        policy: What checks may and may not read.

    Returns:
        Bubblewrap, then the user-switch fallback.
    """
    return (BubblewrapSandbox(policy), UserSwitchSandbox(policy))


async def select_sandbox(candidates: Sequence[Sandbox]) -> Sandbox:
    """Pick the first candidate that works on this host.

    Args:
        candidates: The sandboxes to try, strongest first.

    Returns:
        The first candidate whose probe passes, otherwise a sandbox that refuses every
        check and names why each candidate failed.
    """
    reasons: list[str] = []
    for candidate in candidates:
        reason = await candidate.unavailable()
        if reason is None:
            return candidate
        logger.info(
            "check sandbox candidate unavailable",
            extra={"sandbox": candidate.name, "reason": reason},
        )
        reasons.append(f"{candidate.name}: {reason}")
    return UnavailableSandbox("; ".join(reasons) or "no check sandbox candidates")


def scrub_environment(environment: Mapping[str, str]) -> dict[str, str]:
    """Drop the variables that lead a check to the task's AWS credentials.

    Args:
        environment: The variables a check would get.

    Returns:
        The variables without any AWS or ECS ones, including the container credentials
        endpoint URIs and its authorization token.
    """
    return {
        name: value
        for name, value in environment.items()
        if name not in SCRUBBED_ENV_NAMES and not name.startswith(SCRUBBED_ENV_PREFIXES)
    }


def share_with_group(root: Path, read_only: Iterable[Path]) -> None:
    """Give the owner's group access to a tree, so a check user in that group can use it.

    Directories gain group read, write and search and the setgid bit, so what the check
    creates stays in the group; files gain group read and write, and group execute where
    the owner has it. Paths under `read_only` gain only read and search, and lose group
    write. Symbolic links and entries another user owns are left alone.

    Args:
        root: The tree to share.
        read_only: Paths inside the tree the group may read but never write.

    Raises:
        OSError: A path cannot be changed.
    """
    frozen = tuple(read_only)
    uid = os.getuid()
    _share_entry(root, uid, frozen)
    for directory, names, files in os.walk(root):
        parent = Path(directory)
        for name in (*names, *files):
            _share_entry(parent / name, uid, frozen)


def _share_entry(path: Path, uid: int, read_only: tuple[Path, ...]) -> None:
    """Give the owner's group access to one path.

    Args:
        path: The path.
        uid: The operator's user ID; paths owned by anyone else are skipped.
        read_only: Paths the group may read but never write.
    """
    status = path.lstat()
    if stat.S_ISLNK(status.st_mode) or status.st_uid != uid:
        return
    mode = stat.S_IMODE(status.st_mode)
    directory = stat.S_ISDIR(status.st_mode)
    if any(path.is_relative_to(base) for base in read_only):
        mode = (mode | (READ_ONLY_DIR_BITS if directory else READ_ONLY_FILE_BITS)) & ~GROUP_WRITE
    else:
        mode |= SHARED_DIR_BITS if directory else SHARED_FILE_BITS
    if not directory and mode & OWNER_EXECUTE:
        mode |= GROUP_EXECUTE
    path.chmod(mode)


async def _try(sandbox: Sandbox) -> str | None:
    """Run `true` inside a sandbox.

    Args:
        sandbox: The sandbox.

    Returns:
        None if it ran and exited zero, otherwise why it did not.
    """
    program = shutil.which("true")
    if program is None:
        return "cannot probe the sandbox: `true` not found"
    layout = await asyncio.to_thread(SandboxLayout.create)
    try:
        await asyncio.to_thread(sandbox.prepare, layout.root, layout)
        command = sandbox.wrap(
            (program,), worktree=layout.root, directory=layout.root, layout=layout
        )
        environment = scrub_environment(
            {"PATH": os.defpath, **sandbox.environment(), **layout.environment()}
        )
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=layout.root,
            env=environment,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            output, _ = await process.communicate()
    except (OSError, TimeoutError) as error:
        return f"{sandbox.name} probe failed: {error!r}"
    finally:
        await asyncio.to_thread(layout.remove)
    if process.returncode != 0:
        detail = output.decode("utf-8", errors="replace").strip()[:PROBE_OUTPUT_CHARS]
        return f"{sandbox.name} probe exited {process.returncode}: {detail}"
    return None


def _without_network(command: Sequence[str]) -> tuple[str, ...]:
    """Prefix a command with the program that denies it Internet sockets.

    Args:
        command: The program, as an absolute path, and its arguments.

    Returns:
        The command line that runs it under the `no_network` seccomp filter.
    """
    return (sys.executable, "-I", str(NETWORK_BLOCK_PROGRAM), *command)


def _git_state(worktree: Path) -> tuple[Path, ...]:
    """List the git state a check may read but never write.

    Args:
        worktree: The worktree root.

    Returns:
        The worktree's `.git`, file or directory, whether or not it exists yet, then
        the git directories it points at.
    """
    return _unique((worktree.resolve() / ".git", *_git_dirs(worktree)))


def _git_dirs(worktree: Path) -> tuple[Path, ...]:
    """Find the git directories a linked worktree reads from outside itself.

    Args:
        worktree: The worktree root.

    Returns:
        The worktree's git directory and the repository's common directory, if `.git`
        is a link file; otherwise nothing.
    """
    marker = worktree / ".git"
    if not marker.is_file():
        return ()
    text = marker.read_text(encoding="utf-8", errors="replace").strip()
    if not text.startswith("gitdir:"):
        return ()
    gitdir = (worktree / text.removeprefix("gitdir:").strip()).resolve()
    common = gitdir / "commondir"
    if common.is_file():
        shared = (gitdir / common.read_text(encoding="utf-8").strip()).resolve()
        return (gitdir, shared)
    return (gitdir,)


def _absolute(path: Path) -> Path | None:
    """Resolve a path if it is absolute.

    Args:
        path: The path.

    Returns:
        The resolved path, or None for a relative one.
    """
    return path.resolve() if path.is_absolute() else None


def _unique(paths: Iterable[Path]) -> tuple[Path, ...]:
    """Drop repeated paths, keeping the first of each.

    Args:
        paths: The paths.

    Returns:
        The distinct paths, in order.
    """
    return tuple(dict.fromkeys(paths))


def _under(paths: Iterable[Path], home: Path) -> tuple[Path, ...]:
    """Keep the paths strictly inside HOME; the rest is readable anyway.

    Args:
        paths: The paths.
        home: The real HOME.

    Returns:
        The paths inside HOME, never HOME itself.
    """
    return tuple(path for path in paths if path != home and path.is_relative_to(home))


def _quote(text: str) -> str:
    """Quote a string for a Seatbelt profile.

    Args:
        text: The string.

    Returns:
        The string as a profile literal.
    """
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _subpaths(paths: Iterable[Path]) -> str:
    """Build Seatbelt `subpath` filters.

    Args:
        paths: The directories.

    Returns:
        The filters, space-separated.
    """
    return " ".join(f"(subpath {_quote(str(path))})" for path in paths)


def _literals(paths: Iterable[str]) -> str:
    """Build Seatbelt `literal` filters.

    Args:
        paths: The exact paths.

    Returns:
        The filters, space-separated.
    """
    return " ".join(f"(literal {_quote(path)})" for path in paths)
