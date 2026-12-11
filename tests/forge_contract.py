"""The behavioural contract every Omnissiah `Forge` must meet, as a reusable test base.

A forge's test module subclasses `ForgeContract` and provides a `backend` fixture that
returns a `ForgeBackend`: the forge under test, a base branch the run owns, a way to push a
fresh tagged branch, and a reader for a pull request's comments that does not go through
the forge. `InMemoryForge` runs it on every PR; the sandbox repository runs it once its
GitHub App is provisioned.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import pytest

from omnissiah.core import MergeMethod, PullRequestDraft, PullRequestState

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from omnissiah.core import Forge, PullRequest

UNKNOWN_NUMBER: Final = 987_654_321
STALE_SHA: Final = "f" * 40


async def _mergeability_is_immediate(number: int) -> None:
    """Return at once, for a forge that knows mergeability as soon as it opens.

    Args:
        number: The pull request number, unused.
    """
    del number


@dataclass(frozen=True, slots=True)
class ForgeBackend:
    """One forge under contract, with the setup its tests need.

    Attributes:
        forge: The forge under test.
        base_ref: A branch the run owns, to open pull requests against and merge into.
        push_branch: Pushes a new commit on a fresh branch named from its argument, and
            returns the branch name and the commit's SHA.
        comments: Reads the bodies of a pull request's comments, without going through
            `forge`.
        await_mergeability: Waits until the forge has computed a pull request's
            mergeability, for a forge that computes it after opening; a no-op by default.
    """

    forge: Forge
    base_ref: str
    push_branch: Callable[[str], Awaitable[tuple[str, str]]]
    comments: Callable[[int], Awaitable[Sequence[str]]]
    await_mergeability: Callable[[int], Awaitable[object]] = _mergeability_is_immediate


async def _open(backend: ForgeBackend, name: str, *, draft: bool = False) -> PullRequest:
    """Push a fresh branch and open a pull request from it.

    Args:
        backend: The forge under contract.
        name: The untagged branch name, also used as the title.
        draft: Whether to open it as a draft.

    Returns:
        The opened pull request.
    """
    head_ref, _ = await backend.push_branch(name)
    return await backend.forge.open_pull_request(
        PullRequestDraft(
            title=f"Contract {name}",
            body="Opened by the Forge contract suite.",
            head_ref=head_ref,
            base_ref=backend.base_ref,
            draft=draft,
        )
    )


class ForgeContract:
    """Contract tests shared by every `Forge`; subclass it and add a `backend` fixture."""

    async def test_opened_pull_request_reads_back(self, backend: ForgeBackend) -> None:
        """An opened pull request reads back open, at the pushed commit, with its refs."""
        head_ref, sha = await backend.push_branch("read-back")
        opened = await backend.forge.open_pull_request(
            PullRequestDraft(
                title="Contract read back",
                body="Opened by the Forge contract suite.",
                head_ref=head_ref,
                base_ref=backend.base_ref,
                draft=True,
            )
        )
        read = await backend.forge.get_pull_request(opened.number)
        assert read.number == opened.number
        assert read.title == "Contract read back"
        assert read.head_ref == head_ref
        assert read.base_ref == backend.base_ref
        assert read.head_sha == sha
        assert read.state is PullRequestState.OPEN
        assert read.draft
        assert not read.is_fork

    async def test_unknown_pull_request_raises_key_error(self, backend: ForgeBackend) -> None:
        """Reading a pull request that does not exist raises `KeyError`."""
        with pytest.raises(KeyError):
            await backend.forge.get_pull_request(UNKNOWN_NUMBER)

    async def test_comment_is_visible(self, backend: ForgeBackend) -> None:
        """A comment on a pull request is visible on it."""
        opened = await _open(backend, "comment")
        await backend.forge.comment_on_pull_request(opened.number, "Contract comment.")
        assert "Contract comment." in [
            body.strip() for body in await backend.comments(opened.number)
        ]

    async def test_new_pull_request_has_no_reviews(self, backend: ForgeBackend) -> None:
        """A pull request nobody has reviewed lists no reviews."""
        opened = await _open(backend, "no-reviews")
        assert list(await backend.forge.list_reviews(opened.number)) == []

    async def test_merge_refuses_a_stale_head(self, backend: ForgeBackend) -> None:
        """Merging with an expected head that is not the pull request's head is refused."""
        opened = await _open(backend, "stale-head")
        with pytest.raises(ValueError, match=r"."):
            await backend.forge.merge(
                opened.number, method=MergeMethod.SQUASH, expected_head_sha=STALE_SHA
            )
        assert (await backend.forge.get_pull_request(opened.number)).state is PullRequestState.OPEN

    async def test_merge_at_head_merges_once(self, backend: ForgeBackend) -> None:
        """Merging at the current head merges, and merging again is refused."""
        opened = await _open(backend, "merge")
        await backend.await_mergeability(opened.number)
        await backend.forge.merge(
            opened.number, method=MergeMethod.SQUASH, expected_head_sha=opened.head_sha
        )
        merged = await backend.forge.get_pull_request(opened.number)
        assert merged.state is PullRequestState.MERGED
        with pytest.raises(ValueError, match=r"."):
            await backend.forge.merge(
                opened.number, method=MergeMethod.SQUASH, expected_head_sha=opened.head_sha
            )
