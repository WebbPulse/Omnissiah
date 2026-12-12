"""The local UI's trust boundary: a per-process session token, Host and Origin checks.

`omnissiah ui` listens on a loopback address only, but any page the operator's browser
loads can still aim requests at it. Three checks keep those out:

* The session token. A random token is minted per process and printed once, inside the
  URL `omnissiah ui` opens. Visiting `/session?token=...` exchanges it for an HttpOnly,
  SameSite=Strict cookie, and every `/api` request must carry that cookie. The exchange
  then redirects to its `next` parameter only when that is a path on this server.
* The Host header. A request whose `Host` is not a loopback name with the server's port
  is refused, which defeats DNS rebinding.
* The Origin header. A write whose `Origin` is not the server's own origin is refused,
  which defeats cross-site request forgery.

Token comparisons run in constant time, and the token is never logged.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import Final
from urllib.parse import unquote, urlsplit

SESSION_PATH: Final = "/session"
SESSION_QUERY: Final = "token"
SESSION_NEXT: Final = "next"
NEXT_FALLBACK: Final = "/"
NEXT_MAX_LENGTH: Final = 2048
PRINTABLE: Final = frozenset(chr(code) for code in range(0x21, 0x7F))
API_PREFIX: Final = "/api"
COOKIE_PREFIX: Final = "omnissiah_session_"
LOOPBACK_NAMES: Final = ("127.0.0.1", "localhost", "[::1]")
SAFE_METHODS: Final = frozenset({"GET", "HEAD", "OPTIONS"})
TOKEN_BYTES: Final = 32


def new_token() -> str:
    """Mint a session token.

    Returns:
        A URL-safe random token carrying 256 bits of entropy.
    """
    return secrets.token_urlsafe(TOKEN_BYTES)


def _is_local_path(path: str) -> bool:
    """Whether a path can only lead to this server: one leading slash, no host, no scheme.

    Args:
        path: The path, raw or percent-decoded.

    Returns:
        True when it starts with a slash and has no doubled slash, backslash,
        unprintable character, scheme or host.
    """
    if not path.startswith("/") or "//" in path or "\\" in path or not path.isprintable():
        return False
    parts = urlsplit(path)
    return not parts.scheme and not parts.netloc


def safe_next(candidate: str | None) -> str:
    """Pick where the session exchange redirects: `next` if it stays on this server.

    `next` must be a relative path of printable ASCII that starts with a slash, with no
    doubled slash, scheme, host or backslash, and it must still be one after
    percent-decoding, so that no browser reading it can be sent to another origin.

    Args:
        candidate: The `next` query parameter, or None when absent.

    Returns:
        The candidate when it is safe, otherwise `/`.
    """
    if not candidate or len(candidate) > NEXT_MAX_LENGTH:
        return NEXT_FALLBACK
    if not set(candidate) <= PRINTABLE:
        return NEXT_FALLBACK
    if not _is_local_path(candidate) or not _is_local_path(unquote(candidate)):
        return NEXT_FALLBACK
    return candidate


def is_api_path(path: str) -> bool:
    """Whether a request path belongs to the JSON API, which needs a session.

    Args:
        path: The request path.

    Returns:
        True for `/api` and everything under it.
    """
    return path == API_PREFIX or path.startswith(f"{API_PREFIX}/")


@dataclass(frozen=True, slots=True)
class SessionGuard:
    """The checks one `omnissiah ui` process applies to every request.

    Attributes:
        token: The per-process session token.
        port: The port the server listens on.
    """

    token: str
    port: int

    def __repr__(self) -> str:
        """Describe the guard without its token.

        Returns:
            The guard's port, with the token masked.
        """
        return f"SessionGuard(token='***', port={self.port})"

    @property
    def cookie_name(self) -> str:
        """The session cookie's name, which carries the port so two servers never collide."""
        return f"{COOKIE_PREFIX}{self.port}"

    @property
    def allowed_hosts(self) -> frozenset[str]:
        """The `Host` header values the server answers: loopback names with its port."""
        return frozenset(f"{name}:{self.port}" for name in LOOPBACK_NAMES)

    @property
    def allowed_origins(self) -> frozenset[str]:
        """The `Origin` header values a write may carry: the server's own origins."""
        return frozenset(f"http://{host}" for host in self.allowed_hosts)

    def token_matches(self, candidate: str | None) -> bool:
        """Compare a presented token with the session token in constant time.

        Args:
            candidate: The token presented, or None when none was.

        Returns:
            True only when the candidate is the session token.
        """
        if candidate is None:
            return False
        return secrets.compare_digest(candidate.encode(), self.token.encode())

    def host_allowed(self, host: str | None) -> bool:
        """Whether a request's `Host` header names this server on a loopback address.

        Args:
            host: The `Host` header, or None when it is missing.

        Returns:
            True when the request may be answered.
        """
        return host is not None and host.lower() in self.allowed_hosts

    def origin_allowed(self, method: str, origin: str | None) -> bool:
        """Whether a request's `Origin` is acceptable for its method.

        Reads are always acceptable. A write is acceptable without an `Origin`, as from a
        non-browser client, or with one of the server's own origins.

        Args:
            method: The request method.
            origin: The `Origin` header, or None when it is missing.

        Returns:
            True when the request may proceed.
        """
        if method.upper() in SAFE_METHODS or origin is None:
            return True
        return origin.lower() in self.allowed_origins
