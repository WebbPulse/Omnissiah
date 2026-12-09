"""Tests for OpenTelemetry tracing helpers."""

import io
from collections.abc import Generator
from contextlib import redirect_stdout
from datetime import UTC, datetime

import pytest
from opentelemetry.sdk.trace.export import ConsoleSpanExporter
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

from omnissiah.core import AgentId, Event, Wake, WakeReason
from omnissiah.core.models import IssueKey
from omnissiah.observability import (
    EXPORTER_ENV,
    Attr,
    SpanName,
    api_span,
    configure_tracing,
    current_log_context,
    exporter_from_env,
    extract_context,
    get_tracer,
    inject_context,
    reset_tracing,
    span_attributes,
    traced,
    wake_fields,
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
    with pytest.raises(
        ValueError, match="'jaeger' is not supported; use one of: none, console, otlp"
    ):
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


def event(event_id: str, reason: WakeReason, issue: str | None, pr: int | None) -> Event:
    """Build an event for `project-OMNI`.

    Args:
        event_id: Its ID.
        reason: Why it wakes the SME.
        issue: The ticket it concerns, if any.
        pr: The pull request it concerns, if any.

    Returns:
        The event.
    """
    return Event(
        event_id,
        AgentId("project-OMNI"),
        reason,
        datetime(2026, 1, 1, tzinfo=UTC),
        issue=None if issue is None else IssueKey(issue),
        pull_request=pr,
    )


def test_wake_fields_name_what_every_event_shares() -> None:
    """A wake's SME and events are always named; reason, ticket and PR only when shared."""
    alone = Wake(AgentId("project-OMNI"), (event("e1", WakeReason.COMMENT, "OMNI-1", 4),))
    mixed = Wake(
        AgentId("project-OMNI"),
        (
            event("e1", WakeReason.COMMENT, "OMNI-1", 4),
            event("e2", WakeReason.MENTION, "OMNI-2", 4),
        ),
    )

    assert wake_fields(alone) == {
        "sme_id": "project-OMNI",
        "event_id": "e1",
        "wake_reason": WakeReason.COMMENT,
        "ticket_key": "OMNI-1",
        "pr": 4,
    }
    assert wake_fields(mixed) == {"sme_id": "project-OMNI", "event_id": "e1,e2", "pr": 4}


def test_api_span_is_a_client_span_naming_the_bound_ticket_and_pr(
    spans: InMemorySpanExporter,
) -> None:
    """An API call made inside a tool call is tagged with that call's ticket and PR."""
    with traced(SpanName.TOOL_CALL, ticket_key="OMNI-1", pr=4), api_span(SpanName.TRACKER_API):
        pass
    with api_span(SpanName.FORGE_API):
        pass

    tracker, _, forge = spans.get_finished_spans()
    assert tracker.kind is SpanKind.CLIENT
    assert tracker.attributes == {Attr.TICKET_KEY: "OMNI-1", Attr.PR: 4}
    assert forge.attributes == {}
