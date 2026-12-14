"""The merge halts' routes: read every repository where merging stopped, and clear one.

A halt stops every SME merging in a repository. Only a halt of kind `unverified`, where
Omnissiah could not check a merge against the rulesets, may be cleared here; a `bypass`
halt marks a merge known to have skipped a ruleset and stays until a person looks at it.
"""

import asyncio

from fastapi import APIRouter, HTTPException

from omnissiah.core.merging import HaltKind, MergeHalt
from omnissiah.local.config_service import LocalConfigService, View
from omnissiah.local.http.problems import CONFLICT, NOT_FOUND, problems
from omnissiah.local.merge_store import HaltNotClearableError, SqliteMergeLedger, read_halts


class MergeHaltView(View):
    """One repository where merging stopped.

    Attributes:
        repository: The repository as `owner/name`, in lower case.
        kind: Why merging stopped: a merge bypassed a ruleset, or could not be checked.
        reason: What went wrong, in one line.
        base_ref: The branch the merge landed on.
        pull_request: The merged pull request.
        issue: The issue the merge was for.
        merge_sha: The merge commit, or None if unknown.
        clearable: Whether the halt may be cleared here, which only `unverified` may.
    """

    repository: str
    kind: HaltKind
    reason: str
    base_ref: str
    pull_request: int
    issue: str
    merge_sha: str | None
    clearable: bool


class MergeHaltsView(View):
    """Every repository where merging stopped.

    Attributes:
        halts: The halts, by repository.
    """

    halts: tuple[MergeHaltView, ...]


def _view(repository: str, halt: MergeHalt) -> MergeHaltView:
    """Show one halt.

    Args:
        repository: The repository as `owner/name`.
        halt: The halt.

    Returns:
        The halt's view.
    """
    return MergeHaltView(
        repository=repository,
        kind=halt.kind,
        reason=halt.reason,
        base_ref=halt.base_ref,
        pull_request=halt.pull_request,
        issue=halt.issue,
        merge_sha=halt.merge_sha,
        clearable=halt.kind is HaltKind.UNVERIFIED,
    )


def build_router(service: LocalConfigService) -> APIRouter:
    """Build the merge halts' routes over one config service.

    Args:
        service: The config service, for the data directory.

    Returns:
        The routes' router, to include in the API router.
    """
    router = APIRouter()

    @router.get("/merge-halts", operation_id="listMergeHalts")
    async def list_merge_halts() -> MergeHaltsView:
        """Read every repository where merging stopped, without writing the ledger."""
        halts = await asyncio.to_thread(read_halts, service.load().data_dir)
        return MergeHaltsView(halts=tuple(_view(repo, halt) for repo, halt in halts))

    @router.post(
        "/merge-halts/{owner}/{name}/clear",
        operation_id="clearMergeHalt",
        responses=problems(NOT_FOUND, CONFLICT),
    )
    async def clear_merge_halt(owner: str, name: str) -> MergeHaltView:
        """Let SMEs merge in a repository again, if its merges stopped unverified."""
        repository = f"{owner}/{name}"
        ledger = await asyncio.to_thread(SqliteMergeLedger, service.load().data_dir)
        try:
            halt = await ledger.clear_unverified(repository)
        except KeyError as error:
            detail = f"merging in {repository} has not stopped"
            raise HTTPException(NOT_FOUND, detail) from error
        except HaltNotClearableError as error:
            raise HTTPException(CONFLICT, str(error)) from error
        finally:
            ledger.close()
        return _view(repository.casefold(), halt)

    return router
