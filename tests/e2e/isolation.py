"""Per-run namespaces, teardown and the orphan sweep that keep live e2e runs apart.

Every e2e run takes a `RunNamespace`. Each object the run creates on a live service
carries the namespace's tag in its title, name or branch, so a run, or the scheduled
sweeper, can find exactly what a run made and nothing else. The tag holds the run's
start time, so the sweeper can tell an abandoned run from one still in flight without
trusting any service's own timestamps. A GitHub Actions run derives its nonce from the
run's id and attempt, so a step that runs after the run is cancelled can sweep exactly
its objects.

Two runs never share a tag, so a staging-merge run and a nightly run can overlap:
each run's teardown removes only its own objects, and the sweeper only removes those
of runs older than its age limit.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import IntEnum
from itertools import groupby
from typing import TYPE_CHECKING, Final, Protocol

import anyio

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence
    from pathlib import Path

TAG_PREFIX: Final = "omx-e2e"
STAMP_FORMAT: Final = "%Y%m%dT%H%M%SZ"
NONCE_BYTES: Final = 4
SWEEP_AGE: Final = timedelta(hours=24)
SWEEP_PASSES: Final = 50
SWEEP_CONCURRENCY: Final = 8
NONCE_DIGITS: Final = NONCE_BYTES * 2
TAG_PATTERN: Final = re.compile(
    rf"{TAG_PREFIX}-(?P<stamp>\d{{8}}T\d{{6}}Z)"
    rf"-(?P<nonce>[0-9a-f]{{{NONCE_DIGITS}}})(?![0-9a-f])"
)
GITHUB_RUN_ID: Final = "GITHUB_RUN_ID"
GITHUB_RUN_ATTEMPT: Final = "GITHUB_RUN_ATTEMPT"
GITHUB_RUN_PATTERN: Final = re.compile(r"(?P<run_id>[1-9]\d*)-(?P<attempt>[1-9]\d*)")

type Cleanup = Callable[[], Awaitable[None]]
type RunFilter = Callable[[RunNamespace], bool]


@dataclass(frozen=True, slots=True)
class RunNamespace:
    """The namespace one e2e run creates every live object under.

    Attributes:
        started_at: When the run started, in UTC, to the second.
        nonce: Random hex that keeps runs started in the same second apart.
    """

    started_at: datetime
    nonce: str

    @classmethod
    def new(cls, now: datetime | None = None) -> RunNamespace:
        """Start a fresh namespace.

        Args:
            now: The run's start time, or None for the current time.

        Returns:
            A namespace no other run shares.
        """
        moment = (now if now is not None else datetime.now(UTC)).astimezone(UTC)
        return cls(moment.replace(microsecond=0), secrets.token_hex(NONCE_BYTES))

    @classmethod
    def for_environment(
        cls, environ: Mapping[str, str], now: datetime | None = None
    ) -> RunNamespace:
        """Start the namespace of the GitHub Actions run attempt, or a fresh one locally.

        Args:
            environ: The environment, read for `GITHUB_RUN_ID` and `GITHUB_RUN_ATTEMPT`.
            now: The run's start time, or None for the current time.

        Returns:
            A namespace whose nonce derives from the run's id and attempt when both are
            set, or a random one otherwise.
        """
        fresh = cls.new(now)
        key = f"{environ.get(GITHUB_RUN_ID, '')}-{environ.get(GITHUB_RUN_ATTEMPT, '')}"
        if GITHUB_RUN_PATTERN.fullmatch(key) is None:
            return fresh
        return cls(fresh.started_at, github_run_nonce(key))

    @classmethod
    def find(cls, text: str) -> RunNamespace | None:
        """Recover the namespace whose tag a title, name or branch carries.

        Args:
            text: The text to search.

        Returns:
            The namespace of the first tag in the text, or None if it holds none.
        """
        match = TAG_PATTERN.search(text)
        if match is None:
            return None
        started = datetime.strptime(match["stamp"], STAMP_FORMAT).replace(tzinfo=UTC)
        return cls(started, match["nonce"])

    @property
    def run_id(self) -> str:
        """The run's id: its start time and nonce."""
        return f"{self.started_at.strftime(STAMP_FORMAT)}-{self.nonce}"

    @property
    def tag(self) -> str:
        """The marker every object of the run carries."""
        return f"{TAG_PREFIX}-{self.run_id}"

    @property
    def dynamo_prefix(self) -> str:
        """The key prefix the run's rows take in a shared cloud table."""
        return f"{self.tag}#"

    def title(self, text: str) -> str:
        """Tag an issue or pull request title.

        Args:
            text: The title.

        Returns:
            The title, led by the run's tag.
        """
        return f"[{self.tag}] {text}"

    def name(self, text: str) -> str:
        """Tag a project, label or SME name.

        Args:
            text: The name.

        Returns:
            The name, led by the run's tag.
        """
        return f"{self.tag}-{text}"

    def branch(self, text: str) -> str:
        """Tag a branch name.

        Args:
            text: The branch's own name.

        Returns:
            The branch, under a directory named for the run's tag.
        """
        return f"{self.tag}/{text}"

    def data_dir(self, root: Path) -> Path:
        """Give the run its own local data directory, for its SQLite files.

        Args:
            root: The directory the run's directory goes under.

        Returns:
            The run's directory, which is not created here.
        """
        return root / self.tag

    def owns(self, text: str) -> bool:
        """Tell whether a title, name or branch carries this run's tag.

        Args:
            text: The text to check.

        Returns:
            True if its tag is this run's.
        """
        return RunNamespace.find(text) == self


def older_than(now: datetime, age: timedelta = SWEEP_AGE) -> RunFilter:
    """Select runs that started more than an age ago.

    Args:
        now: The current time.
        age: How old a run must be to be selected.

    Returns:
        The filter.
    """
    return lambda run: now - run.started_at > age


def only(namespace: RunNamespace) -> RunFilter:
    """Select one run.

    Args:
        namespace: The run.

    Returns:
        The filter.
    """
    return lambda run: run == namespace


def github_run_nonce(key: str) -> str:
    """Derive the nonce of a GitHub Actions run attempt's namespace.

    Args:
        key: The run's id and attempt, as `RUN_ID-ATTEMPT`.

    Returns:
        The nonce every namespace of that run attempt carries.

    Raises:
        ValueError: If the key is not two positive integers joined by a hyphen.
    """
    if GITHUB_RUN_PATTERN.fullmatch(key) is None:
        msg = f"not a GitHub run id and attempt: {key!r}"
        raise ValueError(msg)
    return hashlib.sha256(f"github-actions-{key}".encode()).hexdigest()[:NONCE_DIGITS]


def github_run(key: str) -> RunFilter:
    """Select the run of one GitHub Actions run attempt, however old it is.

    Args:
        key: The run's id and attempt, as `RUN_ID-ATTEMPT`.

    Returns:
        The filter.
    """
    nonce = github_run_nonce(key)
    return lambda run: run.nonce == nonce


class LeftoverKind(IntEnum):
    """What a leftover object is, in the order a sweep removes them.

    Pull requests close before their branches are deleted, and issues, documents and
    initiatives go before the projects and labels they hang off.
    """

    PULL_REQUEST = 1
    BRANCH = 2
    ISSUE = 3
    DOCUMENT = 4
    INITIATIVE = 5
    PROJECT = 6
    LABEL = 7


@dataclass(frozen=True, slots=True)
class Leftover:
    """One live object an e2e run created.

    Attributes:
        system: The service it lives on.
        kind: What it is.
        ident: The id the service deletes it by.
        label: Its tagged title, name or branch, for the report.
        run: The run that created it.
    """

    system: str
    kind: LeftoverKind
    ident: str
    label: str
    run: RunNamespace


class Cleaner(Protocol):
    """Finds and removes the tagged objects e2e runs left on one live service."""

    @property
    def system(self) -> str:
        """The service's name, for the report."""
        ...

    async def leftovers(self) -> Sequence[Leftover]:
        """List every object on the service that carries an e2e run's tag.

        Returns:
            The tagged objects. Objects without a well-formed tag are never listed.
        """
        ...

    async def remove(self, leftover: Leftover) -> None:
        """Delete, close or archive one tagged object.

        Args:
            leftover: The object.

        Raises:
            LeftoverKeptError: If the cleaner leaves this kind of object in place.
        """
        ...


class LeftoverKeptError(Exception):
    """Raised by a cleaner that leaves a selected object in place on purpose.

    A sweep counts the object as kept rather than failed, for a cleaner that lacks
    the credential to remove that kind of object.
    """


@dataclass(slots=True)
class SweepReport:
    """What a sweep removed, kept and failed on.

    Attributes:
        removed: The objects removed.
        kept: The tagged objects left alone because their run was not selected, or
            because their cleaner may not remove them.
        failed: Each object or service the sweep could not handle, with the error.
    """

    removed: list[Leftover] = field(default_factory=list[Leftover])
    kept: list[Leftover] = field(default_factory=list[Leftover])
    failed: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])

    @property
    def ok(self) -> bool:
        """Whether nothing failed."""
        return not self.failed

    def summary(self) -> str:
        """Describe the sweep in one line per object, without secrets.

        Returns:
            The summary.
        """
        lines = [f"removed {len(self.removed)}, kept {len(self.kept)}, failed {len(self.failed)}"]
        lines.extend(
            f"removed {item.system} {item.kind.name.lower()} {item.label}" for item in self.removed
        )
        lines.extend(f"failed {what}: {error}" for what, error in self.failed)
        return "\n".join(lines)


def _describe(error: Exception) -> str:
    """Name an error without its traceback.

    Args:
        error: The error.

    Returns:
        Its type and message.
    """
    return f"{type(error).__name__}: {error}"


async def sweep(cleaners: Sequence[Cleaner], select: RunFilter) -> SweepReport:
    """Remove the tagged objects of every selected run from every service.

    Services are swept concurrently, and so are a service's objects of one kind; kinds
    still go in `LeftoverKind` order, so dependents are removed before what they hang
    off. One failure does not stop the rest: every other object is still tried, and the
    report lists what failed.

    Args:
        cleaners: One cleaner per live service.
        select: Which runs' objects to remove.

    Returns:
        The report.
    """
    report = SweepReport()
    async with anyio.create_task_group() as group:
        for cleaner in cleaners:
            group.start_soon(_sweep_service, cleaner, select, report)
    return report


async def _sweep_service(cleaner: Cleaner, select: RunFilter, report: SweepReport) -> None:
    """Remove one service's selected objects, one kind at a time, into a shared report.

    Args:
        cleaner: The service's cleaner.
        select: Which runs' objects to remove.
        report: The report to add to.
    """
    try:
        found = await cleaner.leftovers()
    except Exception as error:  # noqa: BLE001
        report.failed.append((f"listing {cleaner.system}", _describe(error)))
        return
    limiter = anyio.CapacityLimiter(SWEEP_CONCURRENCY)
    for _, of_kind in groupby(sorted(found, key=lambda item: item.kind), lambda item: item.kind):
        async with anyio.create_task_group() as group:
            for leftover in of_kind:
                if select(leftover.run):
                    group.start_soon(_remove, cleaner, leftover, report, limiter)
                else:
                    report.kept.append(leftover)


async def _remove(
    cleaner: Cleaner, leftover: Leftover, report: SweepReport, limiter: anyio.CapacityLimiter
) -> None:
    """Remove one object, recording the outcome in the report.

    Args:
        cleaner: The service's cleaner.
        leftover: The object.
        report: The report to add to.
        limiter: Bounds how many removals the service runs at once.
    """
    async with limiter:
        try:
            await cleaner.remove(leftover)
        except LeftoverKeptError:
            report.kept.append(leftover)
        except Exception as error:  # noqa: BLE001
            what = f"{leftover.system} {leftover.kind.name.lower()} {leftover.label}"
            report.failed.append((what, _describe(error)))
        else:
            report.removed.append(leftover)


async def sweep_until_settled(
    cleaners: Sequence[Cleaner], select: RunFilter, passes: int = SWEEP_PASSES
) -> SweepReport:
    """Sweep again and again until a pass removes nothing, fails, or the passes run out.

    A service may list only a bounded window of its objects, as Standupless does
    with projects, so one pass can leave objects the window did not reach. Each
    pass that removes something frees room for the next to list more.

    Args:
        cleaners: One cleaner per live service.
        select: Which runs' objects to remove.
        passes: The most passes to make.

    Returns:
        Every pass's removals, with what the last pass kept and failed on.
    """
    removed: list[Leftover] = []
    report = SweepReport()
    for _ in range(passes):
        report = await sweep(cleaners, select)
        removed.extend(report.removed)
        if not report.removed or not report.ok:
            break
    return SweepReport(removed=removed, kept=report.kept, failed=report.failed)


class Teardown:
    """Cleanups a run registers as it goes, run newest first when the run ends."""

    def __init__(self) -> None:
        """Start with nothing to clean up."""
        self._steps: list[tuple[str, Cleanup]] = []

    def defer(self, description: str, cleanup: Cleanup) -> None:
        """Register a cleanup.

        Args:
            description: What it removes, named if it fails.
            cleanup: Removes it.
        """
        self._steps.append((description, cleanup))

    async def run(self) -> None:
        """Run every registered cleanup, newest first, even after one fails.

        Raises:
            ExceptionGroup: If any cleanup failed, holding each failure.
        """
        errors: list[Exception] = []
        while self._steps:
            description, cleanup = self._steps.pop()
            try:
                await cleanup()
            except Exception as error:  # noqa: BLE001
                errors.append(RuntimeError(f"cleanup of {description} failed: {_describe(error)}"))
        if errors:
            msg = "e2e teardown left objects behind"
            raise ExceptionGroup(msg, errors)
