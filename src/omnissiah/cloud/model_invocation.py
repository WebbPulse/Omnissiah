"""The cloud switch that lets Omnissiah call a model, off unless explicitly turned on.

Cloud Bedrock stays wired but idle: an environment spends model tokens only when its
`OMNISSIAH_MODEL_INVOCATION_ENABLED` variable is exactly `true`, which Terraform sets from
`model_invocation_enabled`. Anything else, including an unset variable, keeps the router
from starting turns and the turn task from opening a model client.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from omnissiah.cloud.router.turns import UndeployedRuntime

if TYPE_CHECKING:
    from collections.abc import Mapping

    from omnissiah.cloud.router.turns import TurnStarter

MODEL_INVOCATION_ENV: Final = "OMNISSIAH_MODEL_INVOCATION_ENABLED"


def model_invocation_enabled(environ: Mapping[str, str]) -> bool:
    """Read whether this environment may call a model.

    Args:
        environ: The process environment.

    Returns:
        True only when `OMNISSIAH_MODEL_INVOCATION_ENABLED` is `true`, in any case.
    """
    return environ.get(MODEL_INVOCATION_ENV, "").strip().lower() == "true"


def gate_turns(starter: TurnStarter, environ: Mapping[str, str]) -> TurnStarter:
    """Start no turns unless this environment may call a model.

    Events still reach the agents' own queues, so a turn that starts once invocation is
    turned on drains everything that waited.

    Args:
        starter: The turn starter to use when invocation is enabled.
        environ: The process environment.

    Returns:
        The starter, or one that starts nothing.
    """
    if model_invocation_enabled(environ):
        return starter
    return UndeployedRuntime()
