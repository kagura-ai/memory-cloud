"""Pins of the session-store ratchet: OAuth routes, grant code, notices, Bearer check.

See ``tests/auth/session_store_pins/__init__.py`` for the six tables of
``TABLES`` and ``ACCESS_TREATMENT``. A file is listed in ``FILES`` by the
change that adds it (#3405).
"""

from __future__ import annotations

from tests.auth.session_store_pins.treatments import BEHIND_REQUEST_DECISION, LIVENESS

FILES: frozenset[str] = frozenset(
    {
        "api/routes/oauth.py",
        "auth/oauth2_server.py",
        "auth/oauth2_bearer.py",
        "auth/oauth_profile.py",
        "auth/oauth_client_profile.py",
        "services/oauth_grant_revocation.py",
        "services/security_notification_service.py",
    }
)

PINNED: dict[tuple[str, str], int] = {}

READERS: dict[tuple[str, str, str], tuple[int, str]] = {
    ("auth/oauth2_server.py", "browser_session_is_live", "session_holds_user"): (1, LIVENESS),
}

RENEWING_READS: dict[tuple[str, str], int] = {}

HOST_PROFILE_CALLS: dict[tuple[str, str, str], int] = {
    # --- the server and its grants (#3407)
    ("api/routes/oauth.py", "oauth_token", "to_thread"): 1,
    ("api/routes/oauth.py", "oauth_authorize_post", "to_thread"): 1,
    ("api/routes/oauth.py", "_run_oauth_sync", "create_authorization_server"): 1,
    ("api/routes/oauth.py", "device_confirm", "partial"): 1,
    ("auth/oauth2_server.py", "create_authorization_server", "OAuth2AuthorizationServer"): 1,
    ("auth/oauth2_server.py", "_refuse_refresh_without_profile_access", "profile_access_sync"): 1,
    # --- the client loader (#3406)
    ("auth/oauth2_server.py", "query_client", "load_client_sync"): 1,
    (
        "auth/oauth2_server.py",
        "OAuth2AuthorizationServer.__init__.query_client_func",
        "query_client",
    ): 1,
    ("api/routes/oauth.py", "_validate_authorize_redirect_uri", "load_client_sync"): 1,
    (
        "api/routes/oauth.py",
        "oauth_authorize_post._pre_check",
        "_validate_authorize_redirect_uri",
    ): 1,
    ("api/routes/oauth.py", "oauth_authorize_get._sync", "load_client_sync"): 1,
    ("api/routes/oauth.py", "_render_loopback_interstitial", "load_client_sync"): 1,
    ("api/routes/oauth.py", "device_authorize._sync", "load_client_sync"): 1,
    ("api/routes/oauth.py", "device_verify._sync", "load_client_sync"): 1,
    ("api/routes/oauth.py", "_authenticate_endpoint_client", "load_client_sync"): 1,
    ("api/routes/oauth.py", "get_oauth2_client._sync", "load_client_sync"): 1,
    ("api/routes/oauth.py", "update_oauth2_client._sync", "load_client_sync"): 1,
    ("api/routes/oauth.py", "hide_oauth2_client_secret._sync", "load_client_sync"): 1,
    ("api/routes/oauth.py", "regenerate_oauth2_client_secret._sync", "load_client_sync"): 1,
    ("api/routes/oauth.py", "delete_oauth2_client._sync", "load_client_sync"): 1,
    # --- the end of one grant (#3410)
    ("auth/oauth2_server.py", "end_grant", "revoke_grant_sync"): 1,
    ("auth/oauth2_server.py", "_end_reused_grant", "end_grant"): 1,
    ("api/routes/oauth.py", "oauth_revoke._sync", "end_grant"): 1,
    ("services/oauth_grant_revocation.py", "revoke_grant", "grant_end_statements"): 1,
    ("services/oauth_grant_revocation.py", "revoke_grant_sync", "grant_end_statements"): 1,
    # --- the authorize page and the notice of an approval (#3412)
    ("api/routes/oauth.py", "oauth_authorize_get._sync", "validate_authorization_parameters"): 1,
    ("api/routes/oauth.py", "oauth_authorize_post", "schedule_security_notification"): 1,
    (
        "services/security_notification_service.py",
        "schedule_security_notification",
        "_notice_kwargs",
    ): 1,
    # --- the token of a consent page (#3413)
    ("api/routes/oauth.py", "_consent_state", "ConsentState"): 1,
    ("api/routes/oauth.py", "oauth_authorize_post._pre_check", "load_client_sync"): 1,
    # --- the Bearer check (#3408)
    ("auth/oauth2_bearer.py", "verify_oauth_bearer_token", "find_active_oauth_token"): 1,
}

PROFILE_COMPARISONS: dict[tuple[str, str, str], int] = {}

ACCESS_WRITES: dict[tuple[str, str], int] = {}

ACCESS_TREATMENT: dict[tuple[str, str, str], str] = {
    # Asked for the session of the request that approves a client.
    ("auth/oauth2_server.py", "browser_session_is_live", "session_holds_user"): (
        BEHIND_REQUEST_DECISION
    ),
}
