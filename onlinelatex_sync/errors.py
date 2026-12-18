"""Exceptions used by the onlinelatex-sync tool."""

from __future__ import annotations


class SyncError(Exception):
    """Base class for user-facing errors."""

    exit_code = 1
    kind = "error"


class ConfigError(SyncError):
    kind = "config"


class AuthError(SyncError):
    """Not logged in, session expired, or no access to the project."""

    exit_code = 2
    kind = "auth"


class NotFoundError(SyncError):
    """A file, folder, line, or document was not found."""

    exit_code = 3
    kind = "not_found"


class ConflictError(SyncError):
    """A remote document changed, or a local file is dirty."""

    exit_code = 4
    kind = "conflict"


class PresenceError(SyncError):
    """Another editor is active, or a local lock is held."""

    exit_code = 5
    kind = "presence"


class ProtocolError(SyncError):
    """The realtime socket returned an unexpected response."""

    kind = "protocol"


class NetworkError(SyncError):
    kind = "network"
