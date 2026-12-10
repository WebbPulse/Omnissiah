"""The behavioural contract every Omnissiah `SessionStore` must meet, as a reusable test base.

A store's test module subclasses `SessionStoreContract` and provides a `store_factory`
fixture that returns a callable making a fresh, empty store on each call. The contract runs
the Claude Agent SDK's own conformance suite, then the guarantees Omnissiah adds on top:
`uuid` deduplication, ordering under concurrent appends, and a property-based round trip.

A store that also implements `FencedSessionStore` subclasses `FencedSessionStoreContract`
too, and adds a `fenced_stores` fixture: a callable making a new store instance over one
backing store shared by every call, as separate hosts share a bucket or a data directory.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import TYPE_CHECKING, Any, cast

import pytest
from claude_agent_sdk.testing import run_session_store_conformance
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from omnissiah.core import (
    AgentId,
    Lease,
    LeaseFencedSessionStore,
    LeaseLostError,
    TurnFence,
    Wake,
)
from tests.fakes import ManualClock

if TYPE_CHECKING:
    from collections.abc import Callable

    from claude_agent_sdk import SessionKey, SessionStore, SessionStoreEntry

    from omnissiah.core import FencedSessionStore

    StoreFactory = Callable[[], SessionStore]
    FencedFactory = Callable[[], FencedSessionStore]

KEY: SessionKey = {"project_key": "sme", "session_id": "session-1"}
OTHER_PROJECT: SessionKey = {"project_key": "other-sme", "session_id": "session-1"}
TTL = timedelta(minutes=5)

json_scalars = (
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=10)
)
json_values = st.recursive(
    json_scalars,
    lambda children: (
        st.lists(children, max_size=3) | st.dictionaries(st.text(max_size=5), children, max_size=3)
    ),
    max_leaves=6,
)


@st.composite
def entries(draw: st.DrawFn) -> SessionStoreEntry:
    """Draw a transcript entry, with a `uuid` from a small pool so duplicates are common.

    Args:
        draw: Hypothesis's draw function.

    Returns:
        An entry with a `type`, a payload and, usually, a `uuid`.
    """
    entry: dict[str, Any] = {"type": draw(st.text(max_size=8)), "payload": draw(json_values)}
    uuid = draw(st.none() | st.sampled_from(["u1", "u2", "u3", "u4", "u5"]))
    if uuid is not None:
        entry["uuid"] = uuid
    return cast("SessionStoreEntry", entry)


def expected_after(batches: list[list[SessionStoreEntry]]) -> list[SessionStoreEntry]:
    """Model what a store holds after a series of appends.

    Args:
        batches: The appended batches, in order.

    Returns:
        Every entry in order, keeping only the first entry for each `uuid`.
    """
    seen: set[str] = set()
    kept: list[SessionStoreEntry] = []
    for batch in batches:
        for entry in batch:
            uuid = entry.get("uuid")
            if uuid is not None:
                if uuid in seen:
                    continue
                seen.add(uuid)
            kept.append(entry)
    return kept


def entry(**fields: object) -> SessionStoreEntry:
    """Build a transcript entry with a fixed `type`.

    Args:
        **fields: The entry's other fields.

    Returns:
        The entry.
    """
    return cast("SessionStoreEntry", {"type": "x", **fields})


class SessionStoreContract:
    """Contract tests shared by every `SessionStore`; subclass it and add `store_factory`."""

    def test_sdk_conformance(self, store_factory: StoreFactory) -> None:
        """The store passes the Claude Agent SDK's conformance suite."""
        asyncio.run(run_session_store_conformance(store_factory))

    def test_repeated_uuid_across_appends_is_a_no_op(self, store_factory: StoreFactory) -> None:
        """Appending an entry whose `uuid` is already stored changes nothing."""
        store = store_factory()

        async def scenario() -> list[SessionStoreEntry] | None:
            """Append a batch, then retry it with one new entry.

            Returns:
                The stored transcript.
            """
            await store.append(KEY, [entry(uuid="a", n=1), entry(uuid="b", n=2)])
            await store.append(KEY, [entry(uuid="a", n=99), entry(uuid="c", n=3)])
            return await store.load(KEY)

        assert asyncio.run(scenario()) == [
            entry(uuid="a", n=1),
            entry(uuid="b", n=2),
            entry(uuid="c", n=3),
        ]

    def test_repeated_uuid_within_a_batch_keeps_the_first(
        self, store_factory: StoreFactory
    ) -> None:
        """A batch that repeats a `uuid` stores only its first entry with that `uuid`."""
        store = store_factory()

        async def scenario() -> list[SessionStoreEntry] | None:
            """Append one batch with a repeated uuid.

            Returns:
                The stored transcript.
            """
            await store.append(KEY, [entry(uuid="a", n=1), entry(uuid="a", n=2)])
            return await store.load(KEY)

        assert asyncio.run(scenario()) == [entry(uuid="a", n=1)]

    def test_entries_without_uuid_are_never_deduplicated(self, store_factory: StoreFactory) -> None:
        """Identical entries without a `uuid` are all kept."""
        store = store_factory()

        async def scenario() -> list[SessionStoreEntry] | None:
            """Append the same uuid-less entry twice.

            Returns:
                The stored transcript.
            """
            await store.append(KEY, [entry(title="t")])
            await store.append(KEY, [entry(title="t")])
            return await store.load(KEY)

        assert asyncio.run(scenario()) == [entry(title="t"), entry(title="t")]

    def test_dedup_is_per_key(self, store_factory: StoreFactory) -> None:
        """The same `uuid` under a different key is stored again."""
        store = store_factory()
        other: SessionKey = {**KEY, "subpath": "subagents/agent-1"}

        async def scenario() -> tuple[object, object]:
            """Append the same entry to two keys.

            Returns:
                Both stored transcripts.
            """
            await store.append(KEY, [entry(uuid="a")])
            await store.append(other, [entry(uuid="a")])
            return await store.load(KEY), await store.load(other)

        assert asyncio.run(scenario()) == ([entry(uuid="a")], [entry(uuid="a")])

    def test_concurrent_appends_keep_call_order(self, store_factory: StoreFactory) -> None:
        """Appends started concurrently on one key land whole and in call order."""
        store = store_factory()
        batches = [[entry(uuid=f"{i}-{j}", i=i, j=j) for j in range(5)] for i in range(40)]

        async def scenario() -> list[SessionStoreEntry] | None:
            """Start every append at once.

            Returns:
                The stored transcript.
            """
            await asyncio.gather(*(store.append(KEY, batch) for batch in batches))
            return await store.load(KEY)

        assert asyncio.run(scenario()) == [item for batch in batches for item in batch]

    @settings(
        max_examples=50,
        deadline=None,
        suppress_health_check=[
            HealthCheck.function_scoped_fixture,
            HealthCheck.differing_executors,
        ],
    )
    @given(batches=st.lists(st.lists(entries(), max_size=4), max_size=4))
    def test_append_load_round_trip(
        self, store_factory: StoreFactory, batches: list[list[SessionStoreEntry]]
    ) -> None:
        """Loading returns every appended entry in order, minus repeated uuids."""
        store = store_factory()

        async def scenario() -> list[SessionStoreEntry] | None:
            """Append every batch, then load.

            Returns:
                The stored transcript.
            """
            for batch in batches:
                await store.append(KEY, batch)
            return await store.load(KEY)

        expected = expected_after(batches)
        assert asyncio.run(scenario()) == (expected or None)


def lease(clock: ManualClock, token: int) -> Lease:
    """Build a lease on the contract's SME that expires one TTL from now.

    Args:
        clock: The clock the expiry is measured from.
        token: The fencing token.

    Returns:
        The lease.
    """
    agent = AgentId(KEY["project_key"])
    return Lease(agent, Wake(agent, ()), str(token), f"holder-{token}", clock() + TTL)


class FencedSessionStoreContract:
    """Fencing tests shared by every `FencedSessionStore`; subclass it and add `fenced_stores`."""

    def test_current_token_writes(self, fenced_stores: FencedFactory) -> None:
        """A write whose token is the fence, or raises it, is stored."""
        store = fenced_stores()

        async def scenario() -> list[SessionStoreEntry] | None:
            """Fence, write at the fence, then write with a larger token.

            Returns:
                The stored transcript.
            """
            await store.fence(KEY["project_key"], 1)
            await store.fence(KEY["project_key"], 1)
            await store.append_fenced(KEY, [entry(uuid="a")], 1)
            await store.append_fenced(KEY, [entry(uuid="b")], 2)
            return await store.load(KEY)

        assert asyncio.run(scenario()) == [entry(uuid="a"), entry(uuid="b")]

    def test_superseded_append_stores_nothing(self, fenced_stores: FencedFactory) -> None:
        """An append below the fence raises `LeaseLostError` and stores nothing."""
        store = fenced_stores()

        async def scenario() -> list[SessionStoreEntry] | None:
            """Write at token 1, raise the fence to 2, then try token 1 again.

            Returns:
                The stored transcript.
            """
            await store.append_fenced(KEY, [entry(uuid="a")], 1)
            await store.fence(KEY["project_key"], 2)
            with pytest.raises(LeaseLostError):
                await store.append_fenced(KEY, [entry(uuid="b")], 1)
            return await store.load(KEY)

        assert asyncio.run(scenario()) == [entry(uuid="a")]

    def test_a_larger_write_raises_the_fence(self, fenced_stores: FencedFactory) -> None:
        """A write with a larger token supersedes every smaller one, fence included."""
        store = fenced_stores()

        async def scenario() -> None:
            """Write with token 3, then try to fence and write with token 2."""
            await store.append_fenced(KEY, [entry(uuid="a")], 3)
            with pytest.raises(LeaseLostError):
                await store.fence(KEY["project_key"], 2)
            with pytest.raises(LeaseLostError):
                await store.append_fenced(KEY, [entry(uuid="b")], 2)

        asyncio.run(scenario())

    def test_superseded_delete_keeps_the_transcript(self, fenced_stores: FencedFactory) -> None:
        """A delete below the fence raises `LeaseLostError` and deletes nothing."""
        store = fenced_stores()

        async def scenario() -> tuple[object, object]:
            """Write, raise the fence, try a stale delete, then a current one.

            Returns:
                The transcript after the stale delete and after the current one.
            """
            await store.append_fenced(KEY, [entry(uuid="a")], 1)
            await store.fence(KEY["project_key"], 2)
            with pytest.raises(LeaseLostError):
                await store.delete_fenced(KEY, 1)
            kept = await store.load(KEY)
            await store.delete_fenced(KEY, 2)
            return kept, await store.load(KEY)

        assert asyncio.run(scenario()) == ([entry(uuid="a")], None)

    def test_fences_are_per_project_key(self, fenced_stores: FencedFactory) -> None:
        """One SME's fence does not refuse another SME's writes."""
        store = fenced_stores()

        async def scenario() -> list[SessionStoreEntry] | None:
            """Raise one SME's fence high, then write another SME's transcript low.

            Returns:
                The other SME's transcript.
            """
            await store.fence(KEY["project_key"], 9)
            await store.append_fenced(OTHER_PROJECT, [entry(uuid="a")], 1)
            return await store.load(OTHER_PROJECT)

        assert asyncio.run(scenario()) == [entry(uuid="a")]

    def test_unfenced_writes_are_unaffected(self, fenced_stores: FencedFactory) -> None:
        """Plain `append` and `delete` ignore the fence, for callers holding no lease."""
        store = fenced_stores()

        async def scenario() -> list[SessionStoreEntry] | None:
            """Raise the fence, then append without a token.

            Returns:
                The stored transcript.
            """
            await store.fence(KEY["project_key"], 5)
            await store.append(KEY, [entry(uuid="a")])
            return await store.load(KEY)

        assert asyncio.run(scenario()) == [entry(uuid="a")]

    def test_a_fence_raised_on_another_host_refuses_the_stale_holder(
        self, fenced_stores: FencedFactory
    ) -> None:
        """A successor's fence on another instance refuses the old holder's next write."""
        old, new = fenced_stores(), fenced_stores()

        async def scenario() -> list[SessionStoreEntry] | None:
            """Write on the old host, fence on the new one, then write on the old again.

            Returns:
                The transcript as the new host reads it.
            """
            await old.append_fenced(KEY, [entry(uuid="a")], 1)
            await new.fence(KEY["project_key"], 2)
            with pytest.raises(LeaseLostError):
                await old.append_fenced(KEY, [entry(uuid="b")], 1)
            with pytest.raises(LeaseLostError):
                await old.delete_fenced(KEY, 1)
            return await new.load(KEY)

        assert asyncio.run(scenario()) == [entry(uuid="a")]

    def test_a_reclaimed_turn_cannot_write(self, fenced_stores: FencedFactory) -> None:
        """Through `TurnFence`, a turn whose lease was reclaimed is refused mid-turn."""
        clock = ManualClock()
        old_host = LeaseFencedSessionStore(fenced_stores(), clock)
        new_host = LeaseFencedSessionStore(fenced_stores(), clock)
        stale, fresh = lease(clock, 1), lease(clock, 2)

        async def successor() -> None:
            """Start the successor's turn on its own host and write once."""
            async with TurnFence(new_host.store, lambda: fresh).held(KEY["project_key"]):
                await new_host.append(KEY, [entry(uuid="c")])

        async def scenario() -> list[SessionStoreEntry] | None:
            """Run the old turn, start the successor's turn, then write from the old one.

            Returns:
                The transcript after both turns.
            """
            async with TurnFence(old_host.store, lambda: stale).held(KEY["project_key"]):
                await old_host.append(KEY, [entry(uuid="a")])
                await asyncio.create_task(successor())
                with pytest.raises(LeaseLostError):
                    await old_host.append(KEY, [entry(uuid="b")])
            with pytest.raises(LeaseLostError):
                async with TurnFence(old_host.store, lambda: stale).held(KEY["project_key"]):
                    pass
            return await new_host.load(KEY)

        assert asyncio.run(scenario()) == [entry(uuid="a"), entry(uuid="c")]

    def test_an_expired_turn_cannot_write(self, fenced_stores: FencedFactory) -> None:
        """Through `TurnFence`, a turn whose lease expired is refused even before reclaim."""
        clock = ManualClock()
        store = LeaseFencedSessionStore(fenced_stores(), clock)
        held = lease(clock, 1)

        async def scenario() -> list[SessionStoreEntry] | None:
            """Write, let the lease lapse, then write again.

            Returns:
                The stored transcript.
            """
            async with TurnFence(store.store, lambda: held).held(KEY["project_key"]):
                await store.append(KEY, [entry(uuid="a")])
                clock.advance(TTL)
                with pytest.raises(LeaseLostError):
                    await store.append(KEY, [entry(uuid="b")])
                with pytest.raises(LeaseLostError):
                    await store.delete(KEY)
            return await store.load(KEY)

        assert asyncio.run(scenario()) == [entry(uuid="a")]
