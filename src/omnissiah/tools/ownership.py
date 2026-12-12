"""Scope ownership of changed paths, and the sign-off records that enforce it.

The manifest says which scope owns each path. An SME may change only the paths its own
scopes own, unless it declares the change cross-scope; then every other scope that owns a
changed path must sign the change off before it merges.

Every SME's reviews carry the same forge identity, so a review's author cannot tell one
scope's sign-off from another's. Instead `sign_off` writes a `SignoffRecord` into the
review body as a marker line, naming the signing SME, its scopes, the verdict and the
commit. The tool layer refuses any model-written forge text that contains the marker, so
only `sign_off` can write one, and a merge reads sign-offs only from these records. A
record counts for a scope only when the SME it names is the one the manifest gives that
scope, so neither another SME nor a person can sign for it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from omnissiah.core.registry import sme_id

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from omnissiah.core.manifest import Manifest, Scope
    from omnissiah.core.models import Actor, AgentId, Review

SIGNOFF_TAG = "omnissiah:signoff"

_RECORD = re.compile(r"^<!-- omnissiah:signoff (\{.*\}) -->$", re.MULTILINE)


@dataclass(frozen=True, slots=True)
class Ownership:
    """How the changed paths of one change divide among the scopes.

    Attributes:
        own: The caller's scopes that own at least one changed path, by id.
        others: The other scopes that own at least one changed path, by id, with a team
            scope standing for the project scopes derived from it.
        foreign: Changed paths that none of the caller's scopes owns.
        unowned: Changed paths that no scope owns.
    """

    own: frozenset[str]
    others: frozenset[str]
    foreign: tuple[str, ...]
    unowned: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SignoffRecord:
    """One sign-off verdict, as `sign_off` writes it into a review.

    Attributes:
        scopes: The ids of the scopes that signed.
        sha: The pull request head the verdict is for.
        approve: True for a sign-off, False for a change request.
        agent: The SME that signed.
    """

    scopes: tuple[str, ...]
    sha: str
    approve: bool
    agent: str

    def render(self) -> str:
        """Render the record as the marker line that ends a review body.

        Returns:
            An HTML comment holding the record as JSON.
        """
        payload = json.dumps(
            {
                "agent": self.agent,
                "approve": self.approve,
                "scopes": list(self.scopes),
                "sha": self.sha,
            },
            sort_keys=True,
        )
        return f"<!-- {SIGNOFF_TAG} {payload} -->"


def caller_scopes(manifest: Manifest, agent_id: AgentId) -> tuple[Scope, ...]:
    """Find the scopes an SME acts for.

    Args:
        manifest: The scope manifest.
        agent_id: The SME.

    Returns:
        Every scope whose tracker project or initiative is the SME's, in manifest order.
    """
    return tuple(scope for scope in manifest.scopes if sme_id(scope.tracker) == agent_id)


def ownership(
    manifest: Manifest, repo: str, paths: Iterable[str], mine: Iterable[Scope]
) -> Ownership:
    """Divide a change's paths between the caller's scopes and the others.

    A path belongs to the scopes `Manifest.owners_of` names for it, so a more specific
    glob of another scope takes a path from the caller's broader one. A team scope and the
    project scopes derived from it share one `Scope.owner_id`, so each counts the others
    as its own, and another scope's change needs one sign-off from that family, the team
    scope's.

    Args:
        manifest: The scope manifest.
        repo: The repository as `owner/name`.
        paths: The changed paths.
        mine: The caller's scopes.

    Returns:
        Which scopes own the paths, and which paths the caller does not own.
    """
    families = {scope.owner_id for scope in mine}
    own: set[str] = set()
    others: set[str] = set()
    foreign: list[str] = []
    unowned: list[str] = []
    for path in paths:
        found = manifest.owners_of(repo, path)
        mine_here = {scope.id for scope in found if scope.owner_id in families}
        if not found:
            unowned.append(path)
        if mine_here:
            own |= mine_here
        else:
            foreign.append(path)
        others |= {scope.owner_id for scope in found if scope.owner_id not in families}
    return Ownership(
        own=frozenset(own),
        others=frozenset(others),
        foreign=tuple(foreign),
        unowned=tuple(unowned),
    )


def parse_record(body: str) -> SignoffRecord | None:
    """Read the sign-off record from a review body.

    Args:
        body: The review's body.

    Returns:
        The last well-formed record in the body, or None if it has none.
    """
    found: SignoffRecord | None = None
    for match in _RECORD.finditer(body):
        try:
            payload: object = json.loads(match.group(1))
        except ValueError:
            continue
        record = _record(payload)
        if record is not None:
            found = record
    return found


def _record(payload: object) -> SignoffRecord | None:
    """Build a record from its decoded JSON.

    Args:
        payload: The decoded marker payload.

    Returns:
        The record, or None if the payload is not one.
    """
    if not isinstance(payload, dict):
        return None
    fields = cast("dict[str, object]", payload)
    approve, scopes, sha = fields.get("approve"), fields.get("scopes"), fields.get("sha")
    agent = fields.get("agent")
    if not isinstance(approve, bool) or not isinstance(sha, str) or not isinstance(scopes, list):
        return None
    if not isinstance(agent, str):
        return None
    ids: list[str] = []
    for scope in cast("list[object]", scopes):
        if not isinstance(scope, str):
            return None
        ids.append(scope)
    return SignoffRecord(scopes=tuple(ids), sha=sha, approve=approve, agent=agent)


def approvals(
    reviews: Sequence[Review], identity: Actor, sha: str, manifest: Manifest
) -> frozenset[str]:
    """Find the scopes whose latest verdict at a commit is a sign-off.

    Only reviews by the tool layer's own forge identity count, and only records for `sha`
    on reviews GitHub tied to `sha`, so a sign-off on an older head does not carry over.
    A record speaks for a scope only if the SME it names is that scope's SME in the
    manifest. A later change request from a scope withdraws its earlier sign-off.

    Args:
        reviews: The pull request's reviews, oldest first.
        identity: Who the forge acts as.
        sha: The pull request's head.
        manifest: The scope manifest, which says which SME speaks for each scope.

    Returns:
        The ids of the scopes that signed off `sha` and have not since withdrawn.
    """
    verdicts: dict[str, bool] = {}
    for review in reviews:
        if review.author.actor_id != identity.actor_id or review.commit_sha != sha:
            continue
        record = parse_record(review.body)
        if record is None or record.sha != sha:
            continue
        for scope in record.scopes:
            if _speaks_for(manifest, record.agent, scope):
                verdicts[scope] = record.approve
    return frozenset(scope for scope, approved in verdicts.items() if approved)


def _speaks_for(manifest: Manifest, agent: str, scope_id: str) -> bool:
    """Tell whether an SME is the one a scope's sign-off must come from.

    Args:
        manifest: The scope manifest.
        agent: The SME a record names.
        scope_id: The scope the record signs for.

    Returns:
        True if the manifest has the scope and `agent` is its SME.
    """
    try:
        scope = manifest.scope(scope_id)
    except KeyError:
        return False
    return sme_id(scope.tracker) == agent


def signers(manifest: Manifest, scope_ids: Iterable[str]) -> dict[AgentId, tuple[str, ...]]:
    """Group the scopes whose sign-off a change needs by the SME that gives it.

    Args:
        manifest: The scope manifest.
        scope_ids: The scopes, by id.

    Returns:
        Each SME's scopes among `scope_ids`, sorted, keyed by SME in order of first scope.
    """
    grouped: dict[AgentId, list[str]] = {}
    for scope_id in sorted(scope_ids):
        grouped.setdefault(sme_id(manifest.scope(scope_id).tracker), []).append(scope_id)
    return {agent: tuple(ids) for agent, ids in grouped.items()}
