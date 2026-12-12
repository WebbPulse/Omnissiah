"""The `omnissiah constraints` command group: list, add and lift the hub's cross-area constraints.

Constraints live in the local data directory (`omnissiah.local.constraint_store`), where the
workspace hub SME records them and every merge is judged against them. Anyone may list
them; only the owner or a designated writer of the ownership config may add or lift one,
and every attempt is recorded in the audit trail with who made it.
"""

from __future__ import annotations

import asyncio
import getpass
import os
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
from pydantic import ValidationError

from omnissiah.cli.config import CONFIG_OPTION_HELP
from omnissiah.core.ownership import Principal, PrincipalKind
from omnissiah.local.config import ConfigError, load_config
from omnissiah.local.constraint_service import (
    ConstraintRefusedError,
    ConstraintService,
    NewConstraint,
)
from omnissiah.tools.constraints import parse_until

if TYPE_CHECKING:
    from collections.abc import Coroutine

    from omnissiah.local.constraint_service import ConstraintView

constraints_app = typer.Typer(name="constraints", no_args_is_help=True, add_completion=False)

CONSTRAINTS_HELP = (
    "List, add and lift the hub's cross-area constraints, such as a freeze on a branch, "
    "that every merge is judged against."
)
LIST_HELP = "List the constraints that hold now; --all includes lifted and expired ones."
ADD_HELP = (
    "Record a constraint: a release_freeze stops merges into a branch of --repo, or every "
    "branch, until it is lifted or --until passes; a same_release ties the --member pull "
    "requests so they ship in one release. Only the ownership config's owner or a "
    "designated writer may."
)
KIND_HELP = "The kind of constraint: release_freeze or same_release."
MEMBER_HELP = "For a same_release, a pull request as owner/name#N; give it twice or more."
LIFT_HELP = "Lift a constraint so it no longer blocks merges. Only the owner or a writer may."
AS_HELP = "The person acting, as named in the ownership config. The OS user by default."
UNTIL_HELP = "When the freeze ends on its own, as ISO 8601 with an offset."

ConfigOption = Annotated[Path | None, typer.Option("--config", "-c", help=CONFIG_OPTION_HELP)]
AsOption = Annotated[str | None, typer.Option("--as", help=AS_HELP)]


def _fail(message: str) -> typer.Exit:
    """Print an error and build the exit to raise.

    Args:
        message: The error.

    Returns:
        An exit with code 1.
    """
    typer.echo(f"error: {message}", err=True)
    return typer.Exit(code=1)


def _service(config: Path | None, name: str | None) -> ConstraintService:
    """Open the constraint service as a person, over the configured data directory.

    Args:
        config: The config file, if not the default.
        name: The `--as` value, or None for the OS user.

    Returns:
        The service.

    Raises:
        typer.Exit: With exit code 1 if the config is invalid.
    """
    try:
        loaded = load_config(config, os.environ)
    except ConfigError as error:
        raise _fail("; ".join(error.problems)) from None
    principal = Principal(name or getpass.getuser(), PrincipalKind.PERSON)
    return ConstraintService(loaded.data_dir, principal)


def _run[T](call: Coroutine[None, None, T]) -> T:
    """Run one service call, exiting on a refused or invalid write.

    Args:
        call: The service call.

    Returns:
        What the call returns.

    Raises:
        typer.Exit: With exit code 1 if the write is refused or invalid, or names an
            unknown constraint.
    """
    try:
        return asyncio.run(call)
    except (ConstraintRefusedError, ValueError) as error:
        raise _fail(str(error)) from None
    except KeyError as error:
        message = f"there is no constraint {error.args[0]}"
        raise _fail(message) from None


def _describe(view: ConstraintView) -> str:
    """Render one constraint as a line.

    Args:
        view: The constraint.

    Returns:
        Its id, state, what it constrains, who recorded it and why.
    """
    if view.kind == "release_freeze":
        target = f"freeze {view.repo}@{view.branch or '*'}"
        if view.until is not None:
            target += f" until {view.until.isoformat()}"
    elif view.kind == "same_release":
        target = f"same release {', '.join(view.members)}"
    else:
        target = f"unreadable ({view.detail})"
    state = "active" if view.active else "inactive"
    return f"{view.id} [{state}] {target} by {view.created_by}: {view.reason}"


def _new(values: dict[str, object]) -> NewConstraint:
    """Build a new constraint from the command's values.

    Args:
        values: The constraint's fields.

    Returns:
        The constraint.

    Raises:
        typer.Exit: With exit code 1 if the fields are invalid.
    """
    try:
        return NewConstraint.model_validate(values)
    except ValidationError as error:
        raise _fail("; ".join(issue["msg"] for issue in error.errors())) from None


@constraints_app.command(name="list", help=LIST_HELP)
def list_command(
    config: ConfigOption = None,
    *,
    everything: Annotated[
        bool, typer.Option("--all", help="Include lifted and expired constraints.")
    ] = False,
) -> None:
    """List the constraints.

    Args:
        config: The config file, if not the default.
        everything: Whether to include lifted and expired ones.
    """
    view = _run(_service(config, None).constraints())
    for item in view.constraints:
        if everything or item.active:
            typer.echo(_describe(item))


@constraints_app.command(name="add", help=ADD_HELP)
def add_command(  # noqa: PLR0913
    kind: Annotated[str, typer.Argument(help=KIND_HELP)],
    *,
    reason: Annotated[str, typer.Option("--reason", help="Why the constraint holds.")],
    repo: Annotated[
        str | None, typer.Option("--repo", help="For a freeze, the repository as owner/name.")
    ] = None,
    branch: Annotated[
        str | None,
        typer.Option("--branch", help="For a freeze, the branch; every branch when omitted."),
    ] = None,
    until: Annotated[str | None, typer.Option("--until", help=UNTIL_HELP)] = None,
    members: Annotated[list[str] | None, typer.Option("--member", help=MEMBER_HELP)] = None,
    config: ConfigOption = None,
    as_: AsOption = None,
) -> None:
    """Record a constraint.

    Args:
        kind: `release_freeze` or `same_release`.
        reason: Why it holds.
        repo: For a freeze, the repository.
        branch: For a freeze, the branch, or None for every branch.
        until: For a freeze, when it ends, or None to hold until lifted.
        members: For a same-release tie, the pull requests.
        config: The config file, if not the default.
        as_: The person acting, if not the OS user.
    """
    try:
        end = None if until is None else parse_until(until)
    except ValueError as error:
        raise _fail(str(error)) from None
    new = _new(
        {
            "kind": kind,
            "reason": reason,
            "repo": repo,
            "branch": branch,
            "until": end,
            "members": tuple(members or ()),
        }
    )
    typer.echo(_describe(_run(_service(config, as_).add(new))))


@constraints_app.command(name="lift", help=LIFT_HELP)
def lift_command(
    constraint_id: Annotated[str, typer.Argument(help="The constraint's id.")],
    config: ConfigOption = None,
    as_: AsOption = None,
) -> None:
    """Lift a constraint.

    Args:
        constraint_id: The constraint.
        config: The config file, if not the default.
        as_: The person acting, if not the OS user.
    """
    typer.echo(_describe(_run(_service(config, as_).lift(constraint_id))))
