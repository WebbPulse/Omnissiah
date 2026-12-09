"""The behavioural contract every Omnissiah `SessionStore` must meet, as a reusable test base.

A store's test module subclasses `SessionStoreContract` and provides a `store_factory`
fixture that returns a callable making a fresh, empty store on each call. The contract runs
the Claude Agent SDK's own conformance suite, then the guarantees Omnissiah adds on top:
`uuid` deduplication, ordering under concurrent appends, and a property-based round trip.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast

from claude_agent_sdk.testing import run_session_store_conformance
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

if TYPE_CHECKING:
    from collections.abc import Callable

    from claude_agent_sdk import SessionKey, SessionStore, SessionStoreEntry

    StoreFactory = Callable[[], SessionStore]

KEY: SessionKey = {"project_key": "sme", "session_id": "session-1"}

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
