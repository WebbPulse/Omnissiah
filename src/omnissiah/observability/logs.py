"""Structured JSON logging on the standard library `logging` module.

Every record is written as one JSON object per line. The correlation fields an operator
joins on (`sme_id`, `event_id`, `turn_id`, `trace_id`, `ticket_key`, `pr`) come from a
context bound with `log_context`, and `trace_id` and `span_id` fall back to the active
OpenTelemetry span. Messages, `extra` fields and exception traces are redacted.
"""

from __future__ import annotations

import json
import logging
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, TypedDict, Unpack, override

from opentelemetry import trace

from omnissiah.observability.redaction import Redactor, redact, redact_text

if TYPE_CHECKING:
    from collections.abc import Generator
    from typing import TextIO

LOG_CONTEXT_KEYS: Final = ("sme_id", "event_id", "turn_id", "trace_id", "ticket_key", "pr")

_QUIET_LOGGERS: Final = ("httpx", "httpcore")


class LogContext(TypedDict, total=False):
    """The correlation fields every log line carries when they are known.

    Attributes:
        sme_id: The SME agent the work belongs to.
        event_id: The event's idempotency key, from `omnissiah.core.events.event_key`.
        turn_id: The agent turn handling the event.
        trace_id: The OpenTelemetry trace id, as 32 lowercase hex digits.
        ticket_key: The tracker issue key, such as `OMNI-83`.
        pr: The pull request number.
    """

    sme_id: str
    event_id: str
    turn_id: str
    trace_id: str
    ticket_key: str
    pr: int


_CONTEXT: ContextVar[LogContext | None] = ContextVar("omnissiah_log_context", default=None)

_RESERVED: Final = frozenset(
    {
        *logging.LogRecord("", logging.INFO, "", 0, "", (), None).__dict__,
        "message",
        "asctime",
        "taskName",
    }
)


def current_log_context() -> LogContext:
    """Return the correlation fields bound in the current context.

    Returns:
        A copy of the fields bound by every enclosing `log_context`, innermost first.
    """
    bound = _CONTEXT.get()
    return LogContext() if bound is None else LogContext(**bound)


@contextmanager
def log_context(**fields: Unpack[LogContext]) -> Generator[LogContext]:
    """Bind correlation fields to every log line written inside the block.

    Fields merge over any already bound, and the previous binding is restored on exit.
    The binding follows `contextvars`, so it is task-local under asyncio.

    Args:
        **fields: The correlation fields to add or override.

    Yields:
        The merged context in force inside the block.
    """
    merged = current_log_context()
    merged.update(fields)
    token = _CONTEXT.set(merged)
    try:
        yield LogContext(**merged)
    finally:
        _CONTEXT.reset(token)


class JsonFormatter(logging.Formatter):
    """Format a log record as one redacted JSON object on a single line.

    Attributes:
        redactor: Exact secret values masked on top of the name and shape rules.
    """

    def __init__(self, redactor: Redactor | None = None) -> None:
        """Create the formatter.

        Args:
            redactor: Exact secret values to mask. Defaults to an empty `Redactor`, which
                callers can register secrets on later through `redactor`.
        """
        super().__init__()
        self.redactor = Redactor() if redactor is None else redactor

    @override
    def format(self, record: logging.LogRecord) -> str:
        """Render the record as JSON.

        Args:
            record: The record to render.

        Returns:
            A JSON object with `timestamp` (UTC, ISO 8601), `level`, `logger` and
            `message`, then the bound correlation fields, the active span's `trace_id`
            and `span_id` when none was bound, every `extra` field, and `exception`
            when the record carries one. Every value is redacted.
        """
        payload: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_text(record.getMessage(), self.redactor),
        }
        payload.update(current_log_context())
        span_context = trace.get_current_span().get_span_context()
        if span_context.is_valid:
            payload.setdefault("trace_id", trace.format_trace_id(span_context.trace_id))
            payload.setdefault("span_id", trace.format_span_id(span_context.span_id))
        for name, value in record.__dict__.items():
            if name not in _RESERVED and not name.startswith("_"):
                payload[name] = redact(value, name=name, known=self.redactor)
        if record.exc_info:
            payload["exception"] = redact_text(self.formatException(record.exc_info), self.redactor)
        if record.stack_info:
            payload["stack"] = redact_text(self.formatStack(record.stack_info), self.redactor)
        return json.dumps(payload, default=str, ensure_ascii=False)


def configure_logging(
    level: int | str = logging.INFO,
    *,
    stream: TextIO | None = None,
    redactor: Redactor | None = None,
) -> logging.Handler:
    """Send every log record through `JsonFormatter`.

    The root logger gets one JSON handler. Calling this again replaces the handler it
    installed before rather than adding a second one, and leaves other handlers alone.
    The `httpx` and `httpcore` loggers are held at WARNING whatever `level` is, because
    they log every request line, URL and query string included, at INFO and DEBUG.

    Args:
        level: The root logger's level, as a number or a name such as `"DEBUG"`.
        stream: Where to write lines. Defaults to standard error.
        redactor: Exact secret values to mask, such as tokens the process loaded.

    Returns:
        The handler installed on the root logger.
    """
    root = logging.getLogger()
    for existing in list(root.handlers):
        if isinstance(existing.formatter, JsonFormatter):
            root.removeHandler(existing)
    handler = logging.StreamHandler(sys.stderr if stream is None else stream)
    handler.setFormatter(JsonFormatter(redactor))
    root.addHandler(handler)
    root.setLevel(level)
    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    return handler
