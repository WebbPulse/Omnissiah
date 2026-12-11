"""Resume after a restart: release the leases a stopped local process left behind.

Local mode names each lease holder `host:pid` (`default_holder`). When the process dies,
whether it crashed, the watchdog ended it or the host rebooted, its leases stay live in
the SQLite queue until their TTL runs out, and its SMEs' wakes wait that long. On start,
`recover_after_restart` releases every live lease held on this host by a process that no
longer runs, or by this process's own PID (which after a reboot can be a reused one), so
their wakes are claimable at once.

A released wake is claimed again under a larger fence, which the supervisor raises on
the SME's session store before its turn writes anything, so the stopped holder can never
write after the resumed turn starts and the wake runs exactly one turn. The SME's
session itself is durable in the session store, so the resumed turn continues from it.
Leases held on other hosts, or by a process that is still running, are left alone.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING

from omnissiah.local.lock_queue import SqliteLockQueue
from omnissiah.local.supervisor import default_holder

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from omnissiah.core import AgentId

logger = logging.getLogger(__name__)

type PidProbe = Callable[[int], bool]


def process_alive(pid: int) -> bool:
    """Report whether a process with this PID runs on this host.

    Args:
        pid: The process ID.

    Returns:
        True if it runs, including when it belongs to another user.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@dataclass(frozen=True, slots=True)
class LocalHolder:
    """A lease holder as local mode names it.

    Attributes:
        host: The host name.
        pid: The process ID.
    """

    host: str
    pid: int


def parse_holder(holder: str) -> LocalHolder | None:
    """Read a `host:pid` lease holder name.

    Args:
        holder: The holder name.

    Returns:
        The host and PID, or None if the name is not in that form.
    """
    host, separator, pid = holder.rpartition(":")
    if not separator or not host or not pid.isdigit():
        return None
    return LocalHolder(host, int(pid))


def stale_holder(me: LocalHolder, alive: PidProbe) -> Callable[[str], bool]:
    """Build the test for a lease holder that is gone.

    Args:
        me: This process, as a holder.
        alive: Reports whether a PID runs on this host.

    Returns:
        A test that is True for a holder on this host that is this PID or no longer runs.
    """

    def is_stale(holder: str) -> bool:
        """Decide whether one holder is gone.

        Args:
            holder: The holder name.

        Returns:
            True if its lease can be released now.
        """
        parsed = parse_holder(holder)
        if parsed is None or parsed.host != me.host:
            return False
        return parsed.pid == me.pid or not alive(parsed.pid)

    return is_stale


def current_holder() -> LocalHolder:
    """Name this process as the supervisor's default holder does.

    Returns:
        This host and PID.

    Raises:
        ValueError: If the host name cannot be read back as a holder.
    """
    parsed = parse_holder(default_holder())
    if parsed is None:
        msg = "this process's holder name is not host:pid"
        raise ValueError(msg)
    return parsed


async def release_stale_leases(
    queue: SqliteLockQueue, me: LocalHolder, alive: PidProbe = process_alive
) -> list[AgentId]:
    """Requeue the wakes of every lease a stopped process on this host still holds.

    Args:
        queue: The lock queue.
        me: This process, as a holder.
        alive: Reports whether a PID runs on this host.

    Returns:
        The agents whose wakes were requeued.
    """
    released = await queue.release_stale(stale_holder(me, alive))
    if released:
        logger.warning(
            "released leases a stopped process left behind; their wakes are requeued",
            extra={"agents": [str(agent) for agent in released]},
        )
    return released


async def recover_after_restart(
    data_dir: Path, me: LocalHolder | None = None, alive: PidProbe = process_alive
) -> list[AgentId]:
    """Release stale leases in the data directory's lock queue before anything claims.

    Args:
        data_dir: The local-mode data directory.
        me: This process, as a holder, or None for `current_holder`.
        alive: Reports whether a PID runs on this host.

    Returns:
        The agents whose wakes were requeued.
    """
    queue = SqliteLockQueue(data_dir)
    try:
        return await release_stale_leases(queue, current_holder() if me is None else me, alive)
    finally:
        queue.close()
