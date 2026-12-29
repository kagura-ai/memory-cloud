"""Pins of the session-store ratchet: the per-request paths.

See ``tests/auth/session_store_pins/__init__.py`` for the six tables of
``TABLES`` and ``ACCESS_TREATMENT``.
"""

from __future__ import annotations

from tests.auth.session_store_pins.treatments import (
    CONSTRUCTED,
    CONSTRUCTION,
    MCP,
    MIDDLEWARE,
    NOT_YET,
    RENEWAL,
)

FILES: frozenset[str] = frozenset(
    {
        "api/middleware/session.py",
        "mcp_server/auth.py",
        "auth/dependencies.py",
        "auth/sign_in_policy.py",
        "services/invitation_service.py",
    }
)

PINNED: dict[tuple[str, str], int] = {}

READERS: dict[tuple[str, str, str], tuple[int, str]] = {
    ("api/middleware/session.py", "SessionMiddleware.dispatch", "get_session"): (2, MIDDLEWARE),
    ("api/middleware/session.py", "SessionMiddleware.dispatch", "renew_session"): (1, RENEWAL),
    ("mcp_server/auth.py", "_verify_session_cookie", CONSTRUCTION): (1, f"{CONSTRUCTED}: {MCP}"),
    ("mcp_server/auth.py", "_verify_session_cookie", "get_session"): (2, MCP),
    ("mcp_server/auth.py", "_verify_session_cookie", "renew_session"): (1, RENEWAL),
}

# (file, function) -> ``get_session`` references that renew the lifetime.
RENEWING_READS: dict[tuple[str, str], int] = {
    # No verdict is needed: every session is admitted.
    ("api/middleware/session.py", "SessionMiddleware.dispatch"): 1,
    ("mcp_server/auth.py", "_verify_session_cookie"): 1,
}

HOST_PROFILE_CALLS: dict[tuple[str, str, str], int] = {
    ("mcp_server/auth.py", "authenticate_mcp_request", "_verify_session_cookie"): 1,
    # #3379: the REST bearer check judges the token's audience for the profile.
    ("auth/dependencies.py", "get_user_from_api_key_or_session", "verify_oauth_bearer_token"): 1,
}

PROFILE_COMPARISONS: dict[tuple[str, str, str], int] = {
    ("api/middleware/session.py", "SessionMiddleware.dispatch", "get_session"): 2,
    ("api/middleware/session.py", "SessionMiddleware.dispatch", "renew_session"): 1,
    ("mcp_server/auth.py", "_verify_session_cookie", "get_session"): 2,
    ("mcp_server/auth.py", "_verify_session_cookie", "renew_session"): 1,
}

ACCESS_WRITES: dict[tuple[str, str], int] = {}

# (file, function, reader) -> how the reader is treated for host profile access.
# Not stated yet: the change that wires these readers states each row.
ACCESS_TREATMENT: dict[tuple[str, str, str], str] = dict.fromkeys(READERS, NOT_YET)
