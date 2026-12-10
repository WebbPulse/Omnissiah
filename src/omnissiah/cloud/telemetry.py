"""Logs, traces and SQS trace propagation for the cloud Lambdas.

Each Lambda calls `start_telemetry` once per execution environment, and flushes the
returned `Telemetry` after every invocation, because Lambda freezes the environment
between invocations and a span still buffered then may never be exported.

An SQS message carries the W3C trace context of the span that sent it as message
attributes: `trace_attributes` writes them for `SendMessage`, and `record_carrier` reads
them back off a record of a Lambda SQS event for `extract_context`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, TypedDict, cast

from omnissiah.observability import (
    JsonFormatter,
    Redactor,
    SpanFields,
    configure_logging,
    configure_tracing,
    exporter_from_env,
    inject_context,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import TextIO

    from opentelemetry.sdk.trace import TracerProvider

    from omnissiah.cloud.ingress.changes import IngressChange
    from omnissiah.core.models import Event

LOG_LEVEL_ENV: Final = "LOG_LEVEL"
STRING: Final = "String"


class MessageAttributeValue(TypedDict):
    """One SQS message attribute, as `SendMessage` takes it.

    Attributes:
        DataType: The attribute's type, always `String` here.
        StringValue: The value.
    """

    DataType: str
    StringValue: str


@dataclass(frozen=True, slots=True)
class Telemetry:
    """What a Lambda's start-up configured.

    Attributes:
        redactor: Masks every secret the function loads; register each one on it.
        provider: The tracer provider, or None when tracing is a no-op.
    """

    redactor: Redactor
    provider: TracerProvider | None

    def flush(self) -> None:
        """Export every span the invocation ended before Lambda freezes the environment."""
        if self.provider is not None:
            self.provider.force_flush()


def start_telemetry(
    service_name: str, environ: Mapping[str, str], *, stream: TextIO | None = None
) -> Telemetry:
    """Send every log line through the redacting JSON formatter and start tracing.

    The Lambda runtime installs its own plain-text handler on the root logger, which
    would write every line a second time without redaction, so every handler other than
    the JSON one is removed.

    Args:
        service_name: The `service.name` of the function's spans.
        environ: The process environment: `LOG_LEVEL` sets the level, INFO by default,
            and `OMNISSIAH_TRACES_EXPORTER` picks the exporter.
        stream: Where log lines go. Defaults to standard error.

    Returns:
        The redactor the formatter masks with and the tracer provider.

    Raises:
        ValueError: If `OMNISSIAH_TRACES_EXPORTER` names an unsupported exporter.
    """
    exporter = exporter_from_env(environ)
    root = logging.getLogger()
    for handler in list(root.handlers):
        if not isinstance(handler.formatter, JsonFormatter):
            root.removeHandler(handler)
    redactor = Redactor()
    level = environ.get(LOG_LEVEL_ENV, "").strip().upper() or logging.INFO
    configure_logging(level, stream=stream, redactor=redactor)
    return Telemetry(redactor=redactor, provider=configure_tracing(service_name, exporter))


def trace_attributes() -> dict[str, MessageAttributeValue]:
    """Write the current trace context as SQS message attributes.

    Returns:
        The `traceparent` and `tracestate` attributes of the current span, or an empty
        mapping when no span is recording.
    """
    return {
        name: {"DataType": STRING, "StringValue": value} for name, value in inject_context().items()
    }


def record_carrier(record: Mapping[str, object]) -> dict[str, str]:
    """Read the string message attributes off a record of a Lambda SQS event.

    Args:
        record: The record, whose `messageAttributes` maps each name to an object with
            a `stringValue`.

    Returns:
        Each string attribute by name, ready for `extract_context`; empty when the
        record carries none.
    """
    raw = record.get("messageAttributes")
    if not isinstance(raw, dict):
        return {}
    carrier: dict[str, str] = {}
    for name, value in cast("dict[str, object]", raw).items():
        if not isinstance(value, dict):
            continue
        string = cast("dict[str, object]", value).get("stringValue")
        if isinstance(string, str):
            carrier[name] = string
    return carrier


def change_fields(change: IngressChange) -> SpanFields:
    """Derive the correlation fields an ingress change carries.

    Args:
        change: The change.

    Returns:
        The wake reason, plus the event ID, ticket key and pull request number when the
        change has them.
    """
    fields = SpanFields(wake_reason=change.reason)
    if change.event_id is not None:
        fields["event_id"] = change.event_id
    if change.issue is not None:
        fields["ticket_key"] = change.issue
    if change.pull_request is not None:
        fields["pr"] = change.pull_request
    return fields


def event_fields(event: Event) -> SpanFields:
    """Derive the correlation fields a routed agent event carries.

    Args:
        event: The event.

    Returns:
        The agent, event ID and wake reason, plus the ticket key and pull request number
        when the event has them.
    """
    fields = SpanFields(
        sme_id=str(event.agent_id), event_id=event.event_id, wake_reason=event.reason
    )
    if event.issue is not None:
        fields["ticket_key"] = str(event.issue)
    if event.pull_request is not None:
        fields["pr"] = event.pull_request
    return fields
