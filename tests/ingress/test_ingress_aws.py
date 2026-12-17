"""Tests for the ingress's AWS stores, queue message codec and Lambda wiring."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from typing import Final

import pytest

from omnissiah.cloud.ingress.aws import (
    REPLAY_TTL,
    SECRET_TTL,
    ChangeQueue,
    DynamoReplayGuard,
    SsmSecrets,
    StoreError,
    deduplication_id,
    group_id,
    replay_key,
)
from omnissiah.cloud.ingress.changes import (
    MAX_BODY_CHARS,
    IngressChange,
    MessageError,
    clip,
    decode_change,
    encode_change,
)
from omnissiah.cloud.ingress.entrypoint import TRUSTED_LOGINS_VARIABLE, build
from omnissiah.cloud.ingress.normalize import normalize
from omnissiah.cloud.ingress.signatures import Provider, VerifiedDelivery
from tests.ingress.support import (
    NOW,
    ORG,
    AwsError,
    FakeDynamo,
    FakeSqs,
    FakeSsm,
    github_payload,
    linear_payload,
    standupless_payload,
)

PREFIX: Final = "/omnissiah/webhooks"


def comment_change(provider: Provider = Provider.STANDUPLESS, org: str = ORG) -> IngressChange:
    """Normalize a comment delivery.

    Args:
        provider: The provider.
        org: The org.

    Returns:
        The change.
    """
    payloads = {
        Provider.GITHUB: github_payload("issue_comment"),
        Provider.LINEAR: linear_payload("comment"),
        Provider.STANDUPLESS: standupless_payload("comment"),
    }
    delivery = VerifiedDelivery(
        provider=provider,
        signature="0" * 64,
        payload=payloads[provider],
        event_name="issue_comment",
    )
    return normalize(delivery, org, NOW)[0]


def issue_change() -> IngressChange:
    """Normalize a Standupless issue delivery.

    Returns:
        The change.
    """
    delivery = VerifiedDelivery(
        provider=Provider.STANDUPLESS, signature="0" * 64, payload=standupless_payload("issue")
    )
    return normalize(delivery, ORG, NOW)[0]


def test_a_claim_succeeds_once_and_expires_after_the_ttl() -> None:
    """The first claim of a signature wins, a second loses, and the record carries a TTL."""
    dynamo = FakeDynamo()
    guard = DynamoReplayGuard(client=dynamo, table="replay")
    assert guard.claim(ORG, Provider.GITHUB, "a" * 64, NOW)
    assert not guard.claim(ORG, Provider.GITHUB, "a" * 64, NOW)
    [item] = dynamo.items.values()
    assert int(item["expires_at"]["N"]) == int((NOW + REPLAY_TTL).timestamp())


def test_claims_are_scoped_by_org_and_provider() -> None:
    """The same signature for another org or provider is a different claim."""
    guard = DynamoReplayGuard(client=FakeDynamo(), table="replay")
    assert guard.claim(ORG, Provider.GITHUB, "a" * 64, NOW)
    assert guard.claim("other", Provider.GITHUB, "a" * 64, NOW)
    assert guard.claim(ORG, Provider.LINEAR, "a" * 64, NOW)
    assert replay_key(ORG, Provider.GITHUB, "s") == "acme#github#s"


def test_a_released_claim_can_be_claimed_again() -> None:
    """Releasing a claim lets a retry through."""
    guard = DynamoReplayGuard(client=FakeDynamo(), table="replay")
    guard.claim(ORG, Provider.GITHUB, "a" * 64, NOW)
    guard.release(ORG, Provider.GITHUB, "a" * 64)
    assert guard.claim(ORG, Provider.GITHUB, "a" * 64, NOW)


@pytest.mark.parametrize("error", [AwsError("ProvisionedThroughputExceededException"), OSError()])
def test_a_replay_table_failure_is_a_store_error(error: Exception) -> None:
    """Any failure but the condition is a `StoreError`."""
    guard = DynamoReplayGuard(client=FakeDynamo(fail=error), table="replay")
    with pytest.raises(StoreError):
        guard.claim(ORG, Provider.GITHUB, "a" * 64, NOW)
    with pytest.raises(StoreError):
        guard.release(ORG, Provider.GITHUB, "a" * 64)


def test_a_queued_change_round_trips() -> None:
    """A sent message decodes to the change that was sent."""
    sqs = FakeSqs()
    change = comment_change()
    ChangeQueue(client=sqs, queue_url="q").send(change)
    [(body, group, dedup)] = sqs.sent
    assert decode_change(body) == change
    assert group == group_id(change)
    assert dedup == deduplication_id(change)


def test_a_send_failure_is_a_store_error() -> None:
    """A failed send is a `StoreError`."""
    with pytest.raises(StoreError):
        ChangeQueue(client=FakeSqs(fail_after=0), queue_url="q").send(comment_change())


def test_messages_are_grouped_by_org_and_source() -> None:
    """Changes from one org's source share a group, so they are delivered in order."""
    assert group_id(comment_change()) == "acme#standupless:OMNI"
    assert group_id(comment_change(org="other")) != group_id(comment_change())
    assert group_id(comment_change(Provider.GITHUB)) == "acme#github:WebbPulse/omnissiah"


def test_an_unsafe_group_is_hashed() -> None:
    """A source with characters SQS refuses in a group ID is hashed to a safe one."""
    change = replace(comment_change(), source="standupless:é" * 20)
    group = group_id(change)
    assert len(group) == 64
    assert group.isalnum()


def test_deduplication_follows_the_event_key() -> None:
    """Two deliveries of one upstream change dedupe; another org's does not."""
    first = comment_change()
    again = replace(first, origin=replace(first.origin, delivery_id="d-2", received_at=NOW))
    assert deduplication_id(first) == deduplication_id(again)
    assert deduplication_id(first) != deduplication_id(comment_change(org="other"))


def test_issue_changes_dedupe_on_their_update_time() -> None:
    """An issue change an older ingress queued has no key, so it dedupes on its update time."""
    change = replace(issue_change(), event_id=None)
    later = replace(change, occurred_at=change.occurred_at + timedelta(seconds=1))
    assert deduplication_id(change) != deduplication_id(later)
    assert deduplication_id(change) == deduplication_id(replace(change))


def test_secrets_are_read_per_org_and_provider_and_cached() -> None:
    """A secret is read once per TTL from its org's and provider's path."""
    clock = [NOW]
    ssm = FakeSsm(values={f"{PREFIX}/{ORG}/github": "g" * 32})
    secrets = SsmSecrets(client=ssm, prefix=PREFIX, clock=lambda: clock[0])
    assert secrets.secret(ORG, Provider.GITHUB) == b"g" * 32
    assert secrets.secret(ORG, Provider.GITHUB) == b"g" * 32
    assert ssm.reads == 1
    clock[0] = NOW + SECRET_TTL + timedelta(seconds=1)
    secrets.secret(ORG, Provider.GITHUB)
    assert ssm.reads == 2


@pytest.mark.parametrize("values", [{}, {f"{PREFIX}/{ORG}/github": ""}])
def test_a_missing_or_empty_secret_is_none(values: dict[str, str]) -> None:
    """An absent or empty parameter reads as no secret."""
    secrets = SsmSecrets(client=FakeSsm(values=values), prefix=PREFIX, clock=lambda: NOW)
    assert secrets.secret(ORG, Provider.GITHUB) is None


def test_a_parameter_store_failure_is_a_store_error() -> None:
    """Any other read failure is a `StoreError`, never a missing secret."""
    ssm = FakeSsm(fail=AwsError("ThrottlingException"))
    secrets = SsmSecrets(client=ssm, prefix=PREFIX, clock=lambda: NOW)
    with pytest.raises(StoreError):
        secrets.secret(ORG, Provider.GITHUB)


def test_clip_flags_a_cut() -> None:
    """Text over the limit is cut and flagged; text under it is untouched."""
    assert clip("short") == ("short", False)
    text, cut = clip("x" * (MAX_BODY_CHARS + 1))
    assert cut
    assert len(text) == MAX_BODY_CHARS


@pytest.mark.parametrize("provider", list(Provider))
def test_every_provider_round_trips(provider: Provider) -> None:
    """Encoding then decoding is the identity for every provider's change."""
    change = comment_change(provider)
    assert decode_change(encode_change(change)) == change
    assert decode_change(encode_change(change).encode()) == change


def test_a_head_commit_round_trips() -> None:
    """A pull request change's head commit survives encoding."""
    change = replace(comment_change(Provider.GITHUB), head_sha="a" * 40)

    assert decode_change(encode_change(change)) == change


def test_a_message_from_before_head_commits_decodes() -> None:
    """A message an older ingress wrote, with no head commit field, still decodes."""
    change = comment_change(Provider.GITHUB)
    message = json.loads(encode_change(change))
    del message["change"]["head_sha"]

    assert decode_change(json.dumps(message)) == change


def mutate(change_json: str, path: tuple[str, ...], value: object) -> str:
    """Set one field of an encoded message.

    Args:
        change_json: The message.
        path: The keys down to the field.
        value: The new value.

    Returns:
        The changed message.
    """
    message = json.loads(change_json)
    target = message
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return json.dumps(message)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("version",), 2),
        (("change", "kind"), "nope"),
        (("change", "reason"), 7),
        (("change", "occurred_at"), "2026-01-01T00:00:00"),
        (("change", "occurred_at"), "yesterday"),
        (("change", "origin", "provider"), "gitlab"),
        (("change", "origin", "extra"), "x"),
        (("change", "extra"), "x"),
        (("change", "body"), None),
        (("change", "truncated"), "no"),
        (("change", "session_apps"), [1]),
        (("change", "actor"), {"actor_id": "a"}),
        (("change", "pull_request"), "5"),
        (("change", "head_sha"), 5),
    ],
)
def test_a_malformed_message_is_refused(path: tuple[str, ...], value: object) -> None:
    """A message that does not match the schema exactly is a `MessageError`."""
    with pytest.raises(MessageError):
        decode_change(mutate(encode_change(comment_change()), path, value))


@pytest.mark.parametrize("raw", ["", "[]", "not json", b"\xff"])
def test_a_message_that_is_not_an_object_is_refused(raw: str | bytes) -> None:
    """A body that is not a JSON object is a `MessageError`."""
    with pytest.raises(MessageError):
        decode_change(raw)


def test_build_wires_the_environment() -> None:
    """The Lambda entry point wires each client to its configured resource."""
    ssm = FakeSsm(values={f"{PREFIX}/{ORG}/linear": "l" * 32})
    handler = build(
        {
            "WEBHOOK_SECRET_PREFIX": PREFIX,
            "REPLAY_TABLE": "replay",
            "INGRESS_QUEUE_URL": "https://sqs.test/q.fifo",
        },
        ssm=ssm,
        dynamodb=FakeDynamo(),
        sqs=FakeSqs(),
    )
    response = handler.handle(
        {
            "requestContext": {"http": {"method": "POST"}},
            "pathParameters": {"provider": "linear", "org_id": ORG},
            "headers": {},
            "body": "{}",
        }
    )
    assert response["statusCode"] == 401
    assert ssm.reads == 1


@pytest.mark.parametrize(
    ("raw", "logins"),
    [
        (None, frozenset[str]()),
        ("", frozenset[str]()),
        ("ada", frozenset({"ada"})),
        (" ada , grace ,,", frozenset({"ada", "grace"})),
    ],
)
def test_build_reads_the_trusted_github_logins(raw: str | None, logins: frozenset[str]) -> None:
    """The allowlist is a comma-separated variable, empty when unset."""
    environ = {
        "WEBHOOK_SECRET_PREFIX": PREFIX,
        "REPLAY_TABLE": "replay",
        "INGRESS_QUEUE_URL": "https://sqs.test/q.fifo",
    }
    if raw is not None:
        environ[TRUSTED_LOGINS_VARIABLE] = raw
    handler = build(environ, ssm=FakeSsm(), dynamodb=FakeDynamo(), sqs=FakeSqs())
    assert handler.trusted_logins == logins


def test_build_requires_its_configuration() -> None:
    """A missing variable fails at wiring, not on the first request."""
    with pytest.raises(KeyError):
        build({}, ssm=FakeSsm(), dynamodb=FakeDynamo(), sqs=FakeSqs())
