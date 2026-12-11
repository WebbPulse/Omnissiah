"""The `omnissiah service` commands, which install `up` as a launchd or systemd service."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess  # nosec B404
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

from omnissiah.cli.config import CONFIG_OPTION_HELP
from omnissiah.local.config import ConfigError, load_config
from omnissiah.local.service import (
    DEFAULT_LABEL,
    DEFAULT_RESTART_SECONDS,
    ServiceCommandError,
    ServiceManager,
    ServiceSpec,
    carried_environment,
    current_uid,
    install,
    manager_for,
    service_definition,
    uninstall,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

SERVICE_HELP = (
    "Run `omnissiah up --unattended` as a per-user service that starts at login (or boot), "
    "restarts whenever it exits and is restarted by its watchdog when it hangs."
)
INSTALL_HELP = (
    "Write the launchd agent (macOS) or systemd user unit (Linux) for `up --unattended` and "
    "start it. Reinstalling replaces the earlier definition."
)
UNINSTALL_HELP = "Stop the service and delete its launchd agent or systemd user unit."
LABEL_HELP = "The launchd label and systemd unit name."
RESTART_HELP = "Seconds the service manager waits before restarting an exited process."
EXECUTABLE_HELP = "The `omnissiah` program the service runs; defaults to the one on PATH."
MANAGER_HELP = "The service manager; defaults to launchd on macOS and systemd on Linux."
PRINT_HELP = "Print the definition without writing or starting anything."

service_app = typer.Typer(name="service", no_args_is_help=True, add_completion=False)

ConfigOption = Annotated[Path | None, typer.Option("--config", "-c", help=CONFIG_OPTION_HELP)]
LabelOption = Annotated[str, typer.Option("--label", help=LABEL_HELP)]
ManagerOption = Annotated[ServiceManager | None, typer.Option("--manager", help=MANAGER_HELP)]


def run_service_command(argv: Sequence[str]) -> tuple[int, str]:
    """Run a service manager command.

    Args:
        argv: The command.

    Returns:
        Its exit status and stderr.
    """
    completed = subprocess.run(  # noqa: S603  # nosec B603
        list(argv), stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False
    )
    return completed.returncode, completed.stderr


def _fail(message: str) -> typer.Exit:
    """Print an error and build the exit for it.

    Args:
        message: The one-line error.

    Returns:
        The exit with code 1.
    """
    typer.echo(f"error: {message}", err=True)
    return typer.Exit(code=1)


def _manager(chosen: ServiceManager | None) -> ServiceManager:
    """Pick the service manager.

    Args:
        chosen: The one asked for, if any.

    Returns:
        The manager.

    Raises:
        typer.Exit: With code 1 on a system with no supported manager.
    """
    if chosen is not None:
        return chosen
    try:
        return manager_for(platform.system())
    except ValueError as error:
        raise _fail(str(error)) from None


def _executable(given: Path | None) -> Path:
    """Find the `omnissiah` program the service runs.

    Args:
        given: The one asked for, if any.

    Returns:
        Its absolute path.

    Raises:
        typer.Exit: With code 1 if none is found.
    """
    if given is not None:
        return given.expanduser().resolve()
    found = shutil.which("omnissiah") or shutil.which(
        "omnissiah", path=str(Path(sys.executable).parent)
    )
    if found is None:
        msg = "cannot find the omnissiah program on PATH; pass --executable"
        raise _fail(msg)
    return Path(found).resolve()


def _spec(
    config: Path | None, label: str, restart_seconds: int, executable: Path | None
) -> ServiceSpec:
    """Build the service spec from the CLI options and the loaded config.

    Args:
        config: The config file, if not the default.
        label: The service label.
        restart_seconds: The restart interval.
        executable: The program, if not the one on PATH.

    Returns:
        The spec.

    Raises:
        typer.Exit: With code 1 if the config is invalid or the spec is.
    """
    try:
        loaded = load_config(config, os.environ)
    except ConfigError as error:
        raise _fail("; ".join(error.problems)) from None
    try:
        return ServiceSpec(
            executable=_executable(executable),
            config=None if config is None else config.expanduser().resolve(),
            data_dir=loaded.data_dir.resolve(),
            home=Path.home(),
            uid=current_uid(),
            label=label,
            restart_seconds=restart_seconds,
            environment=carried_environment(os.environ),
        )
    except ValueError as error:
        raise _fail(str(error)) from None


@service_app.command(name="install", help=INSTALL_HELP)
def install_command(  # noqa: PLR0913
    *,
    config: ConfigOption = None,
    label: LabelOption = DEFAULT_LABEL,
    restart_seconds: Annotated[
        int, typer.Option("--restart-seconds", min=1, help=RESTART_HELP)
    ] = DEFAULT_RESTART_SECONDS,
    executable: Annotated[Path | None, typer.Option("--executable", help=EXECUTABLE_HELP)] = None,
    manager: ManagerOption = None,
    print_only: Annotated[bool, typer.Option("--print", help=PRINT_HELP)] = False,
) -> None:
    """Install and start the service.

    Args:
        config: The config file, if not the default.
        label: The service label.
        restart_seconds: The restart interval.
        executable: The program, if not the one on PATH.
        manager: The service manager, if not this system's.
        print_only: Print the definition instead of installing it.

    Raises:
        typer.Exit: With code 1 if the service cannot be installed.
    """
    chosen = _manager(manager)
    spec = _spec(config, label, restart_seconds, executable)
    if print_only:
        typer.echo(service_definition(chosen, spec), nl=False)
        return
    try:
        path = install(chosen, spec, run_service_command)
    except ServiceCommandError as error:
        raise _fail(str(error)) from None
    typer.echo(f"installed {chosen.value} service {spec.label} at {path}")
    typer.echo(f"log: {spec.log_path}")
    if chosen is ServiceManager.SYSTEMD:
        typer.echo("to start it at boot without a login, run: loginctl enable-linger")
    else:
        typer.echo("it starts at login; enable automatic login to start it after a reboot")


@service_app.command(name="uninstall", help=UNINSTALL_HELP)
def uninstall_command(*, label: LabelOption = DEFAULT_LABEL, manager: ManagerOption = None) -> None:
    """Stop and remove the service.

    Args:
        label: The service label.
        manager: The service manager, if not this system's.

    Raises:
        typer.Exit: With code 1 if the label is invalid.
    """
    chosen = _manager(manager)
    home = Path.home()
    try:
        spec = ServiceSpec(
            executable=Path(sys.executable),
            config=None,
            data_dir=home,
            home=home,
            uid=current_uid(),
            label=label,
        )
    except ValueError as error:
        raise _fail(str(error)) from None
    path = uninstall(chosen, spec, run_service_command)
    if path is None:
        typer.echo(f"no {chosen.value} service {label} is installed")
        return
    typer.echo(f"removed {chosen.value} service {label} from {path}")
