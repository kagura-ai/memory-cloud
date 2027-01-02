"""Pins of the session-store ratchet: every source file no other pin module lists.

See ``tests/auth/session_store_pins/__init__.py`` for the six tables of
``TABLES`` and ``ACCESS_TREATMENT``.
"""

from __future__ import annotations

from tests.auth.session_store_pins.treatments import (
    BEHIND_REQUEST_DECISION,
    CONSTRUCTED,
    CONSTRUCTION,
    DECIDES,
    EXEMPT_CONTAINER,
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
    # #3403: the MCP endpoint hands the request's profile to its Origin
    # check and to every lookup and creation of an MCP session.
    ("mcp_server/transport.py", "mcp_asgi_app", "_reject_disallowed_origin"): 1,
    ("mcp_server/transport.py", "_reject_disallowed_origin", "_allowed_origins"): 1,
    ("mcp_server/transport.py", "mcp_asgi_app", "_end_session"): 1,
    ("mcp_server/transport.py", "mcp_asgi_app", "_refuse_get_stream"): 1,
    ("mcp_server/transport.py", "mcp_asgi_app", "get_or_create_session"): 2,
    ("mcp_server/transport.py", "mcp_asgi_app", "get_owned_session"): 1,
    # #3419: the workspace such a request is confined to, asked on every request.
    ("mcp_server/transport.py", "mcp_asgi_app", "resolve_profile_connection"): 1,
    # #3428: the request limits of an additional profile; the default one builds none.
    ("mcp_server/transport.py", "mcp_asgi_app", "ProfileRequestLimits"): 1,
    ("mcp_server/profile_connection.py", "resolve_profile_connection", "profile_access"): 1,
    (
        "mcp_server/profile_connection.py",
        "resolve_profile_connection",
        "owned_profile_workspace_id",
    ): 1,
    (
        "mcp_server/profile_connection.py",
        "resolve_profile_connection",
        "profile_default_context_id",
    ): 1,
    # The context marked as the default one in the list of a web session.
    ("api/routes/contexts.py", "_contexts_of_profile", "profile_default_context_id"): 1,
    # #3405, #3420: each challenge names the metadata document of the request's profile.
    ("mcp_server/transport.py", "mcp_asgi_app", "_bearer_challenge"): 2,
    ("mcp_server/transport.py", "_dispatch_message", "_reject_insufficient_scope"): 1,
    ("mcp_server/transport.py", "_reject_insufficient_scope", "_bearer_challenge"): 1,
    ("mcp_server/transport.py", "mcp_asgi_app", "handle_stateless_post"): 1,
    ("mcp_server/transport_stateless.py", "handle_stateless_post", "_reject_insufficient_scope"): 1,
    ("mcp_server/transport.py", "_end_session", "get_owned_session"): 1,
    ("mcp_server/transport.py", "_refuse_get_stream", "get_owned_session"): 1,
    # #3403: the session records the profile it was opened on.
    ("mcp_server/session.py", "MCPSessionManager.get_or_create_session", "MCPSession"): 1,
    # #3427: the name the endpoint gives itself is the one of the request's profile.
    ("mcp_server/transport.py", "_dispatch_message", "_discover_result"): 1,
    ("mcp_server/transport_stateless.py", "handle_stateless_post", "_discover_result"): 1,
    ("mcp_server/transport_stateless.py", "handle_stateless_post", "_complete"): 3,
    ("mcp_server/transport_stateless.py", "handle_stateless_post", "_call_tool"): 1,
    ("mcp_server/transport_stateless.py", "_call_tool", "_complete"): 1,
    # #3427: the reset link is built on the profile the request came from.
    ("services/password_account_service.py", "process_reset_request", "request_reset"): 1,
    # #3402: a re-acceptance is recorded for the terms document of the request's profile.
    ("api/routes/me_terms.py", "accept_terms", "record"): 1,
}

PROFILE_COMPARISONS: dict[tuple[str, str, str], int] = {
    ("auth/session.py", "SessionManager.renew_session", "get_session"): 1,
}

ACCESS_WRITES: dict[tuple[str, str], int] = {}

# (file, function, reader) -> how the reader is treated for host profile access.
ACCESS_TREATMENT: dict[tuple[str, str, str], str] = {
    # The store the session middleware reads with.
    ("api/main.py", "lifespan", CONSTRUCTION): DECIDES,
    # A session-only route: the request was admitted before the handler runs.
    ("api/routes/mfa_settings.py", "enable_mfa", "mark_second_factor"): BEHIND_REQUEST_DECISION,
    # The identity is ``request.state.user`` of the same request.
    ("api/routes/oidc.py", "authorize.perform", "session_holds_user"): BEHIND_REQUEST_DECISION,
    ("api/routes/oidc.py", "authorize.perform", "signed_in_at"): BEHIND_REQUEST_DECISION,
    # The store's own methods: each caller has a row of its own.
    ("auth/session.py", "SessionManager.proven_within", "proven_at"): BEHIND_REQUEST_DECISION,
    ("auth/session.py", "SessionManager.renew_session", "get_session"): BEHIND_REQUEST_DECISION,
    # No request and no cookie: the recovery CLI ends sessions on every profile.
    ("cli/reset_password.py", "_session_store_or_exit", CONSTRUCTION): EXEMPT_CONTAINER,
}
