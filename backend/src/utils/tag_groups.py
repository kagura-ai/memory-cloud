"""The ``tag_groups`` filter: OR inside a group, AND between groups.

``[["A", "B"], ["C"]]`` selects the memories that have ``A`` or ``B``, and
``C``. This module holds the one set of rules for the value, whatever path it
arrives on; the condition itself is built by each store
(``services.memory_listing.tag_groups_predicates``, ``db.qdrant``,
``db.lance_store``).

A value is refused (``ValueError``), never repaired: nothing is dropped, cut or
read as "no filter". Tags are compared as they are stored, so they are not
trimmed, folded or normalised here. The messages name positions, never a tag.

Not to be confused with the internal ``_tag_groups``
(``utils.tag_normalize.TAG_GROUPS_FILTER_KEY``), which recall writes for itself
to carry the spellings of a flat ``tags`` filter.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

TAG_GROUPS_KEY = "tag_groups"
TAG_GROUPS_MAX_GROUPS = 10
# Over all groups, before repeats are removed.
TAG_GROUPS_MAX_TAGS = 50
# The longest tag a memory can be stored with (``MEMORY_TAG_MAX_CHARS``), so
# that every stored tag can be asked for.
TAG_GROUPS_TAG_MAX_CHARS = 100
# A query value, URL-encoded: well below the 64 KB at which the HTTP server
# itself answers a bare 400.
TAG_GROUPS_QUERY_MAX_CHARS = 16_000

# The flat tag filter, which cannot be given together with the groups.
FLAT_TAG_KEYS = ("tags", "tags_match", "tags_normalize")
CONFLICT_MESSAGE = "tag_groups cannot be combined with tags, tags_match or tags_normalize"
_NOT_JSON = "tag_groups must be a JSON array of arrays of tags"


def parse_tag_groups(raw: Any) -> list[list[str]]:
    """Check a ``tag_groups`` value and remove the repeats inside each group.

    A tag named in two groups stays in both, and equal groups stay. Parsing the
    result again returns the same value.

    Args:
        raw: The decoded value as the caller sent it.

    Returns:
        New lists: the groups in order, each with its distinct tags in order.

    Raises:
        ValueError: any other shape, a blank or unstorable tag, or a limit
            exceeded.
    """
    if not isinstance(raw, list) or not raw:
        raise ValueError("tag_groups must be a non-empty array of arrays of tags")
    if len(raw) > TAG_GROUPS_MAX_GROUPS:
        raise ValueError(
            f"tag_groups holds {len(raw)} groups; the limit is {TAG_GROUPS_MAX_GROUPS}"
        )
    for i, group in enumerate(raw):
        if not isinstance(group, list) or not group:
            raise ValueError(f"tag_groups[{i}] must be a non-empty array of tags")
    count = sum(len(group) for group in raw)
    if count > TAG_GROUPS_MAX_TAGS:
        raise ValueError(f"tag_groups holds {count} tags; the limit is {TAG_GROUPS_MAX_TAGS}")
    for i, group in enumerate(raw):
        for j, tag in enumerate(group):
            _check_tag(tag, f"tag_groups[{i}][{j}]")
    return [list(dict.fromkeys(group)) for group in raw]


def _check_tag(tag: Any, where: str) -> None:
    if not isinstance(tag, str) or not tag.strip():
        raise ValueError(f"{where} must be a string that is not blank")
    if len(tag) > TAG_GROUPS_TAG_MAX_CHARS:
        raise ValueError(
            f"{where} has {len(tag)} characters; the limit is {TAG_GROUPS_TAG_MAX_CHARS}"
        )
    # PostgreSQL text holds neither NUL nor a lone surrogate.
    if "\x00" in tag or any("\ud800" <= c <= "\udfff" for c in tag):
        raise ValueError(f"{where} contains characters that cannot be stored")


def tag_groups_of(filters: Mapping[str, Any]) -> list[list[str]] | None:
    """The checked groups of a filter object.

    Args:
        filters: A filter object, as sent by a caller.

    Returns:
        The groups, or None when the object has no ``tag_groups`` key.

    Raises:
        ValueError: a malformed value (``null`` included), or a flat tag key
            beside it, whatever that key's value.
    """
    if TAG_GROUPS_KEY not in filters:
        return None
    if any(key in filters for key in FLAT_TAG_KEYS):
        raise ValueError(CONFLICT_MESSAGE)
    return parse_tag_groups(filters[TAG_GROUPS_KEY])


def parse_tag_groups_query(value: str) -> list[list[str]]:
    """The checked groups of a query parameter: the JSON array as one string.

    Args:
        value: The parameter's value, URL-decoded.

    Raises:
        ValueError: too long once encoded, not JSON, or refused by
            :func:`parse_tag_groups`.
    """
    # Measured before anything parses it; ``errors`` only so that it never raises.
    if len(quote(value, safe="", errors="replace")) > TAG_GROUPS_QUERY_MAX_CHARS:
        raise ValueError(f"tag_groups is over {TAG_GROUPS_QUERY_MAX_CHARS} characters URL-encoded")
    try:
        raw = json.loads(value)
    except (ValueError, RecursionError) as e:
        raise ValueError(_NOT_JSON) from e
    return parse_tag_groups(raw)
