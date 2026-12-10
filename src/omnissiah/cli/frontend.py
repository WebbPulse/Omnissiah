"""Build the UI bundle from a source checkout, so `omnissiah ui` starts in one command.

An installed wheel ships the built bundle and never builds. From a source checkout,
`omnissiah ui` builds `frontend/` into the package's `ui_static` directory when the
bundle is missing or older than its sources. pnpm comes from corepack or npx at the
version `packageManager` pins, so no global pnpm is needed. Each way the build can fail
ends in a `FrontendBuildError` whose message names the one command that fixes it.
"""

import asyncio
import json
import shutil
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from omnissiah.local.http.app import BUNDLE_DIRECTORY

SOURCE_FRONTEND: Final = Path(__file__).resolve().parents[3] / "frontend"
SOURCE_FILES: Final = (
    "index.html",
    "package.json",
    "pnpm-lock.yaml",
    "vite.config.ts",
    "tsconfig.json",
    "tsconfig.app.json",
)
SOURCE_DIRECTORIES: Final = ("src", "public", "tooling")
INSTALL_MARKER: Final = Path("node_modules") / ".modules.yaml"
OUTPUT_TAIL_LINES: Final = 20
RESTART_COMMAND: Final = "uv run omnissiah ui"
CODEARTIFACT_LOGIN: Final = (
    "aws codeartifact login --tool npm --domain webbpulse --domain-owner 432410731887 "
    "--repository npm --namespace @webbpulse --region us-west-2 "
    "--profile WebbPulse-Artifacts/AgentToolkit"
)
AUTH_FAILURE_MARKERS: Final = (
    "ERR_PNPM_FETCH_401",
    "ERR_PNPM_FETCH_403",
    "E401",
    "E403",
    "401 Unauthorized",
    "403 Forbidden",
    "Unable to authenticate",
)


@dataclass(frozen=True)
class CommandResult:
    """What one build command did.

    Attributes:
        returncode: The process exit code.
        output: Its combined stdout and stderr.
    """

    returncode: int
    output: str


type Which = Callable[[str], str | None]
type Runner = Callable[[Sequence[str], Path], CommandResult]
type Echo = Callable[[str], None]


class FrontendBuildError(Exception):
    """The UI could not be built; the message names the command that fixes it."""


async def _run_async(command: Sequence[str], cwd: Path) -> CommandResult:
    """Run a build command to completion and capture its output.

    Args:
        command: The program and its arguments, the program an absolute path.
        cwd: The directory to run it in.

    Returns:
        Its exit code and combined output.
    """
    process = await asyncio.create_subprocess_exec(
        *command,
        cwd=cwd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    stdout, _ = await process.communicate()
    return CommandResult(process.returncode or 0, stdout.decode(errors="replace"))


def run_command(command: Sequence[str], cwd: Path) -> CommandResult:
    """Run a build command to completion and capture its output.

    Args:
        command: The program and its arguments, the program an absolute path.
        cwd: The directory to run it in.

    Returns:
        Its exit code and combined output.
    """
    return asyncio.run(_run_async(command, cwd))


def _pinned_pnpm(frontend: Path) -> str:
    """Read the pnpm version `package.json` pins, without its integrity hash.

    Args:
        frontend: The frontend directory.

    Returns:
        A spec such as `pnpm@12.28.0`, or plain `pnpm` if nothing is pinned.
    """
    manifest: object = json.loads((frontend / "package.json").read_text(encoding="utf-8"))
    if isinstance(manifest, dict):
        pinned = manifest.get("packageManager")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if isinstance(pinned, str) and pinned.startswith("pnpm@"):
            return pinned.split("+", 1)[0]
    return "pnpm"


def pnpm_command(frontend: Path, which: Which = shutil.which) -> list[str]:
    """Choose how to run the pinned pnpm: corepack, then npx, then a pnpm on PATH.

    Args:
        frontend: The frontend directory, whose `package.json` pins pnpm.
        which: Finds a program on PATH.

    Returns:
        The command prefix that runs pnpm.

    Raises:
        FrontendBuildError: If none of corepack, npx or pnpm is on PATH.
    """
    corepack = which("corepack")
    if corepack is not None:
        return [corepack, "pnpm"]
    npx = which("npx")
    if npx is not None:
        return [npx, "--yes", _pinned_pnpm(frontend)]
    pnpm = which("pnpm")
    if pnpm is not None:
        return [pnpm]
    msg = (
        "Building the UI needs Node.js 22 or later, and none of corepack, npx or pnpm is "
        "on PATH. Install Node.js (for example `brew install node`), then rerun "
        f"`{RESTART_COMMAND}`."
    )
    raise FrontendBuildError(msg)


def _source_paths(frontend: Path) -> Iterator[Path]:
    """List the files the bundle is built from.

    Args:
        frontend: The frontend directory.

    Yields:
        Each source file that exists.
    """
    for name in SOURCE_FILES:
        path = frontend / name
        if path.is_file():
            yield path
    for name in SOURCE_DIRECTORIES:
        directory = frontend / name
        if directory.is_dir():
            yield from (path for path in directory.rglob("*") if path.is_file())


def bundle_is_current(frontend: Path, bundle: Path) -> bool:
    """Say whether the built bundle is at least as new as every frontend source.

    Args:
        frontend: The frontend directory.
        bundle: The directory the build writes.

    Returns:
        False if the bundle has no `index.html` or a source changed after it.
    """
    index = bundle / "index.html"
    if not index.is_file():
        return False
    built = index.stat().st_mtime
    return all(path.stat().st_mtime <= built for path in _source_paths(frontend))


def _install_is_current(frontend: Path) -> bool:
    """Say whether `node_modules` was installed after the manifest and lockfile last changed.

    Args:
        frontend: The frontend directory.

    Returns:
        True if no install is needed.
    """
    marker = frontend / INSTALL_MARKER
    if not marker.is_file():
        return False
    installed = marker.stat().st_mtime
    return all(
        (frontend / name).stat().st_mtime <= installed
        for name in ("package.json", "pnpm-lock.yaml")
        if (frontend / name).is_file()
    )


def _failure(command: Sequence[str], result: CommandResult) -> FrontendBuildError:
    """Explain a failed install or build, naming the command that fixes it.

    Args:
        command: What ran.
        result: How it ended.

    Returns:
        The error to raise.
    """
    output = result.output
    if any(marker in output for marker in AUTH_FAILURE_MARKERS):
        if "codeartifact" in output.lower():
            return FrontendBuildError(
                "The npm registry refused the install: your npm config sends packages to "
                "WebbPulse CodeArtifact and its login has expired. The UI needs only the public "
                f"npm registry. Refresh the login, then rerun `{RESTART_COMMAND}`:\n"
                f"  {CODEARTIFACT_LOGIN}"
            )
        return FrontendBuildError(
            "The npm registry refused the install with an authentication error. The UI needs "
            "only https://registry.npmjs.org/, so point npm back at it, then rerun "
            f"`{RESTART_COMMAND}`:\n  npm config delete registry"
        )
    tail = "\n".join(output.strip().splitlines()[-OUTPUT_TAIL_LINES:])
    shown = " ".join(
        Path(command[0]).name if index == 0 else part for index, part in enumerate(command)
    )
    return FrontendBuildError(
        f"Building the UI failed: `{shown}` exited {result.returncode}.\n{tail}\n"
        f"Run it in frontend/ to see the full output, then rerun `{RESTART_COMMAND}`."
    )


def ensure_ui_bundle(
    frontend: Path | None = SOURCE_FRONTEND,
    bundle: Path = BUNDLE_DIRECTORY,
    *,
    which: Which = shutil.which,
    run: Runner = run_command,
    echo: Echo = print,
) -> bool:
    """Build the UI bundle from a source checkout when it is missing or stale.

    Args:
        frontend: The checkout's frontend directory, or None outside a source checkout.
        bundle: The directory the build writes and `omnissiah ui` serves.
        which: Finds a program on PATH.
        run: Runs one command in a directory.
        echo: Reports progress to the operator.

    Returns:
        True if it built the bundle, False if there was nothing to do.

    Raises:
        FrontendBuildError: If the install or build failed, or pnpm cannot be run.
    """
    if frontend is None or not (frontend / "package.json").is_file():
        return False
    if bundle_is_current(frontend, bundle):
        return False
    pnpm = pnpm_command(frontend, which)
    steps: list[list[str]] = []
    if not _install_is_current(frontend):
        steps.append([*pnpm, "install", "--frozen-lockfile"])
    steps.append([*pnpm, "run", "build"])
    echo("Building the UI from frontend/; this takes a minute the first time.")
    for command in steps:
        result = run(command, frontend)
        if result.returncode != 0:
            raise _failure(command, result)
    return True
