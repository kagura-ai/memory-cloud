"""The audience verdict of a route (#3375, #3379).

Whether a route accepts an OAuth access token, judged by the audience the
token is bound to. ``verdict`` is one table over three plain values: the route
family, the kind of host profile the request arrived on, and the class of the
stored audience. It reads nothing else: no setting, no environment variable,
no database, no clock. The caller classifies the stored value first
(``auth.mcp_resource.request_audience_class``).

Two functions ask it: ``mcp_server.auth.authenticate_mcp_request`` for the MCP
endpoint and ``auth.oauth2_bearer.verify_oauth_bearer_token`` for the REST API.
Each passes the kind of the request's host profile (``profile_kind``) and the
class of the stored audience. The rows of the default profile are what the two
did before they asked this module (the MCP endpoint decided inline, the REST
API did not look at the audience), but for the two classes that exist only
beside a configured host profile (#3408), which the default profile refuses.

=====  ==========  ====================================  =======
route  profile     audience                              verdict
=====  ==========  ====================================  =======
rest   default     none, mcp, surface, other             accept
rest   default     profile_mcp, other_profile            refuse
mcp    default     none, mcp, surface                    accept
mcp    default     other, profile_mcp, other_profile     refuse
rest   additional  any                                   refuse
mcp    additional  profile_mcp                           accept
mcp    additional  none, mcp, surface, other,            refuse
                   other_profile
=====  ==========  ====================================  =======

``profile_mcp`` and ``other_profile`` exist only beside a configured host
profile (#3408). ``profile_mcp`` is accepted on the MCP endpoint of its own
profile (#3420). The class also covers a path beneath the resource and other
spellings of it, so the endpoint compares the stored audience with the
profile's identifier as well.

``default`` is the host of the public base URL. ``additional`` is a host
listed in ``HOST_PROFILES`` (``config.host_profiles``) whose entry is enabled,
which it is only outside production (``HOST_PROFILES_ALLOW_ENABLED``,
``config/settings.py``). A request for a listed host that is not enabled is
answered before any credential is read (``api.middleware.host_profile_gate``).

The verdict is about the audience only. An accepted token must still be
active and carry the scope the request needs. API keys and session cookies
have no audience and are not judged here.
"""

from __future__ import annotations

ROUTES = ("rest", "mcp")
PROFILE_KINDS = ("default", "additional")
# The classes ``auth.mcp_resource.request_audience_class`` returns: the four of
# ``audience_class`` and the two that exist only beside a configured host
# profile (#3408).
AUDIENCE_CLASSES = ("none", "mcp", "surface", "other", "profile_mcp", "other_profile")

ACCEPT = "accept"
REFUSE = "refuse"

# The audience classes each route accepts, per profile kind.
_ACCEPTED: dict[tuple[str, str], frozenset[str]] = {
    ("rest", "default"): frozenset({"none", "mcp", "surface", "other"}),
    ("mcp", "default"): frozenset({"none", "mcp", "surface"}),
    ("rest", "additional"): frozenset(),
    ("mcp", "additional"): frozenset({"profile_mcp"}),
}


def verdict(route: str, profile: str, audience: str) -> str:
    """Whether ``route`` accepts a token of this audience class on ``profile``.

    Args:
        route: The route family, one of ``ROUTES``.
        profile: The kind of host profile, one of ``PROFILE_KINDS``.
        audience: The class of the token's stored audience, one of
            ``AUDIENCE_CLASSES``. Never the stored value itself.

    Returns:
        ``ACCEPT`` or ``REFUSE``.

    Raises:
        ValueError: An argument is not one of its values. The message names
            the argument and the values it may take, never the value given.
    """
    for name, value, known in (
        ("route", route, ROUTES),
        ("profile", profile, PROFILE_KINDS),
        ("audience", audience, AUDIENCE_CLASSES),
    ):
        if not isinstance(value, str) or value not in known:
            raise ValueError(f"{name} must be one of: {', '.join(known)}")
    return ACCEPT if audience in _ACCEPTED[(route, profile)] else REFUSE


def profile_kind(profile_id: object) -> str:
    """The kind of the host profile with this id.

    Takes the profile id a request resolves to
    (``auth.host_profile.request_profile_id``), never a stored value. A stored
    value (a missing key of a session record, a NULL column) goes through
    ``auth.host_profile.record_profile_id`` first: there a missing value is the
    default profile, here ``None`` is ``additional``.

    ``default`` for the default profile's id, exactly; ``additional`` for
    every other value, a missing or unknown one included.
    """
    return PROFILE_KINDS[0] if profile_id == PROFILE_KINDS[0] else PROFILE_KINDS[1]
