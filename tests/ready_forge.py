"""An `InMemoryForge` that can also take a pull request out of draft, as `ReviewingForge` needs."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from omnissiah.core.models import PullRequest, PullRequestState
from tests.fakes import InMemoryForge

if TYPE_CHECKING:
    from omnissiah.core.models import Actor


class ReadyForge(InMemoryForge):
    """An in-memory forge that also marks pull requests ready for review.

    Attributes:
        readied: The numbers of the pull requests taken out of draft, in order.
    """

    readied: list[int]

    def __init__(self, me: Actor, repo_id: int = 1) -> None:
        """Create an empty forge.

        Args:
            me: The actor Omnissiah acts as.
            repo_id: The repository's identifier.
        """
        super().__init__(me, repo_id)
        self.readied = []

    async def mark_ready_for_review(self, number: int) -> PullRequest:
        """Take a pull request out of draft.

        Args:
            number: The pull request number.

        Returns:
            The pull request afterwards; one already ready is returned as it is.

        Raises:
            PermissionError: If the pull request comes from a fork.
            ValueError: If the pull request is not open.
        """
        pull_request = self._pull_request(number)
        if pull_request.is_fork:
            msg = "refusing to mark a fork pull request ready"
            raise PermissionError(msg)
        if pull_request.state is not PullRequestState.OPEN:
            msg = "pull request is not open"
            raise ValueError(msg)
        if not pull_request.draft:
            return pull_request
        ready = replace(pull_request, draft=False)
        self.pull_requests[number] = ready
        self.readied.append(number)
        return ready
