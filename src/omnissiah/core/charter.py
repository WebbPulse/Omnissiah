"""The exploratory QA charter: where an exploratory agent may go, as whom, and for how much.

A scope opts into exploratory QA with a `qa_charter` entry in the manifest. The charter is
the safety boundary and the cost cap of every exploratory session run for the scope:

- `target_url` is where a session starts, and `allowed_hosts` is every host it may load,
  including each auth-gate host the target redirects through. Anything else is refused.
- `accounts` name test accounts by a reference into a secret store. A charter never holds
  a credential, so the manifest can be committed and shown to the model.
- `allowed_actions` lists the browser actions a session may take, and `forbidden` is a
  deny list that always includes `BASELINE_FORBIDDEN`. A forbidden action may name URL
  paths that the runner refuses to load.
- `budget` caps tokens, minutes and pages, and the spend, which may not exceed the
  scope's per-turn limit.

Example:
    ```yaml
    qa_charter:
      target_url: https://staging.example.com/
      allowed_hosts:
        - staging.example.com
        - example-staging-gate.auth.us-west-2.amazoncognito.com
      accounts:
        - name: alice
          secret: {store: aws-secrets-manager, id: example/staging/qa-alice}
        - name: bob
          secret: {store: ephemeral-identity, id: alias/example-staging-identity}
      allowed_actions: [navigate, snapshot, screenshot, click, fill, login]
      forbidden:
        - id: payment
          description: Never enter payment details or buy anything.
          paths: ["/billing", "/billing/**"]
      focus: [issue creation, search]
      budget: {max_tokens: 2000000, max_minutes: 30, max_pages: 200}
    ```
"""

from __future__ import annotations

import glob
import posixpath
import re
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from urllib.parse import unquote, urlsplit

WEB_SCHEMES = frozenset({"http", "https"})
BLANK_PAGE = "about:blank"
WILDCARD_PREFIX = "*."


class QaAction(StrEnum):
    """The browser actions an exploratory session can take, one per runner tool."""

    NAVIGATE = "navigate"
    SNAPSHOT = "snapshot"
    SCREENSHOT = "screenshot"
    CLICK = "click"
    FILL = "fill"
    LOGIN = "login"


class SecretStore(StrEnum):
    """The secret stores a test account's credential can be read from.

    Attributes:
        AWS_SECRETS_MANAGER: An AWS Secrets Manager secret, by name or ARN.
        ENVIRONMENT: An environment variable of the runner's process, for local mode.
        EPHEMERAL_IDENTITY: No stored credential: the runner creates a throwaway user for
            each session through the app's ephemeral e2e user route, authorised by an
            identity token it signs with the KMS key this reference names by id, ARN or
            alias, and deletes the user when the session ends.
    """

    AWS_SECRETS_MANAGER = "aws-secrets-manager"
    ENVIRONMENT = "environment"
    EPHEMERAL_IDENTITY = "ephemeral-identity"


@dataclass(frozen=True, slots=True)
class SecretRef:
    """Where a credential lives. Never the credential itself.

    Attributes:
        store: The secret store.
        id: The secret's name or ARN in that store, or the variable name.
    """

    store: SecretStore
    id: str


@dataclass(frozen=True, slots=True)
class QaAccount:
    """A dedicated test account an exploratory session may log in as.

    Attributes:
        name: The account's unique slug within the charter, the only name the model sees.
        secret: Where the runner reads the account's credentials from.
        description: What the account is for, such as its role, or an empty string.
    """

    name: str
    secret: SecretRef
    description: str = ""


@dataclass(frozen=True, slots=True)
class ForbiddenAction:
    """One entry of the charter's deny list.

    Attributes:
        id: The action's slug, such as `payment`.
        description: What the agent must never do, in words the model is given.
        paths: URL path globs, each starting with `/`, that the runner refuses to load on
            any allowed host. Empty when the action cannot be recognised by URL.
    """

    id: str
    description: str
    paths: tuple[str, ...] = ()


BASELINE_FORBIDDEN = (
    ForbiddenAction(
        id="delete-account",
        description="Never delete, deactivate or close an account, workspace or tenant.",
    ),
    ForbiddenAction(
        id="payment",
        description="Never enter payment details, buy, subscribe or change a plan.",
    ),
    ForbiddenAction(
        id="real-email",
        description="Never send email, invitations or messages to addresses outside the "
        "charter's test accounts.",
    ),
)


@dataclass(frozen=True, slots=True)
class QaBudget:
    """The hard caps on one exploratory session.

    Attributes:
        max_tokens: The most model tokens, input and output together, the session may use.
        max_minutes: The longest the session may run, in minutes.
        max_pages: The most page navigations the session may make.
        max_budget_usd: The most the session may spend, in US dollars. Never more than the
            scope's per-turn limit.
    """

    max_tokens: int
    max_minutes: int
    max_pages: int
    max_budget_usd: float


@dataclass(frozen=True, slots=True)
class NavigationVerdict:
    """Whether the runner may load a URL.

    Attributes:
        allowed: True if the URL may be loaded.
        reason: Why it was refused, or an empty string when it is allowed.
    """

    allowed: bool
    reason: str = ""


@dataclass(frozen=True, slots=True)
class QaCharter:
    """A scope's exploratory QA charter.

    Attributes:
        target_url: Where every session starts.
        allowed_hosts: The hosts a session may load, lower case. An entry starting with
            `*.` allows every subdomain of the rest, but not the rest itself.
        accounts: The test accounts, in manifest order.
        allowed_actions: The browser actions a session may take, in manifest order.
        forbidden: The deny list, `BASELINE_FORBIDDEN` merged with the manifest's
            entries, sorted by id. A manifest entry replaces the baseline entry of its id.
        focus: The product areas to explore first, in manifest order.
        budget: The session caps.
    """

    target_url: str
    allowed_hosts: tuple[str, ...]
    accounts: tuple[QaAccount, ...]
    allowed_actions: tuple[QaAction, ...]
    forbidden: tuple[ForbiddenAction, ...]
    focus: tuple[str, ...]
    budget: QaBudget

    def allows(self, action: QaAction) -> bool:
        """Tell whether a session may take a browser action.

        Args:
            action: The action.

        Returns:
            True if the charter lists it in `allowed_actions`.
        """
        return action in self.allowed_actions

    def account(self, name: str) -> QaAccount:
        """Look up a test account by name.

        Args:
            name: The account's name.

        Returns:
            The account.

        Raises:
            KeyError: If the charter has no account of that name.
        """
        for account in self.accounts:
            if account.name == name:
                return account
        raise KeyError(name)

    def host_allowed(self, host: str) -> bool:
        """Tell whether a host is on the allow list.

        Args:
            host: The host name, in any case, with or without a trailing dot.

        Returns:
            True if an entry names it exactly, or a `*.` entry names a parent domain.
        """
        normalized = host.lower().removesuffix(".")
        return any(host_matches(entry, normalized) for entry in self.allowed_hosts)

    def check_navigation(self, url: str) -> NavigationVerdict:
        """Decide whether the runner may load a URL, as a page or as a subresource.

        The runner calls this for every request and again for the page URL after every
        navigation, since a request interceptor does not see redirect hops.

        Args:
            url: The absolute URL.

        Returns:
            Allowed for `about:blank` and for an http or https URL without credentials on
            an allowed host whose path no forbidden action names. Refused otherwise, with
            the reason.
        """
        if url == BLANK_PAGE:
            return NavigationVerdict(allowed=True)
        try:
            host = web_host(url)
        except ValueError as error:
            return NavigationVerdict(allowed=False, reason=str(error))
        if not self.host_allowed(host):
            return NavigationVerdict(allowed=False, reason=f"{host} is not an allowed host")
        path = normalize_url_path(urlsplit(url).path)
        for action in self.forbidden:
            if any(path_matches(pattern, path) for pattern in action.paths):
                return NavigationVerdict(
                    allowed=False, reason=f"{path} is forbidden by {action.id}"
                )
        return NavigationVerdict(allowed=True)


def web_host(url: str) -> str:
    """Read the host of an absolute http or https URL that carries no credentials.

    Args:
        url: The URL.

    Returns:
        The host, lower case and without a trailing dot.

    Raises:
        ValueError: If the URL cannot be parsed, is not http or https, carries a user
            name or password, or has no host.
    """
    parts = urlsplit(url)
    host = parts.hostname
    if parts.scheme.lower() not in WEB_SCHEMES:
        msg = f"{url!r} is not an absolute http or https URL"
        raise ValueError(msg)
    if parts.username is not None or parts.password is not None:
        msg = f"{url!r} carries credentials"
        raise ValueError(msg)
    if not host:
        msg = f"{url!r} has no host"
        raise ValueError(msg)
    return host.removesuffix(".")


def host_matches(entry: str, host: str) -> bool:
    """Tell whether one allow-list entry matches a normalized host.

    Args:
        entry: The entry, a host name or `*.` followed by a domain.
        host: The host, lower case and without a trailing dot.

    Returns:
        True for an exact match, or for a strict subdomain of a `*.` entry's domain.
    """
    if entry.startswith(WILDCARD_PREFIX):
        return host.endswith(entry[1:])
    return host == entry


@cache
def _compile_path(pattern: str) -> re.Pattern[str]:
    """Translate a URL path glob into a regular expression.

    Args:
        pattern: The glob, starting with `/`. `[` is escaped so that brackets are literal.

    Returns:
        The compiled expression, which must match the whole path.
    """
    escaped = pattern.replace("[", "[[]")
    return re.compile(glob.translate(escaped, recursive=True, include_hidden=True, seps="/"))


def path_matches(pattern: str, path: str) -> bool:
    """Tell whether a URL path glob matches a URL path.

    `*` and `?` match within one segment, and a `**` segment matches zero or more whole
    segments, as in the manifest's repository globs. Matching is case-sensitive.

    Args:
        pattern: The glob, starting with `/`.
        path: The URL's path, normalized by `normalize_url_path`.

    Returns:
        True if the glob matches the whole path.
    """
    return _compile_path(pattern).fullmatch(path) is not None


def normalize_url_path(path: str) -> str:
    """Normalize a URL path the way a lenient server would before routing it.

    Args:
        path: The URL's raw path, possibly percent-encoded or empty.

    Returns:
        The decoded path, starting with `/`, with empty, `.` and `..` segments resolved.
    """
    normalized = posixpath.normpath("/" + unquote(path))
    return "/" + normalized.lstrip("/")


def merge_forbidden(declared: tuple[ForbiddenAction, ...]) -> tuple[ForbiddenAction, ...]:
    """Merge a manifest's deny list into the baseline.

    Args:
        declared: The manifest's entries, with unique ids.

    Returns:
        Every baseline entry and every declared entry, a declared entry replacing the
        baseline entry of its id, sorted by id.
    """
    merged = {action.id: action for action in BASELINE_FORBIDDEN}
    merged.update((action.id, action) for action in declared)
    return tuple(merged[action_id] for action_id in sorted(merged))
