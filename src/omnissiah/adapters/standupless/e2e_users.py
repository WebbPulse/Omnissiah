"""Ephemeral test users on a Standupless staging deployment, one per account per session.

Standupless staging mounts `POST /api/auth/e2e/users` and
`DELETE /api/auth/e2e/users/{user_id}` for its own e2e suite. Both require an identity
access token carrying `admin` in its `roles` claim. The runner mints that token itself: an
RS256 JWS whose signature comes from the deployment's KMS identity signing key, which the
charter account names as its `ephemeral-identity` reference. No password is ever stored:
each session's user gets a fresh random one, which lives only in memory and in the login
form, and the user is deleted on release.

The addresses are `e2e-<run>@e2e.invalid`, the only shape the route accepts. `.invalid` is
reserved by RFC 2606, so no mail can reach a real inbox.

Every password and minted token is registered for redaction as soon as it exists. Errors
carry the route's status, `error_code` and `request_id`, never a request or response body.
Minting is refused outright for a production environment, as the route itself is.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import string
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Final, Protocol, cast

from omnissiah.core.charter import QaAccount, SecretStore
from omnissiah.core.models import Secret
from omnissiah.core.qa_accounts import LoginCredentials, ProvisioningError, SecretRegistrar

if TYPE_CHECKING:
    import httpx

type Clock = Callable[[], datetime]

USERS_PATH: Final = "/api/auth/e2e/users"
RESERVED_EMAIL_DOMAIN: Final = "e2e.invalid"
EMAIL_PREFIX: Final = "e2e-"
ADMIN_ROLE: Final = "admin"
JWS_ALGORITHM: Final = "RS256"
TOKEN_LIFETIME: Final = timedelta(minutes=10)
PASSWORD_LENGTH: Final = 32
REFUSED_ENVIRONMENTS: Final = frozenset({"production", "prod"})
_ALPHABET: Final = string.ascii_letters + string.digits


class DigestSigner(Protocol):
    """Signs with an RSA key held elsewhere, such as `KmsDigestSigner`."""

    async def sign(self, key_id: str, message: bytes) -> bytes:
        """Sign a message with RSASSA-PKCS1-v1_5 over its SHA-256 digest.

        Args:
            key_id: The key to sign with.
            message: The bytes to sign.

        Returns:
            The raw signature.
        """
        ...

    async def public_key(self, key_id: str) -> bytes:
        """Read the key's public half.

        Args:
            key_id: The key.

        Returns:
            The DER SubjectPublicKeyInfo.
        """
        ...


@dataclass(frozen=True, slots=True)
class E2eUserConfig:
    """Where the e2e user route lives and what its identity tokens must say.

    Attributes:
        api_url: The deployment's API base URL, such as `https://api.staging.example.com`.
        issuer: The `iss` the identity authorizer expects.
        audience: The `aud` the identity authorizer expects.
        environment: The deployment's environment name. A production one is refused.
    """

    api_url: str
    issuer: str
    audience: str
    environment: str = "staging"


def _b64url(raw: bytes) -> str:
    """Encode bytes as unpadded base64url.

    Args:
        raw: The bytes.

    Returns:
        The encoding.
    """
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_json(value: Mapping[str, object]) -> str:
    """Encode a JSON object as compact, unpadded base64url.

    Args:
        value: The object.

    Returns:
        The encoding.
    """
    return _b64url(json.dumps(value, separators=(",", ":"), sort_keys=True).encode())


def key_id_for_public_key(der: bytes) -> str:
    """Compute a key's JWS `kid`: base64url of the SHA-256 of its DER public key.

    Args:
        der: The DER SubjectPublicKeyInfo.

    Returns:
        The `kid`, as the deployment's JWKS publishes it.
    """
    return _b64url(hashlib.sha256(der).digest())


def generate_password(length: int = PASSWORD_LENGTH) -> str:
    """Generate a random password that meets any reasonable policy.

    Args:
        length: The length, at least 8.

    Returns:
        A password with an upper-case letter, a lower-case letter, a digit and a symbol.

    Raises:
        ValueError: If the length is under 8.
    """
    minimum = 8
    if length < minimum:
        msg = "a password must be at least 8 characters"
        raise ValueError(msg)
    body = "".join(secrets.choice(_ALPHABET) for _ in range(length - 4))
    upper = secrets.choice(string.ascii_uppercase)
    lower = secrets.choice(string.ascii_lowercase)
    digit = secrets.choice(string.digits)
    return f"{upper}{lower}{digit}{body}-"


def ephemeral_email(run: str) -> str:
    """Build the reserved-domain address for one ephemeral user.

    Args:
        run: Identifies the session and account; reduced to lower-case letters, digits and
            hyphens.

    Returns:
        `e2e-<run>@e2e.invalid`.

    Raises:
        ValueError: If nothing is left of the run after cleaning.
    """
    cleaned = "".join(char for char in run.strip().lower() if char.isalnum() or char == "-")
    if not cleaned:
        msg = "an ephemeral address needs a non-empty run id"
        raise ValueError(msg)
    return f"{EMAIL_PREFIX}{cleaned}@{RESERVED_EMAIL_DOMAIN}"


def _error_summary(response: httpx.Response) -> str:
    """Describe a failed answer without quoting its body.

    Args:
        response: The answer.

    Returns:
        The status, plus the envelope's `error_code` and `request_id` when present.
    """
    parts = [str(response.status_code)]
    try:
        payload: object = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        envelope = cast("dict[str, object]", payload)
        parts.extend(
            f"{name}={value}"
            for name in ("error_code", "request_id")
            if isinstance(value := envelope.get(name), str) and value
        )
    return " ".join(parts)


@dataclass(slots=True)
class E2eUserProvisioner:
    """A `TestAccountProvisioner` that creates and deletes Standupless e2e users.

    Attributes:
        http: The HTTP client, with no base URL or auth of its own.
        signer: Signs identity tokens with the account's KMS key.
        config: The deployment's route and token settings.
        register: Registers each password and token for redaction, such as `Redactor.add`.
        run_id: Identifies this session in every address it creates.
        clock: The current time, for token claims.
    """

    http: httpx.AsyncClient
    signer: DigestSigner
    config: E2eUserConfig
    register: SecretRegistrar
    run_id: str
    clock: Clock = field(default=lambda: datetime.now(UTC))
    _key_ids: dict[str, str] = field(default_factory=dict[str, str], init=False)
    _signing_keys: dict[str, str] = field(default_factory=dict[str, str], init=False)

    def __post_init__(self) -> None:
        """Refuse a production deployment.

        Raises:
            ProvisioningError: If the configured environment is a production one.
        """
        if self.config.environment.strip().lower() in REFUSED_ENVIRONMENTS:
            msg = f"ephemeral e2e users are refused in {self.config.environment}"
            raise ProvisioningError(msg)

    async def _admin_token(self, key_id: str, subject: str) -> Secret:
        """Mint a short-lived identity access token with the admin role.

        Args:
            key_id: The KMS key to sign with.
            subject: The token's `sub`.

        Returns:
            The compact JWS, already registered for redaction.
        """
        kid = self._key_ids.get(key_id)
        if kid is None:
            kid = key_id_for_public_key(await self.signer.public_key(key_id))
            self._key_ids[key_id] = kid
        issued = int(self.clock().timestamp())
        claims: dict[str, object] = {
            "typ": "access",
            "sub": subject,
            "iss": self.config.issuer.rstrip("/"),
            "aud": self.config.audience,
            "iat": issued,
            "nbf": issued,
            "exp": issued + int(TOKEN_LIFETIME.total_seconds()),
            "jti": uuid.uuid4().hex,
            "roles": [ADMIN_ROLE],
        }
        header = {"alg": JWS_ALGORITHM, "typ": "JWT", "kid": kid}
        signing_input = f"{_b64url_json(header)}.{_b64url_json(claims)}"
        signature = await self.signer.sign(key_id, signing_input.encode("ascii"))
        token = f"{signing_input}.{_b64url(signature)}"
        self.register(token)
        return Secret(token)

    def _url(self, path: str) -> str:
        """Join a path onto the API base URL.

        Args:
            path: The path, starting with `/`.

        Returns:
            The absolute URL.
        """
        return self.config.api_url.rstrip("/") + path

    async def provision(self, account: QaAccount) -> LoginCredentials:
        """Create a fresh ephemeral user for an `ephemeral-identity` account.

        Args:
            account: The charter's account; its reference names the KMS signing key.

        Returns:
            The new user's address, password and id. The password and the admin token are
            registered for redaction before any request is sent.

        Raises:
            ProvisioningError: If the account is not ephemeral, signing fails, or the route
                does not answer 201 with a user id.
        """
        if account.secret.store is not SecretStore.EPHEMERAL_IDENTITY:
            msg = f"account {account.name} is not an ephemeral-identity account"
            raise ProvisioningError(msg)
        run = f"{self.run_id}-{account.name}"
        email = ephemeral_email(run)
        password = generate_password()
        self.register(password)
        token = await self._admin_token(account.secret.id, f"{EMAIL_PREFIX}{run}-admin")
        response = await self.http.post(
            self._url(USERS_PATH),
            json={"email": email, "password": password, "attributes": {}},
            headers={"Authorization": f"Bearer {token.reveal()}"},
        )
        if response.status_code != HTTPStatus.CREATED:
            msg = (
                f"creating the e2e user for account {account.name} answered "
                f"{_error_summary(response)}"
            )
            raise ProvisioningError(msg)
        try:
            payload: object = response.json()
        except ValueError:
            payload = None
        body = cast("dict[str, object]", payload) if isinstance(payload, dict) else {}
        user_id = body.get("user_id")
        if not isinstance(user_id, str) or not user_id:
            msg = f"creating the e2e user for account {account.name} returned no user id"
            raise ProvisioningError(msg)
        login = body.get("email")
        self._signing_keys[user_id] = account.secret.id
        return LoginCredentials(
            account=account.name,
            login=login if isinstance(login, str) and login else email,
            password=Secret(password),
            user_id=user_id,
            ephemeral=True,
        )

    async def release(self, credentials: LoginCredentials) -> None:
        """Delete an ephemeral user this provisioner created.

        Args:
            credentials: What `provision` returned.

        Raises:
            ProvisioningError: If the user was not made here, or the route does not answer
                200.
        """
        key_id = self._signing_keys.get(credentials.user_id)
        if not credentials.ephemeral or key_id is None:
            msg = f"account {credentials.account} has no e2e user from this session"
            raise ProvisioningError(msg)
        token = await self._admin_token(
            key_id, f"{EMAIL_PREFIX}{self.run_id}-{credentials.account}-admin"
        )
        response = await self.http.delete(
            self._url(f"{USERS_PATH}/{credentials.user_id}"),
            headers={"Authorization": f"Bearer {token.reveal()}"},
        )
        if response.status_code != HTTPStatus.OK:
            msg = (
                f"deleting the e2e user for account {credentials.account} answered "
                f"{_error_summary(response)}"
            )
            raise ProvisioningError(msg)
        del self._signing_keys[credentials.user_id]
