"""The name an additional host profile shows to people (#3412). Settings only, no I/O."""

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
