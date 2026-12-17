"""Tests for reading a repository's CLAUDE.md files."""

from __future__ import annotations

from typing import TYPE_CHECKING

from omnissiah.core.prompt import ConventionsFile
from omnissiah.runtime.conventions import describe_conventions, read_repo_conventions

if TYPE_CHECKING:
    from pathlib import Path


def test_a_repository_without_claude_md_has_no_conventions(tmp_path: Path) -> None:
    """No CLAUDE.md file means no conventions."""
    assert read_repo_conventions(tmp_path) == ()


def test_a_missing_root_has_no_conventions(tmp_path: Path) -> None:
    """A root that does not exist yet, such as an unsynced clone, reads as none."""
    assert read_repo_conventions(tmp_path / "absent") == ()


def test_both_files_are_read_root_first(tmp_path: Path) -> None:
    """The root CLAUDE.md comes before `.claude/CLAUDE.md`, each with its size."""
    (tmp_path / "CLAUDE.md").write_text("Use uv.\n")
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "CLAUDE.md").write_text("No comments.\n")

    files = read_repo_conventions(tmp_path)

    assert files == (
        ConventionsFile("CLAUDE.md", "Use uv.\n", 8),
        ConventionsFile(".claude/CLAUDE.md", "No comments.\n", 13),
    )
    assert describe_conventions(tmp_path, files) == (
        f"{tmp_path / 'CLAUDE.md'} (8 bytes), {tmp_path / '.claude/CLAUDE.md'} (13 bytes)"
    )


def test_only_one_character_past_the_limit_is_read(tmp_path: Path) -> None:
    """A large file is read only far enough to show it exceeds the limit."""
    (tmp_path / "CLAUDE.md").write_text("x" * 100)

    [file] = read_repo_conventions(tmp_path, limit=10)

    assert file.text == "x" * 11
    assert file.size == 100


def test_symlinks_are_skipped(tmp_path: Path) -> None:
    """A CLAUDE.md that links elsewhere, or a linked `.claude`, is not read."""
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("token")
    (outside / "CLAUDE.md").write_text("token")
    (root / "CLAUDE.md").symlink_to(outside / "secret")
    (root / ".claude").symlink_to(outside)

    assert read_repo_conventions(root) == ()
