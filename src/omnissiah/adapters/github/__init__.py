"""GitHub adapter: App authentication, the GitHub `Forge`, and git work as the App."""

from omnissiah.adapters.github._payload import GitHubApiError
from omnissiah.adapters.github.auth import (
    AppNotInstalledError,
    FilePrivateKey,
    GitHubAppAuth,
    GitHubAuthError,
    InstallationToken,
    PermissionLevel,
    PrivateKeySource,
    RepoRef,
)
from omnissiah.adapters.github.forge import GitHubForge, ReviewEvent
from omnissiah.adapters.github.git import (
    GitCommandError,
    GitIdentity,
    GitWorkspace,
    NothingToCommitError,
    TokenSource,
)

__all__ = [
    "AppNotInstalledError",
    "FilePrivateKey",
    "GitCommandError",
    "GitHubApiError",
    "GitHubAppAuth",
    "GitHubAuthError",
    "GitHubForge",
    "GitIdentity",
    "GitWorkspace",
    "InstallationToken",
    "NothingToCommitError",
    "PermissionLevel",
    "PrivateKeySource",
    "RepoRef",
    "ReviewEvent",
    "TokenSource",
]
