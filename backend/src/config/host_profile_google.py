"""Settings parsing for the Google client of an additional host profile.

An additional host profile (``config.host_profiles``) offers the Google sign-in
only with an OAuth client of its own. ``HOST_PROFILE_GOOGLE_CLIENTS`` is a JSON
**array** of objects::

    [{"host_profile": "second",
      "client_id": "example-client-id",
      "client_secret": "<secret>"}]

All three keys are required, and no other is known:

- ``host_profile``: the id of a ``HOST_PROFILES`` entry, listed once. Never
  ``default``: the default host uses ``GOOGLE_CLIENT_ID``.
- ``client_id``: 1 to 255 characters of ``[A-Za-z0-9._-]``, listed once.
- ``client_secret``: 1 to 255 printable ASCII characters without a space.

There is no key for the callback address: it is built from the ``base_url`` of
the entry (``auth.profile_google``), so it cannot name another host.

The setting holds a secret. A malformed value refuses startup; the error names
the entry by position and the key by name and never contains a value. What needs
another setting (the profile is configured, the client is not the one of the
default host) is checked in ``config.settings``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from config.host_profiles import DEFAULT_PROFILE_ID

ENV_NAME = "HOST_PROFILE_GOOGLE_CLIENTS"

_KEYS = ("client_id", "client_secret", "host_profile")
# The id pattern of a HOST_PROFILES entry. A literal: pinned equal to that
# module's by tests/config/test_host_profile_google_settings.py.
_PROFILE_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
# The client id is written into the address of Google's page.
_CLIENT_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,255}")
_CLIENT_SECRET_RE = re.compile(r"[!-~]{1,255}")
# Unknown key names are echoed only when they look like a key name.
_KEY_NAME_RE = re.compile(r"[a-z_]{1,40}")


@dataclass(frozen=True)
class ProfileGoogleClient:
    """The Google OAuth client of one additional host profile."""

    host_profile: str
    client_id: str
    client_secret: str = field(repr=False)


def google_client_error(position: int, message: str) -> ValueError:
    """The refusal of entry ``position`` (one-based); ``message`` holds no value."""
    return ValueError(f"{ENV_NAME}: entry {position} {message}")


def _parse_entry(entry: Any, position: int) -> ProfileGoogleClient:
    if not isinstance(entry, dict):
        raise google_client_error(position, "is not a JSON object")
    missing = [key for key in _KEYS if key not in entry]
    if missing:
        raise google_client_error(position, f"is missing required key(s): {', '.join(missing)}")
    unknown = sorted(set(entry) - set(_KEYS))
    if unknown:
        named = all(_KEY_NAME_RE.fullmatch(key) for key in unknown)
        raise google_client_error(
            position, f"has unknown key(s): {', '.join(unknown) if named else 'an unnamed key'}"
        )
    for key, pattern, form in (
        ("host_profile", _PROFILE_ID_RE, "the id of a HOST_PROFILES entry is required"),
        ("client_id", _CLIENT_ID_RE, "1 to 255 characters of A-Z, a-z, 0-9, '.', '_' or '-'"),
        ("client_secret", _CLIENT_SECRET_RE, "1 to 255 printable characters without a space"),
    ):
        value = entry[key]
        if not isinstance(value, str) or not pattern.fullmatch(value):
            raise google_client_error(position, f"has an invalid '{key}' ({form})")
    if entry["host_profile"] == DEFAULT_PROFILE_ID:
        raise google_client_error(
            position,
            "has an invalid 'host_profile' (the default host uses GOOGLE_CLIENT_ID)",
        )
    return ProfileGoogleClient(**entry)


@lru_cache(maxsize=8)
def parse_profile_google_clients(raw: str | None) -> tuple[ProfileGoogleClient, ...]:
    """Parse and validate ``HOST_PROFILE_GOOGLE_CLIENTS`` (cached per raw value).

    Args:
        raw: The env value as read by Settings. Blank means no client.

    Returns:
        The validated entries in input order.

    Raises:
        ValueError: Not JSON, not an array, an entry that is not an object, a
            missing or unknown key, an invalid value, or a profile or client id
            given twice. The message never contains a value.
    """
    if raw is None or not raw.strip():
        return ()
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError(f"{ENV_NAME} is not valid JSON") from None
    if not isinstance(data, list):
        raise ValueError(f"{ENV_NAME} must be a JSON array of objects")
    clients: list[ProfileGoogleClient] = []
    seen: dict[tuple[str, str], int] = {}
    for position, entry in enumerate(data, start=1):
        client = _parse_entry(entry, position)
        for key in ("host_profile", "client_id"):
            first = seen.setdefault((key, getattr(client, key)), position)
            if first != position:
                raise google_client_error(position, f"has the same '{key}' as entry {first}")
        clients.append(client)
    return tuple(clients)
