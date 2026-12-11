"""Run `omnissiah up --unattended` as a per-user service under launchd or systemd.

`service_definition` renders the definition; `install` writes it and loads it, and
`uninstall` unloads it and deletes it. Both take a `CommandRunner`, so tests check the
files and the commands without touching the host's service manager.

- macOS: a launchd agent at `~/Library/LaunchAgents/<label>.plist`, loaded into the
  user's GUI domain, so it can reach the login keychain. `RunAtLoad` starts it at login
  (automatic login makes that every boot), `KeepAlive` restarts it whenever it exits,
  and `ThrottleInterval` spaces restarts by the restart interval.
- Linux: a systemd user unit at `~/.config/systemd/user/<label>.service`, enabled for
  `default.target`. `Restart=always` with `RestartSec` restarts it whenever it exits, and
  no start limit applies. `loginctl enable-linger` starts it at boot without a login.

The watchdog in `omnissiah.local.watchdog` ends a hung process, which the service
manager then restarts like any other exit.
"""

from __future__ import annotations

import os
import plistlib
import shlex
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

DEFAULT_LABEL = "omnissiah"
DEFAULT_RESTART_SECONDS = 10
STOP_TIMEOUT_SECONDS = 150
LOG_NAME = "service.log"
CARRIED_VARIABLES = ("PATH", "HOME", "LANG")
SYSTEMD_COMMAND_SPECIALS = str.maketrans({"\\": "\\\\", '"': '\\"', "%": "%%", "$": "$$"})
SYSTEMD_VALUE_SPECIALS = str.maketrans({"\\": "\\\\", '"': '\\"', "%": "%%"})
SYSTEMD_PATH_SPECIALS = str.maketrans({"%": "%%"})


class ServiceManager(StrEnum):
    """Which service manager runs the service."""

    LAUNCHD = "launchd"
    SYSTEMD = "systemd"


@dataclass(frozen=True, slots=True)
class ServiceSpec:
    """What the service runs and how.

    Attributes:
        executable: The absolute path of the `omnissiah` program.
        config: The config file `up` reads, or None for the default.
        data_dir: The local-mode data directory, where the service log goes.
        home: The user's home directory.
        uid: The user's ID, for launchd's GUI domain.
        label: The launchd label and systemd unit name.
        restart_seconds: How long the manager waits before restarting an exited process.
        environment: Variables the service runs with, such as `PATH`.
    """

    executable: Path
    config: Path | None
    data_dir: Path
    home: Path
    uid: int
    label: str = DEFAULT_LABEL
    restart_seconds: int = DEFAULT_RESTART_SECONDS
    environment: Mapping[str, str] = field(default_factory=dict[str, str])

    def __post_init__(self) -> None:
        """Validate the spec.

        Raises:
            ValueError: If a path is relative, the label is unsafe as a file name or the
                restart interval is not positive.
        """
        paths = [self.executable, self.data_dir, self.home]
        if self.config is not None:
            paths.append(self.config)
        for path in paths:
            if not path.is_absolute():
                msg = f"service paths must be absolute: {path}"
                raise ValueError(msg)
        if not self.label or not all(char.isalnum() or char in "._-" for char in self.label):
            msg = f"service label must be letters, digits, '.', '_' or '-': {self.label!r}"
            raise ValueError(msg)
        if self.restart_seconds < 1:
            msg = "restart interval must be at least one second"
            raise ValueError(msg)

    @property
    def argv(self) -> list[str]:
        """The command the service runs."""
        command = [str(self.executable), "up", "--unattended"]
        if self.config is not None:
            command += ["--config", str(self.config)]
        return command

    @property
    def log_path(self) -> Path:
        """Where the service's stdout and stderr go."""
        return self.data_dir / LOG_NAME


def carried_environment(environ: Mapping[str, str]) -> dict[str, str]:
    """Pick the variables a service needs from the installing shell, never a secret.

    Args:
        environ: The installing process's environment.

    Returns:
        `PATH`, `HOME` and `LANG` where set, so git, node and the Claude CLI resolve as
        they do interactively.
    """
    return {name: environ[name] for name in CARRIED_VARIABLES if environ.get(name)}


def definition_path(manager: ServiceManager, spec: ServiceSpec) -> Path:
    """Locate where a manager reads the service definition from.

    Args:
        manager: The service manager.
        spec: The service.

    Returns:
        The definition's path under the user's home.
    """
    if manager is ServiceManager.LAUNCHD:
        return spec.home / "Library" / "LaunchAgents" / f"{spec.label}.plist"
    return spec.home / ".config" / "systemd" / "user" / f"{spec.label}.service"


def launchd_plist(spec: ServiceSpec) -> str:
    """Render the launchd agent.

    Args:
        spec: The service.

    Returns:
        The property list, as XML.
    """
    document: dict[str, object] = {
        "Label": spec.label,
        "ProgramArguments": spec.argv,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": spec.restart_seconds,
        "ExitTimeOut": STOP_TIMEOUT_SECONDS,
        "ProcessType": "Background",
        "WorkingDirectory": str(spec.data_dir),
        "StandardOutPath": str(spec.log_path),
        "StandardErrorPath": str(spec.log_path),
        "EnvironmentVariables": dict(spec.environment),
    }
    return plistlib.dumps(document, sort_keys=True).decode()


def _systemd_word(value: str) -> str:
    """Quote one `ExecStart=` word, which systemd expands specifiers and variables in.

    Args:
        value: The word.

    Returns:
        The word in double quotes, with specifiers and variables escaped.
    """
    return f'"{value.translate(SYSTEMD_COMMAND_SPECIALS)}"'


def _systemd_assignment(name: str, value: str) -> str:
    """Quote one `Environment=` assignment, which systemd expands specifiers in but not variables.

    Args:
        name: The variable.
        value: Its value.

    Returns:
        The assignment in double quotes, with specifiers escaped.
    """
    return f'"{name}={value.translate(SYSTEMD_VALUE_SPECIALS)}"'


def _systemd_path(path: Path) -> str:
    """Write a path for a setting systemd reads unquoted, escaping its specifiers.

    Args:
        path: The path.

    Returns:
        The path with each `%` doubled.
    """
    return str(path).translate(SYSTEMD_PATH_SPECIALS)


def systemd_unit(spec: ServiceSpec) -> str:
    """Render the systemd user unit.

    Args:
        spec: The service.

    Returns:
        The unit file.
    """
    environment = [
        f"Environment={_systemd_assignment(name, value)}"
        for name, value in sorted(spec.environment.items())
    ]
    lines = [
        "[Unit]",
        "Description=Omnissiah local mode",
        "StartLimitIntervalSec=0",
        "",
        "[Service]",
        "Type=simple",
        f"ExecStart={' '.join(_systemd_word(word) for word in spec.argv)}",
        f"WorkingDirectory={_systemd_path(spec.data_dir)}",
        *environment,
        "Restart=always",
        f"RestartSec={spec.restart_seconds}",
        "KillSignal=SIGTERM",
        f"TimeoutStopSec={STOP_TIMEOUT_SECONDS}",
        f"StandardOutput=append:{_systemd_path(spec.log_path)}",
        f"StandardError=append:{_systemd_path(spec.log_path)}",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def service_definition(manager: ServiceManager, spec: ServiceSpec) -> str:
    """Render the service definition for a manager.

    Args:
        manager: The service manager.
        spec: The service.

    Returns:
        The definition file's text.
    """
    if manager is ServiceManager.LAUNCHD:
        return launchd_plist(spec)
    return systemd_unit(spec)


def manager_for(system: str) -> ServiceManager:
    """Pick the service manager for an operating system.

    Args:
        system: The operating system's name, as `platform.system` gives it.

    Returns:
        launchd on macOS, systemd on Linux.

    Raises:
        ValueError: On any other system.
    """
    if system == "Darwin":
        return ServiceManager.LAUNCHD
    if system == "Linux":
        return ServiceManager.SYSTEMD
    msg = f"no supported service manager on {system}; run `omnissiah up` under your own"
    raise ValueError(msg)


class ServiceCommandError(Exception):
    """A service manager command failed.

    Attributes:
        command: The command, as a shell would show it.
        returncode: Its exit status.
        detail: The first line it wrote to stderr.
    """

    def __init__(self, command: str, returncode: int, detail: str) -> None:
        """Create the error.

        Args:
            command: The command, as a shell would show it.
            returncode: Its exit status.
            detail: The first line it wrote to stderr.
        """
        super().__init__(f"`{command}` failed (exit {returncode}): {detail}")
        self.command = command
        self.returncode = returncode
        self.detail = detail


type ServiceRunner = Callable[[Sequence[str]], tuple[int, str]]


def _activate_commands(manager: ServiceManager, spec: ServiceSpec, path: Path) -> list[list[str]]:
    """List the commands that load an installed definition and start it.

    Args:
        manager: The service manager.
        spec: The service.
        path: The written definition.

    Returns:
        The commands, in order.
    """
    if manager is ServiceManager.LAUNCHD:
        return [["launchctl", "bootstrap", f"gui/{spec.uid}", str(path)]]
    unit = f"{spec.label}.service"
    return [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", unit],
    ]


def _deactivate_commands(manager: ServiceManager, spec: ServiceSpec) -> list[list[str]]:
    """List the commands that stop the service and unload it.

    Args:
        manager: The service manager.
        spec: The service.

    Returns:
        The commands, in order.
    """
    if manager is ServiceManager.LAUNCHD:
        return [["launchctl", "bootout", f"gui/{spec.uid}/{spec.label}"]]
    return [["systemctl", "--user", "disable", "--now", f"{spec.label}.service"]]


def _run_all(runner: ServiceRunner, commands: Sequence[Sequence[str]]) -> None:
    """Run commands in order, stopping at the first failure.

    Args:
        runner: Runs one command, returning its exit status and stderr.
        commands: The commands.

    Raises:
        ServiceCommandError: If a command fails.
    """
    for command in commands:
        status, stderr = runner(command)
        if status != 0:
            first = next((line for line in stderr.splitlines() if line.strip()), "no output")
            raise ServiceCommandError(shlex.join(command), status, first.strip())


def install(manager: ServiceManager, spec: ServiceSpec, runner: ServiceRunner) -> Path:
    """Write the service definition, replacing any earlier one, and start the service.

    An earlier install of the same label is stopped first; that stop may fail when
    nothing was loaded.

    Args:
        manager: The service manager.
        spec: The service.
        runner: Runs one command, returning its exit status and stderr.

    Returns:
        The definition's path.
    """
    path = definition_path(manager, spec)
    if path.exists():
        for command in _deactivate_commands(manager, spec):
            runner(command)
    path.parent.mkdir(parents=True, exist_ok=True)
    spec.data_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(service_definition(manager, spec), encoding="utf-8")
    _run_all(runner, _activate_commands(manager, spec, path))
    return path


def uninstall(manager: ServiceManager, spec: ServiceSpec, runner: ServiceRunner) -> Path | None:
    """Stop the service and delete its definition.

    Args:
        manager: The service manager.
        spec: The service; only its label, home and uid matter.
        runner: Runs one command, returning its exit status and stderr.

    Returns:
        The deleted definition's path, or None if none was installed.
    """
    path = definition_path(manager, spec)
    if not path.exists():
        return None
    for command in _deactivate_commands(manager, spec):
        runner(command)
    path.unlink()
    if manager is ServiceManager.SYSTEMD:
        runner(["systemctl", "--user", "daemon-reload"])
    return path


def current_uid() -> int:
    """Read this user's ID.

    Returns:
        The real user ID.
    """
    return os.getuid()
