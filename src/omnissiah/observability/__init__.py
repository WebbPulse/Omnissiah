"""Structured logs, secret redaction and OpenTelemetry tracing for omnissiah.

This package sits outside `core`, which stays free of OpenTelemetry. Ingress, router,
turn and adapters import it directly.
"""

from omnissiah.observability.logs import (
    LOG_CONTEXT_KEYS,
    JsonFormatter,
    LogContext,
    configure_logging,
    current_log_context,
    log_context,
)
from omnissiah.observability.redaction import (
    MIN_REDACTABLE_LENGTH,
    REDACTED,
    Redactor,
    is_sensitive_name,
    redact,
    redact_text,
)
from omnissiah.observability.tracing import (
    EXPORTER_ENV,
    EXPORTER_NAMES,
    Attr,
    ExporterName,
    SpanFields,
    SpanName,
    configure_tracing,
    exporter_from_env,
    extract_context,
    get_tracer,
    inject_context,
    reset_tracing,
    span_attributes,
    traced,
)

__all__ = [
    "EXPORTER_ENV",
    "EXPORTER_NAMES",
    "LOG_CONTEXT_KEYS",
    "MIN_REDACTABLE_LENGTH",
    "REDACTED",
    "Attr",
    "ExporterName",
    "JsonFormatter",
    "LogContext",
    "Redactor",
    "SpanFields",
    "SpanName",
    "configure_logging",
    "configure_tracing",
    "current_log_context",
    "exporter_from_env",
    "extract_context",
    "get_tracer",
    "inject_context",
    "is_sensitive_name",
    "log_context",
    "redact",
    "redact_text",
    "reset_tracing",
    "span_attributes",
    "traced",
]
