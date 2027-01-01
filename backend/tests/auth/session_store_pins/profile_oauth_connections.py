"""Pins of the session-store ratchet: the connections of an account on a host profile.

See ``tests/auth/session_store_pins/__init__.py`` for the six tables of
``TABLES`` and ``ACCESS_TREATMENT``. A file is listed in ``FILES`` by the
change that adds it (#3414).
"""

from __future__ import annotations

FILES: frozenset[str] = frozenset(
    {"api/routes/profile_oauth_connections.py", "services/oauth_connections.py"}
)

PINNED: dict[tuple[str, str], int] = {}

READERS: dict[tuple[str, str, str], tuple[int, str]] = {}

RENEWING_READS: dict[tuple[str, str], int] = {}

HOST_PROFILE_CALLS: dict[tuple[str, str, str], int] = {
    (
        "api/routes/profile_oauth_connections.py",
        "list_oauth_connections",
        "list_connections",
    ): 1,
    ("api/routes/profile_oauth_connections.py", "end_oauth_connection", "revoke_grant"): 1,
    # The log line.
    ("api/routes/profile_oauth_connections.py", "end_oauth_connection", "info"): 1,
}

PROFILE_COMPARISONS: dict[tuple[str, str, str], int] = {}

ACCESS_WRITES: dict[tuple[str, str], int] = {}

ACCESS_TREATMENT: dict[tuple[str, str, str], str] = {}
