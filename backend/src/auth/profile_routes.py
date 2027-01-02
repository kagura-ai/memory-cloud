"""The closed list of routes an additional host profile serves (#3425).

On the default profile every route is served. On an additional one a request
reaches a route only when its method and its path are listed here, and only on
the host of the origin the row names: the one the browser meets (``base_url``) or
the one that issues the tokens (``oauth_issuer``). Everything else is answered as
a path that does not exist, before the session store, a credential or the body is
read (``api.main.SessionMiddlewareWrapper``). A route added to the application is
closed on an additional profile until it gets a row.

The table is written out. The smaller sets the routes check themselves
(``auth.profile_surfaces``, ``auth.profile_route_scope``) are part of it.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Final, Literal

from auth.host_profile import request_host_is
from auth.oauth_profile import oauth_profile
from auth.profile_google import GOOGLE_CALLBACK_PATH, GOOGLE_LOGIN_PATH, profile_google_client
from auth.profile_route_scope import compiled_route
from config.host_profiles import DEFAULT_PROFILE_ID

#: Which origin of an additional profile serves a route; ``either`` is both of them.
RouteOrigin = Literal["browser", "issuer", "either"]

#: (method, path) -> the origin of the entry that serves it. Everything else is unknown there.
#: HEAD is a row of its own: only the MCP endpoint answers it.
PROFILE_ROUTES: Final[Mapping[tuple[str, str], RouteOrigin]] = MappingProxyType(
    {
        # The token endpoints and the documents a client discovers them with.
        ("POST", "/api/v1/oauth/token"): "issuer",
        ("POST", "/api/v1/oauth/revoke"): "issuer",
        ("POST", "/api/v1/oauth/introspect"): "issuer",
        ("GET", "/.well-known/oauth-protected-resource/mcp"): "issuer",
        ("GET", "/.well-known/oauth-protected-resource"): "issuer",
        ("GET", "/.well-known/openid-configuration"): "issuer",
        ("GET", "/.well-known/oauth-authorization-server"): "issuer",
        # The MCP endpoint.
        ("GET", "/mcp"): "issuer",
        ("HEAD", "/mcp"): "issuer",
        ("POST", "/mcp"): "issuer",
        ("DELETE", "/mcp"): "issuer",
        ("GET", "/mcp/"): "issuer",
        ("HEAD", "/mcp/"): "issuer",
        ("POST", "/mcp/"): "issuer",
        ("DELETE", "/mcp/"): "issuer",
        # The consent page and its submission.
        ("GET", "/api/v1/oauth/authorize"): "browser",
        ("POST", "/api/v1/oauth/authorize"): "browser",
        # Sign-in, sign-out and the identity of the session.
        ("GET", "/api/v1/auth/config"): "browser",
        ("GET", "/api/v1/auth/me"): "browser",
        ("GET", "/api/v1/auth/accounts"): "browser",
        ("POST", "/api/v1/auth/login"): "browser",
        ("POST", "/api/v1/auth/mfa/verify"): "browser",
        ("POST", "/api/v1/auth/logout"): "browser",
        # The Google sign-in, with a client of the profile only (see ``route_served``).
        ("GET", GOOGLE_LOGIN_PATH): "browser",
        ("GET", GOOGLE_CALLBACK_PATH): "browser",
        # Sign-up by e-mail.
        ("POST", "/api/v1/auth/signup/email/request"): "browser",
        ("POST", "/api/v1/auth/signup/email/preview"): "browser",
        ("POST", "/api/v1/auth/signup/email/complete"): "browser",
        # The first use of the profile by an existing account.
        ("POST", "/api/v1/auth/profile-start/preview"): "browser",
        ("POST", "/api/v1/auth/profile-start/confirm"): "browser",
        # A forgotten password.
        ("POST", "/api/v1/auth/password/reset-request"): "browser",
        ("POST", "/api/v1/auth/password/reset"): "browser",
        # The terms and the connections of the account.
        ("POST", "/api/v1/me/terms-acceptance"): "browser",
        ("GET", "/api/v1/me/oauth/connections"): "browser",
        # The person's own data in the workspace of the profile, to read only.
        ("GET", "/api/v1/contexts"): "browser",
        ("GET", "/api/v1/memory/list"): "browser",
        ("POST", "/api/v1/memory/reference"): "browser",
        ("GET", "/api/v1/workspace/usage/current"): "browser",
        # A constant answer, for a monitor of the host name.
        ("GET", "/health"): "either",
    }
)

#: The rows that exist only while the profile has a Google client.
_GOOGLE_PATHS: Final = frozenset({GOOGLE_LOGIN_PATH, GOOGLE_CALLBACK_PATH})

#: The same for a path with an id, in the form of ``PROFILE_SESSION_PATTERNS``.
PROFILE_ROUTE_PATTERNS: Final[Mapping[tuple[str, str], RouteOrigin]] = MappingProxyType(
    {
        ("DELETE", "/api/v1/me/oauth/connections/{grant_id}"): "browser",
        ("GET", "/api/v1/contexts/{context_id}/tags"): "browser",
        ("GET", "/api/v1/contexts/{context_id}/measurements"): "browser",
        ("GET", "/api/v1/contexts/{context_id}/measurements/metrics"): "browser",
        ("GET", "/api/v1/contexts/{context_id}/measurements/series"): "browser",
    }
)

_PATTERNS: Final = tuple(
    (method, compiled_route(template), origin)
    for (method, template), origin in PROFILE_ROUTE_PATTERNS.items()
)


def _rows(path: str) -> dict[str, RouteOrigin]:
    """Method -> origin of the rows of ``path``, which is compared as it is."""
    rows: dict[str, RouteOrigin] = {
        method: origin for (method, listed), origin in PROFILE_ROUTES.items() if listed == path
    }
    for method, pattern, origin in _PATTERNS:
        if pattern.fullmatch(path) is not None:
            rows[method] = origin
    return rows


def listed_methods(path: str) -> frozenset[str]:
    """The methods an additional profile serves on ``path``, on either origin.

    Args:
        path: The request path (``scope["path"]``), compared exactly: a trailing
            slash, a further segment or another spelling of an id is another path.

    Returns:
        The methods; empty for a path that is not listed.
    """
    return frozenset(_rows(path))


def route_served(host_profile: str, scope: Mapping[str, Any]) -> bool:
    """Whether the request may reach a route. Always on the default profile.

    An ``OPTIONS`` request is served when its path is listed for the origin of the
    host it came in on, whatever the method of the row. The Google sign-in is
    served only on a profile with a Google client (``auth.profile_google``).

    Args:
        host_profile: The host profile id of the request.
        scope: An ASGI scope, or a Starlette request. Not touched on the default
            profile. Of it the method, the path and ``Host`` are read.

    Returns:
        False for everything that is not listed, for another host of the profile
        and for an id without an enabled entry.
    """
    if host_profile == DEFAULT_PROFILE_ID:
        return True
    settings = oauth_profile(host_profile)
    if settings is None:
        return False
    path = scope["path"]
    if path in _GOOGLE_PATHS and profile_google_client(host_profile) is None:
        return False
    rows = _rows(path)
    method = scope["method"]
    origins = set(rows.values()) if method == "OPTIONS" else {rows.get(method)}
    return (
        bool(origins & {"browser", "either"})
        and request_host_is(scope, settings.authorization_origin)
    ) or (bool(origins & {"issuer", "either"}) and request_host_is(scope, settings.issuer))
