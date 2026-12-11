"""Secret redaction for anything that leaves the process as a log line.

Two passes run over every value: field names that name a credential have their whole
value replaced, and free text has known secret shapes (bearer and basic credentials,
GitHub, Anthropic, AWS, Slack, Standupless and Linear tokens, JWTs, PEM private keys,
`token=` style pairs) masked in place. A `Redactor` adds a third pass for exact values
the process knows are secret, such as tokens it minted, whatever their shape. Redaction
of logs is deliberately over-eager: a false positive costs a log reader a little context,
a false negative leaks a credential.

Text published for people, such as a pull request body, goes through `redact_tokens`
instead: the exact values and the distinctive token shapes only, so prose and code that
merely mention a token or a password are left intact.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Final, cast

REDACTED: Final = "[REDACTED]"
MIN_REDACTABLE_LENGTH: Final = 4

_SENSITIVE_NAME: Final = re.compile(
    r"(?:^|[_\-.])(?:authorization|auth|token|tokens|secret|secrets|password|passwd|"
    r"cookie|set-cookie|credential|credentials|api[_\-]?key|private[_\-]?key|"
    r"access[_\-]?key|secret[_\-]?key|session[_\-]?token|signature)(?:$|[_\-.])",
    re.IGNORECASE,
)

_CAMEL_BOUNDARY: Final = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")

_TOKEN_SHAPES: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
        re.DOTALL,
    ),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bsk-[A-Za-z0-9\-_]{16,}"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9\-_]+\.eyJ[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]+"),
    re.compile(r"\bwpk_[A-Za-z0-9\-_]{32,}"),
    re.compile(r"\blin_(?:api|oauth)_[A-Za-z0-9]{32,}"),
)

_CREDENTIAL_WORD: Final = re.compile(r"(?i)\b(?:bearer|basic|token)\s+[A-Za-z0-9\-._~+/]+=*")

_ASSIGNMENT: Final = re.compile(
    r"(?i)(?P<name>\b[\w\-]*(?:authorization|token|secret|password|passwd|api[_\-]?key|"
    r"private[_\-]?key|access[_\-]?key|credential)[\w\-]*)"
    r"(?P<sep>\"?\s*[:=]\s*\"?)(?P<value>[^\s\"'&,;}]+)",
)


class Redactor:
    """Masks registered secret values wherever they appear in text.

    A process knows the credentials it loaded or minted but not where they will surface,
    so it registers each one once. Replacement is longest first, so a secret containing a
    shorter registered one is masked whole. Values shorter than `MIN_REDACTABLE_LENGTH`
    are ignored: they match too much ordinary text to be worth masking.
    """

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        """Register the initial secrets.

        Args:
            secrets: Values to mask. Empty and very short ones are ignored.
        """
        self._secrets: list[str] = []
        self.extend(secrets)

    def add(self, secret: str | None) -> None:
        """Register one more value to mask.

        Args:
            secret: The value. None, empty and very short values are ignored.
        """
        if not secret or len(secret) < MIN_REDACTABLE_LENGTH or secret in self._secrets:
            return
        self._secrets.append(secret)
        self._secrets.sort(key=len, reverse=True)

    def extend(self, secrets: Iterable[str]) -> None:
        """Register several values to mask.

        Args:
            secrets: The values, each handled as by `add`.
        """
        for secret in secrets:
            self.add(secret)

    def scrub(self, text: str) -> str:
        """Replace every registered value in the text.

        Args:
            text: The text to clean.

        Returns:
            The text with each registered value replaced by `[REDACTED]`.
        """
        for secret in self._secrets:
            text = text.replace(secret, REDACTED)
        return text


def is_sensitive_name(name: str) -> bool:
    """Tell whether a field or header name holds a credential.

    Args:
        name: A mapping key, log field or HTTP header name.

    Returns:
        True when the name, split on `_`, `-`, `.` and camelCase humps, has a
        credential word such as `token`, `authorization` or `api_key` as one of its
        parts. Identifier fields such as `event_key` or `ticket_key` are not sensitive.
    """
    return _SENSITIVE_NAME.search(_CAMEL_BOUNDARY.sub("_", name)) is not None


def redact_tokens(text: str, known: Redactor | None = None) -> str:
    """Mask the exact known secrets and the distinctive token shapes in text.

    Args:
        text: Text to publish, such as a comment or a pull request body.
        known: Exact secret values to mask, before the shape patterns run.

    Returns:
        The text with each match replaced by `[REDACTED]`. Words such as `token` or
        `password`, and the values written after them, are left alone.
    """
    if known is not None:
        text = known.scrub(text)
    for pattern in _TOKEN_SHAPES:
        text = pattern.sub(REDACTED, text)
    return text


def redact_text(text: str, known: Redactor | None = None) -> str:
    """Mask every known secret shape inside free text.

    Args:
        text: A log message, exception trace or other string.
        known: Exact secret values to mask as well, before the shape patterns run.

    Returns:
        The text with each match replaced by `[REDACTED]`. A `name=value` or
        `name: value` pair whose name is a credential keeps the name and loses the value.
    """
    text = _CREDENTIAL_WORD.sub(REDACTED, redact_tokens(text, known))
    return _ASSIGNMENT.sub(rf"\g<name>\g<sep>{REDACTED}", text)


def redact(value: object, *, name: str = "", known: Redactor | None = None) -> object:
    """Redact a value of any shape, recursing into mappings and sequences.

    Args:
        value: The value to clean. Strings are scanned with `redact_text`, mappings and
            lists or tuples are walked, and anything else is returned unchanged.
        name: The field name the value was found under, if any.
        known: Exact secret values to mask in every string found.

    Returns:
        `[REDACTED]` when `name` is sensitive and the value is not empty, otherwise a
        cleaned copy of the value. Mappings come back as `dict` with string keys and
        sequences as `list`.
    """
    if name and is_sensitive_name(name) and value not in (None, ""):
        return REDACTED
    if isinstance(value, str):
        return redact_text(value, known)
    if isinstance(value, Mapping):
        items = cast("Mapping[object, object]", value)
        return {str(key): redact(item, name=str(key), known=known) for key, item in items.items()}
    if isinstance(value, list | tuple):
        elements = cast("list[object] | tuple[object, ...]", value)
        return [redact(element, name=name, known=known) for element in elements]
    return value


def redact_tokens_deep(
    value: object, known: Redactor | None = None, keep: frozenset[str] = frozenset()
) -> object:
    """Apply `redact_tokens` to every string inside a value, keeping its shape.

    Use it on structured records that people and agents read back, such as transcript
    entries, where prose that merely mentions a password must survive but a token must not.

    Args:
        value: The value. Mappings and lists or tuples are walked; strings are scanned.
        known: Exact secret values to mask as well.
        keep: Mapping keys whose values are left exactly as they are, such as opaque
            signatures that must round-trip.

    Returns:
        A cleaned copy. Mappings come back as `dict` with their keys unchanged and
        sequences as `list`; anything else is returned as is.
    """
    if isinstance(value, str):
        return redact_tokens(value, known)
    if isinstance(value, Mapping):
        items = cast("Mapping[object, object]", value)
        return {
            key: item if key in keep else redact_tokens_deep(item, known, keep)
            for key, item in items.items()
        }
    if isinstance(value, list | tuple):
        elements = cast("list[object] | tuple[object, ...]", value)
        return [redact_tokens_deep(element, known, keep) for element in elements]
    return value
