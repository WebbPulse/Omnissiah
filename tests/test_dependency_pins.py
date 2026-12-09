"""The dependency-pins rules, exercised against fixture repositories in tmp_path."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from scripts import dependency_pins

DIGEST = "sha256:" + "a" * 64
HASH = "sha256:" + "b" * 64
SHA = "3d3c42e5aac5ba805825da76410c181273ba90b1"
TODAY = "2026-12-08"
NO_FINDINGS: set[tuple[str, int, str]] = set()

LOCKED_PYPROJECT = """\
[project]
name = "service"
version = "0.1.0"
dependencies = ["fastapi"]
"""

HASHED_UV_LOCK = f"""\
version = 1

[[package]]
name = "fastapi"
version = "0.115.0"
source = {{ registry = "https://pypi.org/simple" }}
sdist = {{ url = "https://example.invalid/fastapi.tar.gz", hash = "{HASH}" }}
wheels = [{{ url = "https://example.invalid/fastapi.whl", hash = "{HASH}" }}]

[[package]]
name = "service"
version = "0.1.0"
source = {{ editable = "." }}
"""

UNHASHED_UV_LOCK = """\
version = 1

[[package]]
name = "fastapi"
version = "0.115.0"
source = { registry = "https://pypi.org/simple" }
"""

PACKAGE_JSON = '{"name": "web", "dependencies": {"react": "^19.0.0"}}\n'

PACKAGE_LOCK = """\
{
  "name": "web",
  "lockfileVersion": 3,
  "packages": {
    "": {"name": "web"},
    "node_modules/react": {
      "version": "19.0.0",
      "resolved": "https://registry.npmjs.org/react/-/react-19.0.0.tgz",
      "integrity": "sha512-abc"
    }
  }
}
"""

PROVIDER_LOCK = """\
provider "registry.terraform.io/hashicorp/aws" {
  version     = "6.0.0"
  constraints = "~> 6.0"
  hashes = [
    "h1:one=",
    "h1:two=",
    "h1:three=",
    "zh:0000000000000000000000000000000000000000000000000000000000000000",
  ]
}
"""

SINGLE_PLATFORM_LOCK = """\
provider "registry.terraform.io/hashicorp/aws" {
  version = "6.0.0"
  hashes = [
    "h1:one=",
    "zh:0000000000000000000000000000000000000000000000000000000000000000",
  ]
}
"""

TERRAFORM_ROOT = """\
terraform {
  backend "s3" {}
}

provider "aws" {
  region = "us-west-2"
}
"""


def workflow(run: str) -> str:
    """Wrap a shell script in a minimal workflow step.

    Args:
        run: The step's `run:` script, one line.

    Returns:
        The workflow text.

    """
    return f"""\
name: CI
on:
  pull_request:
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: {run}
"""


def make_repo(root: Path, files: dict[str, str]) -> Path:
    """Create a git repository holding the given files, all tracked.

    Args:
        root: Where to create the repository.
        files: File contents keyed by repository-relative path.

    Returns:
        The repository root.

    """
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)  # noqa: S607
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)  # noqa: S607
    return root


def run(root: Path, capsys: pytest.CaptureFixture[str], *extra: str) -> tuple[int, list[str]]:
    """Run the checker's entrypoint against a repository.

    Args:
        root: The repository root.
        capsys: pytest's output capture.
        *extra: Further command line arguments.

    Returns:
        The exit status and the printed finding lines, summary excluded.

    """
    status = dependency_pins.main(["--repo-root", str(root), "--today", TODAY, *extra])
    lines = capsys.readouterr().out.splitlines()
    return status, [line for line in lines if not line.startswith("Checked ")]


def rules(lines: list[str]) -> set[tuple[str, int, str]]:
    """Reduce finding lines to their path, line and rule.

    Args:
        lines: Finding lines as `path:line: rule: message`.

    Returns:
        The set of (path, line, rule) triples.

    """
    triples: set[tuple[str, int, str]] = set()
    for line in lines:
        path, number, rule, _ = line.split(":", 3)
        triples.add((path, int(number), rule.strip()))
    return triples


@pytest.fixture(autouse=True)
def plain_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """Print findings as plain lines, even when the suite itself runs in Actions.

    Args:
        monkeypatch: pytest's environment patcher.

    """
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)


def test_empty_repository_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A repository with nothing to install has nothing to report."""
    root = make_repo(tmp_path, {"README.md": "hello\n"})
    assert run(root, capsys) == (0, [])


@pytest.mark.parametrize(
    "script",
    [
        "uv sync --locked",
        "uv sync --frozen --all-groups",
        "uv run --frozen pytest",
        "pip install --require-hashes -r requirements.txt",
        "uv pip install --require-hashes -r requirements.txt",
        "pip install --no-deps --require-hashes -r requirements.txt .",
        "npm ci",
        "npm ci --no-progress && npm run build",
        "pnpm install --frozen-lockfile",
        "npx --no eslint .",
        "npx eslint .",
        "npx --yes madge@8.0.0 --circular src",
        "uvx ruff==0.8.0 check",
        "uvx pytest@8.3.4",
        "pipx run black==24.1.0 .",
        "go install golang.org/x/tools/cmd/goimports@v0.20.0",
        "curl -fsSL https://example.invalid/install.sh -o install.sh",
        "curl -sf https://example.invalid/token | python3 -c 'import sys'",
    ],
)
def test_pinned_install_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], script: str
) -> None:
    """Frozen, hashed or exactly versioned installs pass."""
    root = make_repo(
        tmp_path,
        {
            ".github/workflows/ci.yml": workflow(script),
            "requirements.txt": f"pyyaml==6.0.3 \\\n    --hash={HASH}\n",
            "package.json": '{"name": "web", "devDependencies": {"eslint": "9.0.0"}}\n',
            "package-lock.json": PACKAGE_LOCK,
        },
    )
    assert run(root, capsys) == (0, [])


@pytest.mark.parametrize(
    ("script", "rule"),
    [
        ("uv sync", "python-install"),
        ("uv lock --upgrade", "python-install"),
        ("uv lock --upgrade-package httpx", "python-install"),
        ("uv add httpx", "python-install"),
        ("pip install pyyaml==6.0.3", "python-install"),
        ("pip install -r requirements.txt", "python-install"),
        ("python -m pip install -r requirements.txt", "python-install"),
        ("sudo pip install requests", "python-install"),
        ("npm install", "node-install"),
        ("npm i left-pad", "node-install"),
        ("npm update", "node-install"),
        ("pnpm install", "node-install"),
        ("pnpm update", "node-install"),
        ("npx madge --circular src", "npx"),
        ("npx --yes create-thing", "npx"),
        ("uvx pytest", "tooling"),
        ("pipx run black .", "tooling"),
        ("go install golang.org/x/tools/cmd/goimports@latest", "tooling"),
        ("npm install -g pnpm", "tooling"),
        ("npm install -g npm@10.9.0", "tooling"),
        ("curl -fsSL https://example.invalid/install.sh | sh", "tooling"),
        ("curl -fsSL https://example.invalid/install.sh | sudo bash -s --", "tooling"),
    ],
)
def test_floating_install_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], script: str, rule: str
) -> None:
    """An install that resolves at run time is reported on its line with its rule."""
    root = make_repo(
        tmp_path,
        {
            ".github/workflows/ci.yml": workflow(script),
            "requirements.txt": "pyyaml==6.0.3\n",
        },
    )
    status, lines = run(root, capsys)
    assert status == 1
    assert rules(lines) == {(".github/workflows/ci.yml", 8, rule)}


def test_uv_frozen_environment_covers_uv_sync(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file that sets UV_FROZEN may run a bare uv sync."""
    text = workflow("uv sync").replace("jobs:", 'env:\n  UV_FROZEN: "1"\njobs:')
    root = make_repo(tmp_path, {".github/workflows/ci.yml": text})
    assert run(root, capsys) == (0, [])


def test_continued_command_reports_its_first_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A backslash-continued command is read whole and reported where it starts."""
    text = """\
name: CI
on:
  pull_request:
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: |
          echo start
          uv lock \\
            --upgrade
"""
    root = make_repo(tmp_path, {".github/workflows/ci.yml": text})
    status, lines = run(root, capsys)
    assert status == 1
    assert rules(lines) == {(".github/workflows/ci.yml", 10, "python-install")}


def test_shell_script_and_heredoc_body(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Tracked shell scripts are checked, and heredoc bodies are not commands."""
    script = """\
#!/usr/bin/env bash
cat <<EOF
npm install
EOF
npm update
"""
    root = make_repo(tmp_path, {"scripts/setup.sh": script})
    status, lines = run(root, capsys)
    assert status == 1
    assert rules(lines) == {("scripts/setup.sh", 5, "node-install")}


def test_python_project_needs_hashed_lock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A pyproject needs a uv.lock whose registry packages carry hashes."""
    missing = make_repo(tmp_path / "missing", {"pyproject.toml": LOCKED_PYPROJECT})
    status, lines = run(missing, capsys)
    assert status == 1
    assert {rule for _, _, rule in rules(lines)} == {"python-lock"}

    unhashed = make_repo(
        tmp_path / "unhashed",
        {"pyproject.toml": LOCKED_PYPROJECT, "uv.lock": UNHASHED_UV_LOCK},
    )
    status, lines = run(unhashed, capsys)
    assert status == 1
    assert {(path, rule) for path, _, rule in rules(lines)} == {("uv.lock", "python-lock")}

    hashed = make_repo(
        tmp_path / "hashed",
        {"pyproject.toml": LOCKED_PYPROJECT, "uv.lock": HASHED_UV_LOCK},
    )
    assert run(hashed, capsys) == (0, [])


def test_workspace_member_is_covered_by_root_lock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A uv workspace member uses the lock in a parent directory."""
    root = make_repo(
        tmp_path,
        {
            "pyproject.toml": LOCKED_PYPROJECT,
            "uv.lock": HASHED_UV_LOCK,
            "packages/member/pyproject.toml": LOCKED_PYPROJECT,
        },
    )
    assert run(root, capsys) == (0, [])


def test_node_project_needs_integrity_lock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A package.json needs a lockfile whose entries carry integrity."""
    missing = make_repo(tmp_path / "missing", {"package.json": PACKAGE_JSON})
    status, lines = run(missing, capsys)
    assert status == 1
    assert {rule for _, _, rule in rules(lines)} == {"node-lock"}

    no_integrity = PACKAGE_LOCK.replace(',\n      "integrity": "sha512-abc"', "")
    unhashed = make_repo(
        tmp_path / "unhashed",
        {"package.json": PACKAGE_JSON, "package-lock.json": no_integrity},
    )
    status, lines = run(unhashed, capsys)
    assert status == 1
    assert {(path, rule) for path, _, rule in rules(lines)} == {("package-lock.json", "node-lock")}

    locked = make_repo(
        tmp_path / "locked",
        {"package.json": PACKAGE_JSON, "package-lock.json": PACKAGE_LOCK},
    )
    assert run(locked, capsys) == (0, [])


def test_pnpm_lock_entries_need_integrity(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A pnpm resolution without integrity is reported; one with it passes."""
    lock = """\
lockfileVersion: '9.0'
packages:
  react@19.0.0:
    resolution: {integrity: sha512-abc}
  left-pad@1.0.0:
    resolution: {tarball: https://example.invalid/left-pad.tgz}
"""
    root = make_repo(tmp_path, {"package.json": PACKAGE_JSON, "pnpm-lock.yaml": lock})
    status, lines = run(root, capsys)
    assert status == 1
    assert {(path, rule) for path, _, rule in rules(lines)} == {("pnpm-lock.yaml", "node-lock")}


@pytest.mark.parametrize(
    ("dockerfile", "expected"),
    [
        (f"FROM python:3.13-slim@{DIGEST}\nRUN echo hi\n", NO_FINDINGS),
        (
            f"FROM python:3.13-slim@{DIGEST} AS build\nFROM build\nFROM scratch\n",
            NO_FINDINGS,
        ),
        (f"ARG BASE=python:3.13@{DIGEST}\nFROM ${{BASE}}\n", NO_FINDINGS),
        ("FROM python:3.13-slim\n", {("Dockerfile", 1, "image-digest")}),
        ("ARG BASE\nFROM ${BASE}\n", {("Dockerfile", 2, "image-digest")}),
        (
            f"FROM python:3.13@{DIGEST}\nRUN pip install requests\n",
            {("Dockerfile", 2, "python-install")},
        ),
        (
            (
                f"FROM python:3.13@{DIGEST}\nRUN --mount=type=cache,target=/root/.cache "
                "\\\n"
                "    uv lock --upgrade\n"
            ),
            {("Dockerfile", 2, "python-install")},
        ),
        (
            f'FROM node:22@{DIGEST}\nRUN ["npm", "install"]\n',
            {("Dockerfile", 2, "node-install")},
        ),
    ],
)
def test_dockerfile(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    dockerfile: str,
    expected: set[tuple[str, int, str]],
) -> None:
    """Base images need digests, and RUN instructions follow the install rules."""
    root = make_repo(tmp_path, {"Dockerfile": dockerfile})
    status, lines = run(root, capsys)
    assert rules(lines) == expected
    assert status == (1 if expected else 0)


def test_workflow_and_compose_images(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Container, service, compose and image-input images need digests."""
    text = f"""\
name: CI
on:
  workflow_call:
    inputs:
      dynamodb-image:
        type: string
        default: "amazon/dynamodb-local:latest"
      pinned-image:
        type: string
        default: "amazon/dynamodb-local:3.3.2@{DIGEST}"
      warm-base-image:
        type: boolean
        default: true
jobs:
  build:
    runs-on: ubuntu-latest
    container: node:22
    services:
      db:
        image: postgres:17@{DIGEST}
      cache:
        image: ${{{{ inputs.dynamodb-image }}}}
    steps:
      - run: echo hi
"""
    compose = f"""\
services:
  db:
    image: amazon/dynamodb-local:latest
  store:
    image: minio/minio@{DIGEST}
"""
    root = make_repo(
        tmp_path,
        {".github/workflows/ci.yml": text, "docker-compose.yml": compose},
    )
    status, lines = run(root, capsys)
    assert status == 1
    assert rules(lines) == {
        (".github/workflows/ci.yml", 7, "image-digest"),
        (".github/workflows/ci.yml", 17, "image-digest"),
        ("docker-compose.yml", 3, "image-digest"),
    }


def test_composite_action_steps_are_checked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A composite action's run steps follow the install rules."""
    action = """\
name: Setup
runs:
  using: composite
  steps:
    - shell: bash
      run: npm update
"""
    root = make_repo(tmp_path, {"actions/setup/action.yml": action})
    status, lines = run(root, capsys)
    assert status == 1
    assert rules(lines) == {("actions/setup/action.yml", 6, "node-install")}


def test_terraform_root_needs_three_platform_lock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A root module needs a lock with three h1 hashes and a zh hash per provider."""
    missing = make_repo(tmp_path / "missing", {"infra/main.tf": TERRAFORM_ROOT})
    status, lines = run(missing, capsys)
    assert status == 1
    assert {(path, rule) for path, _, rule in rules(lines)} == {("infra/main.tf", "terraform-lock")}

    single = make_repo(
        tmp_path / "single",
        {
            "infra/main.tf": TERRAFORM_ROOT,
            "infra/.terraform.lock.hcl": SINGLE_PLATFORM_LOCK,
        },
    )
    status, lines = run(single, capsys)
    assert status == 1
    assert {(path, rule) for path, _, rule in rules(lines)} == {
        ("infra/.terraform.lock.hcl", "terraform-lock")
    }

    locked = make_repo(
        tmp_path / "locked",
        {"infra/main.tf": TERRAFORM_ROOT, "infra/.terraform.lock.hcl": PROVIDER_LOCK},
    )
    assert run(locked, capsys) == (0, [])


def test_child_module_needs_no_lock(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A reusable module without provider configuration is not a root."""
    module = 'variable "name" {\n  type        = string\n  description = "Name."\n}\n'
    root = make_repo(tmp_path, {"modules/thing/main.tf": module})
    assert run(root, capsys) == (0, [])


@pytest.mark.parametrize(
    ("block", "failing"),
    [
        ('source  = "terraform-aws-modules/vpc/aws"\n  version = "5.1.0"', False),
        ('source  = "terraform-aws-modules/vpc/aws"\n  version = "~> 5.1"', True),
        ('source = "terraform-aws-modules/vpc/aws"', True),
        ('source = "../modules/vpc"', False),
        ('source = "git::https://github.com/org/mod.git?ref=v1.2.3"', False),
        (f'source = "git::https://github.com/org/mod.git?ref={SHA}"', False),
        ('source = "git::https://github.com/org/mod.git?ref=main"', True),
        ('source = "git::https://github.com/org/mod.git"', True),
        ('source = "https://example.invalid/mod.zip"', True),
    ],
)
def test_terraform_module_sources(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], block: str, *, failing: bool
) -> None:
    """Registry modules need an exact version and git modules a tag or SHA ref."""
    text = f'module "thing" {{\n  {block}\n}}\n'
    root = make_repo(tmp_path, {"modules/stack/main.tf": text})
    status, lines = run(root, capsys)
    expected: set[tuple[str, int, str]] = (
        {("modules/stack/main.tf", 1, "terraform-module")} if failing else set()
    )
    assert rules(lines) == expected
    assert status == (1 if failing else 0)


@pytest.mark.parametrize(
    ("image", "failing"),
    [
        (f"public.ecr.aws/docker/library/alpine:3.20@{DIGEST}", False),
        ("${var.image_uri}", False),
        ("${aws_ecr_repository.app.repository_url}@${var.digest}", False),
        ("public.ecr.aws/docker/library/alpine:3.20", True),
        ("${aws_ecr_repository.app.repository_url}:${var.tag}", True),
    ],
)
def test_terraform_image_literals(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], image: str, *, failing: bool
) -> None:
    """A Terraform image literal needs a digest; an interpolation is the caller's."""
    text = f'resource "aws_lambda_function" "app" {{\n  image_uri = "{image}"\n}}\n'
    root = make_repo(tmp_path, {"modules/app/main.tf": text})
    status, lines = run(root, capsys)
    expected: set[tuple[str, int, str]] = (
        {("modules/app/main.tf", 2, "image-digest")} if failing else set()
    )
    assert rules(lines) == expected
    assert status == (1 if failing else 0)


def test_go_module_needs_sum_and_readonly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A go.mod with requirements needs go.sum and some CI run with -mod=readonly."""
    go_mod = "module example.com/m\n\ngo 1.25\n\nrequire github.com/x/y v1.0.0\n"
    bare = make_repo(tmp_path / "bare", {"go.mod": go_mod})
    status, lines = run(bare, capsys)
    assert status == 1
    assert {rule for _, _, rule in rules(lines)} == {"go-sum", "go-readonly"}

    ci = workflow("go test ./...").replace("jobs:", "env:\n  GOFLAGS: -mod=readonly\njobs:")
    complete = make_repo(
        tmp_path / "complete",
        {
            "go.mod": go_mod,
            "go.sum": "github.com/x/y v1.0.0 h1:abc=\n",
            ".github/workflows/ci.yml": ci,
        },
    )
    assert run(complete, capsys) == (0, [])


def allowlisted_repo(root: Path, entry: str) -> Path:
    """Create a repository with one floating install and the given allowlist entry.

    Args:
        root: Where to create the repository.
        entry: The body of one `[[allow]]` table.

    Returns:
        The repository root.

    """
    return make_repo(
        root,
        {
            ".github/workflows/ci.yml": workflow("npm update"),
            ".github/dependency-pins.toml": f"[[allow]]\n{entry}",
        },
    )


def test_allowlist_entry_suppresses_finding(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A current entry naming the rule, path and a ticket allows the finding."""
    entry = (
        'rule = "node-install"\npath = ".github/workflows/*.yml"\n'
        'contains = "npm update"\nticket = "STUP-1"\nexpires = 2027-01-31\n'
    )
    root = allowlisted_repo(tmp_path, entry)
    assert run(root, capsys) == (0, [])


def test_allowlist_entry_expires(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """An expired entry is itself a finding and allows nothing."""
    entry = (
        'rule = "node-install"\npath = ".github/workflows/ci.yml"\n'
        'ticket = "STUP-1"\nexpires = 2026-12-01\n'
    )
    root = allowlisted_repo(tmp_path, entry)
    status, lines = run(root, capsys)
    assert status == 1
    assert {(path, rule) for path, _, rule in rules(lines)} == {
        (".github/dependency-pins.toml", "allowlist"),
        (".github/workflows/ci.yml", "node-install"),
    }


@pytest.mark.parametrize(
    "entry",
    [
        'rule = "node-install"\npath = "*"\nexpires = 2027-01-31\n',
        ('rule = "node-install"\npath = "*"\nticket = "not a ticket"\nexpires = 2027-01-31\n'),
        'rule = "node-install"\npath = "*"\nticket = "STUP-1"\n',
        'rule = "no-such-rule"\npath = "*"\nticket = "STUP-1"\nexpires = 2027-01-31\n',
    ],
)
def test_invalid_allowlist_entry_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], entry: str
) -> None:
    """An entry missing its ticket or expiry, or naming no rule, is rejected."""
    root = allowlisted_repo(tmp_path, entry)
    status, lines = run(root, capsys)
    assert status == 1
    assert (".github/dependency-pins.toml", "allowlist") in {
        (path, rule) for path, _, rule in rules(lines)
    }


def test_unused_allowlist_entry_warns_without_failing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An entry that matches nothing is a warning, so it can be removed."""
    entry = 'rule = "npx"\npath = "*"\nticket = "STUP-1"\nexpires = 2027-01-31\n'
    root = make_repo(
        tmp_path,
        {
            ".github/workflows/ci.yml": workflow("npm ci"),
            ".github/dependency-pins.toml": f"[[allow]]\n{entry}",
        },
    )
    status, lines = run(root, capsys)
    assert status == 0
    assert len(lines) == 1
    assert "warning" in lines[0]
    assert "STUP-1" in lines[0]


def test_annotations_and_summary_in_actions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """In Actions, findings become error annotations and a step summary table."""
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    root = make_repo(tmp_path / "repo", {".github/workflows/ci.yml": workflow("npm update")})
    status, lines = run(root, capsys)
    assert status == 1
    assert lines[0].startswith(
        "::error file=.github/workflows/ci.yml,line=8,title=dependency-pins node-install::"
    )
    assert "node-install" in summary.read_text(encoding="utf-8")


def test_this_repository_passes() -> None:
    """The org repository's own files meet the standard they enforce."""
    root = Path(__file__).resolve().parents[2]
    assert dependency_pins.main(["--repo-root", str(root), "--today", TODAY]) == 0
