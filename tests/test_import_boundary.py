"""Tests for the import-linter contracts that fence the self-installable package."""

import os
import shutil
import subprocess  # nosec B404
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
LINT_IMPORTS = Path(sys.executable).parent / "lint-imports"
LAYERS = ("core", "adapters", "local", "cloud", "cli", "tools")


def _lint_imports(cwd: Path, python_path: Path | None = None) -> subprocess.CompletedProcess[str]:
    """Run import-linter against the contracts in a directory's `pyproject.toml`.

    Args:
        cwd: The directory holding the `pyproject.toml` to read contracts from.
        python_path: A directory to put first on the module search path, so a fake
            `omnissiah` package there shadows the installed one.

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


@pytest.fixture
def fake_tree(tmp_path: Path) -> Path:
    """Lay out a fake `omnissiah` package beside a copy of the real contracts.

    Args:
        tmp_path: The pytest temporary directory.

    Returns:
        The directory holding `pyproject.toml` and the `omnissiah` package.
    """
    shutil.copy(REPO_ROOT / "pyproject.toml", tmp_path / "pyproject.toml")
    package = tmp_path / "omnissiah"
    package.mkdir()
    (package / "__init__.py").write_text("")
    for layer in LAYERS:
        (package / layer).mkdir()
        (package / layer / "__init__.py").write_text("")
    return tmp_path


def _write(root: Path, relative: str, source: str) -> None:
    """Write a module into the fake tree, creating its parent package if needed.

    Args:
        root: The fake tree's root directory.
        relative: The module's path relative to the root.
        source: The module's source text.
    """
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    (path.parent / "__init__.py").touch()
    path.write_text(source)


def test_repository_keeps_every_contract() -> None:
    """The real source tree passes the import-boundary check."""
    result = _lint_imports(REPO_ROOT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "0 broken" in result.stdout


def test_clean_fake_tree_keeps_every_contract(fake_tree: Path) -> None:
    """A tree with no forbidden import passes, so a failure below is the import's doing."""
    result = _lint_imports(fake_tree, fake_tree)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("relative", "source", "forbidden"),
    [
        ("omnissiah/tools/hub.py", "import webbpulse\n", "webbpulse"),
        ("omnissiah/cli/run.py", "from webbpulse.config import Settings\n", "webbpulse"),
        ("omnissiah/core/billing.py", "import omnissiah_saas\n", "omnissiah_saas"),
        ("omnissiah/adapters/plans.py", "from omnissiah_saas import plans\n", "omnissiah_saas"),
        (
            "omnissiah/core/typed.py",
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import webbpulse\n",
            "webbpulse",
        ),
    ],
)
def test_direct_forbidden_import_breaks_the_boundary(
    fake_tree: Path, relative: str, source: str, forbidden: str
) -> None:
    """Any module under omnissiah importing webbpulse or the SaaS layer fails the check."""
    _write(fake_tree, relative, source)
    result = _lint_imports(fake_tree, fake_tree)
    assert result.returncode == 1
    assert f"omnissiah is not allowed to import {forbidden}:" in result.stdout


def test_indirect_layer_import_breaks_core_layering(fake_tree: Path) -> None:
    """Core reaching a deployment mode through another omnissiah module fails the check."""
    _write(fake_tree, "omnissiah/tools/bridge.py", "import omnissiah.cloud\n")
    _write(fake_tree, "omnissiah/core/uses_bridge.py", "import omnissiah.tools.bridge\n")
    result = _lint_imports(fake_tree, fake_tree)
    assert result.returncode == 1
    assert "omnissiah.core.uses_bridge -> omnissiah.tools.bridge" in result.stdout


def test_present_saas_package_is_still_forbidden(fake_tree: Path) -> None:
    """Once the SaaS package exists and imports webbpulse, omnissiah still may not import it."""
    _write(fake_tree, "omnissiah_saas/__init__.py", "import webbpulse\n")
    _write(fake_tree, "omnissiah/core/upsell.py", "import omnissiah_saas\n")
    result = _lint_imports(fake_tree, fake_tree)
    assert result.returncode == 1
    assert "omnissiah.core.upsell -> omnissiah_saas" in result.stdout


def test_core_layering_contract_still_holds(fake_tree: Path) -> None:
    """Core importing a deployment mode fails the core layering contract."""
    _write(fake_tree, "omnissiah/core/wiring.py", "import omnissiah.cloud\n")
    result = _lint_imports(fake_tree, fake_tree)
    assert result.returncode == 1
    assert "omnissiah.core.wiring -> omnissiah.cloud" in result.stdout
