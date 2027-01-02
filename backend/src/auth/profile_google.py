"""The Google client an additional host profile signs people in with.

A profile has one only when it is enabled and ``HOST_PROFILE_GOOGLE_CLIENTS``
names it (``config/host_profile_google.py``). Nothing falls back to the client of
the default host, and the callback address is built from the ``base_url`` of the
entry. Settings only, no I/O.
"""

from __future__ import annotations

from typing import Final

from auth.host_profile import configured_profiles, profile_entry
from config.host_profile_google import ProfileGoogleClient
from config.settings import get_settings

GOOGLE_LOGIN_PATH: Final = "/api/v1/auth/google/login"
GOOGLE_CALLBACK_PATH: Final = "/api/v1/auth/google/callback"


def _clients() -> tuple[ProfileGoogleClient, ...]:
    """The configured clients. Its own function: a test replaces it."""
    return get_settings().host_profile_google_client_list


def profile_google_client(host_profile: str) -> ProfileGoogleClient | None:
    """The client of an enabled additional profile; None for every other id, ``default`` included."""
    if profile_entry(host_profile) is None:
        return None
    return next((client for client in _clients() if client.host_profile == host_profile), None)


def any_profile_google_client() -> bool:
    """Whether an enabled additional profile has a client (the startup asks)."""
    return any(profile_google_client(entry.id) is not None for entry in configured_profiles())


def google_callback_url(host_profile: str) -> str:
    """The callback address of an enabled additional profile.

    Raises:
        ValueError: ``host_profile`` is not an enabled additional profile.
    """
    entry = profile_entry(host_profile)
    if entry is None:
        raise ValueError("A callback address needs an enabled additional host profile")
    return f"{entry.base_url}{GOOGLE_CALLBACK_PATH}"
