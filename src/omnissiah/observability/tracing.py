"""OpenTelemetry tracing for the event pipeline, with a no-op default.

Until `configure_tracing` is given an exporter, every span is a non-recording no-op, so
instrumented code costs almost nothing in tests and in runs without a collector. One
trace follows each event through webhook, router, queue, turn, tool calls and the
tracker and forge API calls they make; `inject_context` and `extract_context` carry it
across the queue.

The provider is held here rather than installed as the OpenTelemetry global, so that
configuring omnissiah's tracing never captures another library's spans and can be
undone with `reset_tracing`.
"""

from __future__ import annotations

from contextlib import contextmanager
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Literal, TypedDict, Unpack

from opentelemetry import propagate, trace
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
    SpanExporter,
)

from omnissiah.observability.logs import LogContext, current_log_context, log_context
from omnissiah.observability.otlp import OtlpJsonSpanExporter

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

    from opentelemetry.context import Context
    from opentelemetry.trace import Span, SpanKind, Tracer

    from omnissiah.core import Wake, WakeReason

INSTRUMENTATION_NAME: Final = "omnissiah"
EXPORTER_ENV: Final = "OMNISSIAH_TRACES_EXPORTER"

type ExporterName = Literal["none", "console", "otlp"]
EXPORTER_NAMES: Final[tuple[ExporterName, ...]] = ("none", "console", "otlp")


class SpanName(StrEnum):
    """The span names of the event pipeline, one per hop."""

    WEBHOOK = "omnissiah.ingress.webhook"
    POLL = "omnissiah.ingress.poll"
    ROUTE = "omnissiah.router.route"
    ENQUEUE = "omnissiah.queue.enqueue"
    DEQUEUE = "omnissiah.queue.dequeue"
    TURN = "omnissiah.turn"
    TOOL_CALL = "omnissiah.tool_call"
    TRACKER_API = "omnissiah.tracker.api"
    FORGE_API = "omnissiah.forge.api"


class Attr(StrEnum):
    """The span attribute names omnissiah sets."""

    EVENT_ID = "omnissiah.event_id"
    SME_ID = "omnissiah.sme_id"
    WAKE_REASON = "omnissiah.wake_reason"
    TURN_ID = "omnissiah.turn_id"
    TICKET_KEY = "omnissiah.ticket_key"
    PR = "omnissiah.pr"
    TOOL_NAME = "omnissiah.tool_name"


class SpanFields(TypedDict, total=False):
    """The correlation fields a span can carry.

    Attributes:
        event_id: The event's idempotency key, from `omnissiah.core.events.event_key`.
        sme_id: The SME agent the work belongs to.
        wake_reason: Why the event woke the agent.
        turn_id: The agent turn handling the event.
        ticket_key: The tracker issue key, such as `OMNI-83`.
        pr: The pull request number.
        tool_name: The tool being called, on a tool-call span.
    """

    event_id: str
    sme_id: str
    wake_reason: WakeReason
    turn_id: str
    ticket_key: str
    pr: int
    tool_name: str


_ATTRS: Final[Mapping[str, Attr]] = {
    "event_id": Attr.EVENT_ID,
    "sme_id": Attr.SME_ID,
    "wake_reason": Attr.WAKE_REASON,
    "turn_id": Attr.TURN_ID,
    "ticket_key": Attr.TICKET_KEY,
    "pr": Attr.PR,
    "tool_name": Attr.TOOL_NAME,
}


class _State:
    """The tracer provider omnissiah configured, if any."""

    provider: TracerProvider | None = None


def span_attributes(**fields: Unpack[SpanFields]) -> dict[str, str | int]:
    """Map correlation fields onto omnissiah's span attribute names.

    Args:
        **fields: The fields known at this hop.

    Returns:
        One attribute per field given, keyed by its `Attr` name, with the wake reason
        as its string value.
    """
    attributes: dict[str, str | int] = {}
    for name, value in fields.items():
        attributes[_ATTRS[name]] = value if isinstance(value, int) else str(value)
    return attributes


def exporter_from_env(environ: Mapping[str, str]) -> SpanExporter | None:
    """Choose a span exporter from `OMNISSIAH_TRACES_EXPORTER`.

    Args:
        environ: The process environment, or any mapping standing in for it.

    Returns:
        A `ConsoleSpanExporter` for `console`, an OTLP/HTTP JSON exporter for `otlp`
        aimed at the standard `OTEL_EXPORTER_OTLP_*` endpoint, and None, meaning no-op
        tracing, for `none` or when the variable is unset or empty.

    Raises:
        ValueError: The variable names an exporter omnissiah does not support.
    """
    name = environ.get(EXPORTER_ENV, "").strip().lower() or "none"
    if name not in EXPORTER_NAMES:
        supported = ", ".join(EXPORTER_NAMES)
        msg = f"{EXPORTER_ENV}={name!r} is not supported; use one of: {supported}"
        raise ValueError(msg)
    if name == "console":
        return ConsoleSpanExporter()
    if name == "otlp":
        return OtlpJsonSpanExporter.from_env(environ)
    return None


def configure_tracing(
    service_name: str, exporter: SpanExporter | None, *, batch: bool = True
) -> TracerProvider | None:
    """Start exporting omnissiah's spans, replacing any earlier configuration.

    Args:
        service_name: The `service.name` resource attribute, such as `omnissiah-local`.
        exporter: Where spans go. None leaves tracing as a no-op.
        batch: Export in the background in batches. Pass False to export each span as
            it ends, which suits short-lived processes and tests.

    Returns:
        The SDK provider now in use, or None when tracing stays a no-op.
    """
    reset_tracing()
    if exporter is None:
        return None
    provider = TracerProvider(resource=Resource.create({SERVICE_NAME: service_name}))
    processor = BatchSpanProcessor(exporter) if batch else SimpleSpanProcessor(exporter)
    provider.add_span_processor(processor)
    _State.provider = provider
    return provider


def reset_tracing() -> None:
    """Flush and shut down the configured provider, returning tracing to a no-op."""
    provider, _State.provider = _State.provider, None
    if provider is not None:
        provider.shutdown()


def get_tracer() -> Tracer:
    """Return omnissiah's tracer.

    Returns:
        A tracer from the configured provider, or a no-op tracer when none is set.
    """
    if _State.provider is None:
        return trace.NoOpTracer()
    return _State.provider.get_tracer(INSTRUMENTATION_NAME)


@contextmanager
def traced(
    name: SpanName | str,
    *,
    kind: SpanKind = trace.SpanKind.INTERNAL,
    context: Context | None = None,
    **fields: Unpack[SpanFields],
) -> Generator[Span]:
    """Run a block inside a span that also binds its fields to log lines.

    The span becomes current, so nested `traced` blocks become its children and log
    lines inside it carry its `trace_id`. An exception escaping the block is recorded
    on the span, which ends with an error status, and is re-raised.

    Args:
        name: The span name, normally a `SpanName`.
        kind: The OpenTelemetry span kind, such as `SpanKind.SERVER` for a webhook.
        context: A parent context from `extract_context`, to continue a trace that
            crossed a queue. Defaults to the current context.
        **fields: Correlation fields set as span attributes and bound to log lines.

    Yields:
        The started span.
    """
    log_fields = LogContext()
    if "event_id" in fields:
        log_fields["event_id"] = fields["event_id"]
    if "sme_id" in fields:
        log_fields["sme_id"] = fields["sme_id"]
    if "turn_id" in fields:
        log_fields["turn_id"] = fields["turn_id"]
    if "ticket_key" in fields:
        log_fields["ticket_key"] = fields["ticket_key"]
    if "pr" in fields:
        log_fields["pr"] = fields["pr"]
    with (
        get_tracer().start_as_current_span(
            str(name), context=context, kind=kind, attributes=span_attributes(**fields)
        ) as span,
        log_context(**log_fields),
    ):
        yield span


def inject_context() -> dict[str, str]:
    """Serialize the current trace context for a queue message.

    Returns:
        W3C `traceparent` and `tracestate` headers for the current span, or an empty
        mapping when no span is recording.
    """
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    return carrier


def extract_context(carrier: Mapping[str, str]) -> Context:
    """Rebuild a trace context from a queue message's headers.

    Args:
        carrier: The headers `inject_context` produced.

    Returns:
        A context to pass to `traced` so the consumer's span joins the producer's trace.
    """
    return propagate.extract(carrier)


@contextmanager
def api_span(name: SpanName | str) -> Generator[Span]:
    """Run an outbound API call inside a CLIENT span tagged with the bound ticket and PR.

    Tracker and forge adapters call this around each HTTP request. The ticket key and
    pull request number come from the log context an enclosing turn or tool call bound,
    since the adapter's own request does not know which ticket it serves.

    Args:
        name: The span name, normally `SpanName.TRACKER_API` or `SpanName.FORGE_API`.

    Yields:
        The started span.
    """
    bound = current_log_context()
    fields = SpanFields()
    if "ticket_key" in bound:
        fields["ticket_key"] = bound["ticket_key"]
    if "pr" in bound:
        fields["pr"] = bound["pr"]
    with traced(name, kind=trace.SpanKind.CLIENT, **fields) as span:
        yield span


def wake_fields(wake: Wake) -> SpanFields:
    """Derive the correlation fields a wake carries.

    Args:
        wake: The wake.

    Returns:
        The SME, and the event ids joined by commas. The wake reason, ticket key and
        pull request number are included only when every event agrees on them, so a
        wake that batches several tickets names none rather than a misleading one.
    """
    fields = SpanFields(
        sme_id=str(wake.agent_id),
        event_id=",".join(event.event_id for event in wake.events),
    )
    reasons = {event.reason for event in wake.events}
    if len(reasons) == 1:
        fields["wake_reason"] = reasons.pop()
    issues = {event.issue for event in wake.events}
    if len(issues) == 1 and (issue := issues.pop()) is not None:
        fields["ticket_key"] = str(issue)
    pulls = {event.pull_request for event in wake.events}
    if len(pulls) == 1 and (pull := pulls.pop()) is not None:
        fields["pr"] = pull
    return fields
