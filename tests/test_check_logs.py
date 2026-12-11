"""Tests for filtering a failed check's log to a bounded excerpt."""

from __future__ import annotations

from omnissiah.core.check_logs import MAX_LINE_CHARS, filter_log


def test_keeps_error_lines_with_context_and_strips_noise() -> None:
    """ANSI codes and Actions timestamps go; error lines keep their neighbours."""
    log = "\n".join(
        [
            "2026-12-10T10:00:00.1234567Z setup",
            *[f"noise {n}" for n in range(20)],
            "before",
            "2026-12-10T10:00:01Z \x1b[31mFAILED tests/test_x.py::test_y\x1b[0m",
            "after",
            *[f"tail {n}" for n in range(20)],
        ]
    )

    excerpt = filter_log(log, context=1)

    assert excerpt.matched
    assert excerpt.lines == ("before", "FAILED tests/test_x.py::test_y", "after")
    assert excerpt.total_lines == 44
    assert not excerpt.truncated


def test_marks_gaps_between_error_regions() -> None:
    """Skipped stretches between kept lines are marked."""
    log = "\n".join(["error: one", "a", "b", "c", "d", "error: two"])

    assert filter_log(log, context=0).lines == ("error: one", "...", "error: two")


def test_falls_back_to_the_tail_without_error_lines() -> None:
    """A log with nothing that looks like an error yields its last lines."""
    log = "\n".join(f"line {n}" for n in range(500))

    excerpt = filter_log(log, max_lines=5)

    assert not excerpt.matched
    assert excerpt.truncated
    assert excerpt.lines == tuple(f"line {n}" for n in range(495, 500))


def test_output_is_bounded_in_lines_characters_and_line_length() -> None:
    """However large the log, the excerpt stays within its caps."""
    log = "\n".join(f"error {n} " + "x" * 2000 for n in range(10_000))

    excerpt = filter_log(log, max_lines=50, max_chars=3000)

    assert len(excerpt.lines) <= 50
    assert sum(len(line) + 1 for line in excerpt.lines) <= 3000
    assert all(len(line) <= MAX_LINE_CHARS + 3 for line in excerpt.lines)
    assert excerpt.truncated
    assert excerpt.lines[-1].startswith("error 9999")
