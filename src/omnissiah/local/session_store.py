"""A Claude Agent SDK `SessionStore` that keeps transcripts as JSONL files on local disk.

Each SME resumes its SDK session across wakes, so its transcript must outlive the process.
`LocalSessionStore` mirrors the SDK's `SessionStore` protocol: `append` and `load`, plus the
optional `list_sessions`, `delete` and `list_subkeys`. The SDK's `project_key` is the SME
name, so every SME's sessions live in their own directory:

```
<data_dir>/sessions/<sme>/<session_id>.jsonl
<data_dir>/sessions/<sme>/<session_id>.subkeys/<quoted subpath>.jsonl
```

Main transcript files always end in `.jsonl` and subkey directories always end in
`.subkeys`, so no session's file can collide with another session's directory. A subpath
such as `subagents/agent-1` is stored as one percent-quoted file name, so subkeys never
nest. Every key segment is checked against a strict character set before it touches the
filesystem, which makes path traversal impossible.

Durability: an append writes every new line of the batch in one `write` to a file opened
with `O_APPEND`, then `fsync`s it, and `fsync`s the directory when the file is new. A crash
can therefore leave at most one torn line, at the end of the file and without its newline.
The reader ignores such a tail, and the next append truncates it before writing, so a torn
line is never glued to a good one. Entries that carry a `uuid` are deduplicated per key, so
the SDK's retry of a batch that partly landed is a no-op for the part that landed.

Fencing: each SME's fence, the largest lease token seen for it, is one integer in
`<data_dir>/session-fences/<sme>.fence`, replaced atomically. A fenced write checks and
raises the fence and then writes while holding the fence file's lock, so no write with a
smaller token can land once a larger one has been seen.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast
from urllib.parse import quote, unquote

from claude_agent_sdk import SessionStore

from omnissiah.core import LeaseLostError

if TYPE_CHECKING:
    from pathlib import Path

    from claude_agent_sdk import (
        SessionKey,
        SessionListSubkeysKey,
        SessionStoreEntry,
        SessionStoreListEntry,
    )

SESSIONS_DIR = "sessions"
FENCES_DIR = "session-fences"
FENCE_SUFFIX = ".fence"
TRANSCRIPT_SUFFIX = ".jsonl"
SUBKEYS_SUFFIX = ".subkeys"
MAX_NAME_BYTES = 255
SEGMENT = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,199}")
NEWLINE = b"\n"

_file_locks: dict[Path, threading.Lock] = {}
_file_locks_guard = threading.Lock()


class InvalidSessionKeyError(ValueError):
    """A session key has a part that is unsafe or invalid as a storage path."""


class CorruptTranscriptError(Exception):
    """A complete line in a stored transcript is not a JSON object."""


def _file_lock(path: Path) -> threading.Lock:
    """Get the process-wide lock that serializes writes to one transcript file.

    Args:
        path: The transcript file.

    Returns:
        The lock shared by every store instance in this process for that file.
    """
    with _file_locks_guard:
        return _file_locks.setdefault(path, threading.Lock())


def _check_segment(part: str, value: str) -> str:
    """Check that a key segment is safe to use as one path component.

    Args:
        part: Which key field the segment came from, for the error message.
        value: The segment.

    Returns:
        The segment, unchanged.

    Raises:
        InvalidSessionKeyError: If the segment is empty, too long, starts with a dot, or has
            a character outside letters, digits, `.`, `_` and `-`.
    """
    if not SEGMENT.fullmatch(value):
        msg = (
            f"{part} {value!r} must be 1 to 200 letters, digits, '.', '_' or '-', "
            "and must not start with '.'"
        )
        raise InvalidSessionKeyError(msg)
    return value


def _check_subpath(subpath: str) -> str:
    """Check a subpath and turn it into a single file name stem.

    Args:
        subpath: The subpath, such as `subagents/agent-1`.

    Returns:
        The subpath with its `/` separators percent-quoted.

    Raises:
        InvalidSessionKeyError: If any `/`-separated segment is invalid, or the quoted name
            is too long for a file name.
    """
    for segment in subpath.split("/"):
        _check_segment("subpath segment", segment)
    stem = quote(subpath, safe="")
    if len((stem + TRANSCRIPT_SUFFIX).encode()) > MAX_NAME_BYTES:
        msg = f"subpath {subpath!r} is too long"
        raise InvalidSessionKeyError(msg)
    return stem


def _encode(entry: SessionStoreEntry) -> bytes:
    """Serialize one entry as a single JSONL line.

    Args:
        entry: The transcript entry.

    Returns:
        The compact, ASCII-only JSON and a trailing newline. JSON escapes any newline or
        non-ASCII character inside a string, so the line holds exactly one entry and even a
        lone surrogate round-trips.
    """
    return json.dumps(entry, separators=(",", ":"), allow_nan=False).encode("ascii") + NEWLINE


def _complete_lines(data: bytes) -> tuple[list[bytes], int]:
    """Split file content into complete lines, ignoring a torn tail.

    Args:
        data: The whole file content.

    Returns:
        The non-empty complete lines without their newlines, and the length of the prefix
        they occupy. Bytes after the last newline are a torn write and are not counted.
    """
    end = data.rfind(NEWLINE) + 1
    return [line for line in data[:end].split(NEWLINE) if line.strip()], end


def _decode(line: bytes, path: Path) -> SessionStoreEntry:
    """Parse one complete transcript line.

    Args:
        line: The line, without its newline.
        path: The file it came from, for the error message.

    Returns:
        The entry.

    Raises:
        CorruptTranscriptError: If the line is not a JSON object.
    """
    try:
        value: object = json.loads(line)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        msg = f"{path}: unparsable transcript line: {error}"
        raise CorruptTranscriptError(msg) from None
    if not isinstance(value, dict):
        msg = f"{path}: transcript line is not a JSON object"
        raise CorruptTranscriptError(msg)
    return cast("SessionStoreEntry", value)


def _fsync_dir(path: Path) -> None:
    """Flush a directory's entries to disk, so a new or removed file survives a crash.

    Args:
        path: The directory.
    """
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _append_durably(path: Path, data: bytes) -> int:
    """Append bytes to a file and flush them to disk.

    Args:
        path: The file, created with owner-only permissions if missing.
        data: The bytes to append.

    Returns:
        The file size afterwards.
    """
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(descriptor, view) :]
        os.fsync(descriptor)
        return os.fstat(descriptor).st_size
    finally:
        os.close(descriptor)


def _read_fence(path: Path) -> int:
    """Read a fence file.

    Args:
        path: The fence file.

    Returns:
        The fence, or 0 if none was ever written.
    """
    try:
        return int(path.read_text(encoding="ascii"))
    except FileNotFoundError:
        return 0


def _advance_fence(path: Path, token: int) -> None:
    """Refuse a superseded token and raise the fence to a newer one.

    The caller holds the fence file's lock.

    Args:
        path: The fence file.
        token: The writer's fencing token.

    Raises:
        LeaseLostError: If the fence is larger than the token.
    """
    current = _read_fence(path)
    if current > token:
        msg = f"{path.stem}: fencing token {token} is superseded by {current}"
        raise LeaseLostError(msg)
    if token == current:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(path.name + ".tmp")
    descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(descriptor, str(token).encode("ascii"))
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    staged.replace(path)
    _fsync_dir(path.parent)


@dataclass(slots=True)
class _Seen:
    """What a store knows about a transcript file it has written.

    Attributes:
        size: The file size after this store's last write. Any other size means the file
            changed underneath the store, and it is rescanned.
        uuids: Every `uuid` in the file.
    """

    size: int
    uuids: set[str] = field(default_factory=set[str])


class LocalSessionStore(SessionStore):
    """Session transcripts as append-only JSONL files under `<data_dir>/sessions/`.

    Safe for concurrent use from one process: appends to the same file are serialized, in
    call order, by a per-file lock. One instance per SME is enforced elsewhere, so no
    cross-process locking is done. File checkpointing is a separate SDK feature and is not
    used here.

    `list_session_summaries` is the protocol's own default, bound unchanged, so the SDK's
    identity check sees it as unimplemented and falls back to `list_sessions` and `load`.
    """

    list_session_summaries = SessionStore.list_session_summaries

    def __init__(self, data_dir: Path) -> None:
        """Create a store rooted in a data directory.

        Args:
            data_dir: The local-mode data directory, such as `LocalConfig.data_dir`. The
                `sessions` directory under it is created on first write.
        """
        self.root = data_dir / SESSIONS_DIR
        self.fences = data_dir / FENCES_DIR
        self._seen: dict[Path, _Seen] = {}
        self._locks: dict[Path, asyncio.Lock] = {}

    def _project_dir(self, project_key: str) -> Path:
        """Find the directory that holds one SME's sessions.

        Args:
            project_key: The SME name.

        Returns:
            The directory, which may not exist.

        Raises:
            InvalidSessionKeyError: If the name is not a safe path segment.
        """
        return self.root / _check_segment("project_key", project_key)

    def fence_path(self, project_key: str) -> Path:
        """Find the file that holds one SME's fence.

        Args:
            project_key: The SME name.

        Returns:
            The file, which may not exist.

        Raises:
            InvalidSessionKeyError: If the name is not a safe path segment.
        """
        return self.fences / (_check_segment("project_key", project_key) + FENCE_SUFFIX)

    def _subkeys_dir(self, key: SessionListSubkeysKey | SessionKey) -> Path:
        """Find the directory that holds a session's subkey transcripts.

        Args:
            key: The session.

        Returns:
            The directory, which may not exist.

        Raises:
            InvalidSessionKeyError: If any part of the key is not a safe path segment.
        """
        session_id = _check_segment("session_id", key["session_id"])
        return self._project_dir(key["project_key"]) / (session_id + SUBKEYS_SUFFIX)

    def path_for(self, key: SessionKey) -> Path:
        """Find the transcript file for a key.

        Args:
            key: The main transcript or subkey.

        Returns:
            The file, which may not exist.

        Raises:
            InvalidSessionKeyError: If any part of the key is not a safe path segment.
        """
        subpath = key.get("subpath")
        if subpath is None:
            session_id = _check_segment("session_id", key["session_id"])
            return self._project_dir(key["project_key"]) / (session_id + TRANSCRIPT_SUFFIX)
        return self._subkeys_dir(key) / (_check_subpath(subpath) + TRANSCRIPT_SUFFIX)

    def _lock(self, path: Path) -> asyncio.Lock:
        """Get the lock that orders this store's appends to one file.

        Args:
            path: The transcript file.

        Returns:
            The lock. `asyncio.Lock` wakes waiters first-in first-out, so appends land in
            call order.
        """
        return self._locks.setdefault(path, asyncio.Lock())

    async def append(self, key: SessionKey, entries: list[SessionStoreEntry]) -> None:
        """Durably append a batch of entries, skipping any whose `uuid` is already stored.

        Args:
            key: The transcript to append to.
            entries: The entries, in order. Entries without a `uuid` are always appended.

        Raises:
            InvalidSessionKeyError: If any part of the key is not a safe path segment.
            CorruptTranscriptError: If the existing file has an unparsable complete line.
        """
        path = self.path_for(key)
        if not entries:
            return
        async with self._lock(path):
            await asyncio.to_thread(self._append_sync, path, entries)

    async def fence(self, project_key: str, token: int) -> None:
        """Raise an SME's fence to a lease token.

        Args:
            project_key: The SME name.
            token: The writer's fencing token.

        Raises:
            InvalidSessionKeyError: If the name is not a safe path segment.
            LeaseLostError: If the fence is already larger than the token.
        """
        path = self.fence_path(project_key)
        await asyncio.to_thread(self._fence_sync, path, token)

    @staticmethod
    def _fence_sync(path: Path, token: int) -> None:
        """Raise a fence with blocking I/O, holding the fence file's process-wide lock.

        Args:
            path: The fence file.
            token: The writer's fencing token.
        """
        with _file_lock(path):
            _advance_fence(path, token)

    async def append_fenced(
        self, key: SessionKey, entries: list[SessionStoreEntry], token: int
    ) -> None:
        """Append like `append`, unless a larger lease token has been seen for the SME.

        Args:
            key: The transcript to append to.
            entries: The entries, in order.
            token: The writer's fencing token.

        Raises:
            InvalidSessionKeyError: If any part of the key is not a safe path segment.
            CorruptTranscriptError: If the existing file has an unparsable complete line.
            LeaseLostError: If the SME's fence is larger than the token. Nothing was stored.
        """
        path = self.path_for(key)
        fence = self.fence_path(key["project_key"])
        if not entries:
            return
        async with self._lock(path):
            await asyncio.to_thread(self._append_fenced_sync, path, fence, entries, token)

    def _append_fenced_sync(
        self, path: Path, fence: Path, entries: list[SessionStoreEntry], token: int
    ) -> None:
        """Check the fence and append with blocking I/O, holding the fence file's lock.

        Args:
            path: The transcript file.
            fence: The SME's fence file.
            entries: The entries, in order.
            token: The writer's fencing token.
        """
        with _file_lock(fence):
            _advance_fence(fence, token)
            self._append_sync(path, entries)

    def _append_sync(self, path: Path, entries: list[SessionStoreEntry]) -> None:
        """Append a batch with blocking I/O, holding the file's process-wide lock.

        The cached uuids are updated only once the batch is on disk. If the write fails,
        the cache is dropped, so the next append rescans the file and a retry of the batch
        is not mistaken for a duplicate.

        Args:
            path: The transcript file.
            entries: The entries, in order.
        """
        with _file_lock(path):
            seen = self._current(path)
            fresh: set[str] = set()
            lines: list[bytes] = []
            for entry in entries:
                uuid = entry.get("uuid")
                if isinstance(uuid, str):
                    if uuid in seen.uuids or uuid in fresh:
                        continue
                    fresh.add(uuid)
                lines.append(_encode(entry))
            if not lines:
                return
            created = not path.exists()
            if created:
                path.parent.mkdir(parents=True, exist_ok=True)
            try:
                size = _append_durably(path, b"".join(lines))
            except BaseException:
                self._seen.pop(path, None)
                raise
            seen.uuids |= fresh
            seen.size = size
            if created:
                _fsync_dir(path.parent)

    def _current(self, path: Path) -> _Seen:
        """Get the uuids in a file, rescanning and repairing it if it changed underneath us.

        A rescan truncates a torn tail left by a crash, so the next append starts on a line
        boundary.

        Args:
            path: The transcript file.

        Returns:
            The file's size and uuids, cached for the next append.

        Raises:
            CorruptTranscriptError: If the file has an unparsable complete line.
        """
        size = path.stat().st_size if path.exists() else 0
        cached = self._seen.get(path)
        if cached is not None and cached.size == size:
            return cached
        seen = _Seen(size=0)
        if size:
            data = path.read_bytes()
            lines, end = _complete_lines(data)
            for line in lines:
                uuid = _decode(line, path).get("uuid")
                if isinstance(uuid, str):
                    seen.uuids.add(uuid)
            if end < len(data):
                with path.open("r+b") as handle:
                    handle.truncate(end)
                    handle.flush()
                    os.fsync(handle.fileno())
            seen.size = end
        self._seen[path] = seen
        return seen

    async def load(self, key: SessionKey) -> list[SessionStoreEntry] | None:
        """Load every entry of a transcript, in append order.

        Args:
            key: The transcript to load.

        Returns:
            The entries, ignoring a torn last line, or None if the key was never written.

        Raises:
            InvalidSessionKeyError: If any part of the key is not a safe path segment.
            CorruptTranscriptError: If a complete line is not a JSON object.
        """
        path = self.path_for(key)
        return await asyncio.to_thread(self._load_sync, path)

    @staticmethod
    def _load_sync(path: Path) -> list[SessionStoreEntry] | None:
        """Read a transcript file with blocking I/O.

        Args:
            path: The transcript file.

        Returns:
            The entries, or None if the file does not exist.
        """
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            return None
        lines, _ = _complete_lines(data)
        return [_decode(line, path) for line in lines]

    async def list_sessions(self, project_key: str) -> list[SessionStoreListEntry]:
        """List an SME's main transcripts.

        Args:
            project_key: The SME name.

        Returns:
            Each session's id and file modification time in Unix epoch milliseconds, in no
            particular order. Subkeys are not listed.

        Raises:
            InvalidSessionKeyError: If the name is not a safe path segment.
        """
        directory = self._project_dir(project_key)
        return await asyncio.to_thread(self._list_sessions_sync, directory)

    @staticmethod
    def _list_sessions_sync(directory: Path) -> list[SessionStoreListEntry]:
        """List main transcript files with blocking I/O.

        Args:
            directory: The SME's session directory.

        Returns:
            Each session's id and modification time in epoch milliseconds.
        """
        if not directory.is_dir():
            return []
        return [
            {
                "session_id": path.name.removesuffix(TRANSCRIPT_SUFFIX),
                "mtime": path.stat().st_mtime_ns // 1_000_000,
            }
            for path in directory.iterdir()
            if path.name.endswith(TRANSCRIPT_SUFFIX) and path.is_file()
        ]

    async def delete(self, key: SessionKey) -> None:
        """Delete a transcript. Deleting a main transcript also deletes all its subkeys.

        Deleting a key that was never written does nothing.

        Args:
            key: The transcript to delete.

        Raises:
            InvalidSessionKeyError: If any part of the key is not a safe path segment.
        """
        path = self.path_for(key)
        subkeys = None if "subpath" in key else self._subkeys_dir(key)
        async with self._lock(path):
            await asyncio.to_thread(self._delete_sync, path, subkeys)

    async def delete_fenced(self, key: SessionKey, token: int) -> None:
        """Delete like `delete`, unless a larger lease token has been seen for the SME.

        Args:
            key: The transcript to delete.
            token: The writer's fencing token.

        Raises:
            InvalidSessionKeyError: If any part of the key is not a safe path segment.
            LeaseLostError: If the SME's fence is larger than the token. Nothing was
                deleted.
        """
        path = self.path_for(key)
        subkeys = None if "subpath" in key else self._subkeys_dir(key)
        fence = self.fence_path(key["project_key"])
        async with self._lock(path):
            await asyncio.to_thread(self._delete_fenced_sync, path, subkeys, fence, token)

    def _delete_fenced_sync(
        self, path: Path, subkeys: Path | None, fence: Path, token: int
    ) -> None:
        """Check the fence and delete with blocking I/O, holding the fence file's lock.

        Args:
            path: The transcript file.
            subkeys: The session's subkey directory, when deleting a main transcript.
            fence: The SME's fence file.
            token: The writer's fencing token.
        """
        with _file_lock(fence):
            _advance_fence(fence, token)
            self._delete_sync(path, subkeys)

    def _delete_sync(self, path: Path, subkeys: Path | None) -> None:
        """Remove a transcript file, and optionally a subkey directory, with blocking I/O.

        Args:
            path: The transcript file.
            subkeys: The session's subkey directory, when deleting a main transcript.
        """
        with _file_lock(path):
            self._seen.pop(path, None)
            path.unlink(missing_ok=True)
        if subkeys is not None and subkeys.is_dir():
            for stale in [cached for cached in self._seen if cached.parent == subkeys]:
                del self._seen[stale]
            shutil.rmtree(subkeys)
        if path.parent.is_dir():
            _fsync_dir(path.parent)

    async def list_subkeys(self, key: SessionListSubkeysKey) -> list[str]:
        """List the subpaths stored under a session, such as subagent transcripts.

        Args:
            key: The session.

        Returns:
            The subpaths, in no particular order. The main transcript is not included.

        Raises:
            InvalidSessionKeyError: If any part of the key is not a safe path segment.
        """
        directory = self._subkeys_dir(key)
        return await asyncio.to_thread(self._list_subkeys_sync, directory)

    @staticmethod
    def _list_subkeys_sync(directory: Path) -> list[str]:
        """List subkey files with blocking I/O.

        Args:
            directory: The session's subkey directory.

        Returns:
            The unquoted subpaths.
        """
        if not directory.is_dir():
            return []
        return [
            unquote(path.name.removesuffix(TRANSCRIPT_SUFFIX))
            for path in directory.iterdir()
            if path.name.endswith(TRANSCRIPT_SUFFIX) and path.is_file()
        ]
