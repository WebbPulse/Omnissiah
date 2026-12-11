"""Tests for the post-deploy cloud smoke, run against the real ingress handler over fakes."""

from __future__ import annotations

import io
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

import pytest
from scripts.cloud_smoke import (
    ORG_PREFIX,
    PREFIX_VARIABLE,
    CloudSmoke,
    SmokeError,
    read_wiring,
    sign_delivery,
)

from omnissiah.cloud.ingress.aws import DynamoReplayGuard, SsmSecrets
from omnissiah.cloud.ingress.handler import IngressHandler
from omnissiah.cloud.ingress.signatures import Provider
from tests.ingress.support import CONDITION_FAILED, NOT_FOUND, AwsError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from omnissiah.cloud.ingress.changes import IngressChange

FUNCTION: Final = "omnissiah-webhook-ingress"
PREFIX: Final = "/omnissiah/webhooks"
TABLE: Final = "omnissiah-webhook-replay"
START: Final = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


@dataclass
class Clock:
    """A clock the fake sleep advances."""

    now: datetime = START

    def __call__(self) -> datetime:
        """Read the time.

        Returns:
            The current fake time.
        """
        return self.now

    def sleep(self, seconds: float) -> None:
        """Advance the time.

        Args:
            seconds: How far.
        """
        self.now += timedelta(seconds=seconds)


@dataclass
class FakeSsm:
    """An in-memory Parameter Store that can lag behind its writes."""

    values: dict[str, tuple[str, int]] = field(default_factory=dict[str, tuple[str, int]])
    lag_reads: int = 0
    deleted: list[str] = field(default_factory=list[str])
    written: list[str] = field(default_factory=list[str])

    def put_parameter(
        self,
        *,
        Name: str,  # noqa: N803
        Value: str,  # noqa: N803
        Type: str,  # noqa: N803
        Tier: str,  # noqa: N803
        Overwrite: bool,  # noqa: N803
    ) -> Mapping[str, object]:
        """Write a SecureString.

        Args:
            Name: The parameter.
            Value: The value.
            Type: Must be SecureString.
            Tier: Must be Standard.
            Overwrite: Must be true.

        Returns:
            The written version.
        """
        assert (Type, Tier, Overwrite) == ("SecureString", "Standard", True)
        self.written.append(Value)
        version = self.values.get(Name, ("", 0))[1] + 1
        self.values[Name] = (Value, version)
        return {"Version": version}

    def get_parameter(self, *, Name: str, WithDecryption: bool) -> Mapping[str, object]:  # noqa: N803
        """Read a parameter, missing for the first `lag_reads` reads.

        Args:
            Name: The parameter.
            WithDecryption: Whether to return the plaintext.

        Returns:
            The parameter.

        Raises:
            AwsError: If it is missing.
        """
        if self.lag_reads > 0:
            self.lag_reads -= 1
            raise AwsError(NOT_FOUND)
        if Name not in self.values:
            raise AwsError(NOT_FOUND)
        value, version = self.values[Name]
        return {
            "Parameter": {"Value": value if WithDecryption else "ciphertext", "Version": version}
        }

    def delete_parameter(self, *, Name: str) -> Mapping[str, object]:  # noqa: N803
        """Delete a parameter.

        Args:
            Name: The parameter.

        Returns:
            An empty response.

        Raises:
            AwsError: If it is missing.
        """
        self.deleted.append(Name)
        if self.values.pop(Name, None) is None:
            raise AwsError(NOT_FOUND)
        return {}


@dataclass
class FakeDynamo:
    """An in-memory replay table."""

    items: dict[str, Mapping[str, Mapping[str, str]]] = field(
        default_factory=dict[str, "Mapping[str, Mapping[str, str]]"]
    )
    drop_writes: bool = False

    def put_item(
        self,
        *,
        TableName: str,  # noqa: N803
        Item: Mapping[str, Mapping[str, str]],  # noqa: N803
        ConditionExpression: str,  # noqa: N803
    ) -> Mapping[str, object]:
        """Write an item unless it exists.

        Args:
            TableName: The table.
            Item: The item.
            ConditionExpression: The condition, unused.

        Returns:
            An empty response.

        Raises:
            AwsError: If the item exists.
        """
        del ConditionExpression
        assert TableName == TABLE
        key = Item["pk"]["S"]
        if key in self.items:
            raise AwsError(CONDITION_FAILED)
        if not self.drop_writes:
            self.items[key] = Item
        return {}

    def delete_item(
        self,
        *,
        TableName: str,  # noqa: N803
        Key: Mapping[str, Mapping[str, str]],  # noqa: N803
    ) -> Mapping[str, object]:
        """Delete an item.

        Args:
            TableName: The table.
            Key: The key.

        Returns:
            An empty response.
        """
        del TableName
        self.items.pop(Key["pk"]["S"], None)
        return {}

    def get_item(
        self,
        *,
        TableName: str,  # noqa: N803
        Key: Mapping[str, Mapping[str, str]],  # noqa: N803
        ConsistentRead: bool,  # noqa: N803
    ) -> Mapping[str, object]:
        """Read an item.

        Args:
            TableName: The table.
            Key: The key.
            ConsistentRead: Must be true.

        Returns:
            The item, if present.
        """
        assert TableName == TABLE
        assert ConsistentRead
        item = self.items.get(Key["pk"]["S"])
        return {} if item is None else {"Item": item}


@dataclass
class ListSink:
    """Collects queued changes."""

    changes: list[IngressChange] = field(default_factory=list["IngressChange"])

    def send(self, change: IngressChange) -> None:
        """Queue a change.

        Args:
            change: The change.
        """
        self.changes.append(change)


@dataclass
class FakeLambda:
    """Runs the real ingress handler as the deployed function would."""

    handler: IngressHandler
    environment: dict[str, str]
    crash: bool = False
    invocations: int = 0

    def get_function_configuration(self, *, FunctionName: str) -> Mapping[str, object]:  # noqa: N803
        """Read the function's configuration.

        Args:
            FunctionName: The function.

        Returns:
            Its environment.
        """
        assert FunctionName == FUNCTION
        return {"FunctionName": FunctionName, "Environment": {"Variables": self.environment}}

    def invoke(self, *, FunctionName: str, Payload: bytes) -> Mapping[str, object]:  # noqa: N803
        """Run the handler on the event.

        Args:
            FunctionName: The function.
            Payload: The event.

        Returns:
            The handler's answer as a stream.
        """
        assert FunctionName == FUNCTION
        self.invocations += 1
        if self.crash:
            return {"FunctionError": "Unhandled", "Payload": io.BytesIO(b"{}")}
        answer = self.handler.handle(json.loads(Payload))
        return {"StatusCode": 200, "Payload": io.BytesIO(json.dumps(answer).encode())}


@dataclass
class Rig:
    """The smoke wired to a fake deployed ingress."""

    clock: Clock = field(default_factory=Clock)
    ssm: FakeSsm = field(default_factory=FakeSsm)
    dynamodb: FakeDynamo = field(default_factory=FakeDynamo)
    sink: ListSink = field(default_factory=ListSink)
    environment: dict[str, str] = field(
        default_factory=lambda: {"WEBHOOK_SECRET_PREFIX": PREFIX, "REPLAY_TABLE": TABLE}
    )
    tokens: int = 0

    def lambda_client(self) -> FakeLambda:
        """Build the fake function over the rig's stores.

        Returns:
            The function.
        """
        handler = IngressHandler(
            secrets=SsmSecrets(client=self.ssm, prefix=PREFIX, clock=self.clock),
            replay=DynamoReplayGuard(client=self.dynamodb, table=TABLE),
            sink=self.sink,
            clock=self.clock,
        )
        return FakeLambda(handler=handler, environment=self.environment)

    def token(self, size: int) -> str:
        """Return a distinct hex token.

        Args:
            size: Its size in bytes.

        Returns:
            The token.
        """
        self.tokens += 1
        return f"{self.tokens:x}".rjust(size * 2, "a")

    def smoke(self, function: FakeLambda | None = None) -> CloudSmoke:
        """Build the smoke.

        Args:
            function: The function to use, else one over the rig's stores.

        Returns:
            The smoke.
        """
        return CloudSmoke(
            lambda_client=function or self.lambda_client(),
            ssm=self.ssm,
            dynamodb=self.dynamodb,
            function=FUNCTION,
            clock=self.clock,
            sleep=self.clock.sleep,
            token=self.token,
            timeout=timedelta(seconds=10),
        )


def test_a_signed_delivery_is_queued_and_its_replay_record_found() -> None:
    """The smoke passes against a working ingress and leaves no secret behind."""
    rig = Rig()
    result = rig.smoke().run()
    assert result.org_id.startswith(ORG_PREFIX)
    assert result.replay_key in rig.dynamodb.items
    assert result.replay_key.startswith(f"{result.org_id}#standupless#")
    assert [change.origin.org_id for change in rig.sink.changes] == [result.org_id]
    assert rig.ssm.values == {}
    assert rig.ssm.deleted == [f"{PREFIX}/{result.org_id}/standupless"]


def test_each_run_uses_a_fresh_org_and_secret() -> None:
    """Two runs never share an org, so no cached secret or replay record interferes."""
    rig = Rig()
    first, second = rig.smoke().run(), rig.smoke().run()
    assert first.org_id != second.org_id
    assert len(rig.sink.changes) == 2


def test_the_smoke_waits_for_ssm_to_serve_the_secret() -> None:
    """A lagging parameter read is retried before the delivery is sent."""
    rig = Rig()
    rig.ssm.lag_reads = 2
    rig.smoke().run()
    assert rig.clock.now == START + timedelta(seconds=4)


def test_a_parameter_that_never_appears_fails_and_is_cleaned_up() -> None:
    """The smoke times out on a parameter SSM never serves and deletes it anyway."""
    rig = Rig()
    rig.ssm.lag_reads = 1000
    function = rig.lambda_client()
    with pytest.raises(SmokeError, match="did not serve version"):
        rig.smoke(function).run()
    assert function.invocations == 0
    assert rig.ssm.values == {}


def test_a_refused_delivery_fails_the_smoke() -> None:
    """An ingress that cannot verify the signature fails the smoke with its status."""
    rig = Rig()
    rig.environment[PREFIX_VARIABLE] = "/elsewhere"
    with pytest.raises(SmokeError, match="answered 401"):
        rig.smoke().run()
    assert rig.ssm.values == {}


def test_a_crashed_ingress_fails_the_smoke() -> None:
    """A function error fails the smoke and still deletes the secret."""
    rig = Rig()
    function = rig.lambda_client()
    function.crash = True
    with pytest.raises(SmokeError, match="crashed with Unhandled"):
        rig.smoke(function).run()
    assert rig.ssm.values == {}


def test_a_missing_replay_record_fails_the_smoke() -> None:
    """A 202 without a readable replay record fails after the timeout."""
    rig = Rig()
    rig.dynamodb.drop_writes = True
    with pytest.raises(SmokeError, match="no replay record"):
        rig.smoke().run()
    assert rig.clock.now >= START + timedelta(seconds=10)


def test_the_secret_never_appears_in_a_failure() -> None:
    """No failure message carries the signing secret."""
    rig = Rig()
    rig.dynamodb.drop_writes = True
    with pytest.raises(SmokeError) as raised:
        rig.smoke().run()
    [secret] = rig.ssm.written
    assert len(secret) == 64
    assert secret not in str(raised.value)


@pytest.mark.parametrize(
    "configuration",
    [
        {},
        {"Environment": {"Variables": {"REPLAY_TABLE": TABLE}}},
        {"Environment": {"Variables": {"WEBHOOK_SECRET_PREFIX": PREFIX, "REPLAY_TABLE": ""}}},
    ],
)
def test_an_unwired_ingress_fails_before_writing_a_secret(
    configuration: Mapping[str, object],
) -> None:
    """Missing wiring is an error."""
    with pytest.raises(SmokeError, match="WEBHOOK_SECRET_PREFIX"):
        read_wiring(configuration)


def test_the_delivery_is_a_routable_standupless_comment() -> None:
    """The signed body normalizes to one comment change for the smoke org."""
    secret = b"k" * 32
    delivery = sign_delivery(secret, "omnissiah-smoke-1", START, "abc")
    path = delivery.event["pathParameters"]
    assert path == {"provider": Provider.STANDUPLESS.value, "org_id": "omnissiah-smoke-1"}
    body = json.loads(str(delivery.event["body"]))
    assert (body["type"], body["action"]) == ("Comment", "create")
    assert body["data"]["id"] == "smoke-abc"
