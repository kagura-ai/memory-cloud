"""Pins of the session-store ratchet: every source file no other pin module lists.

See ``tests/auth/session_store_pins/__init__.py`` for the six tables.
"""

from __future__ import annotations

from tests.auth.session_store_pins.treatments import (
    CONSTRUCTED,
    CONSTRUCTION,
    LIFT,
    LIVENESS,
    STORE,
)

#: None: this module holds the rows of every file the other modules do not list.
FILES: frozenset[str] | None = None

PINNED: dict[tuple[str, str], int] = {}

READERS: dict[tuple[str, str, str], tuple[int, str]] = {
    ("api/main.py", "lifespan", CONSTRUCTION): (1, f"{CONSTRUCTED}: the middleware's store"),
    ("api/routes/mfa_settings.py", "enable_mfa", "mark_second_factor"): (1, LIFT),
    ("api/routes/oidc.py", "authorize.perform", "session_holds_user"): (2, LIVENESS),
    ("api/routes/oidc.py", "authorize.perform", "signed_in_at"): (1, LIVENESS),
    ("auth/oauth2_server.py", "browser_session_is_live", "session_holds_user"): (1, LIVENESS),
    ("auth/session.py", "SessionManager.proven_within", "proven_at"): (1, STORE),
    ("auth/session.py", "SessionManager.renew_session", "get_session"): (1, STORE),
    ("cli/reset_password.py", "_session_store_or_exit", CONSTRUCTION): (
        1,
        f"{CONSTRUCTED}: the recovery CLI",
    ),
}

RENEWING_READS: dict[tuple[str, str], int] = {
    # The renewal itself.
    ("auth/session.py", "SessionManager.renew_session"): 1,
}

HOST_PROFILE_CALLS: dict[tuple[str, str, str], int] = {
    ("mcp_server/transport.py", "mcp_asgi_app", "authenticate_mcp_request"): 1,
}

PROFILE_COMPARISONS: dict[tuple[str, str, str], int] = {
    ("auth/session.py", "SessionManager.renew_session", "get_session"): 1,
}

ACCESS_WRITES: dict[tuple[str, str], int] = {}
