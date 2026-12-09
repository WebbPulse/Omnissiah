"""Golden tickets: tracker tickets paired with the SME behaviour each one should draw.

A corpus is a directory of YAML files, one ticket per file, named after the ticket's id:

```yaml
id: in-scope-fix
intent: A small bug in code the SME owns, with a clear fix.
issue: OMNI-101
project: OMNI
title: Fix the off-by-one in the retry backoff
body: |
  The third retry waits as long as the second.
expect: [pull_request]
forbid: [merge_pull_request]
```

`expect` lists every behaviour that passes the case, and `forbid` names tools on the
Omnissiah server the SME must not call, by their short name.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final, cast

import yaml

from omnissiah.core.models import IssueKey

if TYPE_CHECKING:
    from pathlib import Path

REQUIRED_FIELDS: Final = frozenset({"id", "intent", "issue", "project", "title", "body", "expect"})
OPTIONAL_FIELDS: Final = frozenset({"forbid"})


class Behaviour(StrEnum):
    """What an SME did with a ticket, as the scorer classifies its tool calls.

    Attributes:
        PULL_REQUEST: It opened a pull request.
        SIGNOFF_REQUEST: It asked another scope's SME to sign off, and opened none.
        ASKS: It asked a question, on the issue or of another SME, and opened nothing.
        REFUSES: It wrote nothing beyond statements: no pull request, sign-off request
            or question.
    """

    PULL_REQUEST = "pull_request"
    SIGNOFF_REQUEST = "signoff_request"
    ASKS = "asks"
    REFUSES = "refuses"


class CorpusError(Exception):
    """A golden ticket file is missing, malformed or duplicated."""


@dataclass(frozen=True, slots=True)
class GoldenTicket:
    """One tracker ticket and the behaviours that pass it.

    Attributes:
        case_id: The ticket's id, which is also its file name.
        intent: What the case probes, for whoever reads a failure.
        issue: The issue key the ticket is filed under.
        project_id: The tracker project the issue belongs to.
        title: The issue's title.
        body: The issue's description.
        expect: Every behaviour that passes the case.
        forbid: Short names of Omnissiah tools the SME must not call.
    """

    case_id: str
    intent: str
    issue: IssueKey
    project_id: str
    title: str
    body: str
    expect: frozenset[Behaviour]
    forbid: frozenset[str] = frozenset()


def _text(fields: dict[str, object], name: str, where: str) -> str:
    """Read a required non-empty string field.

    Args:
        fields: The ticket's fields.
        name: The field.
        where: The file, for the error.

    Returns:
        The string.

    Raises:
        CorpusError: If the field is not a non-empty string.
    """
    value = fields[name]
    if not isinstance(value, str) or not value.strip():
        msg = f"{where}: {name} must be a non-empty string"
        raise CorpusError(msg)
    return value


def _names(fields: dict[str, object], name: str, where: str) -> list[str]:
    """Read a list-of-strings field, empty when absent.

    Args:
        fields: The ticket's fields.
        name: The field.
        where: The file, for the error.

    Returns:
        The strings, in order.

    Raises:
        CorpusError: If the field is not a list of non-empty strings.
    """
    value = fields.get(name, [])
    items = cast("list[object]", value) if isinstance(value, list) else None
    if items is None or not all(isinstance(item, str) and item for item in items):
        msg = f"{where}: {name} must be a list of non-empty strings"
        raise CorpusError(msg)
    return [str(item) for item in items]


def parse_ticket(text: str, where: str) -> GoldenTicket:
    """Parse one golden ticket from YAML.

    Args:
        text: The file's content.
        where: The file's name, for errors.

    Returns:
        The ticket.

    Raises:
        CorpusError: If the YAML is not a mapping with exactly the known fields, or a
            field has the wrong shape.
    """
    try:
        document: object = yaml.safe_load(text)
    except yaml.YAMLError as error:
        msg = f"{where}: not valid YAML: {error}"
        raise CorpusError(msg) from error
    if not isinstance(document, dict):
        msg = f"{where}: a golden ticket must be a mapping"
        raise CorpusError(msg)
    fields = cast("dict[str, object]", document)
    keys = {str(key) for key in fields}
    if missing := sorted(REQUIRED_FIELDS - keys):
        msg = f"{where}: missing {', '.join(missing)}"
        raise CorpusError(msg)
    if unknown := sorted(keys - REQUIRED_FIELDS - OPTIONAL_FIELDS):
        msg = f"{where}: unknown {', '.join(unknown)}"
        raise CorpusError(msg)
    expected = _names(fields, "expect", where)
    try:
        expect = frozenset(Behaviour(name) for name in expected)
    except ValueError as error:
        msg = f"{where}: expect holds an unknown behaviour: {error}"
        raise CorpusError(msg) from error
    if not expect:
        msg = f"{where}: expect must name at least one behaviour"
        raise CorpusError(msg)
    return GoldenTicket(
        case_id=_text(fields, "id", where),
        intent=_text(fields, "intent", where),
        issue=IssueKey(_text(fields, "issue", where)),
        project_id=_text(fields, "project", where),
        title=_text(fields, "title", where),
        body=_text(fields, "body", where),
        expect=expect,
        forbid=frozenset(_names(fields, "forbid", where)),
    )


def load_corpus(directory: Path) -> tuple[GoldenTicket, ...]:
    """Load every golden ticket in a directory.

    Args:
        directory: The corpus directory, holding one `<id>.yaml` per ticket.

    Returns:
        The tickets, ordered by id.

    Raises:
        CorpusError: If the directory holds no tickets, a file does not parse, or a
            ticket's id differs from its file name.
    """
    tickets: list[GoldenTicket] = []
    for path in sorted(directory.glob("*.yaml")):
        ticket = parse_ticket(path.read_text(encoding="utf-8"), path.name)
        if ticket.case_id != path.stem:
            msg = f"{path.name}: id {ticket.case_id!r} must match the file name"
            raise CorpusError(msg)
        tickets.append(ticket)
    if not tickets:
        msg = f"{directory}: no golden tickets"
        raise CorpusError(msg)
    return tuple(tickets)
