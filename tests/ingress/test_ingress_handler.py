"""Tests for the webhook ingress handler, end to end against in-memory AWS clients."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Final

import pytest

from omnissiah.cloud.ingress import handler as handler_module
from omnissiah.cloud.ingress.aws import (
    REPLAY_TTL,
    ChangeQueue,
    DynamoReplayGuard,
    SsmSecrets,
)
from omnissiah.cloud.ingress.changes import decode_change
from omnissiah.cloud.ingress.handler import MAX_AGE, MAX_BODY_BYTES, IngressHandler
from omnissiah.cloud.ingress.signatures import Provider
from tests.ingress.support import (
    NOW,
    ORG,
    SECRET,
    FakeDynamo,
    FakeSqs,
    FakeSsm,
    encode,
    github_payload,
    linear_payload,
    signed_headers,
    standupless_payload,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from omnissiah.cloud.ingress.changes import IngressChange
    from omnissiah.cloud.ingress.handler import Response
    from omnissiah.cloud.ingress.signatures import VerifiedDelivery

PREFIX: Final = "/omnissiah/webhooks"


@dataclass
class Rig:
    """A handler wired to fakes.

    Attributes:
        ssm: The parameter store.
        dynamo: The replay table.
        sqs: The queue.
        handler: The handler under test.
    """

    ssm: FakeSsm = field(default_factory=FakeSsm)
    dynamo: FakeDynamo = field(default_factory=FakeDynamo)
    sqs: FakeSqs = field(default_factory=FakeSqs)
    handler: IngressHandler = field(init=False)

    def __post_init__(self) -> None:
        """Store every provider's secret for `ORG` and build the handler."""
        for provider in Provider:
            self.ssm.values[f"{PREFIX}/{ORG}/{provider.value}"] = SECRET.decode()
        self.handler = IngressHandler(
            secrets=SsmSecrets(client=self.ssm, prefix=PREFIX, clock=lambda: NOW),
            replay=DynamoReplayGuard(client=self.dynamo, table="replay"),
            sink=ChangeQueue(client=self.sqs, queue_url="https://sqs.test/q.fifo"),
            clock=lambda: NOW,
        )

    def queued(self) -> list[IngressChange]:
        """Decode every queued message.

        Returns:
            The changes, in send order.
        """
        return [decode_change(body) for body, _, _ in self.sqs.sent]


def request(
    provider: str,
    body: bytes,
    headers: Mapping[str, str],
    *,
    org: str = ORG,
    method: str = "POST",
) -> dict[str, object]:
    """Build an API Gateway HTTP API payload 2.0 event.

    Args:
        provider: The provider path segment.
        body: The raw body.
        headers: The headers.
        org: The org path segment.
        method: The HTTP method.

    Returns:
        The event.
    """
    return {
        "version": "2.0",
        "rawPath": f"/webhooks/{provider}/{org}",
        "requestContext": {"http": {"method": method}},
        "pathParameters": {"provider": provider, "org_id": org},
        "headers": {name.title(): value for name, value in headers.items()},
        "body": body.decode(),
        "isBase64Encoded": False,
    }


def signed(provider: Provider, payload: Mapping[str, object], event: str = "") -> dict[str, object]:
    """Build a correctly signed request.

    Args:
        provider: The provider.
        payload: The body.
        event: GitHub's event name.

    Returns:
        The event.
    """
    body = encode(payload)
    return request(provider.value, body, signed_headers(provider, body, event=event))


def status(response: Response) -> int:
    """Read a response's status.

    Args:
        response: The response.

    Returns:
        The status code.
    """
    return response["statusCode"]


CASES: Final = [
    (Provider.GITHUB, github_payload("issue_comment"), "issue_comment"),
    (Provider.LINEAR, linear_payload("comment"), ""),
    (Provider.STANDUPLESS, standupless_payload("comment"), ""),
]


@pytest.mark.parametrize(("provider", "payload", "event"), CASES)
def test_a_signed_delivery_is_queued_and_accepted(
    provider: Provider, payload: Mapping[str, object], event: str
) -> None:
    """A correctly signed delivery is enqueued and answered 202, and nothing else happens."""
    rig = Rig()
    response = rig.handler.handle(signed(provider, payload, event))
    assert status(response) == 202
    assert json.loads(response["body"]) == {"message": "accepted", "queued": 1}
    [change] = rig.queued()
    assert change.origin.org_id == ORG
    assert change.origin.provider is provider
    assert len(rig.dynamo.items) == 1


@pytest.mark.parametrize(("provider", "payload", "event"), CASES)
def test_a_replayed_delivery_is_refused(
    provider: Provider, payload: Mapping[str, object], event: str
) -> None:
    """The same signed request a second time is 409 and queues nothing more."""
    rig = Rig()
    event_body = signed(provider, payload, event)
    assert status(rig.handler.handle(event_body)) == 202
    assert status(rig.handler.handle(event_body)) == 409
    assert len(rig.sqs.sent) == 1


@pytest.mark.parametrize(("provider", "payload", "event"), CASES)
def test_an_unsigned_delivery_is_refused(
    provider: Provider, payload: Mapping[str, object], event: str
) -> None:
    """A request without a signature is 401 and touches neither the table nor the queue."""
    rig = Rig()
    headers = {"x-github-event": event} if event else {}
    assert status(rig.handler.handle(request(provider.value, encode(payload), headers))) == 401
    assert rig.dynamo.items == {}
    assert rig.sqs.sent == []


@pytest.mark.parametrize("provider", list(Provider))
def test_the_verifier_runs_before_any_parser(
    provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a bad signature the body is never parsed: garbage is 401, and no normalizer runs."""
    calls: list[VerifiedDelivery] = []

    def spy(
        delivery: VerifiedDelivery,
        org_id: str,
        received_at: object,
        *,
        trusted_logins: frozenset[str] = frozenset(),
    ) -> list[IngressChange]:
        """Record a normalizer call.

        Args:
            delivery: The delivery.
            org_id: The org.
            received_at: The time.
            trusted_logins: The allowlisted GitHub logins.

        Returns:
            Nothing.
        """
        del org_id, received_at, trusted_logins
        calls.append(delivery)
        return []

    monkeypatch.setattr(handler_module, "normalize", spy)
    rig = Rig()
    garbage = b"{not json" + b"[" * 10_000
    headers = signed_headers(provider, garbage, secret=b"x" * 32, event="issue_comment")
    assert status(rig.handler.handle(request(provider.value, garbage, headers))) == 401
    assert calls == []
    good = encode(standupless_payload("comment"))
    headers = signed_headers(provider, good, event="ping")
    rig.handler.handle(request(provider.value, good, headers))
    assert len(calls) == 1


def test_a_missing_secret_fails_closed() -> None:
    """An org with no secret configured refuses every request, signed or not."""
    rig = Rig()
    rig.ssm.values.clear()
    response = rig.handler.handle(signed(Provider.LINEAR, linear_payload("comment")))
    assert status(response) == 401


def test_a_stale_github_change_is_refused() -> None:
    """GitHub signs no timestamp, so a change older than the replay record's life is 401."""
    rig = Rig()
    payload = github_payload("issue_comment")
    comment = payload["comment"]
    assert isinstance(comment, dict)
    old = NOW - MAX_AGE - timedelta(seconds=1)
    payload["comment"] = {**comment, "created_at": old.isoformat()}
    assert status(rig.handler.handle(signed(Provider.GITHUB, payload, "issue_comment"))) == 401
    assert rig.dynamo.items == {}


def test_the_replay_record_outlives_the_oldest_accepted_change() -> None:
    """A captured GitHub request is refused as a replay or as stale, never accepted."""
    assert REPLAY_TTL > MAX_AGE


def test_a_malformed_payload_is_400() -> None:
    """A correctly signed payload that is malformed for its event is 400 and claims nothing."""
    rig = Rig()
    payload = {**standupless_payload("comment"), "data": {"id": 5}}
    assert status(rig.handler.handle(signed(Provider.STANDUPLESS, payload))) == 400
    assert rig.dynamo.items == {}


def test_an_event_with_nothing_to_do_is_accepted_without_queueing() -> None:
    """A ping is 202 with nothing queued."""
    rig = Rig()
    payload = {"zen": "Speak like a human.", "repository": {"full_name": "a/b"}}
    response = rig.handler.handle(signed(Provider.GITHUB, payload, "ping"))
    assert status(response) == 202
    assert rig.sqs.sent == []


def test_a_failed_enqueue_releases_the_claim_so_a_retry_succeeds() -> None:
    """If the queue fails part way, the answer is 503 and the sender's retry is accepted."""
    rig = Rig()
    rig.sqs.fail_after = 1
    event = signed(Provider.GITHUB, github_payload("check_run"), "check_run")
    assert status(rig.handler.handle(event)) == 503
    assert rig.dynamo.items == {}
    rig.sqs.fail_after = None
    assert status(rig.handler.handle(event)) == 202
    queued = rig.sqs.sent
    assert len(queued) == 3
    assert queued[0][2] == queued[1][2]


def test_a_replay_table_failure_is_503() -> None:
    """When the replay table cannot be written, nothing is queued and the answer is 503."""
    rig = Rig()
    rig.dynamo.fail = RuntimeError("down")
    response = rig.handler.handle(signed(Provider.LINEAR, linear_payload("comment")))
    assert status(response) == 503
    assert rig.sqs.sent == []


def test_a_body_over_the_limit_is_413() -> None:
    """A body over the size limit is refused before verification."""
    rig = Rig()
    body = b"x" * (MAX_BODY_BYTES + 1)
    headers = signed_headers(Provider.GITHUB, body, event="ping")
    assert status(rig.handler.handle(request("github", body, headers))) == 413
    assert rig.ssm.reads == 0


def test_a_base64_body_is_decoded_before_verification() -> None:
    """API Gateway's base64 encoding is undone, so the signature covers the real bytes."""
    rig = Rig()
    body = encode(linear_payload("comment"))
    event = {
        **request("linear", body, signed_headers(Provider.LINEAR, body)),
        "body": base64.b64encode(body).decode(),
        "isBase64Encoded": True,
    }
    assert status(rig.handler.handle(event)) == 202


def test_a_bad_base64_body_is_400() -> None:
    """A body flagged as base64 that does not decode is 400."""
    rig = Rig()
    event = {**request("linear", b"", {}), "body": "!!!", "isBase64Encoded": True}
    assert status(rig.handler.handle(event)) == 400


@pytest.mark.parametrize(
    ("provider", "org"),
    [("gitlab", ORG), ("github", "-acme"), ("github", "a" * 65), ("github", "a/b"), ("github", "")],
)
def test_an_unknown_route_is_404(provider: str, org: str) -> None:
    """An unknown provider or a malformed org is 404 and reads no secret."""
    rig = Rig()
    assert status(rig.handler.handle(request(provider, b"{}", {}, org=org))) == 404
    assert rig.ssm.reads == 0


def test_a_method_other_than_post_is_405() -> None:
    """Only POST is accepted."""
    rig = Rig()
    assert status(rig.handler.handle(request("github", b"", {}, method="GET"))) == 405


def test_an_event_without_a_route_is_405() -> None:
    """An event without the HTTP context is refused."""
    assert status(Rig().handler.handle({})) == 405


def test_orgs_do_not_share_secrets_or_replay_records() -> None:
    """A delivery signed for one org is refused on another org's path."""
    rig = Rig()
    rig.ssm.values[f"{PREFIX}/other/linear"] = "o" * 32
    body = encode(linear_payload("comment"))
    headers = signed_headers(Provider.LINEAR, body)
    assert status(rig.handler.handle(request("linear", body, headers, org="other"))) == 401
    assert status(rig.handler.handle(request("linear", body, headers))) == 202


def test_an_outsiders_pull_request_comment_is_accepted_but_queues_nothing() -> None:
    """A signed comment by an outsider is acknowledged, and wakes no one."""
    payload = github_payload("issue_comment")
    comment = payload["comment"]
    assert isinstance(comment, dict)
    outsider = {**payload, "comment": {**comment, "author_association": "NONE"}}
    rig = Rig()
    response = rig.handler.handle(signed(Provider.GITHUB, outsider, "issue_comment"))
    assert status(response) == 202
    assert json.loads(response["body"]) == {"message": "accepted", "queued": 0}
    assert rig.queued() == []


def test_the_handlers_allowlist_reaches_the_normalizer() -> None:
    """A login the handler trusts is queued though its association is NONE."""
    payload = github_payload("issue_comment")
    comment = payload["comment"]
    assert isinstance(comment, dict)
    outsider = {**payload, "comment": {**comment, "author_association": "NONE"}}
    rig = Rig()
    rig.handler = replace(rig.handler, trusted_logins=frozenset({"ada"}))
    response = rig.handler.handle(signed(Provider.GITHUB, outsider, "issue_comment"))
    assert status(response) == 202
    assert len(rig.queued()) == 1
