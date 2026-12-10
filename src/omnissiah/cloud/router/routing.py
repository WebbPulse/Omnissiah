"""An org's routing table, its strict JSON codec, and the routing of one ingress change.

The routing table is the slice of an org's registry and manifest the router needs to
turn an unrouted `IngressChange` into per-agent `Event`s without reading upstream:

```json
{
  "version": 1,
  "own_actor_ids": ["<actor ID Omnissiah comments as>"],
  "agents": [
    {
      "agent_id": "sme-...",
      "app_user_ids": ["<tracker app user>"],
      "repos": ["owner/name"],
      "paths": {"owner/name": ["<manifest path glob>"]},
      "handles": {
        "github": ["<app slug>"],
        "linear": ["<app user name>"],
        "standupless": ["<app handle>"]
      }
    }
  ],
  "repo_owners": {"owner/name": ["<agent ID>"]}
}
```

`handles` is optional, and names each provider's mention handles for the agent: the
GitHub App's slug, the Linear app actor's user name, and the Standupless app user's
handle.

`paths` is optional, and holds the agent's manifest path globs for some of its repos. An
agent with no globs for one of its repos owns all of it, as if it held `**` there.

`repo_owners` is optional, and names the agents a pull request falls back to when it
touches no path any agent's globs own.

`route` decides from the change and the table alone:

- A session or prompt goes to the agents that own its app user.
- A pull request change goes to the agents that own the files it changes, by the
  manifest's rule: for each file, the agents whose matching glob is the most specific own
  it. A pull request whose files no agent owns goes to the repository's owners, or, when
  it has none, to every agent on the repository. Without its files, which only a forge
  read gives, it goes to every agent on the repository, or to the repository's owners
  when no agent is on it.
- A comment on a pull request goes to the agents with a manifest rule on its repository.
- A comment inside an agent session goes to the agents that own the session's app users.
- A comment by one of Omnissiah's own actors is dropped.
- A comment that mentions an agent's handle on its provider wakes that agent with a
  `mention`, in scope or not. An agent the comment already reaches gets the `mention`
  in place of the `comment`, under the same key. Mentions inside code are not mentions.
  Ingress carries a GitHub pull request comment, review comment or review as a pull
  request change with the comment's body, so its mentions are read the same way while
  its other agents are still found by the files it touches.
- An issue change, or a comment on a tracker issue, needs the issue's team, project and
  labels to test against each agent's scope. Those come from a tracker read, so the
  change is parked until the router has tracker credentials.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, cast

from omnissiah.cloud.ingress.changes import ChangeKind
from omnissiah.cloud.ingress.signatures import Provider
from omnissiah.core.manifest import matches, normalize_path, specificity
from omnissiah.core.models import AgentId, Event, IssueKey, WakeReason

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from omnissiah.cloud.ingress.changes import IngressChange

ROUTING_VERSION: Final = 1

_TABLE_FIELDS: Final = frozenset({"version", "own_actor_ids", "agents"})
_AGENT_FIELDS: Final = frozenset({"agent_id", "app_user_ids", "repos"})
_OPTIONAL_TABLE_FIELDS: Final = frozenset({"repo_owners"})
_OPTIONAL_AGENT_FIELDS: Final = frozenset({"handles", "paths"})
_WHOLE_REPO: Final = "**"
_MENTIONABLE: Final = frozenset({ChangeKind.COMMENT, ChangeKind.PULL_REQUEST})
_BOT_SUFFIX: Final = "[bot]"
_CODE: Final = re.compile(r"```.*?(?:```|$)|~~~.*?(?:~~~|$)|`[^`\n]*`", re.DOTALL)
_AT_HANDLE: Final = re.compile(r"(?<![\w@/])@([A-Za-z0-9][A-Za-z0-9_-]*)(?:\[bot\])?")
_LINEAR_PROFILE: Final = re.compile(r"https?://linear\.app/[^/\s]+/profiles/([A-Za-z0-9_.-]+)")


class RoutingError(ValueError):
    """A routing table is not valid JSON of the expected shape and version."""


@dataclass(frozen=True, slots=True)
class AgentRoute:
    """What routes changes to one agent.

    Attributes:
        agent_id: The agent.
        app_user_ids: The tracker app users whose agent sessions are this agent's.
        repos: The repositories, as `owner/name`, a manifest rule of the agent covers.
        handles: The handles a comment mentions the agent by, as provider and handle.
        paths: The agent's manifest path globs, as repository and glob. A repository in
            `repos` with no glob here is owned whole.
    """

    agent_id: AgentId
    app_user_ids: frozenset[str] = frozenset()
    repos: frozenset[str] = frozenset()
    handles: frozenset[tuple[Provider, str]] = frozenset()
    paths: frozenset[tuple[str, str]] = frozenset()

    def globs(self, repo: str) -> tuple[str, ...]:
        """List the agent's path globs on one repository.

        Args:
            repo: The repository, as `owner/name`, matched case-insensitively.

        Returns:
            The globs, sorted; `**` when the agent is on the repository with no globs for
            it, and none when it is not on the repository.
        """
        wanted = repo.casefold()
        if not any(r.casefold() == wanted for r in self.repos):
            return ()
        globs = sorted(glob for r, glob in self.paths if r.casefold() == wanted)
        return tuple(globs) if globs else (_WHOLE_REPO,)


@dataclass(frozen=True, slots=True)
class RoutingTable:
    """One org's routing table.

    Attributes:
        agents: Each agent's route.
        own_actor_ids: The actor IDs Omnissiah acts as, whose comments wake no one.
        repo_owners: The agents a pull request falls back to when no agent owns a file it
            changes, as repository and agent.
    """

    agents: tuple[AgentRoute, ...] = ()
    own_actor_ids: frozenset[str] = frozenset()
    repo_owners: frozenset[tuple[str, AgentId]] = frozenset()

    def by_app_users(self, app_user_ids: Iterable[str]) -> frozenset[AgentId]:
        """Find the agents that own any of some app users.

        Args:
            app_user_ids: The app users.

        Returns:
            The agents.
        """
        wanted = frozenset(app_user_ids)
        return frozenset(a.agent_id for a in self.agents if not a.app_user_ids.isdisjoint(wanted))

    def by_repo(self, repo: str) -> frozenset[AgentId]:
        """Find the agents with a manifest rule on a repository.

        GitHub treats repository names case-insensitively, so this does too.

        Args:
            repo: The repository, as `owner/name`.

        Returns:
            The agents.
        """
        wanted = repo.casefold()
        return frozenset(
            a.agent_id for a in self.agents if any(r.casefold() == wanted for r in a.repos)
        )

    def by_paths(self, repo: str, paths: Iterable[str]) -> frozenset[AgentId]:
        """Find the agents that own any of some files, by the manifest's rule.

        A file is owned by the agents whose matching glob on the repository is the most
        specific; several when they tie, and none when no glob matches.

        Args:
            repo: The repository, as `owner/name`, matched case-insensitively.
            paths: Repository-relative file paths.

        Returns:
            The agents.
        """
        rules = [(agent.agent_id, glob) for agent in self.agents for glob in agent.globs(repo)]
        owners: set[AgentId] = set()
        for path in paths:
            normalized = normalize_path(path)
            best: tuple[int, int, int, int] | None = None
            winners: set[AgentId] = set()
            for agent_id, glob in rules:
                if not matches(glob, normalized):
                    continue
                rank = specificity(glob)
                if best is None or rank > best:
                    best, winners = rank, {agent_id}
                elif rank == best:
                    winners.add(agent_id)
            owners |= winners
        return frozenset(owners)

    def owners_of_repo(self, repo: str) -> frozenset[AgentId]:
        """Find the agents a repository's unowned pull requests fall back to.

        Args:
            repo: The repository, as `owner/name`, matched case-insensitively.

        Returns:
            The agents.
        """
        wanted = repo.casefold()
        return frozenset(agent for r, agent in self.repo_owners if r.casefold() == wanted)

    def by_handles(self, provider: Provider, handles: Iterable[str]) -> frozenset[AgentId]:
        """Find the agents some handles on one provider mention.

        Handles match case-insensitively, and a GitHub bot login matches its app slug.

        Args:
            provider: The provider the handles were written on.
            handles: The handles, without the `@`.

        Returns:
            The agents.
        """
        wanted = frozenset(_fold(handle) for handle in handles)
        return frozenset(
            a.agent_id
            for a in self.agents
            if any(p is provider and _fold(h) in wanted for p, h in a.handles)
        )


@dataclass(frozen=True, slots=True)
class Routed:
    """What the router does with one change.

    A parked change can still carry events, for the agents it mentions.

    Attributes:
        events: The per-agent events to enqueue, sorted by agent.
        parked: Whether the change is held back until it can be routed with a tracker
            read.
    """

    events: tuple[Event, ...] = ()
    parked: bool = False


def route(
    change: IngressChange, table: RoutingTable, *, files: Sequence[str] | None = None
) -> Routed:
    """Route one change through its org's routing table.

    Args:
        change: The change.
        table: The org's routing table.
        files: The files a pull request change touches, or None when they are unknown.

    Returns:
        The events to enqueue, and whether the change is parked. A change that wakes no
        agent returns neither.
    """
    if change.actor is not None and change.actor.actor_id in table.own_actor_ids:
        return Routed()
    targets = _targets(change, table, files)
    parked = targets is None
    if change.event_id is None:
        return Routed(parked=parked)
    event_id = change.event_id
    mentioned = _mentioned(change, table)
    woken = (targets or frozenset[AgentId]()) | mentioned
    return Routed(
        events=tuple(
            _event(change, event_id, agent, WakeReason.MENTION if agent in mentioned else None)
            for agent in sorted(woken)
        ),
        parked=parked,
    )


def _targets(
    change: IngressChange, table: RoutingTable, files: Sequence[str] | None
) -> frozenset[AgentId] | None:
    """Find the agents a change goes to.

    Args:
        change: The change.
        table: The org's routing table.
        files: The files a pull request change touches, or None when they are unknown.

    Returns:
        The agents, or None when finding them needs a tracker read.
    """
    match change.kind:
        case ChangeKind.SESSION | ChangeKind.PROMPT:
            apps = () if change.app_user_id is None else (change.app_user_id,)
            return table.by_app_users(apps)
        case ChangeKind.PULL_REQUEST:
            return _pull_request_targets(change.repo, table, files)
        case ChangeKind.COMMENT:
            if change.session_apps:
                return table.by_app_users(change.session_apps)
            if change.repo is not None:
                return table.by_repo(change.repo)
            return None
        case ChangeKind.ISSUE:
            return None


def _pull_request_targets(
    repo: str | None, table: RoutingTable, files: Sequence[str] | None
) -> frozenset[AgentId]:
    """Find the agents a pull request change goes to.

    Args:
        repo: The pull request's repository, as `owner/name`.
        table: The org's routing table.
        files: The files the pull request touches, or None when they are unknown.

    Returns:
        The agents that own its files, or every agent on the repository when the files
        are unknown. Failing those, the repository's owners, and when it has none, every
        agent on the repository, so a pull request on a routed repository is never dropped.
    """
    if repo is None:
        return frozenset()
    on_repo = table.by_repo(repo)
    owners = on_repo if files is None else table.by_paths(repo, files)
    return owners or table.owners_of_repo(repo) or on_repo


def _mentioned(change: IngressChange, table: RoutingTable) -> frozenset[AgentId]:
    """Find the agents a comment mentions.

    A tracker comment arrives as a comment change, and a GitHub pull request comment as
    a pull request change carrying the comment's body.

    Args:
        change: The change.
        table: The org's routing table.

    Returns:
        The agents, empty for a change that carries no comment.
    """
    if change.kind not in _MENTIONABLE or not change.body:
        return frozenset()
    provider = change.origin.provider
    return table.by_handles(provider, mentions(provider, change.body))


def mentions(provider: Provider, body: str) -> frozenset[str]:
    """Read the handles a comment body mentions, outside code.

    Every provider writes `@handle`; GitHub may add a bot login's `[bot]`, and Linear
    may write the mention as a link to the user's profile.

    Args:
        provider: The provider the comment was written on.
        body: The comment's Markdown.

    Returns:
        The handles, casefolded and without the `@`.
    """
    prose = _CODE.sub(" ", body)
    found = {_fold(match.group(1)) for match in _AT_HANDLE.finditer(prose)}
    if provider is Provider.LINEAR:
        found.update(_fold(match.group(1)) for match in _LINEAR_PROFILE.finditer(prose))
    return frozenset(found)


def _fold(handle: str) -> str:
    """Normalize a handle for comparison.

    Args:
        handle: The handle, with or without a GitHub bot login's `[bot]`.

    Returns:
        The handle, casefolded and without `[bot]`.
    """
    return handle.casefold().removesuffix(_BOT_SUFFIX)


def _event(
    change: IngressChange, event_id: str, agent_id: AgentId, reason: WakeReason | None
) -> Event:
    """Build one agent's event from a change.

    Args:
        change: The change.
        event_id: The change's idempotency key, which a mention keeps.
        agent_id: The agent.
        reason: The agent's wake reason, or None for the change's own.

    Returns:
        The event.
    """
    return Event(
        event_id=event_id,
        agent_id=agent_id,
        reason=change.reason if reason is None else reason,
        occurred_at=change.occurred_at,
        subject=change.subject,
        actor=change.actor,
        issue=None if change.issue is None else IssueKey(change.issue),
        pull_request=change.pull_request,
        agent_session_id=change.agent_session_id,
        source=change.source,
    )


def encode_table(table: RoutingTable) -> str:
    """Encode a routing table as versioned JSON.

    Args:
        table: The table.

    Returns:
        The JSON text, with every list sorted.
    """
    return json.dumps(
        {
            "version": ROUTING_VERSION,
            "own_actor_ids": sorted(table.own_actor_ids),
            "agents": [
                {
                    "agent_id": agent.agent_id,
                    "app_user_ids": sorted(agent.app_user_ids),
                    "repos": sorted(agent.repos),
                    "handles": _encode_handles(agent.handles),
                    "paths": _encode_pairs(agent.paths),
                }
                for agent in table.agents
            ],
            "repo_owners": _encode_pairs(table.repo_owners),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def decode_table(data: str | bytes) -> RoutingTable:
    """Decode a routing table that `encode_table` wrote, or an operator wrote by hand.

    Args:
        data: The JSON text.

    Returns:
        The table.

    Raises:
        RoutingError: If the text is not JSON, has another version, names an agent twice,
            or any field is missing, extra or of the wrong type.
    """
    try:
        raw: object = json.loads(data)
    except (ValueError, RecursionError):
        msg = "the routing table is not JSON"
        raise RoutingError(msg) from None
    body = _object(raw, "routing table")
    _fields(body, _TABLE_FIELDS, "routing table", optional=_OPTIONAL_TABLE_FIELDS)
    version = body["version"]
    if isinstance(version, bool) or version != ROUTING_VERSION:
        msg = f"the routing table version is not {ROUTING_VERSION}"
        raise RoutingError(msg)
    agents_raw = body["agents"]
    if not isinstance(agents_raw, list):
        msg = "routing table agents is not a list"
        raise RoutingError(msg)
    agents = tuple(_agent(item) for item in cast("list[object]", agents_raw))
    ids = [agent.agent_id for agent in agents]
    if len(set(ids)) != len(ids):
        msg = "the routing table names an agent twice"
        raise RoutingError(msg)
    repo_owners = frozenset(
        (repo, AgentId(agent))
        for repo, agent in _pairs(body.get("repo_owners", {}), "routing table.repo_owners")
    )
    if not {agent for _, agent in repo_owners} <= set(ids):
        msg = "routing table repo_owners names an agent the table does not"
        raise RoutingError(msg)
    return RoutingTable(
        agents=agents,
        own_actor_ids=_strings(body, "own_actor_ids", "table"),
        repo_owners=repo_owners,
    )


def _agent(value: object) -> AgentRoute:
    """Read one agent's route.

    Args:
        value: The decoded entry.

    Returns:
        The route.

    Raises:
        RoutingError: If the entry is not an agent route object.
    """
    body = _object(value, "agent")
    _fields(body, _AGENT_FIELDS, "agent", optional=_OPTIONAL_AGENT_FIELDS)
    agent_id = body["agent_id"]
    if not isinstance(agent_id, str) or not agent_id:
        msg = "agent.agent_id is not a non-empty string"
        raise RoutingError(msg)
    repos = _strings(body, "repos", "agent")
    paths = _pairs(body.get("paths", {}), "agent.paths")
    folded = {repo.casefold() for repo in repos}
    if any(repo.casefold() not in folded for repo, _ in paths):
        msg = "agent.paths names a repository the agent's repos do not"
        raise RoutingError(msg)
    return AgentRoute(
        agent_id=AgentId(agent_id),
        app_user_ids=_strings(body, "app_user_ids", "agent"),
        repos=repos,
        handles=_handles(body.get("handles", {})),
        paths=paths,
    )


def _encode_handles(handles: frozenset[tuple[Provider, str]]) -> dict[str, list[str]]:
    """Encode an agent's handles as lists keyed by provider.

    Args:
        handles: The handles.

    Returns:
        Each provider with a handle, in order, and its sorted handles.
    """
    return {
        provider.value: sorted(h for p, h in handles if p is provider)
        for provider in sorted(Provider, key=lambda p: p.value)
        if any(p is provider for p, _ in handles)
    }


def _encode_pairs[V: str](pairs: frozenset[tuple[str, V]]) -> dict[str, list[V]]:
    """Encode key and value pairs as sorted lists keyed by sorted key.

    Args:
        pairs: The pairs.

    Returns:
        Each key, in order, and its sorted values.
    """
    return {key: sorted(v for k, v in pairs if k == key) for key in sorted({k for k, _ in pairs})}


def _pairs(value: object, where: str) -> frozenset[tuple[str, str]]:
    """Read an object of lists of non-empty strings as key and value pairs.

    Args:
        value: The decoded object.
        where: What the object is, for the error.

    Returns:
        The pairs.

    Raises:
        RoutingError: If the value is not an object of non-empty keys, each a list of
            non-empty strings.
    """
    body = _object(value, where)
    if any(not key for key in body):
        msg = f"{where} has an empty key"
        raise RoutingError(msg)
    return frozenset((key, item) for key in body for item in _strings(body, key, where))


def _handles(value: object) -> frozenset[tuple[Provider, str]]:
    """Read an agent's handles.

    Args:
        value: The decoded `handles` object.

    Returns:
        The handles, as provider and handle.

    Raises:
        RoutingError: If the value is not an object of known providers, each a list of
            non-empty strings.
    """
    body = _object(value, "agent.handles")
    known = {provider.value: provider for provider in Provider}
    handles: set[tuple[Provider, str]] = set()
    for name in body:
        provider = known.get(name)
        if provider is None:
            msg = "agent.handles names an unknown provider"
            raise RoutingError(msg)
        handles.update((provider, handle) for handle in _strings(body, name, "agent.handles"))
    return frozenset(handles)


def _object(value: object, where: str) -> Mapping[str, object]:
    """Require a JSON object.

    Args:
        value: The decoded value.
        where: What the value is, for the error.

    Returns:
        The object.

    Raises:
        RoutingError: If the value is not an object.
    """
    if not isinstance(value, dict):
        msg = f"{where} is not an object"
        raise RoutingError(msg)
    return cast("dict[str, object]", value)


def _fields(
    body: Mapping[str, object],
    expected: frozenset[str],
    where: str,
    *,
    optional: frozenset[str] = frozenset(),
) -> None:
    """Require an object to have exactly the expected fields, and perhaps optional ones.

    Args:
        body: The object.
        expected: Its required field names.
        where: What the object is, for the error.
        optional: The field names it may also have.

    Raises:
        RoutingError: If a field is missing or extra.
    """
    if not expected <= frozenset(body) <= expected | optional:
        msg = f"{where} does not have the expected fields"
        raise RoutingError(msg)


def _strings(body: Mapping[str, object], name: str, where: str) -> frozenset[str]:
    """Read a list of non-empty strings.

    Args:
        body: The object.
        name: The field.
        where: What the object is, for the error.

    Returns:
        The strings.

    Raises:
        RoutingError: If the value is not a list of non-empty strings.
    """
    value = body[name]
    if not isinstance(value, list):
        msg = f"{where}.{name} is not a list"
        raise RoutingError(msg)
    items = cast("list[object]", value)
    strings = [item for item in items if isinstance(item, str) and item]
    if len(strings) != len(items):
        msg = f"{where}.{name} holds something other than a non-empty string"
        raise RoutingError(msg)
    return frozenset(strings)
