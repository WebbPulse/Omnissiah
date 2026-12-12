"""Post-deploy smoke for a cloud environment: one signed webhook in, one record in Dynamo.

The deploy workflow runs it on staging after the ingress and router are shipped:

    uv run --frozen --no-dev python -m scripts.cloud_smoke --function omnissiah-webhook-ingress

It reads the ingress's wiring from the deployed function's environment, writes a fresh
random signing secret for a throwaway org under the ingress's secret prefix, signs one
synthetic Standupless comment with it and invokes the ingress with it. The ingress must
answer 202 with one change queued, and the replay record it claims for the delivery must
be readable from DynamoDB before the timeout. The secret parameter is deleted whatever
happens, and the secret itself is never printed.

The replay record is the assertion because it is the first durable record a webhook
leaves, written by the ingress before anything routes the change. No model is called: the
throwaway org has no routing table, so the router acknowledges the change and drops it,
and with `model_invocation_enabled` off no turn would start in any case.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import secrets
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Final, Protocol, cast

import boto3

from omnissiah.cloud.ingress.aws import error_code, replay_key
from omnissiah.cloud.ingress.signatures import Provider

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

ORG_PREFIX: Final = "omnissiah-smoke-"
PROVIDER: Final = Provider.STANDUPLESS
PREFIX_VARIABLE: Final = "WEBHOOK_SECRET_PREFIX"
TABLE_VARIABLE: Final = "REPLAY_TABLE"
DEFAULT_TIMEOUT: Final = timedelta(seconds=60)
POLL_INTERVAL: Final = timedelta(seconds=2)

_PARAMETER_NOT_FOUND: Final = "ParameterNotFound"


class SmokeError(Exception):
    """The deployed environment did not do what the smoke expects.

    The message never carries the signing secret.
    """


class Readable(Protocol):
    """A stream boto3 returns a Lambda invocation's payload as."""

    def read(self) -> bytes:
        """Read the whole stream.

        Returns:
            The bytes.
        """
        ...


class LambdaClient(Protocol):
    """The slice of a boto3 Lambda client the smoke uses."""

    def get_function_configuration(self, *, FunctionName: str) -> Mapping[str, object]:  # noqa: N803
        """Read a function's configuration.

        Args:
            FunctionName: The function.

        Returns:
            The configuration, with its variables under `Environment.Variables`.
        """
        ...

    def invoke(self, *, FunctionName: str, Payload: bytes) -> Mapping[str, object]:  # noqa: N803
        """Invoke a function synchronously.

        Args:
            FunctionName: The function.
            Payload: The event, as JSON.

        Returns:
            The response, with the answer under `Payload` and `FunctionError` on a crash.
        """
        ...


class SsmClient(Protocol):
    """The slice of a boto3 SSM client the smoke uses."""

    def put_parameter(
        self,
        *,
        Name: str,  # noqa: N803
        Value: str,  # noqa: N803
        Type: str,  # noqa: N803
        Tier: str,  # noqa: N803
        Overwrite: bool,  # noqa: N803
    ) -> Mapping[str, object]:
        """Write a parameter.

        Args:
            Name: The parameter.
            Value: Its value.
            Type: `SecureString`.
            Tier: `Standard`.
            Overwrite: Whether an existing value is replaced.

        Returns:
            The response, with the written `Version`.
        """
        ...

    def get_parameter(self, *, Name: str, WithDecryption: bool) -> Mapping[str, object]:  # noqa: N803
        """Read a parameter.

        Args:
            Name: The parameter.
            WithDecryption: Whether to decrypt it; the smoke never does.

        Returns:
            The response, with the parameter's `Version` under `Parameter`.
        """
        ...

    def delete_parameter(self, *, Name: str) -> Mapping[str, object]:  # noqa: N803
        """Delete a parameter.

        Args:
            Name: The parameter.

        Returns:
            The response.
        """
        ...


class DynamoDbClient(Protocol):
    """The slice of a boto3 DynamoDB client the smoke uses."""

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
            Key: The item's key, in DynamoDB's typed attribute form.
            ConsistentRead: Whether the read is strongly consistent.

        Returns:
            The response, holding `Item` when the item exists.
        """
        ...


@dataclass(frozen=True, slots=True)
class Wiring:
    """Where the deployed ingress keeps its secrets and replay records.

    Attributes:
        secret_prefix: The SSM path the signing secrets live under.
        replay_table: The DynamoDB replay table.
    """

    secret_prefix: str
    replay_table: str


@dataclass(frozen=True, slots=True)
class Delivery:
    """A signed synthetic webhook, as the API Gateway event the ingress receives.

    Attributes:
        event: The HTTP API payload 2.0 event.
        signature: The signature as lowercase hex, which names the replay record.
    """

    event: Mapping[str, object]
    signature: str


@dataclass(frozen=True, slots=True)
class SmokeResult:
    """What a passing smoke saw.

    Attributes:
        org_id: The throwaway org the delivery was sent for.
        replay_key: The replay record found.
    """

    org_id: str
    replay_key: str


@dataclass(frozen=True, slots=True)
class CloudSmoke:
    """Sends one signed webhook to the deployed ingress and finds its replay record.

    Attributes:
        lambda_client: A Lambda client.
        ssm: An SSM client.
        dynamodb: A DynamoDB client.
        function: The ingress function's name.
        clock: The current time, timezone-aware.
        sleep: Waits a number of seconds between polls.
        token: Returns a random hex string holding the given number of bytes.
        timeout: How long the parameter and the record may take to appear.
    """

    lambda_client: LambdaClient
    ssm: SsmClient
    dynamodb: DynamoDbClient
    function: str
    clock: Callable[[], datetime]
    sleep: Callable[[float], None]
    token: Callable[[int], str]
    timeout: timedelta = DEFAULT_TIMEOUT

    def run(self) -> SmokeResult:
        """Run the smoke once.

        Returns:
            What it saw.

        Raises:
            SmokeError: If the ingress refuses the delivery or the record never appears.
        """
        wiring = read_wiring(
            self.lambda_client.get_function_configuration(FunctionName=self.function)
        )
        org_id = f"{ORG_PREFIX}{self.token(6)}"
        secret = self.token(32)
        parameter = f"{wiring.secret_prefix.rstrip('/')}/{org_id}/{PROVIDER.value}"
        try:
            self._write_secret(parameter, secret)
            delivery = sign_delivery(secret.encode(), org_id, self.clock(), self.token(8))
            self._invoke(delivery)
            key = replay_key(org_id, PROVIDER, delivery.signature)
            self._await_record(wiring.replay_table, key)
        finally:
            self._delete_secret(parameter)
        return SmokeResult(org_id=org_id, replay_key=key)

    def _write_secret(self, parameter: str, secret: str) -> None:
        """Write the signing secret and wait until SSM serves the written version.

        Args:
            parameter: The parameter's name.
            secret: The secret.

        Raises:
            SmokeError: If SSM does not serve the version before the timeout.
        """
        written = self.ssm.put_parameter(
            Name=parameter, Value=secret, Type="SecureString", Tier="Standard", Overwrite=True
        ).get("Version")
        self._poll(
            lambda: _parameter_version(self._read_parameter(parameter)) == written,
            f"parameter {parameter} did not serve version {written}",
        )

    def _read_parameter(self, parameter: str) -> Mapping[str, object] | None:
        """Read the parameter's metadata without decrypting it.

        Args:
            parameter: The parameter's name.

        Returns:
            The response, or None while SSM does not have it yet.
        """
        try:
            return self.ssm.get_parameter(Name=parameter, WithDecryption=False)
        except Exception as error:
            if error_code(error) == _PARAMETER_NOT_FOUND:
                return None
            raise

    def _delete_secret(self, parameter: str) -> None:
        """Delete the signing secret, tolerating one that was never written.

        Args:
            parameter: The parameter's name.
        """
        try:
            self.ssm.delete_parameter(Name=parameter)
        except Exception as error:
            if error_code(error) != _PARAMETER_NOT_FOUND:
                raise

    def _invoke(self, delivery: Delivery) -> None:
        """Send the delivery to the ingress and check it was queued.

        Args:
            delivery: The signed delivery.

        Raises:
            SmokeError: If the function crashed, or answered anything but 202 with one
                change queued.
        """
        response = self.lambda_client.invoke(
            FunctionName=self.function, Payload=json.dumps(delivery.event).encode()
        )
        if response.get("FunctionError"):
            msg = f"the ingress crashed with {response['FunctionError']}"
            raise SmokeError(msg)
        answer = _read_answer(response.get("Payload"))
        status = answer.get("statusCode")
        body = _json_object(answer.get("body"))
        if status != HTTPStatus.ACCEPTED or body.get("queued") != 1:
            msg = f"the ingress answered {status} {body.get('message')!r}, expected 202 queuing 1"
            raise SmokeError(msg)

    def _await_record(self, table: str, key: str) -> None:
        """Wait for the delivery's replay record.

        Args:
            table: The replay table.
            key: The record's partition key.

        Raises:
            SmokeError: If the record is not there before the timeout.
        """

        def present() -> bool:
            """Read the record.

            Returns:
                Whether it exists.
            """
            response = self.dynamodb.get_item(
                TableName=table, Key={"pk": {"S": key}}, ConsistentRead=True
            )
            return "Item" in response

        self._poll(present, f"no replay record for the delivery appeared in {table}")

    def _poll(self, done: Callable[[], bool], failure: str) -> None:
        """Call a check until it holds or the timeout passes.

        Args:
            done: The check.
            failure: The error message on timeout.

        Raises:
            SmokeError: If the check never holds.
        """
        deadline = self.clock() + self.timeout
        while not done():
            if self.clock() >= deadline:
                msg = f"{failure} within {int(self.timeout.total_seconds())}s"
                raise SmokeError(msg)
            self.sleep(POLL_INTERVAL.total_seconds())


def read_wiring(configuration: Mapping[str, object]) -> Wiring:
    """Read the ingress's secret prefix and replay table from its configuration.

    Args:
        configuration: A `GetFunctionConfiguration` response.

    Returns:
        The wiring.

    Raises:
        SmokeError: If either variable is missing.
    """
    variables = _json_object(_json_object(configuration.get("Environment")).get("Variables"))
    prefix, table = variables.get(PREFIX_VARIABLE), variables.get(TABLE_VARIABLE)
    if not isinstance(prefix, str) or not prefix or not isinstance(table, str) or not table:
        msg = f"the ingress has no {PREFIX_VARIABLE} or {TABLE_VARIABLE} set"
        raise SmokeError(msg)
    return Wiring(secret_prefix=prefix, replay_table=table)


def sign_delivery(secret: bytes, org_id: str, now: datetime, comment_id: str) -> Delivery:
    """Build and sign a synthetic Standupless comment as the ingress verifies one.

    Args:
        secret: The signing secret.
        org_id: The org the delivery is for.
        now: The signing time.
        comment_id: A unique comment ID, so the change is never deduplicated away.

    Returns:
        The API Gateway event and its signature.
    """
    created = now.astimezone(UTC).isoformat()
    payload = {
        "type": "Comment",
        "action": "create",
        "data": {
            "id": f"smoke-{comment_id}",
            "issueIdentifier": "SMOKE-1",
            "body": "Post-deploy smoke delivery; no agent is addressed.",
            "createdAt": created,
        },
    }
    body = json.dumps(payload, separators=(",", ":"))
    stamp = str(int(now.timestamp()))
    signature = hmac.new(secret, f"{stamp}.{body}".encode(), hashlib.sha256).hexdigest()
    event: dict[str, object] = {
        "version": "2.0",
        "requestContext": {"http": {"method": "POST"}},
        "pathParameters": {"provider": PROVIDER.value, "org_id": org_id},
        "headers": {
            "content-type": "application/json",
            "x-webhook-signature": f"sha256={signature}",
            "x-webhook-timestamp": stamp,
            "x-webhook-delivery": f"smoke-{comment_id}",
        },
        "body": body,
        "isBase64Encoded": False,
    }
    return Delivery(event=event, signature=signature)


def _read_answer(payload: object) -> Mapping[str, object]:
    """Decode the ingress's answer from an invocation's payload stream.

    Args:
        payload: The response's `Payload`.

    Returns:
        The answer, or an empty object when it is not a JSON object.
    """
    read = getattr(payload, "read", None)
    if not callable(read):
        return {}
    raw = cast("Readable", payload).read()
    try:
        return _json_object(json.loads(raw))
    except ValueError:
        return {}


def _json_object(value: object) -> Mapping[str, object]:
    """Treat a value, or a JSON string holding one, as an object.

    Args:
        value: The value.

    Returns:
        The object, or an empty one when the value is not one.
    """
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def _parameter_version(response: Mapping[str, object] | None) -> object:
    """Read a parameter's version from a `GetParameter` response.

    Args:
        response: The response, or None for a missing parameter.

    Returns:
        The version, or None.
    """
    if response is None:
        return None
    return _json_object(response.get("Parameter")).get("Version")


def main(argv: Sequence[str] | None = None) -> int:
    """Run the smoke against the account the AWS credentials reach.

    Args:
        argv: The arguments, `--function` naming the ingress.

    Returns:
        0 when the smoke passed, 1 when it failed.
    """
    parser = argparse.ArgumentParser(description="Post-deploy webhook smoke.")
    parser.add_argument("--function", required=True, help="The webhook ingress function.")
    parser.add_argument("--timeout", type=int, default=int(DEFAULT_TIMEOUT.total_seconds()))
    args = parser.parse_args(argv)
    smoke = CloudSmoke(
        lambda_client=cast("LambdaClient", boto3.client("lambda")),
        ssm=cast("SsmClient", boto3.client("ssm")),
        dynamodb=cast("DynamoDbClient", boto3.client("dynamodb")),
        function=cast("str", args.function),
        clock=lambda: datetime.now(UTC),
        sleep=time.sleep,
        token=secrets.token_hex,
        timeout=timedelta(seconds=cast("int", args.timeout)),
    )
    try:
        result = smoke.run()
    except SmokeError as error:
        print(f"::error::Webhook smoke failed: {error}", file=sys.stderr)  # noqa: T201
        return 1
    print(f"Signed delivery for {result.org_id} was queued and its replay record found")  # noqa: T201
    return 0


if __name__ == "__main__":
    sys.exit(main())
