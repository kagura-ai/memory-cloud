"""The OAuth settings of a host profile (#3405).

Which issuer, which MCP resource identifier, which browser origin and which grant types
belong to a host profile, resolved from its id. Reads the settings only: no request, no
database, no Redis, no log line. For the default profile each value is the one the
discovery documents and the routes build themselves.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from auth.host_profile import profile_entry
from auth.mcp_resource import mcp_base_path, mcp_resource_identifier
from config.host_profiles import DEFAULT_PROFILE_ID
from utils.public_base_url import frontend_base_url

AUTHORIZATION_CODE: Final = "authorization_code"
REFRESH_TOKEN: Final = "refresh_token"  # noqa: S105 -- a grant type name
DEVICE_CODE: Final = "urn:ietf:params:oauth:grant-type:device_code"


@dataclass(frozen=True)
class OAuthProfile:
    """The OAuth settings of one host profile."""

    profile_id: str
    #: The issuer origin, without a trailing slash.
    issuer: str
    #: The profile's own MCP resource identifier.
    mcp_resource: str
    #: Where the browser meets sign-in and consent.
    authorization_origin: str
    #: The grant types the token endpoint offers.
    grant_types: tuple[str, ...]


def oauth_profile(host_profile: str) -> OAuthProfile | None:
    """The OAuth settings of ``host_profile``; None when the id is no profile a request can have."""
    if host_profile == DEFAULT_PROFILE_ID:
        origin = frontend_base_url(strip_trailing_slash=True)
        return OAuthProfile(
            profile_id=DEFAULT_PROFILE_ID,
            issuer=origin,
            mcp_resource=mcp_resource_identifier(),
            authorization_origin=origin,
            grant_types=(AUTHORIZATION_CODE, REFRESH_TOKEN, DEVICE_CODE),
        )
    entry = profile_entry(host_profile)
    if entry is None:
        return None
    issuer = entry.oauth_issuer or entry.base_url
    return OAuthProfile(
        profile_id=entry.id,
        issuer=issuer,
        mcp_resource=f"{issuer}{mcp_base_path()}",
        authorization_origin=entry.base_url,
        grant_types=(AUTHORIZATION_CODE, REFRESH_TOKEN),
    )


def profile_origins(host_profile: str) -> frozenset[str]:
    """The two origins of an additional profile: its issuer and its ``base_url`` (#3426).

    One origin when both are the same. Empty for an id without an enabled entry, and for
    the default profile, whose origins are settings of their own (``CORS_ORIGINS``).
    """
    found = oauth_profile(host_profile) if host_profile != DEFAULT_PROFILE_ID else None
    return frozenset() if found is None else frozenset({found.issuer, found.authorization_origin})
