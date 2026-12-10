"""Tests for the import-linter contracts between the SaaS layer and omnissiah."""

import os
import shutil
import subprocess  # nosec B404
import sys
from pathlib import Path

import pytest

SAAS_ROOT = Path(__file__).resolve().parent.parent
LINT_IMPORTS = Path(sys.executable).parent / "lint-imports"


def _lint_imports(cwd: Path, python_path: Path | None = None) -> subprocess.CompletedProcess[str]:
    """Run import-linter against the contracts in a directory's `pyproject.toml`.

    Args:
        cwd: The directory holding the `pyproject.toml` to read contracts from.
        python_path: A directory to put first on the module search path, so fake
            `omnissiah` and `omnissiah_saas` packages there shadow the installed ones.

    Returns:
        The finished process, with its combined output in `stdout`.
    """
    env = dict(os.environ)
    if python_path is not None:
        env["PYTHONPATH"] = str(python_path)
    return subprocess.run(  # noqa: S603
        [str(LINT_IMPORTS), "--no-cache", "--no-logo", "pyproject.toml"],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _write(root: Path, relative: str, source: str) -> None:
    """Write a module into the fake tree, creating every enclosing package as needed.

    Args:
        root: The fake tree's root directory.
        relative: The module's path relative to the root.
        source: The module's source text.
    """
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    for package in path.relative_to(root).parents[:-1]:
        (root / package / "__init__.py").touch()
    path.write_text(source)


@pytest.fixture
def fake_tree(tmp_path: Path) -> Path:
    """Lay out fake `omnissiah` and `omnissiah_saas` packages beside the real contracts.

    Args:
        tmp_path: The pytest temporary directory.

    Returns:
        The directory holding `pyproject.toml` and both packages.
    """
    shutil.copy(SAAS_ROOT / "pyproject.toml", tmp_path / "pyproject.toml")
    _write(tmp_path, "omnissiah/adapters/github/_payload.py", "")
    _write(tmp_path, "omnissiah/adapters/github/forge.py", "from . import _payload\n")
    _write(tmp_path, "omnissiah/cloud/ingress.py", "import omnissiah.adapters.github._payload\n")
    _write(tmp_path, "omnissiah_saas/__init__.py", "")
    return tmp_path


def test_saas_package_keeps_every_contract() -> None:
    """The real SaaS package passes the import-boundary check."""
    result = _lint_imports(SAAS_ROOT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "0 broken" in result.stdout


def test_public_import_keeps_every_contract(fake_tree: Path) -> None:
    """The SaaS layer importing a public omnissiah module passes the check."""
    _write(fake_tree, "omnissiah_saas/hosting.py", "import omnissiah.adapters.github.forge\n")
    result = _lint_imports(fake_tree, fake_tree)
    assert result.returncode == 0, result.stdout + result.stderr


def test_private_import_breaks_the_public_interface(fake_tree: Path) -> None:
    """The SaaS layer importing a private omnissiah module fails the check."""
    private_import = "from omnissiah.adapters.github import _payload\n"
    _write(fake_tree, "omnissiah_saas/hosting.py", private_import)
    result = _lint_imports(fake_tree, fake_tree)
    assert result.returncode == 1
    assert "omnissiah_saas.hosting -> omnissiah.adapters.github._payload" in result.stdout


def test_core_importing_the_saas_layer_breaks_the_direction(fake_tree: Path) -> None:
    """The self-installable package importing the SaaS layer fails the check."""
    _write(fake_tree, "omnissiah/core/billing.py", "import omnissiah_saas\n")
    result = _lint_imports(fake_tree, fake_tree)
    assert result.returncode == 1
    assert "omnissiah is not allowed to import omnissiah_saas:" in result.stdout
