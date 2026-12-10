"""Read the `@handle` mentions in a comment's Markdown, the same way for every source.

A mention is `@handle` in prose, never inside inline code or a fenced block, and never
part of an email address or a path. GitHub may write a bot login with its `[bot]`
suffix, and Linear may write a mention as a link to the user's profile. Handles compare
casefolded and without `[bot]`, so `@Omnissiah[bot]` and `@omnissiah` name one bot.
"""

from __future__ import annotations

import re
from typing import Final

BOT_SUFFIX: Final = "[bot]"
_CODE: Final = re.compile(r"```.*?(?:```|$)|~~~.*?(?:~~~|$)|`[^`\n]*`", re.DOTALL)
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
    found = {fold_handle(match.group(1)) for match in _AT_HANDLE.finditer(prose)}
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
