"""Tests for OpenTelemetry tracing helpers."""

import io
from collections.abc import Generator
from contextlib import redirect_stdout

import pytest
from opentelemetry.sdk.trace.export import ConsoleSpanExporter
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

from omnissiah.core import WakeReason
from omnissiah.observability import (
    EXPORTER_ENV,
    Attr,
    SpanName,
    configure_tracing,
    current_log_context,
    exporter_from_env,
    extract_context,
    get_tracer,
    inject_context,
    reset_tracing,
    span_attributes,
    traced,
)


@pytest.fixture
def spans() -> Generator[InMemorySpanExporter]:
    """Yield an exporter that collects every span ended while the test runs."""
    exporter = InMemorySpanExporter()
    configure_tracing("omnissiah-test", exporter, batch=False)
    yield exporter
    reset_tracing()


def test_tracing_is_a_no_op_until_configured() -> None:
    """Without an exporter, spans do not record and no context is propagated."""
    assert configure_tracing("omnissiah-test", None) is None

    with traced(SpanName.TURN, sme_id="project:1") as span:
        assert not span.is_recording()
        assert inject_context() == {}
        assert current_log_context() == {"sme_id": "project:1"}
    assert not get_tracer().start_span("x").is_recording()


def test_span_attributes_use_omnissiah_names() -> None:
    """Each correlation field maps to its `omnissiah.` attribute, enums as plain strings."""
    attributes = span_attributes(
        event_id="comment:OMNI-83:1",
        sme_id="project:1",
        wake_reason=WakeReason.MENTION,
        turn_id="t1",
        ticket_key="OMNI-83",
        pr=42,
        tool_name="get_issue",
    )

    assert attributes == {
        Attr.EVENT_ID: "comment:OMNI-83:1",
        Attr.SME_ID: "project:1",
        Attr.WAKE_REASON: "mention",
        Attr.TURN_ID: "t1",
        Attr.TICKET_KEY: "OMNI-83",
        Attr.PR: 42,
        Attr.TOOL_NAME: "get_issue",
    }
    assert type(attributes[Attr.WAKE_REASON]) is str


def test_traced_records_a_span_with_attributes_and_resource(
    spans: InMemorySpanExporter,
) -> None:
    """A traced block exports one span with its name, kind, attributes and service."""
    with traced(
        SpanName.WEBHOOK,
        kind=SpanKind.SERVER,
        event_id="comment:OMNI-83:1",
        wake_reason=WakeReason.COMMENT,
    ):
        pass

    [span] = spans.get_finished_spans()
    assert span.name == "omnissiah.ingress.webhook"
    assert span.kind is SpanKind.SERVER
    assert dict(span.attributes or {}) == {
        "omnissiah.event_id": "comment:OMNI-83:1",
        "omnissiah.wake_reason": "comment",
    }
    assert span.resource.attributes["service.name"] == "omnissiah-test"


def test_nested_blocks_form_one_trace(spans: InMemorySpanExporter) -> None:
    """Spans opened inside a traced block are its children in the same trace."""
    with traced(SpanName.TURN, sme_id="project:1", turn_id="t1"):
        with traced(SpanName.TOOL_CALL, tool_name="get_issue"):
            assert current_log_context() == {"sme_id": "project:1", "turn_id": "t1"}
        with traced(SpanName.TRACKER_API, ticket_key="OMNI-83", pr=7, event_id="e1"):
            assert current_log_context() == {
                "sme_id": "project:1",
                "turn_id": "t1",
                "ticket_key": "OMNI-83",
                "pr": 7,
                "event_id": "e1",
            }

    tool, tracker, turn = spans.get_finished_spans()
    assert turn.parent is None
    assert turn.context is not None
    for child in (tool, tracker):
        assert child.parent is not None
        assert child.parent.span_id == turn.context.span_id
        assert child.context is not None
        assert child.context.trace_id == turn.context.trace_id


def test_trace_crosses_a_queue_through_its_headers(spans: InMemorySpanExporter) -> None:
    """A consumer span built from injected headers joins the producer's trace."""
    with traced(SpanName.ENQUEUE, kind=SpanKind.PRODUCER):
        headers = inject_context()

    with traced(SpanName.DEQUEUE, kind=SpanKind.CONSUMER, context=extract_context(headers)):
        pass

    producer, consumer = spans.get_finished_spans()
    assert "traceparent" in headers
    assert producer.context is not None
    assert consumer.context is not None
    assert consumer.context.trace_id == producer.context.trace_id
    assert consumer.parent is not None
    assert consumer.parent.span_id == producer.context.span_id


def test_exceptions_mark_the_span_as_an_error(spans: InMemorySpanExporter) -> None:
    """An exception escaping a traced block is recorded and re-raised."""

    def fail() -> None:
        """Raise inside a traced block."""
        with traced(SpanName.TURN):
            message = "boom"
            raise RuntimeError(message)

    with pytest.raises(RuntimeError, match="boom"):
        fail()

    [span] = spans.get_finished_spans()
    assert span.status.status_code is StatusCode.ERROR
    assert [event.name for event in span.events] == ["exception"]


def test_reconfiguring_replaces_the_previous_provider(spans: InMemorySpanExporter) -> None:
    """A second configuration flushes the first and routes new spans to the second."""
    second = InMemorySpanExporter()
    provider = configure_tracing("omnissiah-test", second)

    with traced(SpanName.ROUTE):
        pass
    assert provider is not None
    provider.force_flush()

    assert spans.get_finished_spans() == ()
    assert [span.name for span in second.get_finished_spans()] == ["omnissiah.router.route"]


def test_reset_returns_tracing_to_a_no_op(spans: InMemorySpanExporter) -> None:
    """After a reset, spans stop recording."""
    reset_tracing()

    with traced(SpanName.POLL) as span:
        assert not span.is_recording()
    assert spans.get_finished_spans() == ()


@pytest.mark.parametrize("value", [None, "", "  ", "none", "NONE"])
def test_exporter_from_env_defaults_to_no_op(value: str | None) -> None:
    """An unset, empty or `none` setting means no exporter."""
    environ = {} if value is None else {EXPORTER_ENV: value}

    assert exporter_from_env(environ) is None


def test_exporter_from_env_builds_a_console_exporter() -> None:
    """`console` selects the SDK console exporter."""
    assert isinstance(exporter_from_env({EXPORTER_ENV: "Console"}), ConsoleSpanExporter)


def test_exporter_from_env_rejects_unknown_names() -> None:
    """An unsupported exporter name fails loudly instead of silently dropping spans."""
    with pytest.raises(ValueError, match="'jaeger' is not supported; use one of: none, console"):
        exporter_from_env({EXPORTER_ENV: "jaeger"})


def test_console_exporter_writes_spans_as_json() -> None:
    """The console exporter prints each finished span."""
    out = io.StringIO()
    configure_tracing("omnissiah-test", ConsoleSpanExporter(out=out), batch=False)
    try:
        with redirect_stdout(io.StringIO()), traced(SpanName.FORGE_API, pr=3):
            pass
    finally:
        reset_tracing()

    assert '"omnissiah.forge.api"' in out.getvalue()
