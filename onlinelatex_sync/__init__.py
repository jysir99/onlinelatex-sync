"""onlinelatex-sync: edit and synchronise OnlineLaTeX/Overleaf projects."""

__version__ = "1.0.0"

from .errors import (  # noqa: F401
    AuthError,
    ConfigError,
    ConflictError,
    NetworkError,
    NotFoundError,
    PresenceError,
    ProtocolError,
    SyncError,
)
