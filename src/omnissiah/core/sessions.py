"""Pure session-store logic: entry deduplication, session choice and working directories."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from collections.abc import Set as AbstractSet

    from omnissiah.core.models import AgentId, SessionStoreEntry, SessionStoreListEntry

WORK_ROOT = PurePosixPath("/work")
_AGENT_ID = re.compile(r"[a-z0-9][a-z0-9_-]*")


def unseen_entries(
    seen_uuids: AbstractSet[str], entries: Iterable[SessionStoreEntry]
) -> list[SessionStoreEntry]:
    """Drop entries a store already holds, keyed on their `uuid`.

    Entries without a `uuid`, such as titles and mode markers, are always kept. A `uuid`
    repeated within the batch keeps only its first entry.

    Args:
        seen_uuids: The `uuid` values already stored for the session key.
        entries: The batch being appended, in order.

    Returns:
        The entries to store, in their original order.
    """
    fresh: list[SessionStoreEntry] = []
    batch: set[str] = set()
    for entry in entries:
        uuid = entry.get("uuid")
        if uuid is not None:
            if uuid in seen_uuids or uuid in batch:
                continue
            batch.add(uuid)
        fresh.append(entry)
    return fresh


def latest_session(listing: Sequence[SessionStoreListEntry]) -> str | None:
    """Pick the session to resume from a store listing.

    Args:
        listing: The sessions under one project key, in any order.

    Returns:
        The most recently written session's ID, with ties broken by the greater ID, or None
        if the listing is empty.
    """
    if not listing:
        return None
    return max(listing, key=lambda entry: (entry["mtime"], entry["session_id"]))["session_id"]


def agent_workdir(agent_id: AgentId) -> PurePosixPath:
    """Return the fixed working directory an agent's sessions run in.

    The SDK derives a session's project key from its working directory, so every host
    must use the same path, and it must never be a git worktree.

    Args:
        agent_id: The agent whose directory to return.

    Returns:
        The directory `/work/<agent_id>`.

    Raises:
        ValueError: If the agent ID is not a lowercase slug that is safe as a path segment.
    """
    if not _AGENT_ID.fullmatch(agent_id):
        msg = f"agent ID {agent_id!r} must be a lowercase slug"
        raise ValueError(msg)
    return WORK_ROOT / agent_id
