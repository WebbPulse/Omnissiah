"""A read-only rehearsal of `omnissiah up`: which SMEs it would run, and whether it can.

`plan` reads the tracker's projects and initiatives, resolves every manifest scope to the
SME `up` would attach it to, says whether each scope is opted in, and mints a
metadata-only GitHub App token for every repository an opted-in scope names. It writes
nothing to the tracker, starts no turn and opens no local store, so it is safe to run
against a production tracker before the first `up`.
It works the same for every tracker, since it reads only through the `Tracker` protocol.
"""

from __future__ import annotations

from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

import httpx

from omnissiah.adapters.github import AppNotInstalledError, GitHubApiError, RepoRef
from omnissiah.adapters.github.permissions import METADATA_ONLY, missing_permissions
from omnissiah.adapters.linear.client import LinearError
from omnissiah.adapters.standupless import StanduplessError
from omnissiah.core.manifest import DEFAULT_ADHOC_AUTONOMY, Autonomy, Model, load_manifest
from omnissiah.core.registry import ADHOC_AGENT_ID, PauseOrigin, plan_sync, sme_id
from omnissiah.local.app import (
    UpError,
    claude_credentials,
    github_app,
    open_tracker,
    tracker_credentials,
)
from omnissiah.observability import Redactor
from omnissiah.observability.redaction import redact_text

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from omnissiah.adapters.github import InstallationToken, PermissionLevel
    from omnissiah.core import Tracker
    from omnissiah.core.manifest import Manifest, TrackerScope
    from omnissiah.core.models import AgentId
    from omnissiah.local.app import TrackerOpener
    from omnissiah.local.config import Keychain, LocalConfig

TRACKER_ERRORS = (StanduplessError, LinearError, httpx.HTTPError, UpError)
GITHUB_ERRORS = (GitHubApiError, httpx.HTTPError, OSError)


class InstallationTokens(Protocol):
    """Mints repo-scoped GitHub App installation tokens and reads what the installation grants."""

    async def installation_token(
        self,
        repo: RepoRef,
        *,
        permissions: Mapping[str, PermissionLevel] | None = None,
    ) -> InstallationToken:
        """Mint a token for one repository.

        Args:
            repo: The repository to scope the token to.
            permissions: The permissions to narrow the token to.

        Returns:
            The token.
        """
        ...

    async def installation_permissions(self, repo: RepoRef) -> Mapping[str, str]:
        """Read what the App's installation on a repository grants.

        Args:
            repo: The repository.

        Returns:
            Each permission the installation grants, name to level.
        """
        ...


@dataclass(frozen=True, slots=True)
class ScopePlan:
    """Where one manifest scope lands on the tracker.

    Attributes:
        scope_id: The manifest scope's id.
        tracker: The tracker project or initiative the scope names.
        autonomy: The autonomy the manifest gives the scope.
        agent_id: The SME of the tracker scope it names, or None if that is not open. An
            opted-in scope attaches to it; an opted-out one does not, so `up` keeps it
            paused unless another opted-in scope reports to it.
        name: The tracker scope's display name, or an empty string if it is not open.
        enabled: Whether the scope is opted in.
    """

    scope_id: str
    tracker: TrackerScope
    autonomy: Autonomy
    agent_id: AgentId | None
    name: str
    enabled: bool = True


@dataclass(frozen=True, slots=True)
class AdhocPlan:
    """The ad-hoc SME, which a summons outside every enabled scope wakes.

    Attributes:
        agent_id: The ad-hoc SME's agent ID.
        autonomy: The autonomy the manifest's `adhoc` block gives it.
        model: The model it runs on.
    """

    agent_id: AgentId = ADHOC_AGENT_ID
    autonomy: Autonomy = DEFAULT_ADHOC_AUTONOMY
    model: Model = Model.OPUS


@dataclass(frozen=True, slots=True)
class RepoPlan:
    """Whether the GitHub App can reach one repository the manifest names.

    Attributes:
        repo: The repository as `owner/name`.
        problem: Why the App cannot reach it, or an empty string if it can.
    """

    repo: str
    problem: str = ""


@dataclass(frozen=True, slots=True)
class UpPlan:
    """What `up` would run with a configuration, and what would stop it.

    Attributes:
        scopes: Every manifest scope, in manifest order.
        unlisted: How many open tracker scopes the manifest does not name. `up` creates
            an SME for each and keeps it paused.
        repos: Every repository an opted-in scope names, sorted, or empty when no GitHub
            App is configured.
        adhoc: The ad-hoc SME `up` runs for summonses outside every enabled scope.
    """

    scopes: tuple[ScopePlan, ...]
    unlisted: int
    repos: tuple[RepoPlan, ...] = ()
    adhoc: AdhocPlan = AdhocPlan()

    @property
    def problems(self) -> list[str]:
        """List what would keep `up` from running every opted-in manifest scope.

        Returns:
            One line per opted-in manifest scope the tracker does not hold open, and per
            repository the App cannot reach. Empty when `up` can run every such scope.
        """
        orphans = [
            f"scope {scope.scope_id}: {scope.tracker.kind} {scope.tracker.id} is not an open "
            "tracker scope"
            for scope in self.scopes
            if scope.enabled and scope.agent_id is None
        ]
        repos = [f"repo {repo.repo}: {repo.problem}" for repo in self.repos if repo.problem]
        return orphans + repos


def manifest_repos(manifest: Manifest) -> tuple[str, ...]:
    """List every repository a manifest names, once each.

    Args:
        manifest: The scope manifest.

    Returns:
        The repositories as `owner/name`, sorted.
    """
    return tuple(sorted({rule.repo for scope in manifest.scopes for rule in scope.repos}))


async def resolve_scopes(manifest: Manifest, tracker: Tracker) -> UpPlan:
    """Resolve every manifest scope against the tracker, as a fresh `up` would.

    The project scopes a team scope derives are listed after the manifest's own.

    Args:
        manifest: The scope manifest.
        tracker: The tracker, read only.

    Returns:
        The plan, without repository checks.
    """
    sync = plan_sync(await tracker.list_projects(), await tracker.list_initiatives(), manifest, ())
    live = {sme.agent_id: sme for sme in sync.smes}
    scopes: list[ScopePlan] = []
    for scope in (*manifest.scopes, *sync.derived):
        sme = live.get(sme_id(scope.tracker))
        scopes.append(
            ScopePlan(
                scope_id=scope.id,
                tracker=scope.tracker,
                autonomy=scope.autonomy,
                agent_id=None if sme is None else sme.agent_id,
                name="" if sme is None else sme.name,
                enabled=scope.enabled,
            )
        )
    unlisted = sum(1 for sme in sync.smes if sme.paused_by is PauseOrigin.MANIFEST)
    adhoc = sync.sme(ADHOC_AGENT_ID)
    return UpPlan(
        scopes=tuple(scopes),
        unlisted=unlisted,
        adhoc=AdhocPlan(agent_id=adhoc.agent_id, autonomy=adhoc.autonomy, model=adhoc.model),
    )


async def check_repos(repos: Sequence[str], app: InstallationTokens) -> tuple[RepoPlan, ...]:
    """Check that the GitHub App can reach each repository with every permission it needs.

    Each token is narrowed to read-only metadata, so the check grants nothing it uses. The
    installation's permissions are then compared with `APP_PERMISSIONS`, and each one
    missing or held too low is a problem that says where to grant it.

    Args:
        repos: The repositories as `owner/name`.
        app: The GitHub App.

    Returns:
        One result per repository, in the order given.
    """
    results: list[RepoPlan] = []
    for repo in repos:
        ref = RepoRef.parse(repo)
        try:
            await app.installation_token(ref, permissions=METADATA_ONLY)
        except AppNotInstalledError:
            results.append(RepoPlan(repo, "the GitHub App is not installed on it"))
            continue
        except GITHUB_ERRORS as error:
            results.append(RepoPlan(repo, f"the GitHub App cannot mint a token: {error}"))
            continue
        try:
            granted = await app.installation_permissions(ref)
        except GITHUB_ERRORS as error:
            problem = f"cannot read the GitHub App installation's permissions: {error}"
            results.append(RepoPlan(repo, problem))
            continue
        missing = missing_permissions(granted)
        results.append(RepoPlan(repo, "; ".join(gap.message for gap in missing)))
    return tuple(results)


async def run_plan(
    config: LocalConfig,
    environ: Mapping[str, str],
    keychain: Keychain,
    *,
    tracker_opener: TrackerOpener = open_tracker,
) -> UpPlan:
    """Rehearse `up` against the live tracker and GitHub, changing nothing.

    Args:
        config: The local configuration, already checked.
        environ: The process environment.
        keychain: The OS keychain.
        tracker_opener: Opens the tracker. Tests pass an in-memory one.

    Returns:
        The plan.

    Raises:
        UpError: If the tracker cannot be read.
    """
    manifest = load_manifest(config.manifest)
    tracker_token = tracker_credentials(config, environ, keychain)
    secrets = [claude_credentials(config, environ, keychain).lookup(), tracker_token.lookup()]
    redactor = Redactor(secret.reveal() for secret in secrets if secret is not None)
    async with AsyncExitStack() as stack:
        try:
            tracker, _ = await tracker_opener(config, tracker_token, stack, redactor)
            plan = await resolve_scopes(manifest, tracker)
        except TRACKER_ERRORS as error:
            msg = f"cannot read the tracker: {redact_text(str(error), redactor)}"
            raise UpError(msg) from None
        if config.github is None:
            return plan
        http = await stack.enter_async_context(httpx.AsyncClient())
        repos = await check_repos(
            manifest_repos(manifest.opted_in()), github_app(config.github, http, redactor)
        )
    return UpPlan(scopes=plan.scopes, unlisted=plan.unlisted, repos=repos, adhoc=plan.adhoc)
