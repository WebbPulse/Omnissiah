"""Tests for reading `@handle` mentions out of comment Markdown."""

from __future__ import annotations

import pytest

from omnissiah.core.mentions import fold_handle, mentioned_handles, mentions


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("@omnissiah please look", {"omnissiah"}),
        ("ping @Omnissiah[bot], and @T-Webb1", {"omnissiah", "t-webb1"}),
        ("mail me at me@example.com", frozenset[str]()),
        ("see org/@scoped/pkg", frozenset[str]()),
        ("run `@omnissiah` here", frozenset[str]()),
        ("```\n@omnissiah\n```\nthen @ada", {"ada"}),
        ("~~~\n@omnissiah", frozenset[str]()),
    ],
)
def test_mentioned_handles_reads_prose_only(body: str, expected: set[str] | frozenset[str]) -> None:
    """Handles come from prose, folded, never from code, emails or paths."""
    assert mentioned_handles(body) == expected


def test_linear_profile_links_count_only_when_asked() -> None:
    """A Linear profile link is a mention only where Linear writes mentions that way."""
    body = "cc https://linear.app/webbpulse/profiles/tyler"
    assert mentioned_handles(body) == frozenset()
    assert mentioned_handles(body, linear_profiles=True) == {"tyler"}


def test_mentions_matches_a_handle_however_it_is_written() -> None:
    """`@`, case and the `[bot]` suffix do not change which handle is meant."""
    assert mentions("thanks @omnissiah[bot]", "@Omnissiah")
    assert not mentions("thanks @omnissiah-dev", "omnissiah")
    assert fold_handle("Omnissiah[bot]") == "omnissiah"
