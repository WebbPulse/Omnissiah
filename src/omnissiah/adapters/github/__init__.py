"""GitHub adapter: App authentication and, built on it, the GitHub `Forge`."""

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

__all__ = [
    "AppNotInstalledError",
    "FilePrivateKey",
    "GitHubApiError",
    "GitHubAppAuth",
    "GitHubAuthError",
    "InstallationToken",
    "PermissionLevel",
    "PrivateKeySource",
    "RepoRef",
]
