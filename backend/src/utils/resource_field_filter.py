"""Match resource rows by a field their schema declares (#3261).

The public search (``POST /api/v1/public/{context_id}/search``) takes
``filters: {"<field>": "<value>" | ["v1", "v2"]}``. After the route checked
each field against the context's schema (``services.public_search_filters``)
it passes the result to the search under :data:`RESOURCE_FIELDS_FILTER_KEY`,
as ``{field: [sorted unique values]}``. The Qdrant builder turns each field
into a ``metadata.<field>`` condition: values of one field are OR, fields are
AND. Values are strings and match stored strings only: a stored number or
boolean is not matched by its text. ``ResourceIndexer._project_payload`` writes only public fields to
``payload.metadata``, so a filter never matches a value that is not public.

The key is internal: recall strips it from a caller's filters
(``utils.tag_normalize.INTERNAL_RECALL_FILTER_KEYS``). The builders read it
through :func:`extract_resource_field_filter`, which raises ``ValueError`` on
any shape the route would not produce, so a malformed value fails closed
instead of widening a search.

The public reads (REST public search, public MCP ``recall``) also scope every
search to the published resource's points: they pass the context's
``resource_id`` slug under :data:`RESOURCE_SCOPE_FILTER_KEY`. A resource
point carries that slug as its ``resource_id`` payload key
(``services.resource_indexer.build_resource_point``); a plain memory's point
has no such key. So only the resource's documents compete for the fetched
slots, and a context's notes cannot crowd them out before the row check the
reads still run (``mcp_server.public.scope``: the rows the resource indexer
wrote whose point is the document's resource point, the same points this
scope matches). Qdrant matches the key in ``must``;
LanceDB prefilters ``payload_json`` and checks the parsed payload
(``db.lance_store``). Internal as well, read through
:func:`extract_resource_scope`.
"""

from __future__ import annotations

import re
from typing import Any

RESOURCE_FIELDS_FILTER_KEY = "_resource_fields"
RESOURCE_SCOPE_FILTER_KEY = "_resource_scope"

# ``contexts.resource_id`` is a String(255).
_MAX_SCOPE_LENGTH = 255

# Request bounds: fields per search, values per field, characters per value.
MAX_FILTER_FIELDS = 4
MAX_FILTER_VALUES = 16
MAX_FILTER_VALUE_LENGTH = 256

# A field name usable as one bare segment of a Qdrant payload path: a dot
# would be read as a nested key, and a space or quote is refused by Qdrant.
_FIELD_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")


def is_filter_field_name(name: object) -> bool:
    """Whether ``name`` can be filtered on as ``metadata.<name>``.

    Args:
        name: A schema field name.

    Returns:
        True for 1-64 characters of ``[A-Za-z0-9_-]``.
    """
    return isinstance(name, str) and _FIELD_NAME.fullmatch(name) is not None


def _check_values(name: str, values: object) -> list[str]:
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_FILTER_VALUES:
        raise ValueError(f"Field filter {name!r}: expected 1-{MAX_FILTER_VALUES} values")
    for value in values:
        if not isinstance(value, str) or not 1 <= len(value) <= MAX_FILTER_VALUE_LENGTH:
            raise ValueError(
                f"Field filter {name!r}: each value must be a string of "
                f"1-{MAX_FILTER_VALUE_LENGTH} characters"
            )
    return sorted(set(values))


def extract_resource_field_filter(filters: Any) -> dict[str, list[str]] | None:
    """The field filter carried by ``filters``, or ``None`` when absent.

    Args:
        filters: A search filter dict, or anything else (read as absent).

    Returns:
        ``{field: [sorted unique values]}`` in field order, or ``None`` when
        ``filters`` holds no :data:`RESOURCE_FIELDS_FILTER_KEY`.

    Raises:
        ValueError: The key is present with any other shape: not a non-empty
            mapping of at most :data:`MAX_FILTER_FIELDS` valid field names to
            lists of 1-:data:`MAX_FILTER_VALUES` non-empty strings.
    """
    if not isinstance(filters, dict) or RESOURCE_FIELDS_FILTER_KEY not in filters:
        return None
    raw = filters[RESOURCE_FIELDS_FILTER_KEY]
    if not isinstance(raw, dict) or not 1 <= len(raw) <= MAX_FILTER_FIELDS:
        raise ValueError(f"Field filter: expected 1-{MAX_FILTER_FIELDS} fields")
    result: dict[str, list[str]] = {}
    for name in sorted(raw, key=str):
        if not is_filter_field_name(name):
            raise ValueError("Field filter: invalid field name")
        result[name] = _check_values(name, raw[name])
    return result


def extract_resource_scope(filters: Any) -> str | None:
    """The resource slug ``filters`` scopes the search to, or ``None`` when absent.

    Args:
        filters: A search filter dict, or anything else (read as absent).

    Returns:
        The value of :data:`RESOURCE_SCOPE_FILTER_KEY`, or ``None`` when
        ``filters`` holds no such key.

    Raises:
        ValueError: The key is present with anything but a string of 1-255
            characters.
    """
    if not isinstance(filters, dict) or RESOURCE_SCOPE_FILTER_KEY not in filters:
        return None
    value = filters[RESOURCE_SCOPE_FILTER_KEY]
    if not isinstance(value, str) or not 1 <= len(value) <= _MAX_SCOPE_LENGTH:
        raise ValueError(f"Resource scope: expected a string of 1-{_MAX_SCOPE_LENGTH} characters")
    return value
