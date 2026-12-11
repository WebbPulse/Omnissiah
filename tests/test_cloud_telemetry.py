"""One webhook's trace across ingress, SQS and the router, and the Lambdas' log redaction."""

from __future__ import annotations

import asyncio
import io
import json
import logging
from datetime import timedelta
from typing import TYPE_CHECKING, Final

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, format_trace_id

from omnissiah.cloud.ingress.aws import ChangeQueue, DynamoReplayGuard, SsmSecrets
from omnissiah.cloud.ingress.entrypoint import build as build_ingress
from omnissiah.cloud.ingress.handler import IngressHandler
from omnissiah.cloud.ingress.signatures import Provider
from omnissiah.cloud.router.aws import AgentQueues, S3RoutingTables
from omnissiah.cloud.router.handler import RouterHandler, records
from omnissiah.cloud.router.routing import AgentRoute, RoutingTable, encode_table
from omnissiah.cloud.router.turns import UndeployedRuntime
from omnissiah.cloud.router.wakes import SqsWakeScheduler
from omnissiah.cloud.telemetry import (
    MessageAttributeValue,
    record_carrier,
    start_telemetry,
    trace_attributes,
)
from omnissiah.observability import (
    REDACTED,
    Attr,
    JsonFormatter,
    SpanName,
    configure_tracing,
    reset_tracing,
    traced,
)
from tests.ingress.support import (
    NOW,
    ORG,
    FakeDynamo,
    FakeSqs,
    FakeSsm,
    encode,
    linear_payload,
    signed_headers,
)
from tests.router.support import BUILDER, FakeQueues, FakeS3

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

    from opentelemetry.sdk.trace import ReadableSpan

pytestmark = pytest.mark.component

PREFIX: Final = "/omnissiah/webhooks"
SIGNING_SECRET: Final = "whsec-cloud-signing-value-0123456789"  # noqa: S105
BUCKET: Final = "omnissiah-config"
INGRESS_URL: Final = "https://sqs/omnissiah-ingress.fifo"
INGRESS_ARN: Final = "arn:aws:sqs:us-east-1:123456789012:omnissiah-ingress.fifo"
WAKE_URL: Final = "https://sqs/omnissiah-wakes"
WAKE_ARN: Final = "arn:aws:sqs:us-east-1:123456789012:omnissiah-wakes"
DLQ_ARN: Final = "arn:aws:sqs:us-east-1:123456789012:omnissiah-sme-dlq.fifo"
TABLE: Final = RoutingTable(
    agents=(AgentRoute(BUILDER, app_user_ids=frozenset({"app-1"}), repos=frozenset()),),
    own_actor_ids=frozenset(),
)


@pytest.fixture
def spans() -> Generator[InMemorySpanExporter]:
    """Yield an exporter that collects every span ended while the test runs."""
    exporter = InMemorySpanExporter()
    configure_tracing("omnissiah-test", exporter, batch=False)
    yield exporter
    reset_tracing()


@pytest.fixture
def root_logging() -> Generator[None]:
    """Restore the root logger's handlers and level after the test."""
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    yield
    root.handlers[:] = saved_handlers
    root.setLevel(saved_level)


def ingress(sqs: FakeSqs, ssm: FakeSsm, secrets: SsmSecrets | None = None) -> IngressHandler:
    """Build an ingress handler over fakes, on the fixed test clock.

    Args:
        sqs: The ingress queue.
        ssm: The parameter store, given the org's Linear secret.
        secrets: The secret source, if not a plain one over `ssm`.

    Returns:
        The handler.
    """
    ssm.values[f"{PREFIX}/{ORG}/{Provider.LINEAR.value}"] = SIGNING_SECRET
    return IngressHandler(
        secrets=secrets or SsmSecrets(client=ssm, prefix=PREFIX, clock=lambda: NOW),
        replay=DynamoReplayGuard(client=FakeDynamo(), table="replay"),
        sink=ChangeQueue(client=sqs, queue_url=INGRESS_URL),
        clock=lambda: NOW,
    )


def session_request() -> dict[str, object]:
    """Build a signed Linear agent-session webhook for app user `app-1`.

    Returns:
        The API Gateway HTTP API event.
    """
    body = encode(linear_payload("session"))
    headers = signed_headers(Provider.LINEAR, body, secret=SIGNING_SECRET.encode())
    return {
        "version": "2.0",
        "requestContext": {"http": {"method": "POST"}},
        "pathParameters": {"provider": Provider.LINEAR.value, "org_id": ORG},
        "headers": headers,
        "body": body.decode(),
        "isBase64Encoded": False,
    }


def router(sqs: FakeQueues) -> RouterHandler:
    """Build a router over fakes that routes `app-1` to `BUILDER`.

    Args:
        sqs: The queues.

    Returns:
        The handler.
    """
    s3 = FakeS3()
    s3.objects[BUCKET, f"orgs/{ORG}/routing.json"] = encode_table(TABLE).encode()
    return RouterHandler(
        tables=S3RoutingTables(client=s3, bucket=BUCKET, clock=lambda: NOW),
        agents=AgentQueues(client=sqs, prefix="omnissiah", dead_letter_arn=DLQ_ARN),
        parked=ChangeQueue(client=sqs, queue_url="https://sqs/omnissiah-parked.fifo"),
        starter=UndeployedRuntime(),
        scheduler=SqsWakeScheduler(client=sqs, queue_url=WAKE_URL, clock=lambda: NOW),
        wake_queue_arn=WAKE_ARN,
        clock=lambda: NOW,
    )


def lambda_record(
    body: str, arn: str, attributes: Mapping[str, MessageAttributeValue]
) -> dict[str, object]:
    """Render a sent message as Lambda's SQS event source delivers it.

    Args:
        body: The message body.
        arn: The source queue's ARN.
        attributes: The attributes it was sent with.

    Returns:
        The record, with message attributes in Lambda's camel-case shape.
    """
    return {
        "messageId": "m0",
        "body": body,
        "eventSourceARN": arn,
        "messageAttributes": {
            name: {
                "stringValue": value["StringValue"],
                "stringListValues": [],
                "binaryListValues": [],
                "dataType": value["DataType"],
            }
            for name, value in attributes.items()
        },
    }


def named(finished: tuple[ReadableSpan, ...], name: SpanName) -> list[ReadableSpan]:
    """Pick the finished spans with a name.

    Args:
        finished: The spans.
        name: The name.

    Returns:
        The matching spans, in end order.
    """
    return [span for span in finished if span.name == name]


@pytest.mark.usefixtures("root_logging")
def test_one_trace_spans_the_webhook_the_ingress_queue_and_the_router(
    spans: InMemorySpanExporter,
) -> None:
    """The router's spans and its agent message continue the webhook's trace."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.INFO)
    ingress_sqs, router_sqs = FakeSqs(), FakeQueues()

    response = ingress(ingress_sqs, FakeSsm()).handle(session_request())
    ((body, _, _),) = ingress_sqs.sent
    ((attributes),) = ingress_sqs.attributes
    event = {"Records": [lambda_record(body, INGRESS_ARN, attributes)]}
    assert router(router_sqs).handle(event) == {"batchItemFailures": []}

    assert response["statusCode"] == 202
    finished = spans.get_finished_spans()
    (webhook,) = named(finished, SpanName.WEBHOOK)
    (ingress_enqueue, agent_enqueue) = named(finished, SpanName.ENQUEUE)
    (dequeue,) = named(finished, SpanName.DEQUEUE)
    (routed,) = named(finished, SpanName.ROUTE)
    assert {span.context.trace_id for span in finished if span.context} == {
        webhook.context.trace_id if webhook.context else 0
    }
    assert webhook.kind is SpanKind.SERVER
    assert webhook.attributes is not None
    assert webhook.attributes["http.response.status_code"] == 202
    assert webhook.parent is None
    assert ingress_enqueue.kind is SpanKind.PRODUCER
    assert ingress_enqueue.parent == webhook.context
    assert dequeue.kind is SpanKind.CONSUMER
    assert dequeue.parent is not None
    assert ingress_enqueue.context is not None
    assert dequeue.parent.span_id == ingress_enqueue.context.span_id
    assert routed.parent == dequeue.context
    assert agent_enqueue.parent == routed.context
    assert agent_enqueue.attributes is not None
    assert agent_enqueue.attributes[Attr.SME_ID] == BUILDER
    ((_, agent_attributes),) = router_sqs.attributes
    trace_id = format_trace_id(webhook.context.trace_id if webhook.context else 0)
    assert trace_id in agent_attributes["traceparent"]["StringValue"]
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    (woken,) = [line for line in lines if line["message"].startswith("event ")]
    assert woken["sme_id"] == BUILDER
    assert woken["trace_id"] == trace_id


def test_a_due_wake_continues_the_trace_that_scheduled_it(spans: InMemorySpanExporter) -> None:
    """A due wake's DEQUEUE span joins the trace its scheduler ran in."""
    sqs = FakeQueues()
    handler = router(sqs)

    async def schedule() -> int:
        """Schedule a wake inside a ROUTE span.

        Returns:
            The span's trace id.
        """
        with traced(SpanName.ROUTE) as span:
            await handler.scheduler.schedule(ORG, BUILDER, NOW - timedelta(seconds=1))
            return span.get_span_context().trace_id

    trace_id = asyncio.run(schedule())
    ((_, body, _),) = sqs.delayed
    ((_, attributes),) = sqs.attributes
    handler.handle({"Records": [lambda_record(body, WAKE_ARN, attributes)]})

    (dequeue,) = named(spans.get_finished_spans(), SpanName.DEQUEUE)
    assert dequeue.context is not None
    assert dequeue.context.trace_id == trace_id
    assert dequeue.attributes is not None
    assert dequeue.attributes[Attr.SME_ID] == BUILDER


def test_a_record_without_trace_attributes_starts_its_own_trace(
    spans: InMemorySpanExporter,
) -> None:
    """A message sent with no trace context is dequeued as a new root span."""
    ingress_sqs = FakeSqs()
    ingress(ingress_sqs, FakeSsm()).handle(session_request())
    ((body, _, _),) = ingress_sqs.sent
    spans.clear()

    router(FakeQueues()).handle({"Records": [lambda_record(body, INGRESS_ARN, {})]})

    (dequeue,) = named(spans.get_finished_spans(), SpanName.DEQUEUE)
    assert dequeue.parent is None


def test_no_trace_attributes_are_sent_when_tracing_is_off() -> None:
    """With tracing a no-op, a message carries no trace attributes."""
    reset_tracing()
    with traced(SpanName.ENQUEUE):
        assert trace_attributes() == {}


def test_record_carrier_reads_only_string_attributes() -> None:
    """The carrier keeps string attributes and skips malformed ones."""
    record: dict[str, object] = {
        "messageAttributes": {
            "traceparent": {"stringValue": "00-abc-def-01", "dataType": "String"},
            "blob": {"binaryValue": "AAEC", "dataType": "Binary"},
            "junk": "not-an-object",
        }
    }

    assert record_carrier(record) == {"traceparent": "00-abc-def-01"}
    assert record_carrier({"messageAttributes": None}) == {}
    ((parsed),) = records({"Records": [{"messageId": "m0", **record}]})
    assert parsed.trace_context == {"traceparent": "00-abc-def-01"}


@pytest.mark.usefixtures("root_logging")
def test_a_signing_secret_read_by_the_ingress_never_reaches_a_log_line() -> None:
    """A secret the ingress loads is masked in every line, and the plain handler is gone."""
    plain = logging.StreamHandler(io.StringIO())
    logging.getLogger().addHandler(plain)
    stream = io.StringIO()
    telemetry = start_telemetry("omnissiah-ingress", {"LOG_LEVEL": "debug"}, stream=stream)
    ssm = FakeSsm()
    secrets = SsmSecrets(client=ssm, prefix=PREFIX, clock=lambda: NOW, redactor=telemetry.redactor)

    response = ingress(FakeSqs(), ssm, secrets).handle(session_request())
    logging.getLogger("omnissiah.cloud.test").warning("signing with %s", SIGNING_SECRET)
    telemetry.flush()

    assert response["statusCode"] == 202
    assert plain not in logging.getLogger().handlers
    assert logging.getLogger().level == logging.DEBUG
    assert SIGNING_SECRET not in stream.getvalue()
    assert f"signing with {REDACTED}" in stream.getvalue()


@pytest.mark.usefixtures("root_logging")
def test_the_ingress_entry_point_registers_secrets_on_the_redactor() -> None:
    """`build` hands the redactor to the secret source."""
    redactor = start_telemetry("omnissiah-ingress", {}, stream=io.StringIO()).redactor
    environ = {
        "WEBHOOK_SECRET_PREFIX": PREFIX,
        "REPLAY_TABLE": "replay",
        "INGRESS_QUEUE_URL": INGRESS_URL,
    }

    handler = build_ingress(
        environ, ssm=FakeSsm(), dynamodb=FakeDynamo(), sqs=FakeSqs(), redactor=redactor
    )

    assert isinstance(handler.secrets, SsmSecrets)
    assert handler.secrets.redactor is redactor


def test_an_unsupported_exporter_fails_start_up() -> None:
    """An unknown `OMNISSIAH_TRACES_EXPORTER` stops the Lambda from starting."""
    with pytest.raises(ValueError, match="OMNISSIAH_TRACES_EXPORTER"):
        start_telemetry("omnissiah-router", {"OMNISSIAH_TRACES_EXPORTER": "jaeger"})
