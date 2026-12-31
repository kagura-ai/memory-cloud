"""The host profile of a request and of a stored record (#3374).

A host profile names one public host of the deployment and the names it is
reachable under (``config/host_profiles.py``); the host of ``FRONTEND_URL`` is
the ``default`` one. This module is the only place that maps a request to a
profile: callers pass the result on and never read ``Host`` themselves.

Only an enabled profile is resolved, and one is enabled only outside production
(``HOST_PROFILES_ALLOW_ENABLED``, ``config/settings.py``). While none is enabled
every request resolves to the default profile, and the request is not read for
it. ``request_host_is`` tells the hosts of one profile apart.

Of a request only the raw ``Host`` header is ever read, never a forwarded
header. No log line, no database, no Redis.
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import lru_cache
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit

from config.host_profiles import DEFAULT_PROFILE_ID, HostProfile
from config.settings import get_settings
from utils.public_hostname import host_from_header


def _profiles() -> tuple[HostProfile, ...]:
    """The configured profiles. Its own function: a test replaces it."""
    return get_settings().host_profile_list


def configured_profiles() -> tuple[HostProfile, ...]:
    """The configured profiles, enabled or not (no I/O)."""
    return _profiles()


def profile_entry(host_profile: str) -> HostProfile | None:
    """The enabled configured entry of an additional profile (no I/O).

    None for ``default`` (it has no entry), for an id no entry has and for a
    listed entry that is not enabled.
    """
    for profile in _profiles():
        if profile.id == host_profile:
            return profile if profile.enabled else None
    return None


@lru_cache(maxsize=8)
def _enabled_hosts(profiles: tuple[HostProfile, ...]) -> Mapping[str, str]:
    """Host name (normal form) -> profile id, for the enabled profiles."""
    return MappingProxyType(
        {host: profile.id for profile in profiles if profile.enabled for host in profile.hosts}
    )


def _request_host(scope: Mapping[str, Any]) -> str | None:
    """The host of the request's one ``Host`` header; None for none or several."""
    values = [value for name, value in scope.get("headers") or () if name.lower() == b"host"]
    return host_from_header(values[0]) if len(values) == 1 else None


def request_profile_id(scope: Mapping[str, Any]) -> str:
    """The id of the host profile a request belongs to.

    ``default`` for a host that no enabled profile names (a listed, not
    enabled one never gets here: ``api/middleware/host_profile_gate.py``
    answers it), for a request without ``Host`` and for one with more than
    one ``Host`` header.

    Args:
        scope: An ASGI scope, or a Starlette request (a mapping over its
            scope). Not touched while no profile is enabled.

    Returns:
        The profile id.
    """
    hosts = _enabled_hosts(_profiles())
    if not hosts:
        return DEFAULT_PROFILE_ID
    host = _request_host(scope)
    if host is None:
        return DEFAULT_PROFILE_ID
    return hosts.get(host, DEFAULT_PROFILE_ID)


def request_host_is(scope: Mapping[str, Any], origin: str) -> bool:
    """Whether the request came in on the host of ``origin`` (its port is not compared).

    Args:
        scope: An ASGI scope, or a Starlette request.
        origin: An origin of a ``HOST_PROFILES`` entry, in its normal form.

    Returns:
        False also for a request without ``Host`` or with more than one.
    """
    host = _request_host(scope)
    return host is not None and host == urlsplit(origin).hostname


def record_profile_id(value: object) -> str:
    """The profile id a stored value names.

    A missing (``None``) value is the default profile: a record written
    before the value existed, or one of the default profile, has none.
    Anything that is not a non-empty string gives the empty string, which
    equals no profile, so a comparison fails closed.
    """
    if value is None:
        return DEFAULT_PROFILE_ID
    return value if isinstance(value, str) else ""


def stored_profile(profile_id: str | None) -> str | None:
    """What a record stores for ``profile_id``: nothing for the default profile.

    Returns:
        The id, or None when the record must not carry one (the default
        profile, named or not).

    Raises:
        ValueError: ``profile_id`` is neither None nor a non-empty string.
    """
    if profile_id is None or profile_id == DEFAULT_PROFILE_ID:
        return None
    if not isinstance(profile_id, str) or not profile_id:
        raise ValueError("Invalid host profile id")
    return profile_id
