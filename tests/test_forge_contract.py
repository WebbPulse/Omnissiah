"""The shared `Forge` contract, run against `InMemoryForge` on every PR."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Final

import pytest

from omnissiah.core import Actor, ActorKind
from tests.fakes import InMemoryForge
from tests.forge_contract import ForgeBackend, ForgeContract

if TYPE_CHECKING:
    from collections.abc import Sequence

pytestmark = [pytest.mark.anyio, pytest.mark.component]

BASE: Final = "contract-base"


class TestInMemoryForgeContract(ForgeContract):
    """The shared `Forge` contract, run against `InMemoryForge`."""

    @pytest.fixture
    def backend(self) -> ForgeBackend:
        """Build an empty in-memory forge.

        Returns:
            The forge under contract.
        """
        forge = InMemoryForge(Actor("omnissiah[bot]", "Omnissiah", ActorKind.APP))

        async def push_branch(name: str) -> tuple[str, str]:
            """Record a fresh head commit for a tagged branch.

            Args:
                name: The untagged branch name.

            Returns:
                The branch name and its head SHA.
            """
            branch = f"contract/{name}"
            sha = hashlib.sha1(branch.encode(), usedforsecurity=False).hexdigest()
            forge.heads[branch] = sha
            return branch, sha

        async def comments(number: int) -> Sequence[str]:
            """Read the comments the fake stored for a pull request.

            Args:
                number: The pull request.

            Returns:
                The comment bodies.
            """
            return list(forge.comments.get(number, ()))

        return ForgeBackend(forge=forge, base_ref=BASE, push_branch=push_branch, comments=comments)
