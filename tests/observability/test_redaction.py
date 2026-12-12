"""Tests for secret redaction."""

import pytest

from omnissiah.observability import (
    REDACTED,
    Redactor,
    is_sensitive_name,
    redact,
    redact_text,
    redact_tokens,
)
from omnissiah.observability.redaction import redact_tokens_deep

SECRETS = [
    "ghp_" + "a" * 36,
    "gho_" + "B1" * 18,
    "ghs_" + "c" * 36,
    "github_pat_" + "11ABCDEFG0" * 4,
    "sk-ant-api03-" + "x" * 40,
    "xoxb-" + "1234567890-abcdef",
    "AKIA" + "ABCDEFGHIJKLMNOP",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.c2lnbmF0dXJlLXZhbHVl",
    "wpk_" + "Zm9vYmFy-_" * 4 + "abc",
    "lin_api_" + "a1B2c3D4e5" * 4,
    "lin_oauth_" + "F6g7H8i9J0" * 4,
]


@pytest.mark.parametrize("secret", SECRETS)
def test_known_token_shapes_are_masked_in_text(secret: str) -> None:
    """Each known token shape is replaced wherever it appears in free text."""
    cleaned = redact_text(f"calling the API with {secret} now")

    assert secret not in cleaned
    assert cleaned == f"calling the API with {REDACTED} now"


@pytest.mark.parametrize(
    "header",
    [
        "Authorization: Bearer abc.def-ghi_jkl",
        "authorization: basic dXNlcjpwYXNz",
        "Authorization: token 0123456789abcdef",
    ],
)
def test_authorization_header_values_are_masked(header: str) -> None:
    """Bearer, basic and token credentials in an Authorization header lose their value."""
    cleaned = redact_text(header)

    assert cleaned.startswith(("Authorization: ", "authorization: "))
    assert REDACTED in cleaned
    assert header.rsplit(" ", 1)[-1] not in cleaned


@pytest.mark.parametrize(
    ("text", "leaked"),
    [
        ("https://x.test/cb?access_token=s3cr3t&state=1", "s3cr3t"),
        ('{"client_secret": "hunter2"}', "hunter2"),
        ("password=correct-horse", "correct-horse"),
        ("API_KEY: abcdef123", "abcdef123"),
    ],
)
def test_credential_assignments_keep_the_name_and_lose_the_value(text: str, leaked: str) -> None:
    """A `name=value` or `name: value` pair with a credential name keeps only its name."""
    cleaned = redact_text(text)

    assert leaked not in cleaned
    assert REDACTED in cleaned


def test_pem_private_keys_are_masked_whole() -> None:
    """A PEM private key block is removed from its header to its footer."""
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\nIBAAK\n-----END RSA PRIVATE KEY-----"

    assert redact_text(f"key:\n{pem}\ndone") == f"key:\n{REDACTED}\ndone"


def test_ordinary_text_is_untouched() -> None:
    """Text with no secret shape comes back unchanged."""
    text = "OMNI-83 woke sme project:01M9 for event comment:abc on PR 42"

    assert redact_text(text) == text


@pytest.mark.parametrize(
    "name",
    [
        "token",
        "github_token",
        "Authorization",
        "Proxy-Authorization",
        "x-api-key",
        "apiKey",
        "accessToken",
        "client.secret",
        "PRIVATE_KEY",
        "Cookie",
    ],
)
def test_credential_names_are_sensitive(name: str) -> None:
    """Field and header names that name a credential are sensitive."""
    assert is_sensitive_name(name)


@pytest.mark.parametrize(
    "name", ["event_key", "ticket_key", "event_id", "sme_id", "tokenizer", "keyboard", "author"]
)
def test_identifier_names_are_not_sensitive(name: str) -> None:
    """Identifier fields that merely contain `key` or a credential substring are kept."""
    assert not is_sensitive_name(name)


def test_redact_walks_nested_structures() -> None:
    """Nested mappings and sequences are walked, by name and by value."""
    payload = {
        "headers": {"Authorization": "Bearer abc", "Accept": "application/json"},
        "event_key": "comment:OMNI-83:1",
        "items": ("plain", "ghp_" + "z" * 36),
        "count": 3,
        "token": None,
        "secrets": ["a", "b"],
    }

    assert redact(payload) == {
        "headers": {"Authorization": REDACTED, "Accept": "application/json"},
        "event_key": "comment:OMNI-83:1",
        "items": ["plain", REDACTED],
        "count": 3,
        "token": None,
        "secrets": REDACTED,
    }


def test_redact_masks_a_sensitive_scalar_by_name() -> None:
    """A scalar under a sensitive name is masked whatever its shape."""
    assert redact(12345, name="pin_token") == REDACTED
    assert redact("", name="token") == ""
    assert redact(12345, name="pr") == 12345


def test_redactor_masks_registered_values_longest_first() -> None:
    """Registered values are masked whole, even when one contains another."""
    redactor = Redactor(["opaque-value", "opaque-value-with-suffix"])

    assert redactor.scrub("a opaque-value-with-suffix b opaque-value") == (
        f"a {REDACTED} b {REDACTED}"
    )


def test_redactor_ignores_empty_short_and_repeated_values() -> None:
    """Empty, None, very short and duplicate registrations change nothing."""
    redactor = Redactor()
    redactor.add(None)
    redactor.add("")
    redactor.add("abc")
    redactor.extend(["plain-secret", "plain-secret"])

    assert redactor.scrub("abc plain-secret") == f"abc {REDACTED}"


def test_known_values_are_masked_inside_nested_structures() -> None:
    """`redact` applies registered values to every string it walks."""
    known = Redactor(["shapeless-secret-value"])

    assert redact({"note": ["x shapeless-secret-value"]}, known=known) == {
        "note": [f"x {REDACTED}"]
    }


@pytest.mark.parametrize("secret", SECRETS)
def test_published_text_loses_every_token_shape(secret: str) -> None:
    """Text bound for a tracker or forge loses each distinctive token shape."""
    assert redact_tokens(f"see {secret} here") == f"see {REDACTED} here"


@pytest.mark.parametrize(
    "text",
    [
        "The token is refreshed before it expires.",
        "Set api_key = os.environ['KEY'] in settings.py",
        "Authorization: Bearer is sent on every call",
        "lin_api_short wpk_short",
        "commit 3f2a9c1e8b7d6f5a4c3b2a1908f7e6d5c4b3a291",
    ],
)
def test_published_text_keeps_prose_and_code_that_mention_credentials(text: str) -> None:
    """Words like token or api_key, short look-alikes and commit hashes are left intact."""
    assert redact_tokens(text) == text


def test_published_text_loses_known_values_of_any_shape() -> None:
    """A registered value is masked in published text whatever it looks like."""
    assert redact_tokens("value plain-secret-1", Redactor(["plain-secret-1"])) == (
        f"value {REDACTED}"
    )


def test_redact_tokens_deep_keeps_shape_and_opaque_keys() -> None:
    """Nested strings lose secrets and token shapes; kept keys and prose survive."""
    known = Redactor(["fake-tool-token-value"])
    value = {
        "content": [{"text": "out: fake-tool-token-value ghp_" + "b" * 36}, 3],
        "note": "the password rule stays",
        "signature": "fake-tool-token-value",
    }
    assert redact_tokens_deep(value, known, frozenset({"signature"})) == {
        "content": [{"text": "out: [REDACTED] [REDACTED]"}, 3],
        "note": "the password rule stays",
        "signature": "fake-tool-token-value",
    }
