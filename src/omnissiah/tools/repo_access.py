"""Telling an SME, and the people on its ticket, that the GitHub App cannot reach a repository.

The GitHub App's installations decide which repositories an SME may work in. When a tool
call names a repository outside them, the toolset answers with a structured
`missing_access` result instead of acting, and posts one comment on the ticket the SME is
working, naming the repository and what the App needs there. The comment's first line is
fixed for each repository, so a repository is reported once per ticket however many turns
run into it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

    from omnissiah.core.models import Comment, IssueKey

NEEDED_PERMISSIONS = (
    "read and write access to contents and pull requests, and read access to checks"
)


class MissingRepoAccessError(Exception):
    """A tool call named a repository the GitHub App cannot reach.

    Attributes:
        repo: The repository, as `owner/name`.
    """

    def __init__(self, repo: str) -> None:
        """Name the repository.

        Args:
            repo: The repository, as `owner/name`.
        """
        super().__init__(f"the GitHub App cannot reach {repo}")
        self.repo = repo


@dataclass(frozen=True, slots=True)
class MissingAccess:
    """What a refused call tells the model.

    Attributes:
        repo: The repository the App cannot reach.
        needs: What the App needs before an SME can work there.
        reported_on: The ticket the missing access was reported on, or None when the
            turn has no ticket to report it on.
    """

    repo: str
    needs: str
    reported_on: IssueKey | None


def needs(repo: str, app_slug: str | None) -> str:
    """Say what the App needs before an SME can work in a repository.

    Args:
        repo: The repository, as `owner/name`.
        app_slug: The App's slug, or None when it is not known.

    Returns:
        One sentence naming the installation and the permissions it needs.
    """
    app = "the GitHub App" if app_slug is None else f"the GitHub App `{app_slug}`"
    return f"Install {app} on `{repo}` with {NEEDED_PERMISSIONS}."


def headline(repo: str) -> str:
    """Write the first line of a missing-access comment.

    Args:
        repo: The repository, as `owner/name`.

    Returns:
        The line, the same for every comment about the repository.
    """
    return f"Omnissiah cannot reach `{repo}`: the GitHub App is not installed on it."


def comment_body(repo: str, app_slug: str | None) -> str:
    """Write the comment that reports a repository the App cannot reach.

    Args:
        repo: The repository, as `owner/name`.
        app_slug: The App's slug, or None when it is not known.

    Returns:
        The comment, as Markdown.
    """
    return (
        f"{headline(repo)}\n\n{needs(repo, app_slug)} The rest of this task carries on without it."
    )


def already_reported(repo: str, comments: Iterable[Comment]) -> bool:
    """Tell whether a ticket already carries a missing-access comment for a repository.

    Args:
        repo: The repository, as `owner/name`.
        comments: The ticket's comments.

    Returns:
        True when one of them starts with the repository's headline.
    """
    line = headline(repo).casefold()
    return any(comment.body.casefold().startswith(line) for comment in comments)
