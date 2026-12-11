"""Per-scope tool and credential profiles: what an SME may run beyond Omnissiah's own tools.

By default an SME gets the minimal environment: Omnissiah's own MCP tools, the CLI's file
tools its autonomy allows, and an allowlisted process environment with nothing else
inherited. An operator widens that per scope in the ownership config. A named profile lists
the command-line programs the SME may run, the extra MCP servers it may call (a browser is
one of these), plain environment variables, and the credentials to pass as environment
variables. A scope names one profile, and an SME gets the union of its scopes' profiles,
nothing more.

Credentials are named by reference only: a variable in Omnissiah's own environment or a
credential helper command that prints the secret. Their values are resolved when a turn
starts, never stored in the config, and are registered for redaction wherever the turn's
output is recorded.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Protocol

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence

    from omnissiah.core.interfaces import RegistryStore
    from omnissiah.core.models import AgentId, Secret
    from omnissiah.core.ownership import OwnershipConfig

MINIMAL_PROFILE_NAME: Final = "minimal"
RESERVED_ENV: Final = frozenset({"HOME", "PATH"})
RESERVED_ENV_PREFIXES: Final = ("ANTHROPIC_", "CLAUDE_", "OMNISSIAH_")


class ToolProfileError(Exception):
    """An SME's scopes grant conflicting values, or a credential cannot be resolved."""


class CredentialRefKind(StrEnum):
    """Where a credential's value comes from."""

    ENV = "env"
    COMMAND = "command"


@dataclass(frozen=True, slots=True)
class CredentialRef:
    """A reference to a credential, never its value.

    Attributes:
        kind: Where the value comes from.
        source: For ENV, the one variable in Omnissiah's environment that holds it; for
            COMMAND, the helper's argument vector, run without a shell, whose standard
            output is the value.
    """

    kind: CredentialRefKind
    source: tuple[str, ...]

    @property
    def label(self) -> str:
        """Name the reference for messages without revealing anything secret."""
        return f"{self.kind.value}:{self.source[0]}"


@dataclass(frozen=True, slots=True)
class McpServerGrant:
    """An MCP server, beyond Omnissiah's own, that a profile lets an SME call.

    Attributes:
        name: The server's name, which prefixes its tools as `mcp__<name>__`.
        command: The server's argument vector, started over stdio.
    """

    name: str
    command: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ToolProfile:
    """A named set of grants.

    Attributes:
        name: The profile's name in the config.
        binaries: Programs the SME may run with the CLI's shell tool, by bare name.
        mcp_servers: Extra MCP servers the SME may call.
        env: Variables set to these literal, non-secret values.
        secrets: Variables set to the value each credential reference resolves to.
    """

    name: str
    binaries: frozenset[str] = frozenset()
    mcp_servers: tuple[McpServerGrant, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict[str, str])
    secrets: Mapping[str, CredentialRef] = field(default_factory=dict[str, CredentialRef])


@dataclass(frozen=True, slots=True)
class ToolSettings:
    """The profiles a config defines and which scope uses which.

    Attributes:
        profiles: Each profile by name.
        scopes: The profile name each scope uses. A scope not listed gets the minimal
            environment.
    """

    profiles: Mapping[str, ToolProfile] = field(default_factory=dict[str, ToolProfile])
    scopes: Mapping[str, str] = field(default_factory=dict[str, str])

    def grant(self, scope_ids: Sequence[str]) -> ToolGrant:
        """Merge the profiles an SME's scopes name.

        Args:
            scope_ids: The SME's manifest scope ids.

        Returns:
            The union of their grants, or the minimal grant when none names a profile.

        Raises:
            ToolProfileError: If two profiles set one variable or one MCP server name
                differently.
        """
        names = sorted({self.scopes[scope] for scope in scope_ids if scope in self.scopes})
        return merge_profiles(self.profiles[name] for name in names)


@dataclass(frozen=True, slots=True)
class ToolGrant:
    """Everything one SME may use beyond the minimal environment.

    Attributes:
        profiles: The names of the profiles merged into it, sorted.
        binaries: Programs it may run with the shell tool.
        mcp_servers: Extra MCP servers it may call, sorted by name.
        env: Literal variables.
        secrets: Variables to fill from credential references.
    """

    profiles: tuple[str, ...] = ()
    binaries: frozenset[str] = frozenset()
    mcp_servers: tuple[McpServerGrant, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict[str, str])
    secrets: Mapping[str, CredentialRef] = field(default_factory=dict[str, CredentialRef])

    @property
    def minimal(self) -> bool:
        """Whether the grant adds nothing to the minimal environment."""
        return not (self.binaries or self.mcp_servers or self.env or self.secrets)


MINIMAL_GRANT: Final = ToolGrant()


def _merge_into[T](merged: dict[str, T], additions: Mapping[str, T], what: str) -> None:
    """Add entries to a mapping, refusing a key already set to something else.

    Args:
        merged: The mapping so far, updated in place.
        additions: The entries to add.
        what: What the keys are, for the error message.

    Raises:
        ToolProfileError: If a key is already set to a different value.
    """
    for key, value in additions.items():
        if key in merged and merged[key] != value:
            msg = f"two of the SME's profiles set {what} {key!r} differently"
            raise ToolProfileError(msg)
        merged[key] = value


def merge_profiles(profiles: Iterable[ToolProfile]) -> ToolGrant:
    """Merge profiles into one grant.

    Args:
        profiles: The profiles.

    Returns:
        Their union.

    Raises:
        ToolProfileError: If two profiles set one variable or one MCP server name
            differently.
    """
    names: list[str] = []
    binaries: set[str] = set()
    servers: dict[str, McpServerGrant] = {}
    env: dict[str, str] = {}
    secrets: dict[str, CredentialRef] = {}
    for profile in profiles:
        names.append(profile.name)
        binaries.update(profile.binaries)
        _merge_into(servers, {server.name: server for server in profile.mcp_servers}, "server")
        _merge_into(env, profile.env, "variable")
        _merge_into(secrets, profile.secrets, "credential")
    for name in env.keys() & secrets.keys():
        msg = f"two of the SME's profiles set variable {name!r} differently"
        raise ToolProfileError(msg)
    return ToolGrant(
        profiles=tuple(sorted(names)),
        binaries=frozenset(binaries),
        mcp_servers=tuple(servers[name] for name in sorted(servers)),
        env=env,
        secrets=secrets,
    )


def reserved_env(name: str) -> bool:
    """Tell whether a profile may not set a variable, because Omnissiah manages it.

    Args:
        name: The variable's name.

    Returns:
        True for `PATH`, `HOME` and the Claude, Anthropic and Omnissiah variables.
    """
    return name in RESERVED_ENV or name.startswith(RESERVED_ENV_PREFIXES)


class CredentialSource(Protocol):
    """Resolves a credential reference to its value."""

    async def resolve(self, ref: CredentialRef) -> Secret:
        """Read one credential.

        Args:
            ref: The reference.

        Returns:
            The value.

        Raises:
            ToolProfileError: If the reference does not resolve.
        """
        ...


@dataclass(frozen=True, slots=True)
class ResolvedGrant:
    """A grant with its credentials read, for one turn.

    Attributes:
        grant: What the SME may use.
        secrets: Each credential variable's value.
    """

    grant: ToolGrant = MINIMAL_GRANT
    secrets: Mapping[str, Secret] = field(default_factory=dict[str, "Secret"])

    def environment(self) -> dict[str, str]:
        """Build the variables the grant adds to the SDK environment.

        Call this only at the SDK boundary, and never log the result.

        Returns:
            The literal variables and the revealed credentials.
        """
        revealed = {name: secret.reveal() for name, secret in self.secrets.items()}
        return dict(self.grant.env) | revealed

    def secret_values(self) -> tuple[str, ...]:
        """List the revealed credentials, to register them for redaction.

        Returns:
            Each credential's value.
        """
        return tuple(secret.reveal() for secret in self.secrets.values())


async def resolve_grant(grant: ToolGrant, source: CredentialSource) -> ResolvedGrant:
    """Read every credential a grant names.

    Args:
        grant: The grant.
        source: Resolves each reference.

    Returns:
        The grant with its credentials.

    Raises:
        ToolProfileError: If a reference does not resolve. The turn does not start.
    """
    secrets = {name: await source.resolve(ref) for name, ref in grant.secrets.items()}
    return ResolvedGrant(grant, secrets)


type GrantResolver = Callable[[AgentId], Awaitable[ResolvedGrant]]


def registry_grants(
    registry: RegistryStore,
    config: Callable[[], Awaitable[OwnershipConfig | None]],
    source: CredentialSource,
    on_secret: Callable[[str], None] | None = None,
) -> GrantResolver:
    """Resolve each SME's grant from its scopes when its turn starts.

    Args:
        registry: The SME registry, for each SME's scopes.
        config: Reads the ownership config in force, afresh on every call, so a profile
            change applies at the next turn.
        source: Resolves credential references.
        on_secret: Called with each resolved credential, so the process can mask it in
            its logs, or None.

    Returns:
        A resolver from agent ID to its resolved grant.
    """

    async def resolve(agent_id: AgentId) -> ResolvedGrant:
        """Resolve one SME's grant.

        Args:
            agent_id: The SME's agent ID.

        Returns:
            Its grant, or the minimal one when no config or profile applies.
        """
        current = await config()
        if current is None:
            return ResolvedGrant()
        sme = await registry.get(agent_id)
        resolved = await resolve_grant(current.tools.grant(sme.scope_ids), source)
        if on_secret is not None:
            for value in resolved.secret_values():
                on_secret(value)
        return resolved

    return resolve
