"""Read the `@handle` mentions in a comment's Markdown, the same way for every source.

A mention is `@handle` in prose, never inside inline code or a fenced block, and never
part of an email address, a path or a URL. GitHub may write a bot login with its `[bot]`
suffix, and Linear may write a mention as a link to the user's profile. Handles compare
casefolded and without `[bot]`, so `@Omnissiah[bot]` and `@omnissiah` name one bot.

Supported handles. A comment summons Omnissiah by any of:

- its own handle on the surface: the GitHub App's slug, the Linear app user, or the
  Standupless agent's handle, as that surface resolves it;
- a mention alias the installation configures in its config store, such as `omni`
  beside `omnissiah` (`mention_aliases` in the ownership config locally, and
  `--mention-alias` on `omnissiah routing-table` in the cloud). An alias matches as
  text, exactly and on a word boundary: `@omni` summons, while `@omnibus`, `@omni-dev`,
  `omni@example.com` and an alias inside code or a URL do not. An installation with no
  aliases answers only to its own handles. On Standupless, an agent can also carry the
  alias itself (STUP-970), and the mention then arrives already resolved to the agent.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

type AliasProvider = Callable[[], Awaitable[frozenset[str]]]

BOT_SUFFIX: Final = "[bot]"
_CODE: Final = re.compile(r"```.*?(?:```|$)|~~~.*?(?:~~~|$)|`[^`\n]*`", re.DOTALL)
_URL: Final = re.compile(r"\b(?:https?://|www\.)[^\s<>()\[\]]+")
_AT_HANDLE: Final = re.compile(r"(?<![\w@/])@([A-Za-z0-9][A-Za-z0-9_-]*)(?:\[bot\])?")
_LINEAR_PROFILE: Final = re.compile(r"https?://linear\.app/[^/\s]+/profiles/([A-Za-z0-9_.-]+)")


def fold_handle(handle: str) -> str:
    """Normalize a handle for comparison.

    Args:
        handle: The handle, with or without a GitHub bot login's `[bot]`.

    Returns:
        The handle, casefolded and without `[bot]`.
    """
    return handle.casefold().removesuffix(BOT_SUFFIX)


def mentioned_handles(body: str, *, linear_profiles: bool = False) -> frozenset[str]:
    """Read the handles a comment body mentions, outside code.

    Args:
        body: The comment's Markdown.
        linear_profiles: Also read Linear profile links as mentions.

    Returns:
        The handles, folded and without the `@`.
    """
    prose = _CODE.sub(" ", body)
    found = {fold_handle(match.group(1)) for match in _AT_HANDLE.finditer(_URL.sub(" ", prose))}
    if linear_profiles:
        found.update(fold_handle(match.group(1)) for match in _LINEAR_PROFILE.finditer(prose))
    return frozenset(found)


def mentions(body: str, handle: str) -> bool:
    """Report whether a comment body mentions one handle.

    Args:
        body: The comment's Markdown.
        handle: The handle, with or without `@` and `[bot]`.

    Returns:
        True when the body mentions it outside code.
    """
    return fold_handle(handle.removeprefix("@")) in mentioned_handles(body)


def mentions_any(body: str, handles: Iterable[str]) -> bool:
    """Report whether a comment body mentions any of several handles, such as aliases.

    Args:
        body: The comment's Markdown.
        handles: The handles, each with or without `@` and `[bot]`.

    Returns:
        True when the body mentions one of them outside code and URLs.
    """
    wanted = {fold_handle(handle.removeprefix("@")) for handle in handles}
    return bool(wanted) and not wanted.isdisjoint(mentioned_handles(body))
