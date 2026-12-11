"""Tests for building the UI bundle from a source checkout before `omnissiah ui` serves it."""

import os
import socket
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest
from fastapi import FastAPI
from typer.testing import CliRunner

from omnissiah.cli import app as cli
from omnissiah.cli import ui as cli_ui
from omnissiah.cli.frontend import (
    CODEARTIFACT_LOGIN,
    CommandResult,
    FrontendBuildError,
    bundle_is_current,
    ensure_ui_bundle,
    pnpm_command,
    run_command,
)

PACKAGE_JSON = '{"name": "ui", "packageManager": "pnpm@12.28.0+sha512.abc123"}'
OLD = 1_700_000_000
NEW = OLD + 100


class FakeRunner:
    """Records each command and answers with a scripted result."""

    def __init__(self, bundle: Path, results: Sequence[CommandResult] = ()) -> None:
        """Script the runner.

        Args:
            bundle: Where a successful build writes `index.html`.
            results: The results to answer with, in order; success once they run out.
        """
        self.bundle = bundle
        self.results = list(results)
        self.commands: list[list[str]] = []

    def __call__(self, command: Sequence[str], cwd: Path) -> CommandResult:
        """Record the command and answer it.

        Args:
            command: What would run.
            cwd: Where it would run.

        Returns:
            The next scripted result.
        """
        assert cwd.name == "frontend"
        self.commands.append(list(command))
        result = self.results.pop(0) if self.results else CommandResult(0, "")
        if result.returncode == 0 and command[-1] == "build":
            self.bundle.mkdir(parents=True, exist_ok=True)
            (self.bundle / "index.html").write_text("<html></html>")
        return result


def _which(*present: str) -> dict[str, str]:
    """Map the programs on a fake PATH to their paths.

    Args:
        present: The program names on PATH.

    Returns:
        Each name mapped to a fake absolute path.
    """
    return {name: f"/usr/bin/{name}" for name in present}


def _checkout(tmp_path: Path) -> tuple[Path, Path]:
    """Write a minimal frontend source tree with old timestamps.

    Args:
        tmp_path: The directory to write into.

    Returns:
        The frontend directory and the bundle directory.
    """
    frontend = tmp_path / "frontend"
    (frontend / "src").mkdir(parents=True)
    (frontend / "package.json").write_text(PACKAGE_JSON)
    (frontend / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (frontend / "src" / "main.tsx").write_text("export {};\n")
    for path in (
        frontend / "package.json",
        frontend / "pnpm-lock.yaml",
        frontend / "src" / "main.tsx",
    ):
        os.utime(path, (OLD, OLD))
    return frontend, tmp_path / "ui_static"


def _build(
    frontend: Path | None, bundle: Path, runner: FakeRunner, *present: str
) -> tuple[bool, list[str]]:
    """Run `ensure_ui_bundle` against fakes.

    Args:
        frontend: The frontend directory, or None.
        bundle: The bundle directory.
        runner: The fake command runner.
        present: The programs on the fake PATH.

    Returns:
        Whether it built, and the progress lines it reported.
    """
    lines: list[str] = []
    path = _which(*present)
    built = ensure_ui_bundle(frontend, bundle, which=path.get, run=runner, echo=lines.append)
    return built, lines


def test_outside_a_source_checkout_nothing_is_built(tmp_path: Path) -> None:
    """An installed wheel has no frontend directory, so the shipped bundle is served as is."""
    runner = FakeRunner(tmp_path / "ui_static")
    assert _build(None, tmp_path / "ui_static", runner, "corepack") == (False, [])
    assert _build(tmp_path / "frontend", tmp_path / "ui_static", runner, "corepack") == (False, [])
    assert runner.commands == []


def test_a_missing_bundle_is_installed_and_built_with_corepack(tmp_path: Path) -> None:
    """With no bundle and no node_modules, corepack pnpm installs from the lockfile, then builds."""
    frontend, bundle = _checkout(tmp_path)
    runner = FakeRunner(bundle)
    built, lines = _build(frontend, bundle, runner, "corepack", "npx", "pnpm")
    assert built
    assert len(lines) == 1
    assert runner.commands == [
        ["/usr/bin/corepack", "pnpm", "install", "--frozen-lockfile"],
        ["/usr/bin/corepack", "pnpm", "run", "build"],
    ]
    assert bundle_is_current(frontend, bundle)


def test_a_current_bundle_is_served_without_building(tmp_path: Path) -> None:
    """A bundle newer than every source is left alone."""
    frontend, bundle = _checkout(tmp_path)
    bundle.mkdir()
    (bundle / "index.html").write_text("<html></html>")
    os.utime(bundle / "index.html", (NEW, NEW))
    runner = FakeRunner(bundle)
    assert _build(frontend, bundle, runner, "corepack") == (False, [])
    assert runner.commands == []


def test_a_stale_bundle_is_rebuilt_without_reinstalling(tmp_path: Path) -> None:
    """A source edited after the build triggers a build; a current install is not repeated."""
    frontend, bundle = _checkout(tmp_path)
    bundle.mkdir()
    (bundle / "index.html").write_text("<html></html>")
    os.utime(bundle / "index.html", (NEW, NEW))
    (frontend / "node_modules").mkdir()
    (frontend / "node_modules" / ".modules.yaml").write_text("")
    os.utime(frontend / "node_modules" / ".modules.yaml", (NEW, NEW))
    os.utime(frontend / "src" / "main.tsx", (NEW + 1, NEW + 1))
    runner = FakeRunner(bundle)
    built, _ = _build(frontend, bundle, runner, "corepack")
    assert built
    assert runner.commands == [["/usr/bin/corepack", "pnpm", "run", "build"]]


def test_without_corepack_npx_runs_the_pinned_pnpm(tmp_path: Path) -> None:
    """Node without corepack falls back to npx at the pinned pnpm version, hash dropped."""
    frontend, _ = _checkout(tmp_path)
    assert pnpm_command(frontend, _which("npx", "pnpm").get) == [
        "/usr/bin/npx",
        "--yes",
        "pnpm@12.28.0",
    ]
    assert pnpm_command(frontend, _which("pnpm").get) == ["/usr/bin/pnpm"]


def test_without_node_the_error_names_how_to_install_it(tmp_path: Path) -> None:
    """With no corepack, npx or pnpm on PATH, the error says to install Node.js."""
    frontend, bundle = _checkout(tmp_path)
    runner = FakeRunner(bundle)
    with pytest.raises(FrontendBuildError, match="brew install node") as caught:
        _build(frontend, bundle, runner)
    assert "uv run omnissiah ui" in str(caught.value)
    assert runner.commands == []


def test_an_expired_codeartifact_login_names_the_login_command(tmp_path: Path) -> None:
    """A 401 from CodeArtifact names the exact login command and Granted profile."""
    frontend, bundle = _checkout(tmp_path)
    output = (
        "ERR_PNPM_FETCH_401  GET https://webbpulse-1.d.codeartifact.us-west-2.amazonaws.com"
        "/npm/npm/react: Unauthorized - 401"
    )
    runner = FakeRunner(bundle, [CommandResult(1, output)])
    with pytest.raises(FrontendBuildError) as caught:
        _build(frontend, bundle, runner, "corepack")
    message = str(caught.value)
    assert CODEARTIFACT_LOGIN in message
    assert "--profile WebbPulse-Artifacts/AgentToolkit" in message
    assert len(runner.commands) == 1


def test_another_registry_auth_failure_points_npm_back_at_the_public_registry(
    tmp_path: Path,
) -> None:
    """An auth failure from any other registry says the UI needs only public npm."""
    frontend, bundle = _checkout(tmp_path)
    runner = FakeRunner(bundle, [CommandResult(1, "npm error code E403\n403 Forbidden")])
    with pytest.raises(FrontendBuildError, match="npm config delete registry") as caught:
        _build(frontend, bundle, runner, "corepack")
    assert "codeartifact" not in str(caught.value).lower()


def test_a_failed_build_shows_the_command_and_the_tail_of_its_output(tmp_path: Path) -> None:
    """Any other failure reports the command, its exit code and the last lines it printed."""
    frontend, bundle = _checkout(tmp_path)
    output = "\n".join(f"line {number}" for number in range(40))
    runner = FakeRunner(bundle, [CommandResult(0, ""), CommandResult(2, output)])
    with pytest.raises(FrontendBuildError) as caught:
        _build(frontend, bundle, runner, "corepack")
    message = str(caught.value)
    assert "`corepack pnpm run build` exited 2" in message
    assert "line 39" in message
    assert "line 0\n" not in message


def test_run_command_captures_output_and_exit_code(tmp_path: Path) -> None:
    """The real runner returns the exit code and the combined output."""
    script = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"
    result = run_command([sys.executable, "-c", script], tmp_path)
    assert result.returncode == 3
    assert "out" in result.output
    assert "err" in result.output


def test_the_ui_command_exits_with_the_build_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`omnissiah ui` prints the one fixing command and exits 1 when the build fails."""
    served: list[FastAPI] = []

    def fail(**_kwargs: object) -> bool:
        """Fail as a missing Node.js would."""
        msg = "Install Node.js (for example `brew install node`)"
        raise FrontendBuildError(msg)

    def record(app: FastAPI, _sock: socket.socket) -> None:
        """Keep the app instead of serving it."""
        served.append(app)

    monkeypatch.setattr(cli_ui, "ensure_ui_bundle", fail)
    monkeypatch.setattr(cli_ui, "serve", record)
    result = CliRunner().invoke(cli, ["ui", "--no-open", "--config", str(tmp_path / "c.toml")])
    assert result.exit_code == 1
    assert "brew install node" in result.output
    assert served == []
