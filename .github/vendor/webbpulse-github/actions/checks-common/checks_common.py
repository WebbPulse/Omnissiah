"""Findings, the expiring allowlist and reporting shared by the repository checks.

`dependency-pins` and `standards` both scan a checked-out repository, excuse findings
through a checked-in TOML allowlist whose `[[allow]]` entries name a rule, a path glob,
a ticket and an expiry date, and print each remaining finding as a plain line or a
GitHub error annotation. This module holds that common machinery so the two checks
behave the same way.
"""

from __future__ import annotations

import datetime
import fnmatch
import os
import re
import subprocess
import tomllib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

TICKET = re.compile(r"[A-Z][A-Z0-9]*-\d+")
SUMMARY_ROW_LIMIT = 200


@dataclass(frozen=True)
class Finding[RuleT: str]:
    """One violation of a standard, located in a file.

    Attributes:
        path: The file, relative to the repository root, or empty when the finding
            concerns the pull request rather than a file.
        line: The 1-based line the violation sits on, or 0 for a whole file.
        rule: The rule it breaks, which an allowlist entry names to excuse it.
        message: What is wrong and how to fix it.

    """

    path: str
    line: int
    rule: RuleT
    message: str

    def render(self) -> str:
        """Format the finding as a plain `path:line: rule: message` line.

        Returns:
            The finding as one line of text.

        """
        if not self.path:
            return f"{self.rule}: {self.message}"
        return f"{self.path}:{self.line}: {self.rule}: {self.message}"

    def annotation(self, tool: str) -> str:
        """Format the finding as a GitHub Actions error annotation.

        Args:
            tool: The check's name, which prefixes the annotation title.

        Returns:
            The workflow command that annotates the line in the pull request.

        """
        location = f"file={self.path},line={max(self.line, 1)}," if self.path else ""
        return f"::error {location}title={tool} {self.rule}::{self.message}"


@dataclass(frozen=True)
class AllowEntry:
    """One exception from the allowlist.

    Attributes:
        rule: The rule the entry excuses.
        path: A glob matched against the finding's repository-relative path.
        contains: Text the finding's message must contain, or None to match any.
        ticket: The ticket that tracks removing the exception.
        expires: The last day the entry is honoured.
        line: The 1-based line of the entry in the allowlist file.

    """

    rule: str
    path: str
    contains: str | None
    ticket: str
    expires: datetime.date
    line: int

    def matches[RuleT: str](self, finding: Finding[RuleT]) -> bool:
        """Tell whether the entry excuses a finding.

        Args:
            finding: A finding from the checks.

        Returns:
            True when the rule, the path glob and the optional text all match.

        """
        return (
            finding.rule == self.rule
            and fnmatch.fnmatchcase(finding.path, self.path)
            and (self.contains is None or self.contains in finding.message)
        )


@dataclass(frozen=True)
class Allowlist[RuleT: str]:
    """The parsed allowlist file.

    Attributes:
        entries: The valid entries that have not expired.
        findings: Problems with the file itself: invalid or expired entries.
        document: The whole parsed TOML document, for checks that keep other tables
            in the same file.

    """

    entries: tuple[AllowEntry, ...]
    findings: tuple[Finding[RuleT], ...]
    document: Mapping[str, object] = field(default_factory=dict[str, object])


def parse_date(value: object) -> datetime.date | None:
    """Read an allowlist expiry, written as a TOML date or an ISO date string.

    Args:
        value: The raw `expires` value.

    Returns:
        The date, or None when it is missing or malformed.

    """
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    if isinstance(value, str):
        try:
            return datetime.date.fromisoformat(value)
        except ValueError:
            return None
    return None


def entry_problems(
    raw: Mapping[str, object],
    allowable: Collection[str],
    today: datetime.date,
    max_days: int | None,
) -> list[str]:
    """List what is wrong with one `[[allow]]` table, expiry aside.

    Args:
        raw: The entry as parsed from TOML.
        allowable: The rule names an entry may excuse.
        today: The date the expiry horizon is measured from.
        max_days: The furthest an expiry may lie after today, or None for no limit.

    Returns:
        One sentence per problem, empty when the entry is well formed.

    """
    problems: list[str] = []
    glob = raw.get("path")
    ticket = raw.get("ticket")
    contains = raw.get("contains")
    expires = parse_date(raw.get("expires"))
    if raw.get("rule") not in allowable:
        problems.append(f"`rule` must be one of {', '.join(sorted(allowable))}")
    if not isinstance(glob, str) or not glob:
        problems.append("`path` must be a glob of repository paths")
    if not isinstance(ticket, str) or not TICKET.fullmatch(ticket):
        problems.append(
            "`ticket` must name the ticket that removes the exception, e.g. PLAT-123"
        )
    if expires is None:
        problems.append("`expires` must be a date, e.g. 2027-01-31")
    elif max_days is not None and expires > today + datetime.timedelta(days=max_days):
        problems.append(
            f"`expires` must be at most {max_days} days out, on or before "
            f"{(today + datetime.timedelta(days=max_days)).isoformat()}"
        )
    if contains is not None and not isinstance(contains, str):
        problems.append("`contains` must be a string")
    return problems


def load_allowlist[RuleT: str](  # noqa: PLR0913
    root: Path,
    relative: str,
    today: datetime.date,
    *,
    allowable: Collection[str],
    allowlist_rule: RuleT,
    remedy: str,
    max_days: int | None = None,
) -> Allowlist[RuleT]:
    """Parse the allowlist, reporting invalid and expired entries as findings.

    Args:
        root: The repository root.
        relative: The allowlist path, relative to the root.
        today: The date expiry is judged against.
        allowable: The rule names an entry may excuse.
        allowlist_rule: The rule that findings about the allowlist itself carry.
        remedy: What to do instead of renewing an expired entry, e.g. "fix the pin".
        max_days: The furthest an expiry may lie after today, or None for no limit.

    Returns:
        The usable entries, the findings about the file itself, and the document.

    """
    path = root / relative
    if not path.is_file():
        return Allowlist(entries=(), findings=())
    text = path.read_text(encoding="utf-8")
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        return Allowlist(
            entries=(),
            findings=(
                Finding(
                    relative,
                    getattr(error, "lineno", 1) or 1,
                    allowlist_rule,
                    f"the allowlist is not valid TOML: {error}",
                ),
            ),
        )
    raw_entries = document.get("allow", [])
    entry_lines = [
        text.count("\n", 0, match.start()) + 1
        for match in re.finditer(r"^\s*\[\[allow\]\]", text, re.MULTILINE)
    ]
    entries: list[AllowEntry] = []
    findings: list[Finding[RuleT]] = []
    for index, raw in enumerate(raw_entries if isinstance(raw_entries, list) else []):
        line = entry_lines[index] if index < len(entry_lines) else 1
        if not isinstance(raw, dict):
            findings.append(
                Finding(
                    relative, line, allowlist_rule, "an [[allow]] entry must be a table"
                )
            )
            continue
        problems = entry_problems(raw, allowable, today, max_days)
        if problems:
            findings.append(
                Finding(relative, line, allowlist_rule, "; ".join(problems))
            )
            continue
        rule = str(raw["rule"])
        ticket = str(raw["ticket"])
        expires = parse_date(raw["expires"]) or today
        contains = raw.get("contains")
        if expires < today:
            findings.append(
                Finding(
                    relative,
                    line,
                    allowlist_rule,
                    f"the exception for {ticket} expired on {expires.isoformat()}; "
                    f"{remedy} or renew the entry with a new date",
                )
            )
            continue
        entries.append(
            AllowEntry(
                rule=rule,
                path=str(raw["path"]),
                contains=contains if isinstance(contains, str) else None,
                ticket=ticket,
                expires=expires,
                line=line,
            )
        )
    return Allowlist(
        entries=tuple(entries), findings=tuple(findings), document=document
    )


def discover(root: Path) -> list[PurePosixPath]:
    """List the tracked files of a git repository.

    Args:
        root: The repository root.

    Returns:
        The repository-relative paths, sorted.

    Raises:
        subprocess.CalledProcessError: When `git ls-files` fails.

    """
    listing = subprocess.run(
        ["git", "ls-files", "-z"],  # noqa: S607
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return sorted(PurePosixPath(entry) for entry in listing.split("\0") if entry)


@dataclass(frozen=True)
class Report:
    """How a check names itself in its output.

    Attributes:
        tool: The annotation title prefix, e.g. "dependency-pins".
        heading: The job summary heading, e.g. "Dependency pins".
        failing: The summary sentence after the count of failing findings.
        passing: The summary sentence when nothing failed.

    """

    tool: str
    heading: str
    failing: str
    passing: str


@dataclass(frozen=True)
class Outcome[RuleT: str]:
    """Findings after the allowlist has been applied.

    Attributes:
        failing: The findings that fail the check, allowlist problems first.
        allowed: The findings an allowlist entry excused, with the entry.
        unused: Allowlist entries that excused nothing.

    """

    failing: tuple[Finding[RuleT], ...]
    allowed: tuple[tuple[Finding[RuleT], AllowEntry], ...]
    unused: tuple[AllowEntry, ...]


def apply_allowlist[RuleT: str](
    findings: Sequence[Finding[RuleT]], allowlist: Allowlist[RuleT]
) -> Outcome[RuleT]:
    """Excuse the findings an allowlist entry matches.

    Args:
        findings: Every finding from the checks.
        allowlist: The parsed allowlist.

    Returns:
        The failing and allowed findings and the unused entries.

    """
    failing: list[Finding[RuleT]] = list(allowlist.findings)
    allowed: list[tuple[Finding[RuleT], AllowEntry]] = []
    used: set[int] = set()
    for finding in findings:
        entry = next(
            (entry for entry in allowlist.entries if entry.matches(finding)), None
        )
        if entry is None:
            failing.append(finding)
        else:
            allowed.append((finding, entry))
            used.add(entry.line)
    unused = tuple(entry for entry in allowlist.entries if entry.line not in used)
    return Outcome(failing=tuple(failing), allowed=tuple(allowed), unused=unused)


def write_summary[RuleT: str](
    destination: str, report: Report, outcome: Outcome[RuleT]
) -> None:
    """Append the result to the job summary.

    Args:
        destination: The `GITHUB_STEP_SUMMARY` file.
        report: How the check names itself.
        outcome: The findings after the allowlist was applied.

    """
    findings = outcome.failing
    lines = [f"## {report.heading}", ""]
    if findings:
        lines.append(f"**{len(findings)} finding(s)** {report.failing}")
    else:
        lines.append(report.passing)
    lines.append("")
    if findings:
        counts: dict[str, int] = {}
        for finding in findings:
            counts[finding.rule] = counts.get(finding.rule, 0) + 1
        lines += ["| Rule | Findings |", "| --- | --- |"]
        lines += [f"| `{rule}` | {count} |" for rule, count in sorted(counts.items())]
        lines += ["", "| Location | Rule | Problem |", "| --- | --- | --- |"]
        lines += [
            f"| `{finding.path or 'pull request'}:{finding.line}` | `{finding.rule}` | "
            f"{finding.message.replace('|', '\\|')} |"
            for finding in findings[:SUMMARY_ROW_LIMIT]
        ]
        if len(findings) > SUMMARY_ROW_LIMIT:
            lines.append(
                f"\n{len(findings) - SUMMARY_ROW_LIMIT} more are in the job log."
            )
        lines.append("")
    if outcome.allowed:
        lines += [
            "### Allowed by exception",
            "",
            "| Location | Rule | Ticket | Expires |",
            "| --- | --- | --- | --- |",
        ]
        lines += [
            f"| `{finding.path}:{finding.line}` | `{finding.rule}` | {entry.ticket} | "
            f"{entry.expires.isoformat()} |"
            for finding, entry in outcome.allowed
        ]
        lines.append("")
    if outcome.unused:
        lines += ["### Unused exceptions", ""]
        lines += [
            f"- line {entry.line}: {entry.ticket} (`{entry.rule}` on `{entry.path}`)"
            for entry in outcome.unused
        ]
        lines.append("")
    with Path(destination).open("a", encoding="utf-8") as summary:
        summary.write("\n".join(lines) + "\n")


def publish[RuleT: str](
    report: Report,
    findings: Sequence[Finding[RuleT]],
    allowlist: Allowlist[RuleT],
    allowlist_path: str,
    checked: str,
) -> int:
    """Apply the allowlist, print the result and write the job summary.

    Args:
        report: How the check names itself.
        findings: Every finding from the checks.
        allowlist: The parsed allowlist.
        allowlist_path: The allowlist path, relative to the repository root.
        checked: What was checked, for the closing line, e.g. "42 tracked files".

    Returns:
        0 when nothing failed, 1 otherwise.

    """
    outcome = apply_allowlist(findings, allowlist)
    annotate = os.environ.get("GITHUB_ACTIONS") == "true"
    for finding in outcome.failing:
        print(finding.annotation(report.tool) if annotate else finding.render())
    for entry in outcome.unused:
        message = f"the exception for {entry.ticket} matched nothing; remove it"
        if annotate:
            print(f"::warning file={allowlist_path},line={entry.line}::{message}")
        else:
            print(f"{allowlist_path}:{entry.line}: warning: {message}")
    print(
        f"Checked {checked}: {len(outcome.failing)} findings, "
        f"{len(outcome.allowed)} allowed by exception."
    )
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        write_summary(summary, report, outcome)
    return 1 if outcome.failing else 0
