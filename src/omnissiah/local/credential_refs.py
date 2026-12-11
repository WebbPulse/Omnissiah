"""Resolves the credential references a tool profile names, on the operator's machine.

A reference is either a variable in Omnissiah's own environment or a credential helper,
an argument vector run without a shell whose standard output is the value. A keychain
item, an SSO token or a password manager entry is reached through its own helper, such as
`security find-generic-password -w -s <item>` on macOS. The value is wrapped in a
`Secret` at once and never logged; a helper's standard error is discarded, since helpers
may print the value there too.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Final

from omnissiah.core.models import Secret
from omnissiah.core.tool_profiles import CredentialRefKind, ToolProfileError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from omnissiah.core.tool_profiles import CredentialRef

HELPER_TIMEOUT_SECONDS: Final = 30.0


class LocalCredentialSource:
    """A `CredentialSource` over the process environment and credential helpers."""

    def __init__(
        self, environ: Mapping[str, str], *, timeout: float = HELPER_TIMEOUT_SECONDS
    ) -> None:
        """Create the source.

        Args:
            environ: Omnissiah's own environment, normally `os.environ`.
            timeout: How long a credential helper may run, in seconds.
        """
        self._environ = environ
        self._timeout = timeout

    async def resolve(self, ref: CredentialRef) -> Secret:
        """Read one credential.

        Args:
            ref: The reference.

        Returns:
            The value, with surrounding white space removed.

        Raises:
            ToolProfileError: If the variable is unset or empty, or the helper fails,
                times out or prints nothing.
        """
        value = (
            self._environ.get(ref.source[0], "")
            if ref.kind is CredentialRefKind.ENV
            else await self._run(ref)
        ).strip()
        if not value:
            msg = f"credential {ref.label} resolved to nothing"
            raise ToolProfileError(msg)
        return Secret(value)

    async def _run(self, ref: CredentialRef) -> str:
        """Run a credential helper and read what it prints.

        Args:
            ref: A COMMAND reference.

        Returns:
            Its standard output.

        Raises:
            ToolProfileError: If it cannot start, exits non-zero or times out.
        """
        try:
            process = await asyncio.create_subprocess_exec(
                *ref.source,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError as error:
            msg = f"credential {ref.label} helper could not start: {type(error).__name__}"
            raise ToolProfileError(msg) from None
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), self._timeout)
        except TimeoutError:
            process.kill()
            await process.wait()
            msg = f"credential {ref.label} helper timed out"
            raise ToolProfileError(msg) from None
        if process.returncode != 0:
            msg = f"credential {ref.label} helper exited {process.returncode}"
            raise ToolProfileError(msg)
        return stdout.decode(errors="replace")
