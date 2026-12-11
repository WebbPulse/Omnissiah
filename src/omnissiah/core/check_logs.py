"""Filtering a failed check's log down to the lines that explain the failure.

A CI job log runs to megabytes, so an SME never reads one whole. `filter_log` strips ANSI
colour codes and the timestamps GitHub Actions puts on every line, keeps each line that
looks like an error with a little context around it, and caps the result in lines and
characters. A log with no line that looks like an error yields its tail instead, where a
job's failure usually is.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

DEFAULT_MAX_LINES: Final = 120
DEFAULT_MAX_CHARS: Final = 12_000
DEFAULT_CONTEXT: Final = 2
MAX_LINE_CHARS: Final = 400

_ANSI: Final = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_TIMESTAMP: Final = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z ?")
_ERROR: Final = re.compile(
    r"##\[error\]|\berror\b|\bfailed\b|\bfailure\b|\bFAIL(?:ED)?\b|Traceback|"
    r"\bexception\b|\bassert(?:ion)?\b|exit code [1-9]|\bpanic\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class LogExcerpt:
    """The part of a log worth reading.

    Attributes:
        lines: The kept lines, in log order, with `...` where lines were skipped.
        total_lines: How many lines the whole log had.
        matched: Whether the lines were chosen because they look like errors, rather
            than taken from the log's tail.
        truncated: Whether the caps cut what was chosen.
    """

    lines: tuple[str, ...]
    total_lines: int
    matched: bool
    truncated: bool


def _clean(line: str) -> str:
    """Strip a log line's colour codes and timestamp, and cap its length.

    Args:
        line: The raw line.

    Returns:
        The cleaned line.
    """
    cleaned = _TIMESTAMP.sub("", _ANSI.sub("", line)).rstrip()
    if len(cleaned) > MAX_LINE_CHARS:
        return f"{cleaned[:MAX_LINE_CHARS]}..."
    return cleaned


def _chosen(lines: list[str], context: int) -> list[int] | None:
    """Pick the indexes of error lines and their context.

    Args:
        lines: The cleaned lines.
        context: How many lines to keep on each side of an error line.

    Returns:
        The indexes, sorted, or None when no line looks like an error.
    """
    hits = [index for index, line in enumerate(lines) if _ERROR.search(line)]
    if not hits:
        return None
    keep: set[int] = set()
    for hit in hits:
        keep.update(range(max(0, hit - context), min(len(lines), hit + context + 1)))
    return sorted(keep)


def filter_log(
    log: str,
    *,
    max_lines: int = DEFAULT_MAX_LINES,
    max_chars: int = DEFAULT_MAX_CHARS,
    context: int = DEFAULT_CONTEXT,
) -> LogExcerpt:
    """Cut a log down to its error lines and their context, within fixed bounds.

    When there are more error lines than fit, the last ones are kept, since a job's
    final errors are the ones that failed it.

    Args:
        log: The raw log.
        max_lines: The most lines to keep, gap markers included.
        max_chars: The most characters to keep, newlines included.
        context: How many lines to keep on each side of an error line.

    Returns:
        The excerpt.
    """
    lines = [_clean(line) for line in log.splitlines()]
    chosen = _chosen(lines, context)
    matched = chosen is not None
    indexes = chosen if chosen is not None else list(range(len(lines)))
    picked: list[str] = []
    previous: int | None = None
    for index in indexes:
        if previous is not None and index != previous + 1:
            picked.append("...")
        picked.append(lines[index])
        previous = index
    kept: list[str] = []
    size = 0
    for line in reversed(picked):
        if len(kept) >= max_lines or size + len(line) + 1 > max_chars:
            break
        kept.append(line)
        size += len(line) + 1
    kept.reverse()
    return LogExcerpt(
        lines=tuple(kept),
        total_lines=len(lines),
        matched=matched,
        truncated=len(kept) < len(picked),
    )
