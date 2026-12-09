"""An OTLP/HTTP span exporter that speaks the protocol's JSON encoding over httpx.

OTLP/HTTP accepts `application/json` as well as protobuf, and the OpenTelemetry and ADOT
collectors take both on their HTTP receiver (port 4318). Encoding JSON here keeps the
protobuf exporter package and its dependencies out of the lock file; httpx is already a
dependency. The endpoint follows the standard `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` and
`OTEL_EXPORTER_OTLP_ENDPOINT` variables, so a collector sidecar needs no omnissiah-specific
setting.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Final, override

import httpx
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace import format_span_id, format_trace_id

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from opentelemetry.sdk.trace import Event, ReadableSpan
    from opentelemetry.util.types import Attributes, AttributeValue

TRACES_ENDPOINT_ENV: Final = "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"
ENDPOINT_ENV: Final = "OTEL_EXPORTER_OTLP_ENDPOINT"
DEFAULT_ENDPOINT: Final = "http://localhost:4318"
TRACES_PATH: Final = "/v1/traces"
DEFAULT_TIMEOUT_SECONDS: Final = 10.0

type Json = dict[str, object]

logger = logging.getLogger(__name__)


def traces_endpoint(environ: Mapping[str, str]) -> str:
    """Resolve the OTLP/HTTP traces URL the way the OpenTelemetry SDKs do.

    Args:
        environ: The process environment, or any mapping standing in for it.

    Returns:
        `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` as given, else `OTEL_EXPORTER_OTLP_ENDPOINT`
        with `/v1/traces` appended, else the local collector's default.
    """
    traces = environ.get(TRACES_ENDPOINT_ENV, "").strip()
    if traces:
        return traces
    base = environ.get(ENDPOINT_ENV, "").strip() or DEFAULT_ENDPOINT
    return f"{base.rstrip('/')}{TRACES_PATH}"


def _any_value(value: AttributeValue | None) -> Json:
    """Encode one attribute value as an OTLP `AnyValue`.

    Args:
        value: A string, boolean, integer, float or a sequence of them, or None.

    Returns:
        The tagged value. 64-bit integers are decimal strings, as OTLP JSON requires,
        and None is the empty `AnyValue`.
    """
    if value is None:
        return {}
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, str):
        return {"stringValue": value}
    return {"arrayValue": {"values": [_any_value(item) for item in value]}}


def _attributes(attributes: Attributes) -> list[Json]:
    """Encode an attribute mapping as OTLP key-value pairs.

    Args:
        attributes: The attributes, or None.

    Returns:
        One `{"key", "value"}` object per attribute, in the mapping's order.
    """
    if not attributes:
        return []
    return [{"key": key, "value": _any_value(value)} for key, value in attributes.items()]


def _event(event: Event) -> Json:
    """Encode a span event, such as a recorded exception.

    Args:
        event: The event.

    Returns:
        The OTLP span event.
    """
    return {
        "timeUnixNano": str(event.timestamp),
        "name": event.name,
        "attributes": _attributes(event.attributes),
    }


def encode_span(span: ReadableSpan) -> Json:
    """Encode one finished span in OTLP JSON.

    Args:
        span: The span.

    Returns:
        The OTLP `Span`, with hex trace and span ids as the JSON encoding specifies and
        the SDK's span kind shifted onto OTLP's numbering, which reserves zero.
    """
    context = span.get_span_context()
    encoded: Json = {
        "traceId": "" if context is None else format_trace_id(context.trace_id),
        "spanId": "" if context is None else format_span_id(context.span_id),
        "name": span.name,
        "kind": span.kind.value + 1,
        "startTimeUnixNano": str(span.start_time or 0),
        "endTimeUnixNano": str(span.end_time or 0),
        "attributes": _attributes(span.attributes),
        "events": [_event(event) for event in span.events],
        "status": {"code": span.status.status_code.value, "message": span.status.description or ""},
    }
    if span.parent is not None:
        encoded["parentSpanId"] = format_span_id(span.parent.span_id)
    return encoded


def encode_spans(spans: Sequence[ReadableSpan]) -> Json:
    """Group spans by resource and instrumentation scope into one OTLP export request.

    Args:
        spans: The finished spans.

    Returns:
        The `ExportTraceServiceRequest` body.
    """
    resources: dict[int, tuple[Json, dict[tuple[str, str], list[Json]]]] = {}
    for span in spans:
        _, scopes = resources.setdefault(
            id(span.resource),
            ({"attributes": _attributes(span.resource.attributes)}, {}),
        )
        scope = span.instrumentation_scope
        key = ("", "") if scope is None else (scope.name, scope.version or "")
        scopes.setdefault(key, []).append(encode_span(span))
    return {
        "resourceSpans": [
            {
                "resource": resource,
                "scopeSpans": [
                    {"scope": {"name": name, "version": version}, "spans": encoded}
                    for (name, version), encoded in scopes.items()
                ],
            }
            for resource, scopes in resources.values()
        ]
    }


class OtlpJsonSpanExporter(SpanExporter):
    """Send spans to an OTLP/HTTP collector as JSON.

    Attributes:
        endpoint: The full traces URL spans are posted to.
    """

    def __init__(
        self,
        endpoint: str,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        """Create the exporter.

        Args:
            endpoint: The full traces URL, such as `http://localhost:4318/v1/traces`.
            timeout_seconds: The timeout applied to each export request.
            transport: The HTTP transport, for tests. Defaults to httpx's own.
        """
        self.endpoint = endpoint
        self._client = httpx.Client(timeout=timeout_seconds, transport=transport)

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> OtlpJsonSpanExporter:
        """Create an exporter for the endpoint the standard OTLP variables name.

        Args:
            environ: The process environment, or any mapping standing in for it.

        Returns:
            The exporter.
        """
        return cls(traces_endpoint(environ))

    @override
    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        """Post one batch of spans.

        Args:
            spans: The finished spans.

        Returns:
            SUCCESS when the collector accepted the batch, otherwise FAILURE. Export
            never raises, so a missing collector cannot fail the work being traced.
        """
        try:
            response = self._client.post(self.endpoint, json=encode_spans(spans))
        except httpx.HTTPError as error:
            logger.warning(
                "span export failed", extra={"cause": type(error).__name__, "spans": len(spans)}
            )
            return SpanExportResult.FAILURE
        if response.is_error:
            logger.warning(
                "span export refused", extra={"status": response.status_code, "spans": len(spans)}
            )
            return SpanExportResult.FAILURE
        return SpanExportResult.SUCCESS

    @override
    def shutdown(self) -> None:
        """Release the HTTP client's connections."""
        self._client.close()

    @override
    def force_flush(self, timeout_millis: int = 30000) -> bool:
        """Report that nothing is buffered, since every export posts at once.

        Args:
            timeout_millis: Unused; exports are synchronous.

        Returns:
            True.
        """
        del timeout_millis
        return True
