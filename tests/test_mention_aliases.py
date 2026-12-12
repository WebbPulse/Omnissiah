"""Tests for installation mention aliases: matching, the config store and its provider."""

from __future__ import annotations

from contextlib import closing
from typing import TYPE_CHECKING

import pytest

from omnissiah.core.mentions import mentions_any
from omnissiah.core.ownership import (
    OwnershipConfig,
    OwnershipError,
    Principal,
    PrincipalKind,
    parse_ownership,
)
from omnissiah.local.app import mention_aliases
from omnissiah.local.ownership_store import SqliteOwnershipStore

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.anyio

CONFIG = """
version: 1
owner: alice
areas:
  - id: platform
    teams: [PLAT]
    scopes: [modules]
    default_scope: modules
"""
ALIASED = "mention_aliases: [omni]\n" + CONFIG


@pytest.mark.parametrize(
    "body",
    ["@omni please look", "@Omni, please look", "cc @omnissiah", "(@omni)", "> @omni"],
)
def test_the_handle_or_its_alias_in_prose_is_a_mention(body: str) -> None:
    """The alias matches exactly as the full handle does, ignoring case."""
    assert mentions_any(body, ("omnissiah", "omni"))


@pytest.mark.parametrize(
    "body",
    [
        "@omnibus please look",
        "@omni-dev please look",
        "@omni_bot please look",
        "write to omni@example.com",
        "run `@omni` here",
        "```\n@omni\n```",
        "see https://example.com/@omni",
        "see www.example.com/@omni/profile",
        "omni please look",
    ],
)
def test_text_that_only_resembles_the_alias_is_not_a_mention(body: str) -> None:
    """A longer handle, an email address, code, a URL or the bare word is not the alias."""
    assert not mentions_any(body, ("omnissiah", "omni"))


def test_no_handles_match_nothing() -> None:
    """With no handles to look for, nothing is a mention."""
    assert not mentions_any("@omni please look", ())


def test_aliases_are_read_from_the_ownership_config() -> None:
    """The config store's document carries the installation's aliases."""
    assert parse_ownership(ALIASED).mention_aliases == ("omni",)
    assert parse_ownership(CONFIG).mention_aliases == ()


@pytest.mark.parametrize("alias", ["@omni", "omni bot", "-omni", "o" * 40])
def test_an_alias_that_is_not_a_handle_is_refused(alias: str) -> None:
    """Only a bare handle is a valid alias."""
    with pytest.raises(OwnershipError):
        parse_ownership(f"mention_aliases: [{alias!r}]\n" + CONFIG)


async def test_the_local_provider_reads_the_stored_aliases(tmp_path: Path) -> None:
    """The local pollers read the aliases from the stored ownership config."""
    with closing(SqliteOwnershipStore(tmp_path)) as store:
        provider = mention_aliases(store.current)
        assert provider is not None
        empty = await provider()
        await store.write(ALIASED, Principal("alice", PrincipalKind.PERSON))
        stored = await provider()

    assert (empty, stored) == (frozenset(), frozenset({"omni"}))


async def test_an_installation_without_aliases_reads_none() -> None:
    """A config with no aliases, or no config store at all, yields no alias."""

    async def unaliased() -> OwnershipConfig | None:
        """Answer a stored config that names no alias.

        Returns:
            The config.
        """
        return parse_ownership(CONFIG)

    provider = mention_aliases(unaliased)

    assert provider is not None
    assert await provider() == frozenset()
    assert mention_aliases(None) is None
