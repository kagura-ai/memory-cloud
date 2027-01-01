"""CORS per host profile (#3426).

The default profile has the policy the application registers: the arguments of the
library's middleware, with the origins of ``CORS_ORIGINS``. An additional profile has
one of its own: the two origins of its entry, the methods the route list has for the
path, and the request headers its routes read. ``CORS_ORIGINS`` describes the default
profile only; on an additional one it has no effect, ``*`` included.

Credentials are never allowed on an additional profile. The session cookie belongs to
one host, and a page of the profile calls its own origin, which needs no CORS; between
the two hosts of an entry only bearer and client credentials are used.

The middleware refuses no request other than a preflight: a request from elsewhere is
served without ``Access-Control-Allow-Origin``. A path the profile does not serve was
answered before it (``auth.profile_routes``).
"""

from __future__ import annotations

from typing import Final

from starlette.middleware.cors import CORSMiddleware
from starlette.types import Receive, Scope, Send

from auth.host_profile import request_profile_id
from auth.oauth_profile import profile_origins
from auth.profile_routes import listed_methods
from config.host_profiles import DEFAULT_PROFILE_ID

#: The headers of the request limits, for a web UI on another origin.
EXPOSED_HEADERS: Final = (
    "Retry-After",
    "X-RateLimit-Limit",
    "X-RateLimit-Remaining",
    "X-RateLimit-Reset",
)
#: On an additional profile also the challenge and the session id of the MCP endpoint.
_PROFILE_EXPOSED_HEADERS: Final = (*EXPOSED_HEADERS, "WWW-Authenticate", "Mcp-Session-Id")
#: The request headers the routes of an additional profile read.
_PROFILE_REQUEST_HEADERS: Final = (
    "Accept",
    "Authorization",
    "Content-Type",
    "MCP-Protocol-Version",
    "Mcp-Method",
    "Mcp-Name",
    "Mcp-Session-Id",
)


class ProfileCORSMiddleware(CORSMiddleware):
    """``CORSMiddleware`` with a closed policy on an additional host profile.

    Takes the arguments of the library; they describe the default profile.
    """

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Answer a preflight, or pass the request on, by the policy of its host profile."""
        if scope["type"] != "http":
            await super().__call__(scope, receive, send)
            return
        host_profile = request_profile_id(scope)
        if host_profile == DEFAULT_PROFILE_ID:
            await super().__call__(scope, receive, send)
            return
        # Built per request: the entry of the profile and the path decide it.
        policy = CORSMiddleware(
            self.app,
            allow_origins=profile_origins(host_profile),
            allow_methods=sorted(listed_methods(scope["path"])),
            allow_headers=_PROFILE_REQUEST_HEADERS,
            expose_headers=_PROFILE_EXPOSED_HEADERS,
        )
        await policy(scope, receive, send)
