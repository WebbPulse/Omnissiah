"""Tests for the launchd and systemd definitions `omnissiah service` generates and installs."""

from __future__ import annotations

import plistlib
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest
from typer.testing import CliRunner

from omnissiah.cli import app
from omnissiah.local.service import (
    ServiceCommandError,
    ServiceManager,
    ServiceSpec,
    carried_environment,
    definition_path,
    install,
    launchd_plist,
    manager_for,
    systemd_unit,
    uninstall,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

HOME = Path("/home/op")
EXECUTABLE = Path("/opt/omni/.venv/bin/omnissiah")
CONFIG = Path("/home/op/omni config/config.toml")
DATA = Path("/home/op/.local/share/omnissiah")
CONFIG_TOML = """\
manifest = "manifest.yaml"
data_dir = "data"

[tracker]
kind = "standupless"
workspace_id = "ws-1"
"""


def _spec(home: Path = HOME, **changes: object) -> ServiceSpec:
    """Build a service spec under a home directory.

    Args:
        home: The user's home.
        **changes: Fields to override.

    Returns:
        The spec.
    """
    spec = ServiceSpec(
        executable=EXECUTABLE,
        config=CONFIG,
        data_dir=DATA,
        home=home,
        uid=501,
        restart_seconds=7,
        environment={"PATH": "/usr/bin:/opt/homebrew/bin", "HOME": str(home)},
    )
    return replace(spec, **changes)


class RecordingRunner:
    """A service command runner that records each command and answers scripted statuses."""

    def __init__(self, failing: str | None = None) -> None:
        """Create the runner.

        Args:
            failing: A word whose commands fail, or None for none.
        """
        self.commands: list[list[str]] = []
        self._failing = failing

    def __call__(self, argv: Sequence[str]) -> tuple[int, str]:
        """Record a command.

        Args:
            argv: The command.

        Returns:
            Exit 0, or 5 with an error when the command names the failing word.
        """
        self.commands.append(list(argv))
        if self._failing is not None and self._failing in argv:
            return 5, "\nBootstrap failed: 5: Input/output error\n"
        return 0, ""


def test_launchd_plist_starts_at_load_and_restarts_on_every_exit() -> None:
    """The plist runs `up --unattended`, keeps it alive and throttles restarts."""
    document = cast("dict[str, object]", plistlib.loads(launchd_plist(_spec()).encode()))
    assert document["Label"] == "omnissiah"
    assert document["ProgramArguments"] == [
        str(EXECUTABLE),
        "up",
        "--unattended",
        "--config",
        str(CONFIG),
    ]
    assert document["RunAtLoad"] is True
    assert document["KeepAlive"] is True
    assert document["ThrottleInterval"] == 7
    assert document["StandardOutPath"] == str(DATA / "service.log")
    assert document["StandardErrorPath"] == str(DATA / "service.log")
    assert document["WorkingDirectory"] == str(DATA)
    assert document["EnvironmentVariables"] == {
        "PATH": "/usr/bin:/opt/homebrew/bin",
        "HOME": str(HOME),
    }


def test_launchd_plist_omits_config_when_default() -> None:
    """Without a config path the service runs `up --unattended` on the default config."""
    document = cast("dict[str, object]", plistlib.loads(launchd_plist(_spec(config=None)).encode()))
    assert document["ProgramArguments"] == [str(EXECUTABLE), "up", "--unattended"]


def test_systemd_unit_restarts_always_and_quotes_arguments() -> None:
    """The unit restarts on every exit, has no start limit and quotes paths with spaces."""
    unit = systemd_unit(_spec())
    lines = unit.splitlines()
    assert (
        f'ExecStart="{EXECUTABLE}" "up" "--unattended" "--config" '
        '"/home/op/omni config/config.toml"'
    ) in lines
    assert "Restart=always" in lines
    assert "RestartSec=7" in lines
    assert "StartLimitIntervalSec=0" in lines
    assert "WantedBy=default.target" in lines
    assert 'Environment="PATH=/usr/bin:/opt/homebrew/bin"' in lines
    assert f"StandardOutput=append:{DATA / 'service.log'}" in lines


def test_systemd_unit_escapes_each_setting_as_systemd_reads_it() -> None:
    """Specifiers are escaped everywhere, variables only in ExecStart, and paths stay unquoted."""
    data = Path("/srv/100%/$HOME")
    spec = _spec(
        executable=Path("/opt/$x/omnissiah"),
        data_dir=data,
        environment={"PATH": '/a%b/$c/"d"\\e'},
    )
    lines = systemd_unit(spec).splitlines()
    assert 'Environment="PATH=/a%%b/$c/\\"d\\"\\\\e"' in lines
    assert lines[lines.index("[Service]") + 2].startswith('ExecStart="/opt/$$x/omnissiah" ')
    assert "WorkingDirectory=/srv/100%%/$HOME" in lines
    assert "StandardOutput=append:/srv/100%%/$HOME/service.log" in lines


def test_systemd_user_unit_has_no_system_targets() -> None:
    """A user unit cannot order against `network-online.target`, so it names none."""
    assert "network-online" not in systemd_unit(_spec())


def test_spec_rejects_relative_paths_and_unsafe_labels() -> None:
    """Paths must be absolute, the label a plain file name and restarts at least a second."""
    with pytest.raises(ValueError, match="absolute"):
        _spec(executable=Path("omnissiah"))
    with pytest.raises(ValueError, match="label"):
        _spec(label="../evil")
    with pytest.raises(ValueError, match="restart"):
        _spec(restart_seconds=0)


def test_carried_environment_keeps_only_path_home_and_lang() -> None:
    """Nothing but PATH, HOME and LANG is copied, so no secret lands in the definition."""
    environ = {"PATH": "/bin", "HOME": "/h", "CLAUDE_CODE_OAUTH_TOKEN": "sk-secret", "LANG": ""}
    assert carried_environment(environ) == {"PATH": "/bin", "HOME": "/h"}


def test_manager_for_each_system() -> None:
    """Darwin uses launchd, Linux systemd, and anything else is refused."""
    assert manager_for("Darwin") is ServiceManager.LAUNCHD
    assert manager_for("Linux") is ServiceManager.SYSTEMD
    with pytest.raises(ValueError, match="no supported service manager"):
        manager_for("Windows")


def test_install_launchd_writes_the_agent_and_bootstraps_it(tmp_path: Path) -> None:
    """Install writes `~/Library/LaunchAgents/<label>.plist` and bootstraps the GUI domain."""
    runner = RecordingRunner()
    spec = _spec(tmp_path, data_dir=tmp_path / "data")
    path = install(ServiceManager.LAUNCHD, spec, runner)
    assert path == tmp_path / "Library" / "LaunchAgents" / "omnissiah.plist"
    assert path.read_text(encoding="utf-8") == launchd_plist(spec)
    assert runner.commands == [["launchctl", "bootstrap", "gui/501", str(path)]]
    assert (tmp_path / "data").is_dir()


def test_reinstall_boots_out_the_earlier_agent_first(tmp_path: Path) -> None:
    """A second install unloads the first, even when that unload fails, then loads again."""
    spec = _spec(tmp_path, data_dir=tmp_path / "data")
    install(ServiceManager.LAUNCHD, spec, RecordingRunner())
    runner = RecordingRunner(failing="bootout")
    path = install(ServiceManager.LAUNCHD, spec, runner)
    assert runner.commands == [
        ["launchctl", "bootout", "gui/501/omnissiah"],
        ["launchctl", "bootstrap", "gui/501", str(path)],
    ]


def test_install_systemd_enables_and_starts_the_unit(tmp_path: Path) -> None:
    """Install writes the user unit, reloads systemd and enables it with `--now`."""
    runner = RecordingRunner()
    spec = _spec(tmp_path, data_dir=tmp_path / "data")
    path = install(ServiceManager.SYSTEMD, spec, runner)
    assert path == tmp_path / ".config" / "systemd" / "user" / "omnissiah.service"
    assert path.read_text(encoding="utf-8") == systemd_unit(spec)
    assert runner.commands == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", "omnissiah.service"],
    ]


def test_install_reports_a_failed_activation(tmp_path: Path) -> None:
    """A failing bootstrap raises with the command and its first stderr line."""
    spec = _spec(tmp_path, data_dir=tmp_path / "data")
    with pytest.raises(ServiceCommandError) as raised:
        install(ServiceManager.LAUNCHD, spec, RecordingRunner(failing="bootstrap"))
    assert raised.value.returncode == 5
    assert "Bootstrap failed: 5: Input/output error" in str(raised.value)
    assert "launchctl bootstrap gui/501" in str(raised.value)


@pytest.mark.parametrize("manager", list(ServiceManager))
def test_uninstall_stops_and_deletes_the_definition(
    tmp_path: Path, manager: ServiceManager
) -> None:
    """Uninstall unloads the service and removes its file; a second uninstall finds none."""
    spec = _spec(tmp_path, data_dir=tmp_path / "data")
    install(manager, spec, RecordingRunner())
    runner = RecordingRunner()
    assert uninstall(manager, spec, runner) == definition_path(manager, spec)
    assert not definition_path(manager, spec).exists()
    if manager is ServiceManager.LAUNCHD:
        assert runner.commands == [["launchctl", "bootout", "gui/501/omnissiah"]]
    else:
        assert runner.commands == [
            ["systemctl", "--user", "disable", "--now", "omnissiah.service"],
            ["systemctl", "--user", "daemon-reload"],
        ]
    second = RecordingRunner()
    assert uninstall(manager, spec, second) is None
    assert second.commands == []


@pytest.mark.parametrize(
    ("manager", "marker"),
    [(ServiceManager.LAUNCHD, "<key>KeepAlive</key>"), (ServiceManager.SYSTEMD, "Restart=always")],
)
def test_cli_install_print_renders_without_installing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manager: ServiceManager, marker: str
) -> None:
    """`service install --print` prints the definition and writes nothing under home."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    config = tmp_path / "config.toml"
    config.write_text(CONFIG_TOML)
    result = CliRunner().invoke(
        app,
        [
            "service",
            "install",
            "--print",
            "--manager",
            manager.value,
            "--config",
            str(config),
            "--executable",
            str(EXECUTABLE),
        ],
    )
    assert result.exit_code == 0, result.output
    assert marker in result.output
    assert "--unattended" in result.output
    assert str(tmp_path / "data" / "service.log") in result.output
    assert not (tmp_path / "home").exists()
