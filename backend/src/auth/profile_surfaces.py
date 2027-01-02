"""Which sign-in, OAuth and MCP surfaces a host profile offers (#3388, #3411, #3420).

An additional host profile offers a subset of the sign-in surfaces of the
default one, and of the OAuth routes those that ``OAUTH_SURFACE`` lists, each on
one host of the profile. Of the MCP endpoint it offers ``/mcp`` on the host of its
issuer. A surface that is not offered is answered as a path that does not
exist (``SurfaceSwitchedOffError``: the 404 body of an unknown path). With no
host profile configured every request belongs to the default profile, so
nothing here refuses and nothing is read.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final, Literal

from fastapi import Request

from auth.host_profile import request_host_is, request_profile_id
from auth.oauth_profile import oauth_profile
from auth.profile_google import profile_google_client
from config.host_profiles import DEFAULT_PROFILE_ID
from utils.exceptions import SurfaceSwitchedOffError

#: Which origin of an additional profile a route answers on: the one the browser
#: meets sign-in and consent on, or the one that issues the tokens.
OAuthOrigin = Literal["browser", "issuer"]

#: The OAuth routes an additional host profile serves: (method, path of the application).
#: A route that is not listed is closed there, so a new route is closed until it is listed.
OAUTH_SURFACE: Final[Mapping[tuple[str, str], OAuthOrigin]] = MappingProxyType(
    {
        ("GET", "/api/v1/oauth/authorize"): "browser",
        ("POST", "/api/v1/oauth/authorize"): "browser",
        ("POST", "/api/v1/oauth/token"): "issuer",
        ("POST", "/api/v1/oauth/revoke"): "issuer",
        ("POST", "/api/v1/oauth/introspect"): "issuer",
        ("GET", "/.well-known/oauth-protected-resource/mcp"): "issuer",
        ("GET", "/.well-known/oauth-protected-resource"): "issuer",
        ("GET", "/.well-known/openid-configuration"): "issuer",
        ("GET", "/.well-known/oauth-authorization-server"): "issuer",
    }
)

#: The paths of the MCP endpoint an additional host profile serves.
_MCP_PATHS: Final = frozenset({"/mcp", "/mcp/"})


def provider_sign_in_offered(host_profile: str) -> bool:
    """Whether every provider start and callback exists on the profile.

    Only on the default one: the GitHub sign-in, and the connect and refresh
    starts of a signed-in session. For the Google sign-in ask
    ``google_sign_in_offered``. Its own function: a test replaces it.
    """
    return host_profile == DEFAULT_PROFILE_ID


def google_sign_in_offered(host_profile: str) -> bool:
    """Whether a Google sign-in can start and finish on the profile.

    On an additional one only with a client of its own (``auth.profile_google``).
    """
    return host_profile == DEFAULT_PROFILE_ID or profile_google_client(host_profile) is not None


async def require_default_profile(request: Request) -> None:
    """FastAPI dependency: 404 unless the request belongs to the default profile.

    Raises:
        SurfaceSwitchedOffError: The request came in on an additional profile.
    """
    if request_profile_id(request) != DEFAULT_PROFILE_ID:
        raise SurfaceSwitchedOffError()


async def require_additional_profile(request: Request) -> None:
    """404 a route that exists only on an additional host profile (#3401)."""
    if request_profile_id(request) == DEFAULT_PROFILE_ID:
        raise SurfaceSwitchedOffError()


async def require_oauth_surface(request: Request) -> None:
    """FastAPI dependency: 404 an OAuth route the request's host does not serve (#3411).

    The default profile serves every route. An additional one serves the rows of
    ``OAUTH_SURFACE``, each on the host of its origin; the path is compared exactly.

    Raises:
        SurfaceSwitchedOffError: The route is not listed, or it is served on
            another host of the profile.
    """
    host_profile = request_profile_id(request)
    if host_profile == DEFAULT_PROFILE_ID:
        return
    served_on = OAUTH_SURFACE.get((request.method, request.scope["path"]))
    settings = oauth_profile(host_profile)
    if served_on is None or settings is None:
        raise SurfaceSwitchedOffError()
    origin = settings.issuer if served_on == "issuer" else settings.authorization_origin
    if not request_host_is(request, origin):
        raise SurfaceSwitchedOffError()


async def require_mcp_surface(request: Request) -> None:
    """FastAPI dependency: 404 the MCP endpoint where the request's host does not serve it (#3420).

    The default profile serves every path. An additional one serves the endpoint
    itself, on the host of its issuer: the resource its tokens are bound to is
    built from that origin.

    Raises:
        SurfaceSwitchedOffError: Another path, or another host of the profile.
    """
    host_profile = request_profile_id(request)
    if host_profile == DEFAULT_PROFILE_ID:
        return
    settings = oauth_profile(host_profile)
    if (
        settings is None
        or request.scope["path"] not in _MCP_PATHS
        or not request_host_is(request, settings.issuer)
    ):
        raise SurfaceSwitchedOffError()
