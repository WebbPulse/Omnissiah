"""Remove what crashed e2e runs left on the live tenants.

Run as `python -m tests.e2e.sweep`. It removes every tagged object whose run started
more than 24 hours ago, which no live run can still be using, and leaves younger runs
alone so it can overlap a run in flight. It sweeps again while a pass still removes
something, because a service may list only a bounded window of its objects. It exits
non-zero if anything failed.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

from tests.e2e.isolation import SWEEP_AGE, older_than, sweep_until_settled
from tests.e2e.live import open_cleaners

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from tests.e2e.isolation import SweepReport

MIN_AGE: Final = timedelta(hours=2)


async def run_sweep(environ: Mapping[str, str], age: timedelta, now: datetime) -> SweepReport:
    """Sweep every configured tenant until a pass removes nothing.

    Standupless projects are deleted only with `STANDUPLESS_E2E_SWEEP_API_KEY`,
    and kept when it is not set.

    Args:
        environ: The environment naming the tenants and their credentials.
        age: How old a run must be for its objects to be removed.
        now: The current time.

    Returns:
        The report.
    """
    async with AsyncExitStack() as stack:
        cleaners = await open_cleaners(stack, environ, sweep=True)
        return await sweep_until_settled(cleaners, older_than(now, age))


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    """Sweep the live tenants and print what was removed.

    Args:
        argv: The command-line arguments, or None for the process's.
        environ: The environment, or None for the process's.

    Returns:
        The exit status: 0 if nothing failed, 1 otherwise.

    Raises:
        SystemExit: If the age is under two hours, which an e2e run still in flight
            could be.
    """
    parser = argparse.ArgumentParser(description="Remove objects left by old e2e runs.")
    parser.add_argument(
        "--max-age-hours",
        type=float,
        default=SWEEP_AGE.total_seconds() / 3600,
        help="remove objects of runs older than this many hours",
    )
    arguments = parser.parse_args(argv)
    age = timedelta(hours=float(arguments.max_age_hours))
    if age < MIN_AGE:
        parser.error(f"--max-age-hours must be at least {MIN_AGE.total_seconds() / 3600:g}")
    report = asyncio.run(
        run_sweep(environ if environ is not None else os.environ, age, datetime.now(UTC))
    )
    sys.stdout.write(report.summary() + "\n")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
