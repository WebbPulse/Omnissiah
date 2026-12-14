"""GitHub adapter: App authentication, the GitHub `Forge`, git work and the event poller."""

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
    BranchInUseError,
    GitCommandError,
    GitIdentity,
    GitWorkspace,
    NothingToCommitError,
    TokenSource,
    UntrustedWorktreeError,
)
from omnissiah.adapters.github.normalize import ChangeKind, GitHubChange, change_events
from omnissiah.adapters.github.open_work import GitHubOpenPullRequests
from omnissiah.adapters.github.poller import (
    AreaRouter,
    GitHubPoller,
    IssueLookup,
    PollPolicy,
    Router,
    area_router,
    manifest_router,
)

__all__ = [
    "AppNotInstalledError",
    "AreaRouter",
    "BranchInUseError",
    "ChangeKind",
    "FilePrivateKey",
    "GitCommandError",
    "GitHubApiError",
    "GitHubAppAuth",
    "GitHubAuthError",
    "GitHubChange",
    "GitHubForge",
    "GitHubOpenPullRequests",
    "GitHubPoller",
    "GitIdentity",
    "GitWorkspace",
    "InstallationToken",
    "IssueLookup",
    "NothingToCommitError",
    "PermissionLevel",
    "PollPolicy",
    "PrivateKeySource",
    "RepoRef",
    "ReviewEvent",
    "Router",
    "TokenSource",
    "UntrustedWorktreeError",
    "area_router",
    "change_events",
    "manifest_router",
]
