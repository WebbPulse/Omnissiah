"""Static rules on the Terraform root that `terraform test` cannot express.

`terraform test` asserts on the resources a plan holds, but cannot ask what resource
types a root declares. These tests read the `.tf` sources: the root declares no EC2 or
VPC resources, and every SQS queue it declares is encrypted at rest.
"""

import re
from pathlib import Path
from typing import Final

import pytest

TERRAFORM: Final = Path(__file__).parents[1] / "terraform"
RESOURCE: Final = re.compile(
    r'^resource\s+"(?P<type>[^"]+)"\s+"(?P<name>[^"]+)"\s*\{', re.MULTILINE
)
SSE_ON: Final = re.compile(r"^\s*sqs_managed_sse_enabled\s*=\s*true\s*$", re.MULTILINE)
KMS_KEY: Final = re.compile(r"^\s*kms_master_key_id\s*=", re.MULTILINE)
BANNED: Final = frozenset(
    {
        "aws_autoscaling_group",
        "aws_ec2_fleet",
        "aws_eip",
        "aws_instance",
        "aws_launch_configuration",
        "aws_launch_template",
        "aws_nat_gateway",
        "aws_spot_fleet_request",
        "aws_spot_instance_request",
        "aws_vpc",
    }
)


def resources(source: str) -> list[tuple[str, str, str]]:
    """Find the top-level resource blocks in Terraform source.

    Args:
        source: The contents of a `.tf` file.

    Returns:
        Each resource's type, name and body, the body without its outer braces.
    """
    found: list[tuple[str, str, str]] = []
    for match in RESOURCE.finditer(source):
        depth, end = 1, match.end()
        while depth and end < len(source):
            depth += {"{": 1, "}": -1}.get(source[end], 0)
            end += 1
        found.append((match["type"], match["name"], source[match.end() : end - 1]))
    return found


def unencrypted_queues(source: str) -> list[str]:
    """Name the SQS queues that turn on neither SQS-managed nor KMS encryption.

    Args:
        source: The contents of a `.tf` file.

    Returns:
        The `aws_sqs_queue` names without encryption.
    """
    return [
        name
        for kind, name, body in resources(source)
        if kind == "aws_sqs_queue" and not (SSE_ON.search(body) or KMS_KEY.search(body))
    ]


def _root() -> str:
    """Read every `.tf` file of the root, tests excluded.

    Returns:
        The files' contents, joined.
    """
    files = sorted(TERRAFORM.glob("*.tf"))
    assert files, f"no Terraform files in {TERRAFORM}"
    return "\n".join(path.read_text(encoding="utf-8") for path in files)


def test_the_root_declares_no_ec2_or_vpc() -> None:
    """Compute is serverless: no instance, fleet, launch template, VPC or NAT."""
    declared = {kind for kind, _, _ in resources(_root())}
    assert declared, "the resource scan found nothing; the pattern is broken"
    assert not declared & BANNED


def test_every_queue_in_the_root_is_encrypted() -> None:
    """Every SQS queue the root declares is encrypted at rest."""
    assert unencrypted_queues(_root()) == []


@pytest.mark.parametrize(
    ("body", "unencrypted"),
    [
        ("", ["q"]),
        ("  sqs_managed_sse_enabled = false\n", ["q"]),
        ("  sqs_managed_sse_enabled = true\n", []),
        ('  kms_master_key_id = aws_kms_key.q.arn\n  tags = { a = "b" }\n', []),
        ("  redrive_policy = jsonencode({ maxReceiveCount = 3 })\n", ["q"]),
    ],
)
def test_queue_encryption_is_read_from_the_queue_block(body: str, unencrypted: list[str]) -> None:
    """Only the queue's own block counts, nested braces included."""
    source = (
        f'resource "aws_sqs_queue" "q" {{\n{body}}}\n\n'
        'resource "aws_sqs_queue" "other" {\n  sqs_managed_sse_enabled = true\n}\n'
    )
    assert unencrypted_queues(source) == unencrypted
