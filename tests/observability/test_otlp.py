"""Tests for the OTLP/HTTP JSON span exporter."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import httpx
import pytest
from opentelemetry.sdk.trace.export import SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, format_span_id, format_trace_id

from omnissiah.observability import (
    SpanName,
    configure_tracing,
    exporter_from_env,
    reset_tracing,
    traced,
)
from omnissiah.observability.otlp import (
    DEFAULT_ENDPOINT,
    OtlpJsonSpanExporter,
    encode_spans,
    traces_endpoint,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from opentelemetry.sdk.trace import ReadableSpan

ENDPOINT = "http://collector.test:4318/v1/traces"


def finished_spans() -> Sequence[ReadableSpan]:
    """Record a parent span and a failing client child.

    Returns:
        The finished spans, child first.
    """
    collected = InMemorySpanExporter()
    configure_tracing("omnissiah-test", collected, batch=False)
    try:
        with traced(SpanName.TURN, sme_id="project-OMNI", pr=7):  # noqa: SIM117
            with pytest.raises(RuntimeError), traced(SpanName.FORGE_API, kind=SpanKind.CLIENT):
                raise RuntimeError(SpanName.FORGE_API)
        return collected.get_finished_spans()
    finally:
        reset_tracing()


def test_traces_endpoint_prefers_the_traces_variable() -> None:
    """The traces URL is used as given; the base URL gets the traces path appended."""
    assert traces_endpoint({}) == f"{DEFAULT_ENDPOINT}/v1/traces"
    assert traces_endpoint({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318/"}) == (
        "http://c:4318/v1/traces"
    )
    assert (
        traces_endpoint(
            {
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318",
                "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": ENDPOINT,
            }
        )
        == ENDPOINT
    )


def test_otlp_is_selected_by_the_exporter_variable_and_unset_stays_off() -> None:
    """`OMNISSIAH_TRACES_EXPORTER=otlp` builds the exporter; unset builds none."""
    exporter = exporter_from_env(
        {"OMNISSIAH_TRACES_EXPORTER": "otlp", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": ENDPOINT}
    )

    assert isinstance(exporter, OtlpJsonSpanExporter)
    assert exporter.endpoint == ENDPOINT
    exporter.shutdown()
    assert exporter_from_env({}) is None


def test_spans_encode_as_otlp_json() -> None:
    """Ids are hex, kinds use OTLP numbering, ints are strings and parents link up."""
    child, parent = finished_spans()

    body = json.loads(json.dumps(encode_spans([child, parent])))

    (resource_spans,) = body["resourceSpans"]
    service = {"key": "service.name", "value": {"stringValue": "omnissiah-test"}}
    assert service in resource_spans["resource"]["attributes"]
    (scope_spans,) = resource_spans["scopeSpans"]
    encoded_child, encoded_parent = scope_spans["spans"]
    assert child.context is not None
    assert parent.context is not None
    assert encoded_child["traceId"] == format_trace_id(child.context.trace_id)
    assert encoded_child["parentSpanId"] == format_span_id(parent.context.span_id)
    assert encoded_child["kind"] == 3
    assert encoded_child["status"]["code"] == 2
    assert encoded_child["events"][0]["name"] == "exception"
    assert "parentSpanId" not in encoded_parent
    assert encoded_parent["kind"] == 1
    assert {"key": "omnissiah.pr", "value": {"intValue": "7"}} in encoded_parent["attributes"]


def test_export_posts_the_batch_to_the_collector() -> None:
    """A batch the collector accepts is posted once as JSON and reported a success."""
    requests: list[httpx.Request] = []

    def accept(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={})

    exporter = OtlpJsonSpanExporter(ENDPOINT, transport=httpx.MockTransport(accept))
    spans = finished_spans()

    assert exporter.export(spans) is SpanExportResult.SUCCESS
    (request,) = requests
    assert str(request.url) == ENDPOINT
    assert request.headers["content-type"] == "application/json"
    assert json.loads(request.content) == encode_spans(spans)
    assert exporter.force_flush()
    exporter.shutdown()


def refuse(request: httpx.Request) -> httpx.Response:
    """Answer as a collector that is down.

    Args:
        request: The export request.

    Returns:
        A 503.
    """
    del request
    return httpx.Response(503)


def unreachable(request: httpx.Request) -> httpx.Response:
    """Fail as an unreachable collector does.

    Args:
        request: The export request.

    Raises:
        httpx.ConnectError: Always.
    """
    raise httpx.ConnectError(ENDPOINT, request=request)


@pytest.mark.parametrize("respond", [refuse, unreachable], ids=["refused", "unreachable"])
def test_export_failures_are_reported_not_raised(
    respond: Callable[[httpx.Request], httpx.Response],
) -> None:
    """A collector that refuses or is unreachable yields FAILURE and never raises."""
    exporter = OtlpJsonSpanExporter(ENDPOINT, transport=httpx.MockTransport(respond))

    assert exporter.export(finished_spans()) is SpanExportResult.FAILURE
    exporter.shutdown()
