"""Field filters of the public search: which schema fields qualify (#3261).

``POST /api/v1/public/{context_id}/search`` takes ``filters: {"<field>":
"<value>" | ["v1", "v2"]}``. A field qualifies when every definition carrying
its name in the context's latest resource schema:

- is ``public`` (missing = public, as ``ResourceIndexer._project_payload``
  reads it): only public fields are written to ``payload.metadata``;
- is of type ``text``: values are matched as exact strings. The type is not
  enforced on ingestion (``_project_payload`` copies the raw value), so a
  row that stored a number or boolean for the field never matches;
- has a name usable as a bare payload path segment
  (``utils.resource_field_filter.is_filter_field_name``);
- is hinted ``facet`` (the same substring test as the indexer), or is
  ``record_type`` of a registered feed schema: the server writes it from the
  feed kind, and a registered schema's definitions cannot change without
  changing its registered hash.

A filter only narrows: the condition is added to the context isolation, and
a field that is not public now is refused even when older points still carry
it. A field made filterable later matches the rows indexed while it was
public, whatever its hint then (``metadata`` holds every public field).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from models.sync_feed_schemas import StoredSchemaRow, stored_schema
from utils.exceptions import ValidationError
from utils.resource_field_filter import is_filter_field_name

FEED_RECORD_KIND_FIELD = "record_type"


class SearchFilterRefusedError(ValidationError):
    """A refused ``filters`` of the public search (422 ``VAL-001``).

    An expected refusal of client input, so the API's exception handler logs
    it as a warning. Its message names no field: the handler logs the message,
    and the request line records only the number of filter fields, never
    their names. The refused field is in ``details.field``.
    """

    log_level = "warning"


def _qualifies(definition: Mapping[str, Any], *, feed_kind: bool) -> bool:
    if definition.get("classification", "public") != "public":
        return False
    if definition.get("type") != "text":
        return False
    hint = definition.get("index_hint")
    return feed_kind or (isinstance(hint, str) and "facet" in hint)


def filterable_fields(schema: StoredSchemaRow | None) -> frozenset[str]:
    """The names the public search may filter on in a context with ``schema``.

    Args:
        schema: The context's latest resource schema row, or ``None``.

    Returns:
        The filterable field names (empty without a schema).
    """
    if schema is None:
        return frozenset()
    definitions = schema.field_definitions or []
    registered = stored_schema(schema) is not None
    by_name: dict[str, list[Mapping[str, Any]]] = {}
    for definition in definitions:
        if not isinstance(definition, Mapping):
            continue
        name = definition.get("name")
        if isinstance(name, str):
            by_name.setdefault(name, []).append(definition)
    return frozenset(
        name
        for name, group in by_name.items()
        if is_filter_field_name(name)
        and all(
            _qualifies(d, feed_kind=registered and name == FEED_RECORD_KIND_FIELD) for d in group
        )
    )


def resolve_public_filters(
    filters: Mapping[str, str | Sequence[str]], schema: StoredSchemaRow | None
) -> dict[str, list[str]]:
    """Check a request's field filters against the schema.

    Args:
        filters: The request's ``filters`` (shape already validated: at most
            four fields, each a string or a list of strings).
        schema: The context's latest resource schema row, or ``None``.

    Returns:
        ``{field: [sorted unique values]}`` for the internal filter key
        ``utils.resource_field_filter.RESOURCE_FIELDS_FILTER_KEY``.

    Raises:
        SearchFilterRefusedError: 422 ``VAL-001`` naming the first field (in name
            order) that is not filterable, with ``reason``
            ``filter_field_not_filterable`` and the sorted
            ``filterable_fields``. An unknown and a non-public field get the
            same answer.
    """
    allowed = filterable_fields(schema)
    resolved: dict[str, list[str]] = {}
    for name in sorted(filters):
        if name not in allowed:
            raise SearchFilterRefusedError(
                "A field in filters cannot be used as a search filter in this context "
                "(see details.field)",
                field=f"filters.{name}",
                reason="filter_field_not_filterable",
                filterable_fields=sorted(allowed),
            )
        value = filters[name]
        values = [value] if isinstance(value, str) else list(value)
        resolved[name] = sorted(set(values))
    return resolved
