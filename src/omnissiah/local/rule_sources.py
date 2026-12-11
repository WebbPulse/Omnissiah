"""Reads operating rule sources for local mode: local files, HTTPS URLs and tracker documents.

A file source is refused when its real path lies under a directory an agent or a pull
request can write: the data directory, which holds each SME's working directory, and the
workspace directory, which holds every repository clone and worktree. Otherwise an SME
could rewrite the house rules it and its peers start each turn with.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

import httpx

from omnissiah.core.rules import (
    RuleSource,
    RuleSourceError,
    RuleSourceKind,
    RuleSourceTooLargeError,
    check_size,
)

if TYPE_CHECKING:
    from omnissiah.core.interfaces import Tracker

URL_TIMEOUT_SECONDS: Final = 10.0


def _too_large(source: RuleSource, max_bytes: int) -> RuleSourceTooLargeError:
    """Build the error for a source found over the cap before it was read whole.

    Args:
        source: The source.
        max_bytes: The cap.

    Returns:
        The error.
    """
    return RuleSourceTooLargeError(
        f"rule source {source.label} is over the cap of {max_bytes} bytes; "
        "shorten it or raise rules.max_bytes, it is never truncated"
    )


def _decode(source: RuleSource, data: bytes) -> str:
    """Decode a source's bytes as UTF-8.

    Args:
        source: The source.
        data: Its bytes.

    Returns:
        Its text.

    Raises:
        RuleSourceError: If the bytes are not UTF-8.
    """
    try:
        return data.decode()
    except UnicodeDecodeError as error:
        msg = f"rule source {source.label} is not UTF-8 text"
        raise RuleSourceError(msg) from error


@dataclass(frozen=True, slots=True)
class LocalRuleReader:
    """Reads rule sources from this machine, the operator's URLs and the tracker.

    Attributes:
        tracker: The tracker, for document sources.
        http: The HTTP client, for URL sources.
        protected: Directories an agent or a pull request can write; a file source whose
            real path lies under one is refused.
    """

    tracker: Tracker
    http: httpx.AsyncClient
    protected: tuple[Path, ...] = ()

    async def read(self, source: RuleSource, max_bytes: int) -> str:
        """Read a source whole, stopping early once it is over the cap.

        Args:
            source: The source.
            max_bytes: The cap, in UTF-8 bytes.

        Returns:
            The source's text.

        Raises:
            RuleSourceError: If it cannot be read or is over the cap.
        """
        if source.kind is RuleSourceKind.FILE:
            text = _decode(
                source, await asyncio.to_thread(_read_file, source, max_bytes, self.protected)
            )
        elif source.kind is RuleSourceKind.URL:
            text = _decode(source, await self._fetch(source, max_bytes))
        else:
            text = await self._document(source)
        return check_size(source, text, max_bytes)

    async def _fetch(self, source: RuleSource, max_bytes: int) -> bytes:
        """Fetch an HTTPS source without following redirects.

        Args:
            source: The URL source.
            max_bytes: The cap.

        Returns:
            The body.

        Raises:
            RuleSourceError: If the request fails, is not a success, or is over the cap.
        """
        if not source.location.startswith("https://"):
            msg = f"rule source {source.label} is not an HTTPS URL"
            raise RuleSourceError(msg)
        body = bytearray()
        try:
            async with self.http.stream(
                "GET", source.location, timeout=URL_TIMEOUT_SECONDS, follow_redirects=False
            ) as response:
                if not response.is_success:
                    msg = f"rule source {source.label} answered HTTP {response.status_code}"
                    raise RuleSourceError(msg)
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > max_bytes:
                        raise _too_large(source, max_bytes)
        except httpx.HTTPError as error:
            msg = f"rule source {source.label} could not be fetched: {type(error).__name__}"
            raise RuleSourceError(msg) from error
        return bytes(body)

    async def _document(self, source: RuleSource) -> str:
        """Read a tracker document source.

        Args:
            source: The document source.

        Returns:
            The document's text.

        Raises:
            RuleSourceError: If the project or the document does not exist, or the tracker
                fails, so the cache falls back to the last good copy.
        """
        try:
            documents = await self.tracker.list_documents(source.project)
        except KeyError as error:
            msg = f"rule source {source.label}: the tracker has no project {source.project}"
            raise RuleSourceError(msg) from error
        except Exception as error:
            msg = f"rule source {source.label} could not be read: {type(error).__name__}"
            raise RuleSourceError(msg) from error
        for document in documents:
            if document.document_id == source.location:
                return document.content
        msg = f"rule source {source.label}: no such document in {source.project}"
        raise RuleSourceError(msg)


def _read_file(source: RuleSource, max_bytes: int, protected: tuple[Path, ...]) -> bytes:
    """Read a file source, refusing it before reading when it is over the cap.

    Args:
        source: The file source.
        max_bytes: The cap.
        protected: Directories an agent or a pull request can write.

    Returns:
        The file's bytes.

    Raises:
        RuleSourceError: If it lies under a protected directory, cannot be read or is
            over the cap.
    """
    path = Path(source.location).expanduser().resolve()
    for root in protected:
        if path.is_relative_to(root.expanduser().resolve()):
            msg = (
                f"rule source {source.label} is inside {root}, which an agent or a pull "
                "request can write; keep operating rules outside Omnissiah's data and "
                "workspace directories"
            )
            raise RuleSourceError(msg)
    try:
        if path.stat().st_size > max_bytes:
            raise _too_large(source, max_bytes)
        return path.read_bytes()
    except OSError as error:
        msg = f"rule source {source.label} could not be read: {error.strerror}"
        raise RuleSourceError(msg) from error
