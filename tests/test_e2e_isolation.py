"""Tests for the e2e run namespaces, teardown and orphan sweep."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import anyio
import pytest

from tests.e2e.isolation import (
    Leftover,
    LeftoverKind,
    RunNamespace,
    Teardown,
    github_run,
    github_run_nonce,
    older_than,
    only,
    sweep,
)

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 12, 9, 12, 30, 15, 999, tzinfo=UTC)


def test_a_namespace_tags_every_kind_of_object_recoverably() -> None:
    """Titles, names, branches and data directories all carry the run's tag."""
    run = RunNamespace.new(NOW)
    assert run.started_at == NOW.replace(microsecond=0)
    assert run.tag.startswith("omx-e2e-20261209T123015Z-")
    for text in (run.title("t"), run.name("p"), run.branch("b"), run.dynamo_prefix):
        assert RunNamespace.find(text) == run
        assert run.owns(text)
    assert run.data_dir(Path("/tmp/e2e")) == Path("/tmp/e2e") / run.tag  # noqa: S108
    assert run.branch("fix") == f"{run.tag}/fix"


def test_two_runs_started_together_never_share_a_tag() -> None:
    """The nonce keeps runs that start in the same second apart."""
    first, second = RunNamespace.new(NOW), RunNamespace.new(NOW)
    assert first != second
    assert not first.owns(second.title("t"))


def test_a_github_run_attempt_derives_the_same_namespace_every_time() -> None:
    """The nonce comes from the run's id and attempt, so a later step can recompute it."""
    environ = {"GITHUB_RUN_ID": "12345678901", "GITHUB_RUN_ATTEMPT": "1"}
    first = RunNamespace.for_environment(environ, NOW)
    later = RunNamespace.for_environment(environ, NOW + timedelta(minutes=3))
    assert first.nonce == later.nonce == github_run_nonce("12345678901-1")
    assert first.started_at == NOW.replace(microsecond=0)
    assert RunNamespace.find(first.title("t")) == first


def test_each_github_run_attempt_gets_its_own_nonce() -> None:
    """A re-run attempt and a different run never share a nonce with the first attempt."""
    nonces = {
        github_run_nonce("12345678901-1"),
        github_run_nonce("12345678901-2"),
        github_run_nonce("12345678902-1"),
    }
    assert len(nonces) == 3


@pytest.mark.parametrize(
    "environ",
    [
        {},
        {"GITHUB_RUN_ID": "12345678901"},
        {"GITHUB_RUN_ATTEMPT": "1"},
        {"GITHUB_RUN_ID": "", "GITHUB_RUN_ATTEMPT": "1"},
        {"GITHUB_RUN_ID": "not-a-number", "GITHUB_RUN_ATTEMPT": "1"},
    ],
)
def test_a_local_run_keeps_a_random_nonce(environ: dict[str, str]) -> None:
    """Without a complete GitHub run id and attempt, two runs still never share a tag."""
    first = RunNamespace.for_environment(environ, NOW)
    second = RunNamespace.for_environment(environ, NOW)
    assert first != second
    assert RunNamespace.find(first.title("t")) == first


def test_a_github_run_filter_selects_only_that_attempt_however_young() -> None:
    """The cancel sweep selects its own run even a second old, and no other run."""
    mine = RunNamespace.for_environment({"GITHUB_RUN_ID": "77", "GITHUB_RUN_ATTEMPT": "3"}, NOW)
    retry = RunNamespace.for_environment({"GITHUB_RUN_ID": "77", "GITHUB_RUN_ATTEMPT": "4"}, NOW)
    select = github_run("77-3")
    assert select(mine)
    assert not select(retry)
    assert not select(RunNamespace.new(NOW))


@pytest.mark.parametrize("key", ["77", "77-", "-3", "077-3", "77-0", "77-3-1", "x-3"])
def test_a_malformed_github_run_key_is_refused(key: str) -> None:
    """Only `RUN_ID-ATTEMPT` with positive integers names a run attempt."""
    with pytest.raises(ValueError, match="not a GitHub run id and attempt"):
        github_run_nonce(key)


@pytest.mark.parametrize(
    "text",
    [
        "no tag here",
        "omx-e2e-20261209T123015Z-zzzzzzzz",
        "omx-e2e-20261209T123015Z-abc",
        "omx-e2e-20261209T123015Z-abcdef0123",
        "omx-e2e-2026129T123015Z-abcdef01",
    ],
)
def test_text_without_a_well_formed_tag_belongs_to_no_run(text: str) -> None:
    """Only an exact tag is recognised, so nothing else can be swept."""
    assert RunNamespace.find(text) is None


def test_age_filters_select_old_runs_and_one_run() -> None:
    """A sweep by age leaves young runs alone, and a run's own teardown selects only it."""
    old = RunNamespace.new(NOW - timedelta(hours=25))
    young = RunNamespace.new(NOW - timedelta(hours=23))
    assert older_than(NOW)(old)
    assert not older_than(NOW)(young)
    assert only(young)(young)
    assert not only(young)(old)


@dataclass(slots=True)
class FakeCleaner:
    """A tenant holding tagged objects in memory.

    Attributes:
        objects: The objects still on the tenant.
        refuse: Idents whose removal fails.
        broken: Whether listing fails.
        removed: The idents removed, in order.
    """

    objects: list[Leftover] = field(default_factory=list[Leftover])
    refuse: set[str] = field(default_factory=set[str])
    broken: bool = False
    removed: list[str] = field(default_factory=list[str])

    @property
    def system(self) -> str:
        """The tenant's name."""
        return "fake"

    async def leftovers(self) -> list[Leftover]:
        """List the objects.

        Returns:
            The objects.

        Raises:
            ConnectionError: If the tenant is broken.
        """
        if self.broken:
            msg = "tenant unreachable"
            raise ConnectionError(msg)
        return list(self.objects)

    async def remove(self, leftover: Leftover) -> None:
        """Remove an object unless refused.

        Args:
            leftover: The object.

        Raises:
            PermissionError: If its removal is refused.
        """
        if leftover.ident in self.refuse:
            msg = "forbidden"
            raise PermissionError(msg)
        self.objects.remove(leftover)
        self.removed.append(leftover.ident)


def _object(run: RunNamespace, kind: LeftoverKind, ident: str) -> Leftover:
    """Build a tagged object.

    Args:
        run: Its run.
        kind: What it is.
        ident: Its id.

    Returns:
        The object.
    """
    return Leftover("fake", kind, ident, run.name(ident), run)


async def test_sweep_removes_selected_runs_in_dependency_order() -> None:
    """Pull requests go before branches and issues before projects; other runs stay."""
    mine, theirs = RunNamespace.new(NOW), RunNamespace.new(NOW)
    cleaner = FakeCleaner(
        [
            _object(mine, LeftoverKind.PROJECT, "p"),
            _object(mine, LeftoverKind.BRANCH, "b"),
            _object(theirs, LeftoverKind.ISSUE, "x"),
            _object(mine, LeftoverKind.ISSUE, "i"),
            _object(mine, LeftoverKind.PULL_REQUEST, "1"),
        ]
    )

    report = await sweep([cleaner], only(mine))

    assert report.ok
    assert cleaner.removed == ["1", "b", "i", "p"]
    assert [item.ident for item in report.kept] == ["x"]
    assert [item.ident for item in cleaner.objects] == ["x"]
    assert report.summary().startswith("removed 4, kept 1, failed 0")


async def test_sweep_keeps_going_past_failures_and_reports_them() -> None:
    """A refused removal or an unreachable tenant does not stop the rest of the sweep."""
    run = RunNamespace.new(NOW)
    healthy = FakeCleaner(
        [_object(run, LeftoverKind.ISSUE, "a"), _object(run, LeftoverKind.ISSUE, "b")],
        refuse={"a"},
    )

    report = await sweep([FakeCleaner(broken=True), healthy], only(run))

    assert not report.ok
    assert healthy.removed == ["b"]
    assert report.failed[0] == ("listing fake", "ConnectionError: tenant unreachable")
    assert report.failed[1][1] == "PermissionError: forbidden"
    assert "failed fake issue" in report.summary()


@dataclass(slots=True)
class Rendezvous:
    """Holds every arrival until the expected number have arrived.

    Attributes:
        expected: How many arrivals release them all.
        arrived: How many have arrived so far.
        released: Set once every expected arrival is in.
    """

    expected: int
    arrived: int = 0
    released: anyio.Event = field(default_factory=anyio.Event)

    async def arrive(self) -> None:
        """Arrive, and wait until every expected arrival is in."""
        self.arrived += 1
        if self.arrived == self.expected:
            self.released.set()
        await self.released.wait()


@dataclass(slots=True)
class MeetingCleaner:
    """A tenant whose removals each wait at a shared rendezvous before completing.

    Attributes:
        objects: The objects on the tenant.
        meeting: Where each removal waits.
        name: The tenant's name.
    """

    objects: list[Leftover]
    meeting: Rendezvous
    name: str

    @property
    def system(self) -> str:
        """The tenant's name."""
        return self.name

    async def leftovers(self) -> list[Leftover]:
        """List the objects.

        Returns:
            The objects.
        """
        return list(self.objects)

    async def remove(self, leftover: Leftover) -> None:
        """Wait at the rendezvous, then remove the object.

        Args:
            leftover: The object.
        """
        await self.meeting.arrive()
        self.objects.remove(leftover)


async def test_sweep_removes_across_services_and_within_a_kind_concurrently() -> None:
    """Every service's same-kind removals are in flight together, not one after another."""
    run = RunNamespace.new(NOW)
    meeting = Rendezvous(expected=4)
    cleaners = [
        MeetingCleaner(
            [_object(run, LeftoverKind.ISSUE, f"{name}-{n}") for n in range(2)], meeting, name
        )
        for name in ("first", "second")
    ]

    with anyio.fail_after(1):
        report = await sweep(cleaners, only(run))

    assert report.ok
    assert len(report.removed) == 4
    assert all(not cleaner.objects for cleaner in cleaners)


async def test_teardown_runs_every_cleanup_newest_first_even_after_a_failure() -> None:
    """Every cleanup runs once, in reverse, and the failures surface together."""
    calls: list[str] = []
    teardown = Teardown()

    def step(name: str, *, fail: bool = False) -> None:
        """Register a cleanup that records its call.

        Args:
            name: Its name.
            fail: Whether it raises.
        """

        async def cleanup() -> None:
            """Record the call and maybe fail.

            Raises:
                OSError: If told to fail.
            """
            calls.append(name)
            if fail:
                raise OSError(name)

        teardown.defer(name, cleanup)

    step("first")
    step("second", fail=True)
    step("third")

    with pytest.raises(ExceptionGroup) as raised:
        await teardown.run()

    assert calls == ["third", "second", "first"]
    (error,) = raised.value.exceptions
    assert "cleanup of second failed: OSError: second" in str(error)
    await teardown.run()
    assert calls == ["third", "second", "first"]
