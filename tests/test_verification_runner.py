"""Tests for the subprocess verifier, which runs real commands in a temporary worktree."""

import asyncio
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from omnissiah.core.manifest import VerificationCheck
from omnissiah.core.verification import CheckStatus, gate
from omnissiah.observability.redaction import REDACTED, Redactor
from omnissiah.verification import SubprocessVerifier

if TYPE_CHECKING:
    from omnissiah.core.interfaces import Verifier

pytestmark = pytest.mark.anyio

SHA = "0123456789abcdef0123456789abcdef01234567"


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
    verifier: Verifier = SubprocessVerifier()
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
    record = await SubprocessVerifier().verify((check,), tmp_path, SHA)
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
    record = await SubprocessVerifier().verify(checks, worktree, SHA)
    assert [evidence.status for evidence in record.evidence] == [CheckStatus.ERROR] * 2
    assert "is not a directory" in record.evidence[0].output
    assert "leaves the worktree" in record.evidence[1].output


async def test_reports_a_command_that_cannot_start(tmp_path: Path) -> None:
    """A missing program is reported as an error with no exit code."""
    check = VerificationCheck("ghost", ("omnissiah-no-such-program",))
    evidence = (await SubprocessVerifier().verify((check,), tmp_path, SHA)).evidence[0]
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
    record = await SubprocessVerifier().verify((_python("slow", source, 1),), tmp_path, SHA)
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
    verifier = SubprocessVerifier(redactor=Redactor(["minted-secret-value"]))
    output = (await verifier.verify((check,), tmp_path, SHA)).evidence[0].output
    assert token not in output
    assert "hunter22" not in output
    assert "minted-secret-value" not in output
    assert output.count(REDACTED) == 3


async def test_truncates_long_output_keeping_both_ends(tmp_path: Path) -> None:
    """Output past the limit keeps its start and end and is flagged as truncated."""
    check = _python("loud", "print('START' + 'x' * 100000 + 'END')")
    evidence = (
        await SubprocessVerifier(max_output_chars=200).verify((check,), tmp_path, SHA)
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
        env_allowlist={"PATH", "OMNI_KEEP"},
        extra_env={"OMNI_EXTRA": "1"},
        environ={"PATH": "/usr/bin:/bin", "OMNI_KEEP": "1", "OMNI_DROP": "1"},
    )
    evidence = (await verifier.verify((check,), tmp_path, SHA)).evidence[0]
    assert evidence.output.strip() == "['OMNI_EXTRA', 'OMNI_KEEP']"
