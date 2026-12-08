"""Smoke tests for core import boundaries and the CLI stubs."""

import ast
from pathlib import Path

import pytest
from typer.testing import CliRunner

import omnissiah.core
from omnissiah.cli import app

CORE = Path(omnissiah.core.__file__).parent
FORBIDDEN = ("omnissiah.adapters", "omnissiah.local", "omnissiah.cloud", "omnissiah.cli")


def _imported_modules(path: Path) -> set[str]:
    """Collect the modules a Python file imports.

    Args:
        path: The Python file to parse.

    Returns:
        The names from its `import` statements and the module names from its `from`
        imports, as written. A `from . import` with no module name is skipped.
    """
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_core_imports_nothing_environment_specific() -> None:
    """Core modules import nothing from adapters, deployment modes, the CLI or the SDK."""
    offenders = {
        f"{path.name}: {name}"
        for path in CORE.rglob("*.py")
        for name in _imported_modules(path)
        if name.startswith(FORBIDDEN) or name.startswith("claude_agent_sdk")
    }
    assert offenders == set()


def test_cli_help_lists_commands() -> None:
    """The CLI help lists every command."""
    result = CliRunner().invoke(app, ["--help"])
    assert result.exit_code == 0
    for command in ("up", "status", "wake", "attach", "logs"):
        assert command in result.output


@pytest.mark.parametrize(
    "args",
    [["up"], ["status"], ["wake", "sme"], ["attach", "sme"], ["logs", "sme"]],
)
def test_cli_stubs_exit_nonzero(args: list[str]) -> None:
    """Every stub command exits non-zero and says it is not implemented."""
    result = CliRunner().invoke(app, args)
    assert result.exit_code != 0
    assert "not implemented" in result.output
