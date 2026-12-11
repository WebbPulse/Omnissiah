"""Assert that the self-installable `omnissiah` wheel carries no WebbPulse or SaaS-layer code.

The hosted SaaS layer lives in the `omnissiah-saas` workspace member and may depend on
WebbPulse packages. The `omnissiah` wheel must not: neither its files, nor its declared
requirements, nor the dependency set the lockfile resolves for it. CI builds the wheel and
exports that set, then runs:

    uv run python -m scripts.core_wheel_boundary dist/omnissiah-*.whl requirements.txt

Findings print one per line, and the exit status is 1 when anything was found.
"""

from __future__ import annotations

import argparse
import re
import sys
import zipfile
from email.parser import HeaderParser
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

FORBIDDEN_DISTRIBUTIONS: Final = frozenset({"webbpulse", "omnissiah-saas"})
"""Distributions the core may not require, each also forbidding its `name-*` relatives."""

FORBIDDEN_TOP_LEVEL: Final = frozenset({"webbpulse", "omnissiah_saas"})
"""Import packages the core wheel may not ship."""

_NAME: Final = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")


def normalize(name: str) -> str:
    """Normalize a distribution name as PEP 503 does.

    Args:
        name: A distribution name as written.

    Returns:
        The name lowercased, with each run of `-`, `_` and `.` folded to one `-`.
    """
    return re.sub(r"[-_.]+", "-", name).lower()


def is_forbidden(name: str) -> bool:
    """Tell whether a distribution belongs to WebbPulse or the SaaS layer.

    Args:
        name: A distribution name, normalized or not.

    Returns:
        True when the name is a forbidden distribution or starts with one and a `-`.
    """
    normalized = normalize(name)
    return any(
        normalized == forbidden or normalized.startswith(f"{forbidden}-")
        for forbidden in FORBIDDEN_DISTRIBUTIONS
    )


def requirement_name(requirement: str) -> str | None:
    """Read the distribution name at the start of a requirement line.

    Args:
        requirement: A PEP 508 requirement or a line of a requirements file.

    Returns:
        The distribution name, or None when the line names no distribution.
    """
    match = _NAME.match(requirement.strip())
    return match.group(0) if match is not None else None


def wheel_findings(wheel: Path) -> Iterator[str]:
    """Find forbidden files and declared requirements in a built wheel.

    Args:
        wheel: The path to the `.whl` file.

    Yields:
        One message per forbidden top-level package or `Requires-Dist` entry.
    """
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        top_level = sorted({PurePosixPath(name).parts[0] for name in names})
        for package in top_level:
            if package in FORBIDDEN_TOP_LEVEL:
                yield f"{wheel.name}: ships forbidden package {package}"
        metadata_names = [name for name in names if name.endswith(".dist-info/METADATA")]
        for metadata_name in metadata_names:
            headers = HeaderParser().parsestr(archive.read(metadata_name).decode("utf-8"))
            for requirement in headers.get_all("Requires-Dist") or []:
                name = requirement_name(requirement)
                if name is not None and is_forbidden(name):
                    yield f"{wheel.name}: requires forbidden distribution {name}"


def requirements_findings(requirements: Path) -> Iterator[str]:
    """Find forbidden distributions in a resolved requirements file.

    Args:
        requirements: A file written by `uv export`, one pinned distribution per entry.

    Yields:
        One message per forbidden distribution the file pins.
    """
    for number, line in enumerate(requirements.read_text(encoding="utf-8").splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "-")):
            continue
        name = requirement_name(stripped)
        if name is not None and is_forbidden(name):
            yield f"{requirements.name}:{number}: resolves forbidden distribution {name}"


def main(argv: Sequence[str] | None = None) -> int:
    """Check a built core wheel and its resolved dependency set.

    Args:
        argv: The command-line arguments, without the program name.

    Returns:
        0 when the wheel and its dependency set are clean, otherwise 1.
    """
    parser = argparse.ArgumentParser(
        description="Fail when the omnissiah wheel carries WebbPulse or SaaS-layer code."
    )
    parser.add_argument("wheel", type=Path, help="The built omnissiah wheel.")
    parser.add_argument(
        "requirements", type=Path, help="The wheel's resolved set, exported by `uv export`."
    )
    arguments = parser.parse_args(argv)
    wheel: Path = arguments.wheel
    requirements: Path = arguments.requirements
    findings = [*wheel_findings(wheel), *requirements_findings(requirements)]
    for finding in findings:
        sys.stdout.write(f"{finding}\n")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
