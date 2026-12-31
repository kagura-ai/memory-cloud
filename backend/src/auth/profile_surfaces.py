"""Which sign-in surfaces a host profile offers (#3388).

An additional host profile offers a subset of the sign-in surfaces of the
default one. A surface that is not offered is answered as a path that does not
exist (``SurfaceSwitchedOffError``: the 404 body of an unknown path). With no
host profile configured every request belongs to the default profile, so
nothing here refuses and nothing is read.
"""

from __future__ import annotations

from fastapi import Request

from auth.host_profile import request_profile_id
from config.host_profiles import DEFAULT_PROFILE_ID
from utils.exceptions import SurfaceSwitchedOffError


def provider_sign_in_offered(host_profile: str) -> bool:
    """Whether a provider (external) sign-in can start or finish on the profile.

    Only on the default profile in this release: a ``HOST_PROFILES`` entry has
    no provider settings. Its own function: a test replaces it.
    """
    return host_profile == DEFAULT_PROFILE_ID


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
