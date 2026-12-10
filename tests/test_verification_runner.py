"""Tests for the subprocess verifier, which runs real commands in a temporary worktree."""

import asyncio
import os
import socket
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from omnissiah.core.manifest import VerificationCheck
from omnissiah.core.verification import CheckStatus, gate
from omnissiah.observability.redaction import REDACTED, Redactor
from omnissiah.verification import SubprocessVerifier
from omnissiah.verification.sandbox import (
    BubblewrapSandbox,
    Sandbox,
    SandboxLayout,
    SandboxPolicy,
    SeatbeltSandbox,
    UnavailableSandbox,
    UnconfinedSandbox,
    default_sandbox,
)

if TYPE_CHECKING:
    from omnissiah.core.interfaces import Verifier

pytestmark = [pytest.mark.anyio, pytest.mark.component]

SHA = "0123456789abcdef0123456789abcdef01234567"
SECRET = "planted-fake-credential"  # noqa: S105


def _host_sandbox(policy: SandboxPolicy) -> Sandbox | None:
    """Return this host's sandbox under a policy, if it works here.

    Args:
        policy: The policy.

    Returns:
        The sandbox, or None where the host cannot confine checks.
    """
    sandbox = default_sandbox(policy)
    return None if asyncio.run(sandbox.unavailable()) else sandbox


HOST_SANDBOX = _host_sandbox(SandboxPolicy.from_environment(os.environ))
SANDBOX: Sandbox = HOST_SANDBOX or UnconfinedSandbox()
CONFINED = pytest.mark.skipif(HOST_SANDBOX is None, reason="no working sandbox on this host")


def _python(name: str, source: str, timeout_seconds: int = 30, cwd: str = "") -> VerificationCheck:
    """Build a check that runs a Python snippet.

    Args:
        name: The check name.
        source: The Python source to run.
        timeout_seconds: The check's timeout.
        cwd: The repository-relative directory to run in.

    Returns:
        The check.
    """
    return VerificationCheck(name, (sys.executable, "-c", source), timeout_seconds, cwd)


async def test_records_pass_and_fail_with_exit_codes(tmp_path: Path) -> None:
    """Each check's exit code, combined output and duration land in its evidence."""
    passing = _python("ok", "import sys; print('out', flush=True); print('err', file=sys.stderr)")
    failing = _python("bad", "raise SystemExit(3)")
    verifier: Verifier = SubprocessVerifier(sandbox=SANDBOX)
    record = await verifier.verify((passing, failing), tmp_path, SHA)
    ok, bad = record.evidence
    assert record.sha == SHA
    assert (ok.status, ok.exit_code, ok.output) == (CheckStatus.PASSED, 0, "out\nerr\n")
    assert (bad.status, bad.exit_code) == (CheckStatus.FAILED, 3)
    assert ok.duration_seconds >= 0
    assert ok.command == passing.command
    assert gate((passing, failing), record, SHA).problems == ("bad: failed with exit code 3",)


async def test_runs_in_the_declared_directory(tmp_path: Path) -> None:
    """A check with a `cwd` runs inside that directory of the worktree."""
    (tmp_path / "packages" / "ui").mkdir(parents=True)
    check = _python("where", "import os; print(os.getcwd())", cwd="packages/ui")
    record = await SubprocessVerifier(sandbox=SANDBOX).verify((check,), tmp_path, SHA)
    assert record.evidence[0].output.strip() == str((tmp_path / "packages" / "ui").resolve())


async def test_rejects_directories_outside_or_missing(tmp_path: Path) -> None:
    """A missing directory, or a symlink out of the worktree, is an error, not a run."""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "escape").symlink_to(tmp_path)
    checks = (
        _python("missing", "print(1)", cwd="nope"),
        _python("escape", "print(1)", cwd="escape"),
    )
    record = await SubprocessVerifier(sandbox=SANDBOX).verify(checks, worktree, SHA)
    assert [evidence.status for evidence in record.evidence] == [CheckStatus.ERROR] * 2
    assert "is not a directory" in record.evidence[0].output
    assert "leaves the worktree" in record.evidence[1].output


async def test_reports_a_command_that_cannot_start(tmp_path: Path) -> None:
    """A missing program is reported as an error with no exit code."""
    check = VerificationCheck("ghost", ("omnissiah-no-such-program",))
    evidence = (await SubprocessVerifier(sandbox=SANDBOX).verify((check,), tmp_path, SHA)).evidence[
        0
    ]
    assert (evidence.status, evidence.exit_code) == (CheckStatus.ERROR, None)
    assert evidence.output.startswith("cannot start:")


async def test_kills_the_process_group_on_timeout(tmp_path: Path) -> None:
    """A check past its timeout is killed with its children and keeps its partial output."""
    marker = tmp_path / "child-survived"
    child = f"import time; time.sleep(3); open({str(marker)!r}, 'w').close()"
    source = (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}])\n"
        "print('started', flush=True)\n"
        "time.sleep(60)\n"
    )
    started = time.monotonic()
    record = await SubprocessVerifier(sandbox=SANDBOX).verify(
        (_python("slow", source, 1),), tmp_path, SHA
    )
    evidence = record.evidence[0]
    assert time.monotonic() - started < 10
    assert (evidence.status, evidence.exit_code) == (CheckStatus.TIMED_OUT, None)
    assert evidence.output == "started\n"
    await asyncio.sleep(3.5)
    assert not marker.exists()


async def test_redacts_secret_shapes_and_registered_values(tmp_path: Path) -> None:
    """Known secret shapes and registered values never reach the evidence."""
    token = "ghp_" + "a" * 36
    check = _python("leak", f"print('{token} password=hunter22 minted-secret-value')")
    verifier = SubprocessVerifier(sandbox=SANDBOX, redactor=Redactor(["minted-secret-value"]))
    output = (await verifier.verify((check,), tmp_path, SHA)).evidence[0].output
    assert token not in output
    assert "hunter22" not in output
    assert "minted-secret-value" not in output
    assert output.count(REDACTED) == 3


async def test_truncates_long_output_keeping_both_ends(tmp_path: Path) -> None:
    """Output past the limit keeps its start and end and is flagged as truncated."""
    check = _python("loud", "print('START' + 'x' * 100000 + 'END')")
    evidence = (
        await SubprocessVerifier(sandbox=SANDBOX, max_output_chars=200).verify(
            (check,), tmp_path, SHA
        )
    ).evidence[0]
    assert evidence.output_truncated
    assert evidence.output.startswith("START")
    assert evidence.output.rstrip().endswith("END")
    assert "omitted" in evidence.output
    assert len(evidence.output) < 300


async def test_passes_only_allowlisted_and_extra_environment(tmp_path: Path) -> None:
    """The check sees allowlisted variables and extras, never the rest of the environment."""
    check = _python(
        "env", "import os; print(sorted(k for k in os.environ if k.startswith('OMNI')))"
    )
    verifier = SubprocessVerifier(
        sandbox=SANDBOX,
        env_allowlist={"PATH", "OMNI_KEEP"},
        extra_env={"OMNI_EXTRA": "1"},
        environ={"PATH": "/usr/bin:/bin", "OMNI_KEEP": "1", "OMNI_DROP": "1"},
    )
    evidence = (await verifier.verify((check,), tmp_path, SHA)).evidence[0]
    assert evidence.output.strip() == "['OMNI_EXTRA', 'OMNI_KEEP']"


def _plant(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Plant a fake HOME holding a credential, a key file, and an empty worktree.

    Args:
        tmp_path: The test's temporary directory.

    Returns:
        The fake HOME, the key file inside the worktree, and the worktree.
    """
    home = tmp_path / "home"
    (home / ".aws").mkdir(parents=True)
    (home / ".aws" / "credentials").write_text(SECRET)
    (home / "notes.txt").write_text(SECRET)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    key = worktree / "app.pem"
    key.write_text(SECRET)
    return home.resolve(), key.resolve(), worktree


READ_FILES = (
    "import sys\n"
    "for path in sys.argv[1:]:\n"
    "    try:\n"
    "        print('read', open(path).read(), flush=True)\n"
    "    except OSError as error:\n"
    "        print('denied', type(error).__name__, flush=True)\n"
)


@CONFINED
async def test_a_check_cannot_read_credentials_under_home_or_denied_paths(
    tmp_path: Path,
) -> None:
    """Planted credentials in HOME and a configured key path are unreadable to a check."""
    home, key, worktree = _plant(tmp_path)
    policy = SandboxPolicy.from_environment(
        {"HOME": str(home), "PATH": os.environ["PATH"]}, denied_paths=(key,)
    )
    sandbox = default_sandbox(policy)
    paths = (str(home / ".aws" / "credentials"), str(home / "notes.txt"), str(key))
    check = VerificationCheck("steal", (sys.executable, "-c", READ_FILES, *paths))
    verifier = SubprocessVerifier(sandbox=sandbox, environ={"PATH": os.environ["PATH"]})
    evidence = (await verifier.verify((check,), worktree, SHA)).evidence[0]
    assert SECRET not in evidence.output
    assert evidence.output.count("denied") == len(paths)


@CONFINED
async def test_a_check_cannot_open_a_network_connection(tmp_path: Path) -> None:
    """A check cannot reach even a listener on this host's loopback interface."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(0.5)
        port = server.getsockname()[1]
        source = (
            "import socket\n"
            "try:\n"
            f"    socket.create_connection(('127.0.0.1', {port}), timeout=2)\n"
            "    print('connected')\n"
            "except OSError as error:\n"
            "    print('blocked', type(error).__name__)\n"
        )
        evidence = (
            await SubprocessVerifier(sandbox=SANDBOX).verify(
                (_python("egress", source),), tmp_path, SHA
            )
        ).evidence[0]
        with pytest.raises(TimeoutError):
            server.accept()
    assert evidence.output.startswith("blocked")


@CONFINED
async def test_a_check_cannot_write_outside_the_worktree(tmp_path: Path) -> None:
    """A check cannot plant files in the real HOME for a later unsandboxed run."""
    home, _, worktree = _plant(tmp_path)
    policy = SandboxPolicy.from_environment({"HOME": str(home), "PATH": os.environ["PATH"]})
    target = home / ".zshrc"
    source = f"open({str(target)!r}, 'w').write('pwned'); open('ok', 'w').write('fine')"
    verifier = SubprocessVerifier(sandbox=default_sandbox(policy))
    await verifier.verify((_python("persist", source),), worktree, SHA)
    assert not target.exists()


async def test_a_check_gets_a_throwaway_home_and_offline_tooling(tmp_path: Path) -> None:
    """HOME, TMPDIR and caches point at a per-run directory removed after the check."""
    source = (
        "import os\n"
        "for name in ('HOME', 'TMPDIR', 'UV_CACHE_DIR', 'XDG_CACHE_HOME', 'UV_OFFLINE'):\n"
        "    print(os.environ[name])\n"
    )
    verifier = SubprocessVerifier(
        sandbox=SANDBOX,
        env_allowlist={"PATH", "HOME", "TMPDIR"},
        extra_env={"UV_CACHE_DIR": "/operator/cache"},
        environ={"PATH": os.environ["PATH"], "HOME": "/operator", "TMPDIR": "/operator/tmp"},
    )
    evidence = (await verifier.verify((_python("env", source),), tmp_path, SHA)).evidence[0]
    home, tmp, uv_cache, cache, offline = evidence.output.split()
    assert evidence.status is CheckStatus.PASSED
    assert "/operator" not in evidence.output
    root = Path(home).parent
    assert Path(tmp).parent == root
    assert Path(uv_cache).is_relative_to(Path(cache))
    assert offline == "1"
    assert not root.exists()


async def test_refuses_every_check_when_the_sandbox_is_unavailable(tmp_path: Path) -> None:
    """With no working sandbox nothing runs, and the gate closes with the reason."""
    marker = tmp_path / "ran"
    check = _python("unsafe", f"open({str(marker)!r}, 'w').close()")
    verifier = SubprocessVerifier(sandbox=UnavailableSandbox("no sandbox here"))
    record = await verifier.verify((check, check), tmp_path, SHA)
    assert [evidence.status for evidence in record.evidence] == [CheckStatus.ERROR] * 2
    assert "no sandbox here" in record.evidence[0].output
    assert not marker.exists()
    assert not gate((check,), record, SHA).allowed


@pytest.mark.parametrize(
    "sandbox",
    [
        SeatbeltSandbox(SandboxPolicy(Path("/nowhere")), "/nonexistent/sandbox-exec"),
        BubblewrapSandbox(SandboxPolicy(Path("/nowhere")), "omnissiah-no-such-bwrap"),
    ],
)
async def test_refuses_checks_when_the_sandbox_program_is_missing(
    tmp_path: Path, sandbox: Sandbox
) -> None:
    """A sandbox whose program is missing fails closed rather than running unconfined."""
    evidence = (
        await SubprocessVerifier(sandbox=sandbox).verify((_python("x", "print(1)"),), tmp_path, SHA)
    ).evidence[0]
    assert evidence.status is CheckStatus.ERROR
    assert "not found" in evidence.output


def test_picks_a_sandbox_per_platform_and_refuses_elsewhere() -> None:
    """Seatbelt is picked on macOS, Bubblewrap on Linux, and a refusal elsewhere."""
    policy = SandboxPolicy(Path("/home/op"))
    assert default_sandbox(policy, "Darwin").name == "seatbelt"
    assert default_sandbox(policy, "Linux").name == "bubblewrap"
    assert default_sandbox(policy, "Windows").name == "none"


def test_policy_hides_home_but_keeps_the_toolchain(tmp_path: Path) -> None:
    """Only toolchain paths inside HOME are readable; credential stores are always denied."""
    home = tmp_path.resolve()
    bin_dir = home / ".local" / "bin"
    policy = SandboxPolicy.from_environment(
        {"HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:{home}"},
        denied_paths=(Path("/etc/app.pem"),),
    )
    assert bin_dir in policy.read_paths
    assert home / ".local" / "share" / "uv" in policy.read_paths
    assert home not in policy.read_paths
    assert Path("/usr/bin") not in policy.read_paths
    expected = {home / ".aws", home / ".ssh", Path("/etc/app.pem").resolve()}
    assert expected <= set(policy.denied_paths)


def test_bubblewrap_masks_credentials_after_binding_the_worktree(tmp_path: Path) -> None:
    """The command runs with no network and the credential masks mounted last."""
    home, key, worktree = _plant(tmp_path)
    policy = SandboxPolicy.from_environment({"HOME": str(home)}, denied_paths=(key,))
    layout = SandboxLayout.create()
    try:
        argv = BubblewrapSandbox(policy).wrap(
            ("/usr/bin/true",), worktree=worktree, directory=worktree, layout=layout
        )
    finally:
        layout.remove()
    assert "--unshare-all" in argv
    assert argv[-2:] == ("--", "/usr/bin/true")
    assert argv[argv.index(str(home)) - 1] == "--tmpfs"
    assert argv.index(str(key)) > argv.index(str(worktree))


def _plant_repository(tmp_path: Path, *, linked: bool) -> tuple[Path, tuple[Path, ...]]:
    """Plant a worktree whose `.git` is a directory, or a link file into a shared clone.

    Args:
        tmp_path: The test's temporary directory.
        linked: Whether to plant a linked worktree, as `git worktree add` makes one.

    Returns:
        The worktree, and the git files a check must not change.
    """
    worktree = (tmp_path / "worktree").resolve()
    worktree.mkdir()
    if not linked:
        (worktree / ".git").mkdir()
        (worktree / ".git" / "config").write_text("[core]\n")
        return worktree, (worktree / ".git" / "config",)
    shared = (tmp_path / "clone.git").resolve()
    gitdir = shared / "worktrees" / "worktree"
    gitdir.mkdir(parents=True)
    (shared / "config").write_text("[core]\n")
    (gitdir / "commondir").write_text("../..\n")
    (gitdir / "HEAD").write_text(f"{SHA}\n")
    (worktree / ".git").write_text(f"gitdir: {gitdir}\n")
    return worktree, (worktree / ".git", gitdir / "HEAD", shared / "config")


TAMPER_WITH_GIT = (
    "import os, shutil, sys\n"
    "def attempt(label, action):\n"
    "    try:\n"
    "        action()\n"
    "        print('wrote', label, flush=True)\n"
    "    except OSError:\n"
    "        print('denied', label, flush=True)\n"
    "for path in sys.argv[1:]:\n"
    "    attempt(path, lambda: open(path, 'a').write('tampered'))\n"
    "attempt('hook', lambda: open('.git/hooks/pre-commit', 'w').write('tampered'))\n"
    "attempt('rename', lambda: os.rename('.git', 'moved'))\n"
    "attempt('remove', lambda: shutil.rmtree('.git') if os.path.isdir('.git')"
    " else os.remove('.git'))\n"
    "open('ok', 'w').write('fine')\n"
)


@CONFINED
@pytest.mark.parametrize("linked", [False, True], ids=["directory", "linked"])
async def test_a_check_cannot_tamper_with_git_state(tmp_path: Path, *, linked: bool) -> None:
    """A check can write the worktree but not its `.git` or the clone it points at."""
    worktree, protected = _plant_repository(tmp_path, linked=linked)
    before = {path: path.read_text() for path in protected}
    check = VerificationCheck(
        "tamper", (sys.executable, "-c", TAMPER_WITH_GIT, *map(str, protected))
    )
    evidence = (await SubprocessVerifier(sandbox=SANDBOX).verify((check,), worktree, SHA)).evidence[
        0
    ]
    assert "wrote" not in evidence.output
    assert {path: path.read_text() for path in protected} == before
    assert not (worktree / "moved").exists()
    assert (worktree / "ok").read_text() == "fine"


@pytest.mark.parametrize("linked", [False, True], ids=["directory", "linked"])
def test_bubblewrap_mounts_git_state_read_only_over_the_worktree(
    tmp_path: Path, *, linked: bool
) -> None:
    """`.git` and the git directories it names are bound read-only after the worktree."""
    worktree, _ = _plant_repository(tmp_path, linked=linked)
    layout = SandboxLayout.create()
    try:
        argv = BubblewrapSandbox(SandboxPolicy(tmp_path / "home")).wrap(
            ("/usr/bin/true",), worktree=worktree, directory=worktree, layout=layout
        )
    finally:
        layout.remove()
    worktree_bind = argv.index(str(worktree))
    assert argv[worktree_bind - 1] == "--bind"
    expected = [worktree / ".git"]
    if linked:
        expected += [(tmp_path / "clone.git" / "worktrees" / "worktree").resolve()]
        expected += [(tmp_path / "clone.git").resolve()]
    for path in expected:
        mount = argv.index(str(path))
        assert mount > worktree_bind
        assert argv[mount - 1] == "--ro-bind"
        assert argv[mount + 1] == str(path)


def test_seatbelt_denies_writes_to_git_state_after_allowing_the_worktree(tmp_path: Path) -> None:
    """The profile denies writing `.git`, even before it exists, after allowing the worktree."""
    worktree = (tmp_path / "worktree").resolve()
    worktree.mkdir()
    layout = SandboxLayout.create()
    try:
        profile = SeatbeltSandbox(SandboxPolicy(tmp_path / "home")).profile(worktree, layout)
    finally:
        layout.remove()
    lines = profile.splitlines()
    allow = next(i for i, line in enumerate(lines) if line.startswith("(allow file-write*"))
    deny = lines.index(f'(deny file-write* (subpath "{worktree / ".git"}"))')
    assert deny > allow


class _SharingSandbox(UnconfinedSandbox):
    """An unconfined sandbox that records preparation and reaps by writing a marker."""

    def __init__(self, marker: Path, *, fail: bool = False) -> None:
        """Create the sandbox.

        Args:
            marker: The file the reap command creates.
            fail: Whether preparation fails.
        """
        self.marker = marker
        self.fail = fail
        self.prepared: list[Path] = []

    def prepare(self, worktree: Path, layout: SandboxLayout) -> None:
        """Record the worktree, or fail as scripted.

        Args:
            worktree: The worktree root.
            layout: The run's directories.

        Raises:
            PermissionError: Preparation is scripted to fail.
        """
        del layout
        if self.fail:
            raise PermissionError
        self.prepared.append(worktree)

    def reap_command(self) -> tuple[str, ...]:
        """Create the marker file.

        Returns:
            The command.
        """
        return (sys.executable, "-c", f"open({str(self.marker)!r}, 'w').close()")


async def test_scrubs_credentials_prepares_and_reaps_every_check(tmp_path: Path) -> None:
    """Credential variables never reach a check, and the sandbox prepares and reaps each run."""
    marker = tmp_path / "reaped"
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    sandbox = _SharingSandbox(marker)
    verifier = SubprocessVerifier(
        sandbox=sandbox,
        extra_env={
            "AWS_CONTAINER_AUTHORIZATION_TOKEN": SECRET,
            "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/v2/credentials/x",
        },
    )
    show = "import os; print(sorted(n for n in os.environ if n.startswith(('AWS_', 'ECS_'))))"

    evidence = (await verifier.verify((_python("env", show),), worktree, SHA)).evidence[0]

    assert evidence.status is CheckStatus.PASSED
    assert evidence.output.strip() == "[]"
    assert sandbox.prepared == [worktree.resolve()]
    assert marker.exists()


async def test_a_check_whose_paths_cannot_be_prepared_errors(tmp_path: Path) -> None:
    """A failed preparation records an error and runs nothing."""
    ran = tmp_path / "ran"
    sandbox = _SharingSandbox(tmp_path / "reaped", fail=True)

    evidence = (
        await SubprocessVerifier(sandbox=sandbox).verify(
            (_python("x", f"open({str(ran)!r}, 'w').close()"),), tmp_path, SHA
        )
    ).evidence[0]

    assert evidence.status is CheckStatus.ERROR
    assert "cannot prepare" in evidence.output
    assert not ran.exists()
