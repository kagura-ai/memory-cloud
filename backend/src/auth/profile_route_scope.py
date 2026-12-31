"""The REST routes a web session reaches on an additional host profile (#3402).

On the default profile a web session is a credential on every route, as
before. On an additional profile it is one only on the routes listed here.
On every other route the session middleware does not read the cookie: the
request is handled as one without a session, nothing is read from the
session store, nothing is renewed, no access decision is asked, and a route
that reads ``request.state.user`` itself finds none.

A route joins the set in the release that binds it to a host profile.
"""

from __future__ import annotations

from typing import Final

from config.host_profiles import DEFAULT_PROFILE_ID

#: (method, path) on which a web session is a credential on an additional host profile.
PROFILE_SESSION_ROUTES: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("GET", "/api/v1/auth/me"),
        ("POST", "/api/v1/auth/logout"),
        ("GET", "/api/v1/auth/accounts"),
        ("POST", "/api/v1/me/terms-acceptance"),
        # The consent page and its submission (#3412).
        ("GET", "/api/v1/oauth/authorize"),
        ("POST", "/api/v1/oauth/authorize"),
    }
)


def session_route_in_scope(host_profile: str, method: str, path: str) -> bool:
    """Whether the session cookie is read for this request. Always on the default profile.

    Args:
        host_profile: The host profile id of the request.
        method: The request method.
        path: The request path (``request.scope["path"]``), compared exactly. A
            root path of the server is part of it, so no route is in scope under one.
    """
    return host_profile == DEFAULT_PROFILE_ID or (method, path) in PROFILE_SESSION_ROUTES
