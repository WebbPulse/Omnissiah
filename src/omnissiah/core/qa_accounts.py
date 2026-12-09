"""Test-account provisioning for exploratory QA: credentials the model never sees.

A charter names each test account by a `SecretRef`. Before a session starts, the runner
turns every reference into `LoginCredentials` through a `TestAccountProvisioner`, and
afterwards releases them. The model is only ever told an account's name: the login and the
password stay with the runner, which fills the login form itself.

- `StaticCredentialProvisioner` reads a stored credential through a `SecretReader`. The
  secret is a JSON object with a `password` and one of `username`, `email` or `login`.
- An ephemeral provisioner, such as the Standupless e2e user adapter, creates a throwaway
  user per session and deletes it on release.
- `RoutingProvisioner` picks between them by the reference's store, and
  `provisioned_accounts` provisions a whole charter and always releases what it made.

Every provisioner takes a `SecretRegistrar`, normally a `Redactor`'s `add`, and registers
each password and minted token the moment it exists, so the value is masked in every log
line, tool result and tracker post from then on. No error raised here carries a secret.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol, cast

from omnissiah.core.charter import QaAccount, SecretRef, SecretStore
from omnissiah.core.models import Secret

if TYPE_CHECKING:
    from collections.abc import Iterable

type SecretRegistrar = Callable[[str], None]

LOGIN_FIELDS = ("username", "email", "login")


class ProvisioningError(Exception):
    """A test account could not be provisioned, read or released.

    The message names the account and what went wrong, never a credential.
    """


@dataclass(frozen=True, slots=True)
class LoginCredentials:
    """What the runner signs a test account in with. Never shown to the model.

    Attributes:
        account: The charter account's name, the only part the model may see.
        login: The user name or email address typed into the login form.
        password: The password, wrapped so it cannot print.
        user_id: The app's id for the user, or an empty string if it is not known.
        ephemeral: True if the user was created for this session and is deleted on
            release.
    """

    account: str
    login: str
    password: Secret
    user_id: str = ""
    ephemeral: bool = False

    def describe(self) -> str:
        """Say who the session is signed in as, in words safe for the model.

        Returns:
            A sentence naming only the charter account.
        """
        return f"logged in as account {self.account}"


class SecretReader(Protocol):
    """Reads a secret's current value from the store a reference names."""

    async def read(self, ref: SecretRef) -> Secret:
        """Read a secret.

        Args:
            ref: Where the secret lives.

        Returns:
            The secret's value.

        Raises:
            ProvisioningError: If the store does not hold it or cannot be read.
        """
        ...


class TestAccountProvisioner(Protocol):
    """Turns a charter's test account into credentials, and gives them back afterwards."""

    async def provision(self, account: QaAccount) -> LoginCredentials:
        """Make an account ready to sign in with.

        Args:
            account: The charter's account.

        Returns:
            The credentials, with every secret part already registered for redaction.

        Raises:
            ProvisioningError: If the account cannot be provisioned.
        """
        ...

    async def release(self, credentials: LoginCredentials) -> None:
        """Give back credentials this provisioner made, deleting an ephemeral user.

        Args:
            credentials: What `provision` returned.

        Raises:
            ProvisioningError: If an ephemeral user could not be deleted.
        """
        ...


@dataclass(frozen=True, slots=True)
class EnvironmentSecretReader:
    """A `SecretReader` for the `environment` store: a variable of the runner's process.

    Attributes:
        environ: The variables to read, normally `os.environ`.
    """

    environ: Mapping[str, str] = field(default_factory=lambda: os.environ)

    async def read(self, ref: SecretRef) -> Secret:
        """Read a secret from an environment variable.

        Args:
            ref: An `environment` reference naming the variable.

        Returns:
            The variable's value.

        Raises:
            ProvisioningError: If the reference is for another store, or the variable is
                unset or blank.
        """
        if ref.store is not SecretStore.ENVIRONMENT:
            msg = f"the environment reader cannot read a {ref.store} secret"
            raise ProvisioningError(msg)
        value = self.environ.get(ref.id, "").strip()
        if not value:
            msg = f"environment variable {ref.id} is unset or blank"
            raise ProvisioningError(msg)
        return Secret(value)


@dataclass(frozen=True, slots=True)
class RoutingSecretReader:
    """A `SecretReader` that hands each reference to the reader for its store.

    Attributes:
        readers: The reader for each store this runner can read.
    """

    readers: Mapping[SecretStore, SecretReader]

    async def read(self, ref: SecretRef) -> Secret:
        """Read a secret through the reader for its store.

        Args:
            ref: Where the secret lives.

        Returns:
            The secret's value.

        Raises:
            ProvisioningError: If no reader is configured for the store, or it fails.
        """
        reader = self.readers.get(ref.store)
        if reader is None:
            msg = f"no secret reader is configured for the {ref.store} store"
            raise ProvisioningError(msg)
        return await reader.read(ref)


def parse_login_secret(account: str, secret: Secret) -> tuple[str, Secret]:
    """Split a stored credential into its login and password.

    Args:
        account: The charter account's name, for error messages.
        secret: A JSON object with a non-empty `password` and one of `username`, `email`
            or `login`.

    Returns:
        The login and the password.

    Raises:
        ProvisioningError: If the secret is not such an object. The message never quotes
            the secret.
    """
    try:
        document: object = json.loads(secret.reveal())
    except json.JSONDecodeError:
        msg = f"the secret for account {account} is not a JSON object"
        raise ProvisioningError(msg) from None
    if not isinstance(document, dict):
        msg = f"the secret for account {account} is not a JSON object"
        raise ProvisioningError(msg)
    entries = cast("dict[object, object]", document)
    fields = {str(key): value for key, value in entries.items()}
    password = fields.get("password")
    if not isinstance(password, str) or not password:
        msg = f"the secret for account {account} has no password"
        raise ProvisioningError(msg)
    for name in LOGIN_FIELDS:
        login = fields.get(name)
        if isinstance(login, str) and login:
            return login, Secret(password)
    msg = f"the secret for account {account} has none of {', '.join(LOGIN_FIELDS)}"
    raise ProvisioningError(msg)


@dataclass(frozen=True, slots=True)
class StaticCredentialProvisioner:
    """A `TestAccountProvisioner` for long-lived accounts whose credential is stored.

    Attributes:
        reader: Reads the account's secret from its store.
        register: Registers each password for redaction, such as `Redactor.add`.
    """

    reader: SecretReader
    register: SecretRegistrar

    async def provision(self, account: QaAccount) -> LoginCredentials:
        """Read an account's stored credential.

        Args:
            account: The charter's account.

        Returns:
            The stored login and password. The raw secret and the password are
            registered for redaction before this returns.

        Raises:
            ProvisioningError: If the secret cannot be read or parsed.
        """
        secret = await self.reader.read(account.secret)
        self.register(secret.reveal())
        login, password = parse_login_secret(account.name, secret)
        self.register(password.reveal())
        return LoginCredentials(account=account.name, login=login, password=password)

    async def release(self, credentials: LoginCredentials) -> None:
        """Do nothing: a stored account outlives the session.

        Args:
            credentials: What `provision` returned.
        """


@dataclass(slots=True)
class RoutingProvisioner:
    """A `TestAccountProvisioner` that picks a provisioner by each account's store.

    Attributes:
        stored: Provisions accounts whose credential is stored.
        ephemeral: Provisions `ephemeral-identity` accounts, or None if this runner
            cannot create ephemeral users.
    """

    stored: TestAccountProvisioner
    ephemeral: TestAccountProvisioner | None = None
    _made_by: dict[str, TestAccountProvisioner] = field(
        default_factory=dict[str, "TestAccountProvisioner"], init=False
    )

    def _for_store(self, store: SecretStore, account: str) -> TestAccountProvisioner:
        """Choose the provisioner for a store.

        Args:
            store: The account's secret store.
            account: The account's name, for the error message.

        Returns:
            The provisioner.

        Raises:
            ProvisioningError: If the account is ephemeral and no ephemeral provisioner is
                configured.
        """
        if store is not SecretStore.EPHEMERAL_IDENTITY:
            return self.stored
        if self.ephemeral is None:
            msg = f"account {account} needs an ephemeral user, and none can be created here"
            raise ProvisioningError(msg)
        return self.ephemeral

    async def provision(self, account: QaAccount) -> LoginCredentials:
        """Provision an account through the provisioner for its store.

        Args:
            account: The charter's account.

        Returns:
            The credentials.
        """
        provisioner = self._for_store(account.secret.store, account.name)
        credentials = await provisioner.provision(account)
        self._made_by[account.name] = provisioner
        return credentials

    async def release(self, credentials: LoginCredentials) -> None:
        """Release credentials through the provisioner that made them.

        Args:
            credentials: What `provision` returned.

        Raises:
            ProvisioningError: If this router did not provision the account, or the
                release fails.
        """
        provisioner = self._made_by.pop(credentials.account, None)
        if provisioner is None:
            msg = f"account {credentials.account} was not provisioned here"
            raise ProvisioningError(msg)
        await provisioner.release(credentials)


@asynccontextmanager
async def provisioned_accounts(
    provisioner: TestAccountProvisioner, accounts: Iterable[QaAccount]
) -> AsyncGenerator[Mapping[str, LoginCredentials]]:
    """Provision every account for one session, and release them all when it ends.

    Accounts are released in reverse order, whether the session succeeds, fails or a later
    account fails to provision. Every release is attempted even when one fails.

    Args:
        provisioner: Provisions and releases each account.
        accounts: The charter's accounts.

    Yields:
        The credentials by account name.

    Raises:
        ProvisioningError: If an account cannot be provisioned, or a release fails after
            the session ended cleanly.
    """
    made: dict[str, LoginCredentials] = {}
    failures: list[str] = []
    try:
        for account in accounts:
            made[account.name] = await provisioner.provision(account)
        yield made
    finally:
        for credentials in reversed(list(made.values())):
            try:
                await provisioner.release(credentials)
            except ProvisioningError as error:
                failures.append(str(error))
    if failures:
        msg = "releasing test accounts failed: " + "; ".join(failures)
        raise ProvisioningError(msg)
