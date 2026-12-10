"""Tests for the on-disk `LocalSessionStore`: the shared contract, crash safety and key safety."""

from __future__ import annotations

import asyncio
import itertools
from typing import TYPE_CHECKING, cast

import pytest

from omnissiah.core import LeaseLostError
from omnissiah.local.session_store import (
    CorruptTranscriptError,
    InvalidSessionKeyError,
    LocalSessionStore,
)
from tests.session_store_contract import (
    KEY,
    FencedSessionStoreContract,
    SessionStoreContract,
    entry,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from claude_agent_sdk import SessionKey, SessionStore, SessionStoreEntry

    from omnissiah.core import FencedSessionStore

pytestmark = pytest.mark.component


class TestLocalSessionStoreContract(SessionStoreContract):
    """The shared `SessionStore` contract, run against `LocalSessionStore`."""

    @pytest.fixture
    def store_factory(self, tmp_path: Path) -> Callable[[], SessionStore]:
        """Make stores, each in its own fresh data directory.

        Args:
            tmp_path: The test's temporary directory.

        Returns:
            A callable that makes an empty store on each call.
        """
        counter = itertools.count()
        return lambda: LocalSessionStore(tmp_path / str(next(counter)))


class TestLocalSessionStoreFencing(FencedSessionStoreContract):
    """The shared fencing contract, run against `LocalSessionStore`."""

    @pytest.fixture
    def fenced_stores(self, tmp_path: Path) -> Callable[[], FencedSessionStore]:
        """Make stores that share one data directory, as restarted processes do.

        Args:
            tmp_path: The test's temporary directory.

        Returns:
            A callable that makes a new store over the shared directory on each call.
        """
        return lambda: LocalSessionStore(tmp_path)


def _load(store: LocalSessionStore, key: SessionKey = KEY) -> list[SessionStoreEntry] | None:
    """Load a transcript synchronously.

    Args:
        store: The store.
        key: The transcript.

    Returns:
        The stored entries, or None.
    """
    return asyncio.run(store.load(key))


def _append(
    store: LocalSessionStore, batch: list[SessionStoreEntry], key: SessionKey = KEY
) -> None:
    """Append a batch synchronously.

    Args:
        store: The store.
        batch: The entries.
        key: The transcript.
    """
    asyncio.run(store.append(key, batch))


def test_layout_is_per_sme_jsonl(tmp_path: Path) -> None:
    """Transcripts live at `<data_dir>/sessions/<sme>/<session_id>.jsonl`."""
    store = LocalSessionStore(tmp_path)
    _append(store, [entry(uuid="a")])
    _append(store, [entry(uuid="b")], {**KEY, "subpath": "subagents/agent-1"})
    main = tmp_path / "sessions" / "sme" / "session-1.jsonl"
    sub = tmp_path / "sessions" / "sme" / "session-1.subkeys" / "subagents%2Fagent-1.jsonl"
    assert main.read_text() == '{"type":"x","uuid":"a"}\n'
    assert sub.is_file()


def test_transcripts_survive_a_new_store_instance(tmp_path: Path) -> None:
    """A store opened on the same data directory sees earlier transcripts and their uuids."""
    _append(LocalSessionStore(tmp_path), [entry(uuid="a", n=1)])
    reopened = LocalSessionStore(tmp_path)
    _append(reopened, [entry(uuid="a", n=2), entry(uuid="b", n=3)])
    assert _load(reopened) == [entry(uuid="a", n=1), entry(uuid="b", n=3)]


@pytest.mark.parametrize("reopen", [False, True])
def test_torn_last_line_is_ignored_then_repaired(tmp_path: Path, *, reopen: bool) -> None:
    """A crash mid-write leaves a torn tail that load ignores and the next append truncates."""
    store = LocalSessionStore(tmp_path)
    _append(store, [entry(uuid="a", n=1)])
    path = store.path_for(KEY)
    with path.open("ab") as handle:
        handle.write(b'{"type":"x","uuid":"b","n":')
    if reopen:
        store = LocalSessionStore(tmp_path)

    assert _load(store) == [entry(uuid="a", n=1)]
    _append(store, [entry(uuid="b", n=2)])
    assert _load(store) == [entry(uuid="a", n=1), entry(uuid="b", n=2)]
    assert path.read_bytes().count(b"\n") == 2
    assert path.read_bytes().endswith(b"\n")


def test_torn_only_line_loads_as_empty(tmp_path: Path) -> None:
    """A file holding only a torn first line exists but has no entries."""
    store = LocalSessionStore(tmp_path)
    path = store.path_for(KEY)
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"type":"x"')
    assert _load(store) == []


def test_torn_line_does_not_count_toward_dedup(tmp_path: Path) -> None:
    """An entry whose write was torn can be appended again on retry."""
    store = LocalSessionStore(tmp_path)
    path = store.path_for(KEY)
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"type":"x","uuid":"a"}\n{"type":"x","uuid":"b"')
    _append(store, [entry(uuid="a"), entry(uuid="b")])
    assert _load(store) == [entry(uuid="a"), entry(uuid="b")]


@pytest.mark.parametrize("line", [b"not json", b"[1, 2]", b"\xff\xfe"])
def test_corrupt_complete_line_raises(tmp_path: Path, line: bytes) -> None:
    """A complete line that is not a JSON object is reported, not silently dropped."""
    store = LocalSessionStore(tmp_path)
    path = store.path_for(KEY)
    path.parent.mkdir(parents=True)
    path.write_bytes(line + b'\n{"type":"x"}\n')
    with pytest.raises(CorruptTranscriptError):
        _load(store)
    with pytest.raises(CorruptTranscriptError):
        _append(store, [entry(uuid="a")])


def test_empty_append_creates_nothing(tmp_path: Path) -> None:
    """Appending an empty batch to a new key writes no file."""
    store = LocalSessionStore(tmp_path)
    _append(store, [])
    assert _load(store) is None
    assert not (tmp_path / "sessions").exists()


def test_files_are_private(tmp_path: Path) -> None:
    """Transcript files are readable only by their owner."""
    store = LocalSessionStore(tmp_path)
    _append(store, [entry(uuid="a")])
    assert store.path_for(KEY).stat().st_mode & 0o077 == 0


BAD_KEYS = [
    {"project_key": "..", "session_id": "s"},
    {"project_key": ".", "session_id": "s"},
    {"project_key": "", "session_id": "s"},
    {"project_key": "a/b", "session_id": "s"},
    {"project_key": "/etc", "session_id": "s"},
    {"project_key": "sme", "session_id": "../escape"},
    {"project_key": "sme", "session_id": ".."},
    {"project_key": "sme", "session_id": ".hidden"},
    {"project_key": "sme", "session_id": "a\\b"},
    {"project_key": "sme", "session_id": "nul\x00byte"},
    {"project_key": "sme", "session_id": "x" * 201},
    {"project_key": "sme", "session_id": "s", "subpath": ""},
    {"project_key": "sme", "session_id": "s", "subpath": "../../escape"},
    {"project_key": "sme", "session_id": "s", "subpath": "a//b"},
    {"project_key": "sme", "session_id": "s", "subpath": "/abs"},
    {"project_key": "sme", "session_id": "s", "subpath": "a/%2e%2e"},
    {"project_key": "sme", "session_id": "s", "subpath": "/".join(["abcdefghij"] * 30)},
]


@pytest.mark.parametrize("raw", BAD_KEYS)
def test_unsafe_keys_are_rejected_everywhere(tmp_path: Path, raw: dict[str, str]) -> None:
    """Every method rejects a key that could escape its directory, and nothing is written."""
    store = LocalSessionStore(tmp_path / "data")
    key = cast("SessionKey", raw)

    async def attempts() -> None:
        """Call every method with the bad key, expecting each to raise."""
        with pytest.raises(InvalidSessionKeyError):
            await store.append(key, [entry(uuid="a")])
        with pytest.raises(InvalidSessionKeyError):
            await store.load(key)
        with pytest.raises(InvalidSessionKeyError):
            await store.delete(key)
        if "subpath" not in raw:
            with pytest.raises(InvalidSessionKeyError):
                await store.list_subkeys(
                    {"project_key": raw["project_key"], "session_id": raw["session_id"]}
                )

    asyncio.run(attempts())
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("project_key", ["..", "a/b", ""])
def test_unsafe_project_key_is_rejected_by_list_sessions(tmp_path: Path, project_key: str) -> None:
    """Listing sessions rejects a project key that could escape the sessions directory."""
    store = LocalSessionStore(tmp_path)
    with pytest.raises(InvalidSessionKeyError):
        asyncio.run(store.list_sessions(project_key))


def test_sanitized_cwd_project_key_is_accepted(tmp_path: Path) -> None:
    """The SDK's default project key, a sanitized cwd starting with '-', is a valid key."""
    store = LocalSessionStore(tmp_path)
    key: SessionKey = {"project_key": "-Users-someone-repo", "session_id": "s"}
    _append(store, [entry(uuid="a")], key)
    assert _load(store, key) == [entry(uuid="a")]


def test_failed_write_does_not_poison_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch whose write fails can be retried; its uuids are not treated as stored."""
    store = LocalSessionStore(tmp_path)
    _append(store, [entry(uuid="a")])

    def fail(*_: object) -> int:
        """Fail every write.

        Raises:
            OSError: Always.
        """
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr("omnissiah.local.session_store.os.write", fail)
        with pytest.raises(OSError, match="No space"):
            _append(store, [entry(uuid="b")])
    _append(store, [entry(uuid="b")])
    assert _load(store) == [entry(uuid="a"), entry(uuid="b")]


def test_the_fence_survives_a_restart(tmp_path: Path) -> None:
    """A fence raised before a restart still refuses the stale token afterwards."""

    async def scenario() -> None:
        """Fence in one store, then write stale in a reopened one."""
        await LocalSessionStore(tmp_path).fence(KEY["project_key"], 7)
        with pytest.raises(LeaseLostError):
            await LocalSessionStore(tmp_path).append_fenced(KEY, [entry(uuid="a")], 6)

    asyncio.run(scenario())
    assert LocalSessionStore(tmp_path).fence_path(KEY["project_key"]).read_text() == "7"


def test_fence_keys_are_checked(tmp_path: Path) -> None:
    """A project key that is unsafe as a path is refused before any fence is written."""
    with pytest.raises(InvalidSessionKeyError):
        asyncio.run(LocalSessionStore(tmp_path).fence("../escape", 1))
