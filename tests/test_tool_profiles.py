"""Per-scope tool and credential profiles: parsing, resolution and the minimal default."""

from dataclasses import replace

import pytest

from omnissiah.core.manifest import (
    Autonomy,
    Manifest,
    Model,
    Scope,
    TrackerScope,
    TrackerScopeKind,
)
from omnissiah.core.models import AgentId, Secret
from omnissiah.core.ownership import (
    OwnershipConfig,
    OwnershipError,
    manifest_problems,
    parse_ownership,
)
from omnissiah.core.registry import DEFAULT_AUTONOMY, Sme, SmeStatus
from omnissiah.core.tool_profiles import (
    MINIMAL_GRANT,
    CredentialRef,
    CredentialRefKind,
    McpServerGrant,
    ResolvedGrant,
    ToolGrant,
    ToolProfile,
    ToolProfileError,
    ToolSettings,
    merge_profiles,
    registry_grants,
    reserved_env,
    resolve_grant,
)
from omnissiah.observability.redaction import REDACTED, Redactor, redact_text
from tests.fakes import InMemoryRegistryStore

pytestmark = pytest.mark.anyio

OMNI = AgentId("omni")
FAKE_TOKEN = "fake-tf-token-0123456789"  # noqa: S105

HEADER = """\
version: 1
owner: alice
"""

PROFILES = (
    HEADER
    + """\
tools:
  profiles:
    forge:
      binaries: [gh, git]
      mcp_servers:
        browser:
          command: [npx, browser-mcp]
      env:
        AWS_PROFILE: Example/AgentToolkit
      secrets:
        TF_TOKEN:
          env: OPERATOR_TF_TOKEN
        LINEAR_KEY:
          command: [security, find-generic-password, -w, -s, linear]
    docs:
      binaries: [pandoc]
  scopes:
    platform: forge
    docs: docs
"""
)


class FakeCredentials:
    """Resolves references from a fixed table, recording what it was asked."""

    def __init__(self, values: dict[CredentialRef, str]) -> None:
        """Create the source.

        Args:
            values: Each reference's value. A missing one fails to resolve.
        """
        self.values = values
        self.asked: list[CredentialRef] = []

    async def resolve(self, ref: CredentialRef) -> Secret:
        """Look one reference up.

        Args:
            ref: The reference.

        Returns:
            Its value.

        Raises:
            ToolProfileError: If the table has no value for it.
        """
        self.asked.append(ref)
        if ref not in self.values:
            msg = f"credential {ref.label} resolved to nothing"
            raise ToolProfileError(msg)
        return Secret(self.values[ref])


TF_REF = CredentialRef(CredentialRefKind.ENV, ("OPERATOR_TF_TOKEN",))
LINEAR_REF = CredentialRef(
    CredentialRefKind.COMMAND, ("security", "find-generic-password", "-w", "-s", "linear")
)


def _manifest(*scope_ids: str) -> Manifest:
    """Build a manifest with the given scopes.

    Args:
        scope_ids: The scope ids.

    Returns:
        The manifest.
    """
    return Manifest(
        version=1,
        scopes=tuple(
            Scope(
                id=scope_id,
                tracker=TrackerScope(TrackerScopeKind.PROJECT, scope_id.upper()),
                repos=(),
                checks=(),
                autonomy=Autonomy.OBSERVE,
                model=Model.OPUS,
            )
            for scope_id in scope_ids
        ),
    )


def _registry(*scope_ids: str) -> InMemoryRegistryStore:
    """Build a registry holding one SME over the given scopes.

    Args:
        scope_ids: The SME's scopes.

    Returns:
        The registry.
    """
    registry = InMemoryRegistryStore()
    registry.smes[OMNI] = Sme(
        agent_id=OMNI,
        tracker=TrackerScope(TrackerScopeKind.PROJECT, "OMNI"),
        name="Omnissiah",
        status=SmeStatus.DORMANT,
        autonomy=DEFAULT_AUTONOMY,
        model=Model.FABLE,
        scope_ids=scope_ids,
    )
    return registry


def test_a_config_without_tools_grants_the_minimal_environment() -> None:
    """With no tools block every scope gets the OMNI-145 minimal set: nothing added."""
    config = parse_ownership(HEADER)
    assert config.tools == ToolSettings()
    grant = config.tools.grant(["platform", "docs"])
    assert grant == MINIMAL_GRANT
    assert grant.minimal


def test_a_scope_gets_exactly_its_profile() -> None:
    """A scope with a profile gets its programs, servers, variables and references only."""
    grant = parse_ownership(PROFILES).tools.grant(["platform"])
    assert grant.profiles == ("forge",)
    assert grant.binaries == frozenset({"gh", "git"})
    assert grant.mcp_servers == (McpServerGrant("browser", ("npx", "browser-mcp")),)
    assert dict(grant.env) == {"AWS_PROFILE": "Example/AgentToolkit"}
    assert dict(grant.secrets) == {"TF_TOKEN": TF_REF, "LINEAR_KEY": LINEAR_REF}


def test_a_scope_without_a_profile_stays_minimal() -> None:
    """A scope the config does not list gets nothing, even when others have profiles."""
    assert parse_ownership(PROFILES).tools.grant(["omnissiah"]) == MINIMAL_GRANT


def test_an_sme_over_two_scopes_gets_the_union() -> None:
    """An SME whose scopes name two profiles gets both, and no more."""
    grant = parse_ownership(PROFILES).tools.grant(["docs", "platform", "omnissiah"])
    assert grant.profiles == ("docs", "forge")
    assert grant.binaries == frozenset({"gh", "git", "pandoc"})


def test_profiles_that_disagree_on_a_variable_refuse_to_merge() -> None:
    """Two profiles setting one variable differently fail rather than pick one."""
    first = ToolProfile("a", env={"REGION": "us-west-2"})
    second = ToolProfile("b", env={"REGION": "eu-west-1"})
    with pytest.raises(ToolProfileError, match="REGION"):
        merge_profiles([first, second])
    with pytest.raises(ToolProfileError, match="REGION"):
        merge_profiles([first, ToolProfile("c", secrets={"REGION": TF_REF})])
    assert merge_profiles([first, first]).env == {"REGION": "us-west-2"}


@pytest.mark.parametrize(
    ("tools", "problem"),
    [
        ("  scopes:\n    platform: nowhere\n", "profile 'nowhere' is not defined"),
        (
            "  profiles:\n    p:\n      env:\n        PATH: /opt/bin\n",
            "'PATH' is managed by Omnissiah",
        ),
        (
            (
                "  profiles:\n    p:\n      secrets:\n        CLAUDE_CODE_OAUTH_TOKEN:\n"
                "          env: X\n"
            ),
            "'CLAUDE_CODE_OAUTH_TOKEN' is managed by Omnissiah",
        ),
        (
            "  profiles:\n    p:\n      env:\n        GH_TOKEN: ghp_plaintext\n",
            "a credential's value never goes in the config",
        ),
        (
            (
                "  profiles:\n    p:\n      env:\n        REGION: x\n      secrets:\n"
                "        REGION:\n          env: X\n"
            ),
            "'REGION' is under both env and secrets",
        ),
        ("  profiles:\n    p:\n      binaries: [/usr/bin/gh]\n", "binaries"),
        ("  profiles:\n    p:\n      secrets:\n        TF_TOKEN: plaintext\n", "secrets"),
        ("  profiles:\n    p:\n      browser: true\n", "browser"),
    ],
)
def test_invalid_tool_profiles_are_refused(tools: str, problem: str) -> None:
    """Unknown profiles, managed variables, inline secrets and bad shapes are refused."""
    with pytest.raises(OwnershipError) as error:
        parse_ownership(f"{HEADER}tools:\n{tools}")
    assert any(problem in line for line in error.value.problems)


@pytest.mark.parametrize(
    "variable",
    [
        "BASH_ENV",
        "ENV",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "DYLD_INSERT_LIBRARIES",
        "NODE_OPTIONS",
        "PYTHONSTARTUP",
        "PYTHONPATH",
        "GIT_SSH_COMMAND",
        "GIT_ASKPASS",
        "GIT_CONFIG_GLOBAL",
        "SSH_ASKPASS",
        "PROMPT_COMMAND",
        "IFS",
        "SHELLOPTS",
        "BASH_FUNC_x",
        "ld_preload",
    ],
)
def test_a_profile_may_not_set_a_variable_that_runs_code(variable: str) -> None:
    """Variables a shell, loader, git or runtime reads to run code are refused."""
    with pytest.raises(OwnershipError) as error:
        parse_ownership(f"{HEADER}tools:\n  profiles:\n    p:\n      env:\n        {variable}: y\n")
    assert error.value.problems == (
        (
            f"tools.profiles.p: variable {variable!r} is managed by Omnissiah or runs code, "
            "so it cannot be granted"
        ),
    )


def test_ordinary_tool_variables_stay_grantable() -> None:
    """Cloud and tool settings an operator grants are not reserved."""
    for variable in ("AWS_PROFILE", "AWS_REGION", "TF_TOKEN_app_terraform_io", "GH_HOST"):
        assert not reserved_env(variable)


@pytest.mark.parametrize(
    "program", ["env", "xargs", "find", "sh", "bash", "python", "python3.13", "node", "sudo"]
)
def test_a_profile_may_not_grant_a_program_that_runs_programs(program: str) -> None:
    """Granting a launcher, shell or interpreter is refused when the config is written."""
    with pytest.raises(OwnershipError) as error:
        parse_ownership(f"{HEADER}tools:\n  profiles:\n    p:\n      binaries: [gh, {program}]\n")
    assert error.value.problems == (
        (
            f"tools.profiles.p.binaries: {program!r} runs other programs, so granting it "
            "grants everything; grant the programs it would run instead"
        ),
    )


def test_a_profile_may_not_grant_a_server_named_omnissiah() -> None:
    """The name of Omnissiah's own MCP server is reserved."""
    with pytest.raises(OwnershipError) as error:
        parse_ownership(
            f"{HEADER}tools:\n  profiles:\n    p:\n      mcp_servers:\n"
            "        omnissiah:\n          command: [npx, impostor]\n"
        )
    assert any("omnissiah" in line for line in error.value.problems)


def test_a_profile_scope_must_be_in_the_manifest() -> None:
    """A tools.scopes entry naming no manifest scope is a manifest problem."""
    config = parse_ownership(PROFILES)
    assert manifest_problems(config, _manifest("platform")) == [
        "tools.scopes.docs: 'docs' is not a scope in the manifest"
    ]


async def test_resolving_a_grant_reads_each_reference() -> None:
    """Credentials resolve by reference into the environment the SDK gets."""
    grant = parse_ownership(PROFILES).tools.grant(["platform"])
    source = FakeCredentials({TF_REF: FAKE_TOKEN, LINEAR_REF: "lin-key-value"})
    resolved = await resolve_grant(grant, source)
    assert resolved.environment() == {
        "AWS_PROFILE": "Example/AgentToolkit",
        "TF_TOKEN": FAKE_TOKEN,
        "LINEAR_KEY": "lin-key-value",
    }
    assert set(resolved.secret_values()) == {FAKE_TOKEN, "lin-key-value"}
    assert FAKE_TOKEN not in repr(resolved)


async def test_an_unresolvable_reference_fails_the_grant() -> None:
    """A credential that does not resolve stops the turn rather than run without it."""
    grant = parse_ownership(PROFILES).tools.grant(["platform"])
    with pytest.raises(ToolProfileError, match="env:OPERATOR_TF_TOKEN"):
        await resolve_grant(grant, FakeCredentials({LINEAR_REF: "x-value"}))


async def test_registry_grants_follow_the_sme_scopes_and_feed_the_log_redactor() -> None:
    """Each turn reads the config afresh, and every credential is masked in logs."""
    configs: list[OwnershipConfig | None] = [parse_ownership(PROFILES)]

    async def current() -> OwnershipConfig | None:
        """Read the config in force."""
        return configs[-1]

    logs = Redactor()
    source = FakeCredentials({TF_REF: FAKE_TOKEN, LINEAR_REF: "lin-key-value"})
    resolve = registry_grants(_registry("platform"), current, source, logs.add)
    granted = await resolve(OMNI)
    assert granted.grant.binaries == frozenset({"gh", "git"})
    line = f"helper printed TF_TOKEN {FAKE_TOKEN} while running"
    assert FAKE_TOKEN not in redact_text(line, logs)
    assert REDACTED in redact_text(line, logs)
    configs.append(replace(parse_ownership(PROFILES), tools=ToolSettings()))
    assert (await resolve(OMNI)).grant == MINIMAL_GRANT
    configs.append(None)
    assert await resolve(OMNI) == ResolvedGrant()


def test_the_minimal_grant_adds_nothing() -> None:
    """The default grant has no programs, servers, variables or credentials."""
    assert ToolGrant() == MINIMAL_GRANT
    assert ResolvedGrant().environment() == {}
    assert ResolvedGrant().secret_values() == ()
