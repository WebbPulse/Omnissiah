"""Remove what crashed e2e runs left on the live tenants.

Run as `python -m tests.e2e.sweep`. It removes every tagged object whose run started
more than 24 hours ago, which no live run can still be using, and leaves younger runs
alone so it can overlap a run in flight. With `--run RUN_ID-ATTEMPT` it instead removes
exactly the objects of that GitHub Actions run attempt, however young, for a cancelled
run to clean up after itself. It sweeps again while a pass still removes something,
because a service may list only a bounded window of its objects. It exits non-zero if
anything failed.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

from tests.e2e.isolation import (
    GITHUB_RUN_PATTERN,
    SWEEP_AGE,
    github_run,
    older_than,
    sweep_until_settled,
)
from tests.e2e.live import open_cleaners

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from tests.e2e.isolation import RunFilter, SweepReport

MIN_AGE: Final = timedelta(hours=2)


async def run_sweep(environ: Mapping[str, str], select: RunFilter) -> SweepReport:
    """Sweep every configured tenant until a pass removes nothing.

    Standupless projects are deleted only with `STANDUPLESS_E2E_SWEEP_API_KEY`,
    and kept when it is not set.

    Args:
        environ: The environment naming the tenants and their credentials.
        select: Which runs' objects to remove.

    Returns:
        The report.
    """
    async with AsyncExitStack() as stack:
        cleaners = await open_cleaners(stack, environ, sweep=True)
        return await sweep_until_settled(cleaners, select)


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    """Sweep the live tenants and print what was removed.

    Args:
        argv: The command-line arguments, or None for the process's.
        environ: The environment, or None for the process's.

    Returns:
        The exit status: 0 if nothing failed, 1 otherwise.

    Raises:
        SystemExit: If the age is under two hours, which an e2e run still in flight
            could be, or the run is not a GitHub run id and attempt.
    """
    parser = argparse.ArgumentParser(description="Remove objects left by old e2e runs.")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--max-age-hours",
        type=float,
        default=SWEEP_AGE.total_seconds() / 3600,
        help="remove objects of runs older than this many hours",
    )
    selection.add_argument(
        "--run",
        metavar="RUN_ID-ATTEMPT",
        help="remove every object of this GitHub Actions run attempt, however young",
    )
    arguments = parser.parse_args(argv)
    run: str | None = arguments.run
    if run is not None:
        if GITHUB_RUN_PATTERN.fullmatch(run) is None:
            parser.error(f"--run must be a GitHub run id and attempt, RUN_ID-ATTEMPT: {run!r}")
        select = github_run(run)
    else:
        age = timedelta(hours=float(arguments.max_age_hours))
        if age < MIN_AGE:
            parser.error(f"--max-age-hours must be at least {MIN_AGE.total_seconds() / 3600:g}")
        select = older_than(datetime.now(UTC), age)
    report = asyncio.run(run_sweep(environ if environ is not None else os.environ, select))
    sys.stdout.write(report.summary() + "\n")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
