"""The name an additional host profile shows (#3412). Settings only, no I/O.

To people it is the name of the service on the authorize pages and in the mails; to clients
it is the realm of the challenges (#3427).
"""

from __future__ import annotations

from urllib.parse import urlsplit

from auth.host_profile import profile_entry


def profile_display_name(host_profile: str) -> str | None:
    """The name the pages and notices of an additional host profile show.

    Args:
        host_profile: A host profile id.

    Returns:
        ``display_name`` of the entry, or the host of its ``base_url`` when it
        gives none. None for ``default`` and for an id without an enabled entry.
    """
    entry = profile_entry(host_profile)
    if entry is None:
        return None
    return entry.display_name or urlsplit(entry.base_url).hostname


def challenge_realm(host_profile: str) -> str | None:
    """The name of an additional host profile in a ``WWW-Authenticate`` header (#3427).

    A name that cannot stand in a quoted ASCII header value as it is gives way to the host
    of the profile.

    Args:
        host_profile: A host profile id.

    Returns:
        The realm, without quotes. None for ``default`` and for an id without an enabled
        entry: the caller keeps its own text.
    """
    entry = profile_entry(host_profile)
    if entry is None:
        return None
    name = entry.display_name
    if name and name.isascii() and not set(name) & {'"', "\\"}:
        return name
    return urlsplit(entry.base_url).hostname
