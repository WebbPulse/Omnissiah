"""Tests for GitHub App authentication: JWTs, repo-scoped installation tokens and caching."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import httpx
import jwt
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from omnissiah.adapters.github import (
    AppNotInstalledError,
    FilePrivateKey,
    GitHubAppAuth,
    GitHubAuthError,
    GitHubForge,
    GitIdentity,
    GitWorkspace,
    RepoRef,
)
from omnissiah.core.models import AuthMode, Secret
from omnissiah.observability.redaction import Redactor
from tests.fakes import ManualClock, StaticCredentialProvider

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator
    from pathlib import Path

    from omnissiah.core.interfaces import CredentialProvider

pytestmark = [pytest.mark.anyio, pytest.mark.component]

API = "https://api.github.com"
APP_ID = "123456"
REPO = RepoRef("WebbPulse", "omnissiah")
OTHER = RepoRef("WebbPulse", "sandbox")
START = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
MINTED = "ghs_installationtoken0001"
REMINTED = "ghs_installationtoken0002"


@dataclass(frozen=True, slots=True)
class KeyPair:
    """An RSA key pair generated for the tests.

    Attributes:
        private_pem: The private key, PEM-encoded.
        public_pem: The public key, PEM-encoded.
    """

    private_pem: str
    public_pem: str


@pytest.fixture(scope="module")
def key_pair() -> KeyPair:
    """Generate an RSA key pair once for the module.

    Returns:
        The key pair.
    """
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return KeyPair(
        private_pem=private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode(),
        public_pem=private.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode(),
    )


@pytest.fixture
def clock() -> ManualClock:
    """Make a clock at the test start time.

    Returns:
        The clock.
    """
    return ManualClock(START)


@pytest.fixture
def router() -> Iterator[respx.MockRouter]:
    """Intercept every HTTP request, so no test reaches the network.

    Yields:
        The router to register GitHub routes on.
    """
    with respx.mock(base_url=API, assert_all_called=False) as mocked:
        yield mocked


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    """Make an HTTP client.

    Yields:
        The client.
    """
    async with httpx.AsyncClient() as http:
        yield http


@pytest.fixture
def auth(key_pair: KeyPair, client: httpx.AsyncClient, clock: ManualClock) -> GitHubAppAuth:
    """Make an App auth over the generated key.

    Args:
        key_pair: The generated key pair.
        client: The HTTP client.
        clock: The test clock.

    Returns:
        The App auth.
    """
    provider: CredentialProvider = StaticCredentialProvider(
        AuthMode.API_KEY, Secret(key_pair.private_pem)
    )
    return GitHubAppAuth(APP_ID, provider, client=client, clock=clock)


def _install(router: respx.MockRouter, repo: RepoRef, installation_id: int = 42) -> respx.Route:
    """Register the installation lookup for a repository.

    Args:
        router: The router.
        repo: The repository.
        installation_id: The installation's ID.

    Returns:
        The route.
    """
    return router.get(f"/repos/{repo.owner}/{repo.name}/installation").respond(
        200, json={"id": installation_id}
    )


def _mint(
    router: respx.MockRouter, *tokens: str, installation_id: int = 42, lifetime_hours: int = 1
) -> respx.Route:
    """Register the access token endpoint, returning each token in turn.

    Args:
        router: The router.
        *tokens: The tokens to return, one per call.
        installation_id: The installation's ID.
        lifetime_hours: How long each token is valid from `START`.

    Returns:
        The route.
    """
    expires = (START + timedelta(hours=lifetime_hours)).isoformat().replace("+00:00", "Z")
    return router.post(f"/app/installations/{installation_id}/access_tokens").mock(
        side_effect=[
            httpx.Response(201, json={"token": token, "expires_at": expires}) for token in tokens
        ]
    )


def _key_file(path: Path, text: str) -> Path:
    """Write a key file readable only by its owner.

    Args:
        path: Where to write it.
        text: The file's content.

    Returns:
        The path.
    """
    path.write_text(text)
    path.chmod(0o600)
    return path


def _decode(token: str, key_pair: KeyPair) -> dict[str, object]:
    """Verify and decode an App JWT.

    Args:
        token: The JWT.
        key_pair: The key pair it was signed with.

    Returns:
        The JWT's claims.
    """
    return jwt.decode(
        token,
        key_pair.public_pem,
        algorithms=["RS256"],
        options={"verify_exp": False, "verify_iat": False},
    )


async def test_app_jwt_is_signed_by_the_app_and_short_lived(
    auth: GitHubAppAuth, key_pair: KeyPair
) -> None:
    """The App JWT verifies against the App key, names the App and lives under ten minutes."""
    claims = _decode((await auth.app_jwt()).reveal(), key_pair)
    assert claims["iss"] == APP_ID
    assert claims["iat"] == int((START - timedelta(seconds=60)).timestamp())
    assert claims["exp"] == int((START + timedelta(minutes=9)).timestamp())


async def test_installation_token_is_scoped_to_one_repo(
    auth: GitHubAppAuth, router: respx.MockRouter, key_pair: KeyPair
) -> None:
    """Minting asks GitHub for a token restricted to the repo and the permissions given."""
    lookup = _install(router, REPO)
    mint = _mint(router, MINTED)

    token = await auth.installation_token(REPO, permissions={"contents": "write"})

    assert token.token.reveal() == MINTED
    assert token.expires_at == START + timedelta(hours=1)
    assert token.repo == REPO
    assert json.loads(mint.calls.last.request.content) == {
        "repositories": ["omnissiah"],
        "permissions": {"contents": "write"},
    }
    for route in (lookup, mint):
        scheme, _, credential = route.calls.last.request.headers["Authorization"].partition(" ")
        assert scheme == "Bearer"
        assert _decode(credential, key_pair)["iss"] == APP_ID


async def test_installation_token_is_cached_until_near_expiry(
    auth: GitHubAppAuth, router: respx.MockRouter, clock: ManualClock
) -> None:
    """A token is reused while fresh and minted again five minutes before it expires."""
    lookup = _install(router, REPO)
    mint = _mint(router, MINTED, REMINTED)

    first = await auth.installation_token(REPO)
    clock.now = START + timedelta(minutes=54, seconds=59)
    assert (await auth.installation_token(REPO)).token.reveal() == MINTED
    clock.now = START + timedelta(minutes=55)
    refreshed = await auth.installation_token(REPO)

    assert first.token.reveal() == MINTED
    assert refreshed.token.reveal() == REMINTED
    assert mint.call_count == 2
    assert lookup.call_count == 1


async def test_tokens_are_cached_per_repo_and_permission_set(
    auth: GitHubAppAuth, router: respx.MockRouter
) -> None:
    """Different repos or different permissions never share a token."""
    _install(router, REPO)
    _install(router, OTHER)
    mint = _mint(router, "ghs_a", "ghs_b", "ghs_c")

    narrow = await auth.installation_token(REPO, permissions={"contents": "read"})
    broad = await auth.installation_token(REPO)
    other = await auth.installation_token(OTHER)

    assert [t.token.reveal() for t in (narrow, broad, other)] == ["ghs_a", "ghs_b", "ghs_c"]
    assert json.loads(mint.calls.last.request.content) == {"repositories": ["sandbox"]}


async def test_app_not_installed_raises(auth: GitHubAppAuth, router: respx.MockRouter) -> None:
    """A repo without the App installed raises `AppNotInstalledError`."""
    router.get("/repos/WebbPulse/omnissiah/installation").respond(404, json={})

    with pytest.raises(AppNotInstalledError) as raised:
        await auth.installation_token(REPO)
    assert raised.value.status_code == 404


async def test_refused_mint_raises_with_status(
    auth: GitHubAppAuth, router: respx.MockRouter
) -> None:
    """GitHub refusing to mint raises `GitHubAuthError` carrying the status code."""
    _install(router, REPO)
    router.post("/app/installations/42/access_tokens").respond(403, json={"message": "no"})

    with pytest.raises(GitHubAuthError) as raised:
        await auth.installation_token(REPO, permissions={"administration": "write"})
    assert raised.value.status_code == 403
    assert str(raised.value).endswith(f"for {REPO.full_name} with administration: write")


async def test_a_422_for_a_narrowed_token_names_the_requested_permissions(
    auth: GitHubAppAuth, router: respx.MockRouter
) -> None:
    """A 422 refusal of a narrowed token names every requested permission as possibly lacking."""
    _install(router, REPO)
    router.post("/app/installations/42/access_tokens").respond(422, json={"message": "no"})

    with pytest.raises(GitHubAuthError) as raised:
        await auth.installation_token(
            REPO, permissions={"administration": "read", "actions": "read"}
        )
    assert raised.value.status_code == 422
    assert str(raised.value) == (
        f"GitHub refused an installation token for {REPO.full_name}: "
        "GitHub answered 422 to a token narrowed to actions: read, administration: read; "
        "the installation may lack one of these permissions"
    )


async def test_a_422_for_one_narrowed_permission_pins_the_message(
    auth: GitHubAppAuth, router: respx.MockRouter
) -> None:
    """A 422 refusal of a single narrowed permission gives the exact halt reason."""
    _install(router, REPO)
    router.post("/app/installations/42/access_tokens").respond(422, json={"message": "no"})

    with pytest.raises(GitHubAuthError) as raised:
        await auth.installation_token(REPO, permissions={"administration": "read"})
    assert raised.value.status_code == 422
    assert str(raised.value) == (
        f"GitHub refused an installation token for {REPO.full_name}: "
        "GitHub answered 422 to a token narrowed to administration: read; "
        "the installation may lack one of these permissions"
    )


async def test_a_refused_broad_token_names_no_permissions(
    auth: GitHubAppAuth, router: respx.MockRouter
) -> None:
    """A refusal of an unnarrowed token keeps the plain message."""
    _install(router, REPO)
    router.post("/app/installations/42/access_tokens").respond(422, json={"message": "no"})

    with pytest.raises(GitHubAuthError) as raised:
        await auth.installation_token(REPO)
    assert str(raised.value) == f"GitHub refused an installation token for {REPO.full_name}"


async def test_installation_permissions_reads_what_the_installation_grants(
    auth: GitHubAppAuth, router: respx.MockRouter, key_pair: KeyPair
) -> None:
    """The installation's permissions are read as the App, from its installation."""
    _install(router, REPO)
    read = router.get("/app/installations/42").respond(
        200, json={"id": 42, "permissions": {"contents": "write", "checks": "read"}}
    )

    granted = await auth.installation_permissions(REPO)

    assert granted == {"contents": "write", "checks": "read"}
    _, _, credential = read.calls.last.request.headers["Authorization"].partition(" ")
    assert _decode(credential, key_pair)["iss"] == APP_ID


async def test_installation_permissions_raises_when_github_refuses(
    auth: GitHubAppAuth, router: respx.MockRouter
) -> None:
    """A refused installation read raises `GitHubAuthError` with its status code."""
    _install(router, REPO)
    router.get("/app/installations/42").respond(403, json={"message": "no"})

    with pytest.raises(GitHubAuthError) as raised:
        await auth.installation_permissions(REPO)
    assert raised.value.status_code == 403


async def test_missing_private_key_raises(client: httpx.AsyncClient) -> None:
    """With no private key configured, signing raises `GitHubAuthError`."""
    auth = GitHubAppAuth(APP_ID, StaticCredentialProvider(AuthMode.API_KEY), client=client)
    with pytest.raises(GitHubAuthError, match="no GitHub App private key"):
        await auth.app_jwt()


async def test_invalid_private_key_raises_without_echoing_it(client: httpx.AsyncClient) -> None:
    """A malformed key raises `GitHubAuthError` whose message and cause omit the key."""
    bogus = "-----BEGIN PRIVATE KEY-----\nnot-a-real-key-material\n-----END PRIVATE KEY-----"
    auth = GitHubAppAuth(
        APP_ID, StaticCredentialProvider(AuthMode.API_KEY, Secret(bogus)), client=client
    )
    with pytest.raises(GitHubAuthError) as raised:
        await auth.app_jwt()
    assert "not-a-real-key-material" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__


async def test_file_private_key_reads_the_current_file(key_pair: KeyPair, tmp_path: Path) -> None:
    """`FilePrivateKey` reads the file on every resolve, so a rotated key is picked up."""
    path = tmp_path / "app.pem"
    source = FilePrivateKey(path)
    _key_file(path, key_pair.private_pem + "\n")
    first = await source.resolve()
    _key_file(path, "rotated")
    second = await source.resolve()

    assert first is not None
    assert first.reveal() == key_pair.private_pem.strip()
    assert second is not None
    assert second.reveal() == "rotated"


async def test_file_private_key_empty_or_missing(tmp_path: Path) -> None:
    """An empty key file resolves to None and a missing one raises `GitHubAuthError`."""
    empty = _key_file(tmp_path / "empty.pem", "\n")
    assert await FilePrivateKey(empty).resolve() is None
    with pytest.raises(GitHubAuthError, match="cannot read"):
        await FilePrivateKey(tmp_path / "missing.pem").resolve()


async def test_app_signs_with_a_key_from_a_file(
    key_pair: KeyPair, tmp_path: Path, client: httpx.AsyncClient, clock: ManualClock
) -> None:
    """A file-backed key signs a JWT the public key verifies."""
    path = _key_file(tmp_path / "app.pem", key_pair.private_pem)
    auth = GitHubAppAuth(APP_ID, FilePrivateKey(path), client=client, clock=clock)
    assert _decode((await auth.app_jwt()).reveal(), key_pair)["iss"] == APP_ID


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604])
async def test_file_private_key_shared_with_others_is_refused(
    key_pair: KeyPair, tmp_path: Path, mode: int
) -> None:
    """A key file its group or other users can read is refused without being read."""
    path = _key_file(tmp_path / "app.pem", key_pair.private_pem)
    path.chmod(mode)
    with pytest.raises(GitHubAuthError, match="chmod 600") as raised:
        await FilePrivateKey(path).resolve()
    assert f"{mode:04o}" in str(raised.value)
    assert key_pair.private_pem not in str(raised.value)


async def test_the_key_and_every_minted_token_are_registered_for_redaction(
    key_pair: KeyPair, router: respx.MockRouter, client: httpx.AsyncClient, clock: ManualClock
) -> None:
    """The PEM, each of its lines, the App JWT and each minted token are masked once used."""
    redactor = Redactor()
    provider: CredentialProvider = StaticCredentialProvider(
        AuthMode.API_KEY, Secret(key_pair.private_pem)
    )
    auth = GitHubAppAuth(APP_ID, provider, client=client, clock=clock, redactor=redactor)
    _install(router, REPO)
    _mint(router, MINTED)
    app_jwt = (await auth.app_jwt()).reveal()
    await auth.installation_token(REPO)
    body_line = key_pair.private_pem.splitlines()[3]

    leaked = f"pem {key_pair.private_pem} line {body_line} jwt {app_jwt} token {MINTED}"
    scrubbed = redactor.scrub(leaked)

    assert scrubbed == "pem [REDACTED] line [REDACTED] jwt [REDACTED] token [REDACTED]"


async def test_httpx_auth_sends_the_installation_token(
    auth: GitHubAppAuth, router: respx.MockRouter, client: httpx.AsyncClient
) -> None:
    """The httpx auth sets the repo's installation token as a bearer credential."""
    _install(router, REPO)
    _mint(router, MINTED)
    pulls = router.get("/repos/WebbPulse/omnissiah/pulls").respond(200, json=[])

    await client.get(f"{API}/repos/WebbPulse/omnissiah/pulls", auth=auth.httpx_auth(REPO))

    assert pulls.calls.last.request.headers["Authorization"] == f"Bearer {MINTED}"


async def test_tokens_and_keys_never_reach_logs_or_reprs(
    auth: GitHubAppAuth,
    router: respx.MockRouter,
    key_pair: KeyPair,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Neither the token, the JWT nor the private key appears in logs or reprs."""
    _install(router, REPO)
    _mint(router, MINTED)
    caplog.set_level(logging.DEBUG)

    token = await auth.installation_token(REPO)
    app_jwt = await auth.app_jwt()

    rendered = caplog.text + repr(token) + str(token) + repr(app_jwt)
    for secret in (MINTED, app_jwt.reveal(), key_pair.private_pem.splitlines()[1]):
        assert secret not in rendered


def test_repo_ref_parse_and_validation() -> None:
    """`RepoRef.parse` splits owner and name and rejects unsafe or malformed names."""
    assert RepoRef.parse("WebbPulse/omnissiah") == REPO
    assert REPO.full_name == "WebbPulse/omnissiah"
    for bad in ("omnissiah", "a/b/c", "../x", "a/..", "a/b c", "/x"):
        with pytest.raises(ValueError, match="owner"):
            RepoRef.parse(bad)


async def test_git_workspace_mints_a_contents_write_token(
    auth: GitHubAppAuth, router: respx.MockRouter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git's token can push contents and nothing else."""
    _install(router, REPO)
    mint = _mint(router, MINTED)
    shim = tmp_path / "bin" / "git"
    shim.parent.mkdir()
    shim.write_text("#!/bin/sh\nexit 0\n")
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim.parent))
    workspace = GitWorkspace.for_github(
        REPO, tmp_path / "clone", auth, GitIdentity.for_app("omnissiah", 7)
    )

    await workspace.sync()

    assert json.loads(mint.calls.last.request.content) == {
        "repositories": ["omnissiah"],
        "permissions": {"contents": "write"},
    }


async def test_forge_mints_only_the_permissions_its_endpoints_use(
    auth: GitHubAppAuth, router: respx.MockRouter, client: httpx.AsyncClient
) -> None:
    """The forge's token covers pull requests, merges and check runs, and no issues access."""
    _install(router, REPO)
    mint = _mint(router, MINTED)
    router.post("/repos/WebbPulse/omnissiah/issues/5/comments").respond(201, json={})
    forge = GitHubForge(REPO, auth, client=client)

    await forge.comment_on_pull_request(5, "hello")

    assert json.loads(mint.calls.last.request.content) == {
        "repositories": ["omnissiah"],
        "permissions": {"pull_requests": "write", "contents": "write", "checks": "read"},
    }


def _list_installations(router: respx.MockRouter, *installation_ids: int) -> respx.Route:
    """Register the App's installation listing.

    Args:
        router: The router.
        *installation_ids: The installations to list.

    Returns:
        The route.
    """
    return router.get("/app/installations").respond(
        200, json=[{"id": installation_id} for installation_id in installation_ids]
    )


def _list_repositories(router: respx.MockRouter, *listings: list[list[str]]) -> respx.Route:
    """Register installation repository listings, one page per call.

    Args:
        router: The router.
        *listings: Each listing's pages of full names, in the order they are read; every
            page of a listing but its last links the next.

    Returns:
        The route.
    """
    responses: list[httpx.Response] = []
    for pages in listings:
        for index, names in enumerate(pages):
            headers = (
                {"Link": f'<{API}/installation/repositories?page={index + 2}>; rel="next"'}
                if index + 1 < len(pages)
                else {}
            )
            body = {"repositories": [{"full_name": name} for name in names]}
            responses.append(httpx.Response(200, json=body, headers=headers))
    return router.get("/installation/repositories").mock(side_effect=responses)


async def test_installed_repos_lists_every_installation_across_pages(
    auth: GitHubAppAuth, router: respx.MockRouter
) -> None:
    """The listing walks every installation and page, with a metadata-only token each."""
    _list_installations(router, 42, 43)
    first = _mint(router, MINTED, installation_id=42)
    second = _mint(router, REMINTED, installation_id=43)
    listing = _list_repositories(
        router,
        [["WebbPulse/omnissiah"], ["WebbPulse/sandbox"]],
        [["Other/site", "Other/bad name"]],
    )

    repos = await auth.installed_repos()

    assert repos == (RepoRef("Other", "site"), REPO, OTHER)
    assert json.loads(first.calls.last.request.content) == {"permissions": {"metadata": "read"}}
    assert json.loads(second.calls.last.request.content) == {"permissions": {"metadata": "read"}}
    assert listing.call_count == 3
    assert listing.calls.last.request.headers["Authorization"] == f"Bearer {REMINTED}"


async def test_installed_repos_is_cached_for_the_listing_tokens_lifetime(
    auth: GitHubAppAuth, router: respx.MockRouter, clock: ManualClock
) -> None:
    """The listing is reused until five minutes before its token expires, then read again."""
    installations = _list_installations(router, 42)
    _mint(router, MINTED, REMINTED)
    _list_repositories(router, [["WebbPulse/omnissiah"]], [["WebbPulse/omnissiah"]])
    await auth.installed_repos()
    clock.advance(timedelta(minutes=54))
    await auth.installed_repos()
    assert installations.call_count == 1
    clock.advance(timedelta(minutes=1))
    await auth.installed_repos()
    assert installations.call_count == 2


async def test_installed_repos_remembers_each_repos_installation(
    auth: GitHubAppAuth, router: respx.MockRouter
) -> None:
    """A token for a listed repository is minted without looking its installation up."""
    _list_installations(router, 42)
    _mint(router, MINTED, REMINTED)
    _list_repositories(router, [["WebbPulse/omnissiah"]])
    lookup = _install(router, REPO)
    await auth.installed_repos()
    token = await auth.installation_token(REPO)
    assert token.token.reveal() == REMINTED
    assert lookup.call_count == 0


async def test_installed_repos_raises_when_github_refuses_the_listing(
    auth: GitHubAppAuth, router: respx.MockRouter
) -> None:
    """A refused installation listing is an auth error, not an empty listing."""
    router.get("/app/installations").respond(401)
    with pytest.raises(GitHubAuthError, match="installations listing"):
        await auth.installed_repos()


async def test_installed_repos_refuses_to_follow_a_page_outside_the_api(
    auth: GitHubAppAuth, router: respx.MockRouter
) -> None:
    """A next-page link off the API host is never sent a credential."""
    _list_installations(router, 42)
    _mint(router, MINTED)
    router.get("/installation/repositories").respond(
        200,
        json={"repositories": []},
        headers={"Link": '<https://evil.example/steal>; rel="next"'},
    )
    with pytest.raises(GitHubAuthError, match="outside the GitHub API"):
        await auth.installed_repos()
