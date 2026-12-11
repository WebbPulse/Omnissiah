"""Tests for structured JSON logging."""

import io
import json
import logging
from collections.abc import Generator

import httpx
import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from omnissiah.observability import (
    LOG_CONTEXT_KEYS,
    REDACTED,
    JsonFormatter,
    Redactor,
    configure_logging,
    configure_tracing,
    current_log_context,
    log_context,
    reset_tracing,
    traced,
)


@pytest.fixture
def capture() -> Generator[tuple[logging.Logger, io.StringIO]]:
    """Yield a logger whose records are written as JSON into a buffer."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("omnissiah.tests.observability")
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    yield logger, stream
    logger.removeHandler(handler)
    reset_tracing()


def _lines(stream: io.StringIO) -> list[dict[str, object]]:
    """Parse every JSON line written to the buffer.

    Args:
        stream: The buffer the handler wrote to.

    Returns:
        One decoded object per line.
    """
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_records_are_single_line_json_with_the_base_fields(
    capture: tuple[logging.Logger, io.StringIO],
) -> None:
    """A record renders as one JSON object with timestamp, level, logger and message."""
    logger, stream = capture

    logger.info("woke %s", "sme")

    [line] = _lines(stream)
    assert line["level"] == "INFO"
    assert line["logger"] == "omnissiah.tests.observability"
    assert line["message"] == "woke sme"
    assert str(line["timestamp"]).endswith("+00:00")
    assert "trace_id" not in line


def test_bound_context_is_on_every_line_and_restored_after(
    capture: tuple[logging.Logger, io.StringIO],
) -> None:
    """Fields bound by nested `log_context` blocks merge and unwind in order."""
    logger, stream = capture

    with log_context(sme_id="project:1", event_id="comment:OMNI-83:1"):
        with log_context(turn_id="t1", ticket_key="OMNI-83", pr=42) as bound:
            logger.info("inner")
            assert bound == current_log_context()
        logger.info("outer")
    logger.info("none")

    inner, outer, none = _lines(stream)
    assert {key: inner[key] for key in ("sme_id", "event_id", "turn_id", "ticket_key", "pr")} == {
        "sme_id": "project:1",
        "event_id": "comment:OMNI-83:1",
        "turn_id": "t1",
        "ticket_key": "OMNI-83",
        "pr": 42,
    }
    assert "turn_id" not in outer
    assert outer["sme_id"] == "project:1"
    assert not set(LOG_CONTEXT_KEYS) & none.keys()


def test_extra_fields_are_included_and_redacted(
    capture: tuple[logging.Logger, io.StringIO],
) -> None:
    """`extra` fields are emitted, with credentials masked by name and by shape."""
    logger, stream = capture
    token = "ghp_" + "q" * 36

    logger.info(
        "calling with %s",
        token,
        extra={"github_token": "plain", "headers": {"Authorization": "Bearer x"}, "n": 1},
    )

    [line] = _lines(stream)
    assert token not in json.dumps(line)
    assert line["message"] == f"calling with {REDACTED}"
    assert line["github_token"] == REDACTED
    assert line["headers"] == {"Authorization": REDACTED}
    assert line["n"] == 1


def test_exceptions_and_stacks_are_rendered_and_redacted(
    capture: tuple[logging.Logger, io.StringIO],
) -> None:
    """An exception trace is attached as a redacted string."""
    logger, stream = capture
    secret = "sk-ant-" + "k" * 30

    logger.error("failed", exc_info=RuntimeError(secret), stack_info=True)

    [line] = _lines(stream)
    assert "RuntimeError" in str(line["exception"])
    assert secret not in str(line["exception"])
    assert "stack" in line


def test_unserializable_extras_fall_back_to_str(
    capture: tuple[logging.Logger, io.StringIO],
) -> None:
    """An `extra` value JSON cannot encode is written as its string form."""
    logger, stream = capture

    logger.info("set", extra={"labels": {"a"}})

    [line] = _lines(stream)
    assert line["labels"] == "{'a'}"


def test_active_span_supplies_trace_and_span_ids(
    capture: tuple[logging.Logger, io.StringIO],
) -> None:
    """Inside a recording span, lines carry its trace and span ids."""
    logger, stream = capture
    exporter = InMemorySpanExporter()
    configure_tracing("test", exporter, batch=False)

    with traced("work", sme_id="project:1") as span:
        logger.info("inside")

    [line] = _lines(stream)
    context = span.get_span_context()
    assert line["trace_id"] == f"{context.trace_id:032x}"
    assert line["span_id"] == f"{context.span_id:016x}"
    assert line["sme_id"] == "project:1"


def test_bound_trace_id_wins_over_the_active_span(
    capture: tuple[logging.Logger, io.StringIO],
) -> None:
    """An explicitly bound `trace_id` is not overwritten by the span's."""
    logger, stream = capture
    configure_tracing("test", InMemorySpanExporter(), batch=False)

    with traced("work"), log_context(trace_id="f" * 32):
        logger.info("inside")

    [line] = _lines(stream)
    assert line["trace_id"] == "f" * 32


def test_configure_logging_installs_one_json_handler_on_root() -> None:
    """Repeated calls replace the JSON handler and leave other handlers in place."""
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    other = logging.NullHandler()
    root.addHandler(other)
    stream = io.StringIO()
    try:
        configure_logging("DEBUG")
        handler = configure_logging(logging.DEBUG, stream=stream)
        logging.getLogger("omnissiah.tests.root").debug("hello")

        json_handlers = [h for h in root.handlers if isinstance(h.formatter, JsonFormatter)]
        assert json_handlers == [handler]
        assert other in root.handlers
        assert root.level == logging.DEBUG
        assert json.loads(stream.getvalue().splitlines()[-1])["message"] == "hello"
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)


def test_formatter_masks_values_registered_on_its_redactor() -> None:
    """A secret registered after setup is masked in messages, extras and exceptions."""
    stream = io.StringIO()
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    try:
        handler = configure_logging(stream=stream, redactor=Redactor())
        formatter = handler.formatter
        assert isinstance(formatter, JsonFormatter)
        formatter.redactor.add("minted-at-runtime")
        logging.getLogger("omnissiah.tests.known").warning(
            "got minted-at-runtime", extra={"note": "minted-at-runtime"}
        )
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)

    assert "minted-at-runtime" not in stream.getvalue()
    [line] = _lines(stream)
    assert line["message"] == f"got {REDACTED}"
    assert line["note"] == REDACTED


def test_configure_logging_holds_httpx_and_httpcore_at_warning() -> None:
    """Request-line logs from httpx and httpcore are dropped while Omnissiah logs at DEBUG."""
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    quiet = [logging.getLogger(name) for name in ("httpx", "httpcore")]
    saved_quiet = [logger.level for logger in quiet]
    stream = io.StringIO()
    try:
        configure_logging(logging.DEBUG, stream=stream)
        transport = httpx.MockTransport(lambda _: httpx.Response(200))
        with httpx.Client(transport=transport) as client:
            client.get("https://example.test/hook?token=secret-in-url")
        for logger in quiet:
            logger.debug("quiet debug")
            logger.info("quiet info")
        logging.getLogger("httpcore.http11").debug("quiet child debug")
        logging.getLogger("httpx").warning("loud warning")
        logging.getLogger("omnissiah.tests.httpx").debug("own debug")
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)
        for logger, level in zip(quiet, saved_quiet, strict=True):
            logger.setLevel(level)

    assert "secret-in-url" not in stream.getvalue()
    assert [(line["logger"], line["message"]) for line in _lines(stream)] == [
        ("httpx", "loud warning"),
        ("omnissiah.tests.httpx", "own debug"),
    ]
