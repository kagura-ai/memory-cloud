"""The REST routes a web session reaches on an additional host profile (#3402).

On the default profile a web session is a credential on every route, as
before. On an additional profile it is one only on the routes listed here.
On every other route the session middleware does not read the cookie: the
request is handled as one without a session, nothing is read from the
session store, nothing is renewed, no access decision is asked, and a route
that reads ``request.state.user`` itself finds none.

A route joins the set in the release that binds it to a host profile. A route
with an id in its path is listed as a pattern beside the exact pairs (#3414).
"""

from __future__ import annotations

import re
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
        # The connections of the account on the profile (#3414).
        ("GET", "/api/v1/me/oauth/connections"),
    }
)

#: (method, route template) of the same kind. ``{grant_id}`` is the one placeholder
#: known: a UUID in its canonical form, in lower case.
PROFILE_SESSION_PATTERNS: Final[frozenset[tuple[str, str]]] = frozenset(
    {("DELETE", "/api/v1/me/oauth/connections/{grant_id}")}
)

_GRANT_ID: Final = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def compiled_route(template: str) -> re.Pattern[str]:
    """The template as an expression for ``fullmatch``; everything but the id is literal."""
    return re.compile(_GRANT_ID.join(re.escape(part) for part in template.split("{grant_id}")))


_PATTERNS: Final = tuple(
    (method, compiled_route(template)) for method, template in sorted(PROFILE_SESSION_PATTERNS)
)


def session_route_in_scope(host_profile: str, method: str, path: str) -> bool:
    """Whether the session cookie is read for this request. Always on the default profile.

    Args:
        host_profile: The host profile id of the request.
        method: The request method.
        path: The request path (``request.scope["path"]``), compared exactly with
            the pairs and matched as a whole by the patterns: another spelling of
            an id, a trailing slash or a further segment is out of scope. A root
            path of the server is part of it, so no route is in scope under one.
    """
    return (
        host_profile == DEFAULT_PROFILE_ID
        or (method, path) in PROFILE_SESSION_ROUTES
        or any(
            method == listed and pattern.fullmatch(path) is not None
            for listed, pattern in _PATTERNS
        )
    )
