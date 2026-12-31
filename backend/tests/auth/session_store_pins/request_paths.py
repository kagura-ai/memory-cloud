"""Pins of the session-store ratchet: the per-request paths.

See ``tests/auth/session_store_pins/__init__.py`` for the six tables of
``TABLES`` and ``ACCESS_TREATMENT``.
"""

from __future__ import annotations

from tests.auth.session_store_pins.treatments import (
    BEHIND_REQUEST_DECISION,
    CONSTRUCTED,
    CONSTRUCTION,
    DECIDES,
    MCP,
    MIDDLEWARE,
    RENEWAL,
)

FILES: frozenset[str] = frozenset(
    {
        "api/middleware/session.py",
        "mcp_server/auth.py",
        "auth/dependencies.py",
        "auth/sign_in_policy.py",
        "services/invitation_service.py",
        "services/request_limits.py",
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
    # No verdict is needed: every session is admitted. The MCP reader also reads
    # this way when the middleware in front of it already allowed the session.
    ("api/middleware/session.py", "SessionMiddleware.dispatch"): 1,
    ("mcp_server/auth.py", "_verify_session_cookie"): 1,
}

HOST_PROFILE_CALLS: dict[tuple[str, str, str], int] = {
    # #3390: the per-request access decision of the REST API.
    ("api/middleware/session.py", "SessionMiddleware.dispatch", "request_profile_access"): 1,
    # #3390: the same decision on the MCP endpoint's cookie path.
    ("mcp_server/auth.py", "_verify_session_cookie", "request_profile_access"): 1,
    ("mcp_server/auth.py", "authenticate_mcp_request", "_verify_session_cookie"): 1,
    # #3408: an OAuth access token on the MCP endpoint, within the request's profile.
    ("mcp_server/auth.py", "authenticate_mcp_request", "_verify_oauth2_token"): 1,
    ("mcp_server/auth.py", "_verify_oauth2_token", "find_active_oauth_token"): 1,
    ("mcp_server/auth.py", "_verify_oauth2_token", "OAuthGrant"): 1,
    # #3417: what a request with such a token records about itself.
    ("mcp_server/auth.py", "authenticate_mcp_request", "ProfileCredential"): 1,
    # #3406: the registered scope of the token's client, read within the same profile.
    ("mcp_server/auth.py", "_verify_oauth2_token", "_registered_client_scope"): 1,
    ("mcp_server/auth.py", "_registered_client_scope", "load_registered_scope"): 1,
    # #3390: accepting an invitation needs access to the default profile.
    (
        "services/invitation_service.py",
        "InvitationService.accept_invitation",
        "require_profile_access",
    ): 1,
    # #3379: the REST bearer check judges the token's audience for the profile.
    ("auth/dependencies.py", "get_user_from_api_key_or_session", "verify_oauth_bearer_token"): 1,
    # The current workspace of a session of an additional profile (#3400).
    ("auth/dependencies.py", "_session_workspace_id", "owned_profile_workspace_id"): 1,
    # The same workspace, for the request limits of its plan.
    ("services/request_limits.py", "session_allowance", "owned_profile_workspace_id"): 1,
}

PROFILE_COMPARISONS: dict[tuple[str, str, str], int] = {
    ("api/middleware/session.py", "SessionMiddleware.dispatch", "get_session"): 2,
    ("api/middleware/session.py", "SessionMiddleware.dispatch", "renew_session"): 1,
    ("mcp_server/auth.py", "_verify_session_cookie", "get_session"): 2,
    ("mcp_server/auth.py", "_verify_session_cookie", "renew_session"): 1,
}

ACCESS_WRITES: dict[tuple[str, str], int] = {}

# (file, function, reader) -> how the reader is treated for host profile access.
ACCESS_TREATMENT: dict[tuple[str, str, str], str] = {
    # The read the per-request decision is taken on.
    ("api/middleware/session.py", "SessionMiddleware.dispatch", "get_session"): DECIDES,
    # Only for a session the decision did not hold and the sign-in policy admitted.
    ("api/middleware/session.py", "SessionMiddleware.dispatch", "renew_session"): (
        BEHIND_REQUEST_DECISION
    ),
    ("mcp_server/auth.py", "_verify_session_cookie", CONSTRUCTION): DECIDES,
    ("mcp_server/auth.py", "_verify_session_cookie", "get_session"): DECIDES,
    ("mcp_server/auth.py", "_verify_session_cookie", "renew_session"): BEHIND_REQUEST_DECISION,
}
