"""Tests for session-store logic and the in-memory store's SDK conformance."""

from collections.abc import Callable
from pathlib import PurePosixPath

import claude_agent_sdk
import pytest
from claude_agent_sdk.testing import run_session_store_conformance

from omnissiah.core import (
    AgentId,
    SessionKey,
    SessionStoreEntry,
    agent_workdir,
    latest_session,
    unseen_entries,
)
from omnissiah.core.interfaces import FencedSessionStore
from tests.fakes import InMemorySessionStore
from tests.session_store_contract import FencedSessionStoreContract, SessionStoreContract

pytestmark = pytest.mark.anyio

KEY: SessionKey = {"project_key": "-work-sme", "session_id": "s1"}


class SdkSessionStore(InMemorySessionStore, claude_agent_sdk.SessionStore):
    """The in-memory store, declared as the SDK's protocol to prove the shapes line up."""


class TestInMemorySessionStoreContract(SessionStoreContract):
    """The shared `SessionStore` contract, run against the in-memory fake."""

    @pytest.fixture
    def store_factory(self) -> Callable[[], claude_agent_sdk.SessionStore]:
        """Make in-memory stores.

        Returns:
            A callable that makes an empty store on each call.
        """
        return SdkSessionStore


class TestInMemorySessionStoreFencing(FencedSessionStoreContract):
    """The shared fencing contract, run against the in-memory fake."""

    @pytest.fixture
    def fenced_stores(self) -> Callable[[], FencedSessionStore]:
        """Hand out one shared in-memory store, which stands in for every host.

        Returns:
            A callable that returns the same store on each call.
        """
        store = InMemorySessionStore()
        return lambda: store


def test_unseen_entries_dedupes_on_uuid_only() -> None:
    """Known and repeated uuids are dropped and entries without one are kept."""
    entries: list[SessionStoreEntry] = [
        {"type": "user", "uuid": "a"},
        {"type": "title"},
        {"type": "user", "uuid": "b"},
        {"type": "user", "uuid": "b"},
        {"type": "title"},
    ]
    assert unseen_entries({"a"}, entries) == [
        {"type": "title"},
        {"type": "user", "uuid": "b"},
        {"type": "title"},
    ]


def test_latest_session() -> None:
    """The newest session wins, and ties go to the greater ID."""
    assert latest_session([]) is None
    assert (
        latest_session(
            [
                {"session_id": "old", "mtime": 1},
                {"session_id": "b", "mtime": 5},
                {"session_id": "c", "mtime": 5},
            ]
        )
        == "c"
    )


def test_agent_workdir() -> None:
    """Agents run in a fixed directory, and unsafe IDs are rejected."""
    assert agent_workdir(AgentId("core-sme")) == PurePosixPath("/work/core-sme")
    for bad in ("../etc", "Core", "a/b", ""):
        with pytest.raises(ValueError, match="slug"):
            agent_workdir(AgentId(bad))


async def test_in_memory_store_passes_sdk_conformance() -> None:
    """The in-memory store passes the Agent SDK's own conformance suite."""
    await run_session_store_conformance(
        SdkSessionStore, skip_optional=frozenset({"list_session_summaries"})
    )


async def test_append_is_idempotent_for_retried_batches() -> None:
    """Appending a batch again, as the SDK does on retry, stores nothing new."""
    store = InMemorySessionStore()
    batch: list[SessionStoreEntry] = [{"type": "user", "uuid": "a"}, {"type": "x", "uuid": "b"}]
    await store.append(KEY, batch)
    await store.append(KEY, batch)
    assert await store.load(KEY) == batch
