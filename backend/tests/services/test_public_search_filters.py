"""#3261: which schema fields the public search may filter on.

A name is filterable when every definition carrying it is public, of type
``text``, has a bare path-segment name, and is hinted ``facet`` — or it is
``record_type`` of a registered feed schema (the server writes it from the
feed kind; the stored definitions cannot carry a hint without changing the
registered hash). Anything else is refused with one reason, so the answer
does not tell an unknown field from a private one.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from models.sync_feed_schemas import SCHEMA_V1, SCHEMA_V2
from services.public_search_filters import filterable_fields, resolve_public_filters
from utils.exceptions import ValidationError


def _schema(*defs: dict[str, Any], version: int = 1) -> SimpleNamespace:
    return SimpleNamespace(schema_version=version, field_definitions=list(defs))


def _field(name: str, **overrides: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "name": name,
        "type": "text",
        "description": name,
        "classification": "public",
        "index_hint": "facet",
    }
    d.update(overrides)
    return d


def test_a_public_text_facet_field_is_filterable():
    schema = _schema(_field("lang"), _field("title", index_hint="fulltext+vector"))
    assert filterable_fields(schema) == frozenset({"lang"})


@pytest.mark.parametrize("hint", ["facet", "sort+facet", "fulltext,facet", "facet vector"])
def test_facet_is_read_as_the_indexer_reads_it(hint: str):
    assert filterable_fields(_schema(_field("lang", index_hint=hint))) == {"lang"}


def test_a_missing_classification_is_public_as_the_indexer_reads_it():
    d = _field("lang")
    del d["classification"]
    assert filterable_fields(_schema(d)) == {"lang"}


@pytest.mark.parametrize(
    "definition",
    [
        _field("lang", classification="internal"),
        _field("lang", classification="pii"),
        _field("lang", classification="confidential"),
        _field("lang", type="number"),
        _field("lang", type="array"),
        _field("lang", index_hint=""),
        _field("lang", index_hint=None),
        _field("lang", index_hint="fulltext,vector"),
        _field("a.b"),
        _field("a b"),
        _field("x" * 65),
        _field("言語"),
    ],
)
def test_other_fields_are_not_filterable(definition: dict[str, Any]):
    assert filterable_fields(_schema(definition)) == frozenset()


def test_a_name_with_one_private_definition_is_not_filterable():
    schema = _schema(_field("lang"), _field("lang", classification="pii"))
    assert filterable_fields(schema) == frozenset()


def test_malformed_definitions_are_skipped():
    schema = _schema(_field("lang"), {"type": "text"}, "junk", {"name": 3})  # type: ignore[arg-type]
    assert filterable_fields(schema) == {"lang"}


def test_no_schema_is_nothing():
    assert filterable_fields(None) == frozenset()


@pytest.mark.parametrize("registered", [SCHEMA_V1, SCHEMA_V2])
def test_a_registered_feed_schema_filters_on_record_type_only(registered):
    row = _schema(*registered.stored_definitions(), version=registered.version)
    assert filterable_fields(row) == frozenset({"record_type"})


def test_an_unregistered_schema_with_an_unhinted_record_type_does_not():
    row = _schema(*SCHEMA_V1.stored_definitions(), version=SCHEMA_V1.version + 40)
    assert filterable_fields(row) == frozenset()
    owner = _schema(_field("record_type", index_hint=""))
    assert filterable_fields(owner) == frozenset()


def test_an_owner_schema_may_hint_record_type_facet():
    assert filterable_fields(_schema(_field("record_type"))) == {"record_type"}


# ---------------------------------------------------------------- resolve


def test_resolve_turns_strings_into_sorted_unique_lists():
    schema = _schema(_field("lang"), _field("record_type"))
    got = resolve_public_filters({"record_type": ["page", "faq", "page"], "lang": "en"}, schema)
    assert got == {"lang": ["en"], "record_type": ["faq", "page"]}


@pytest.mark.parametrize(
    "schema",
    [
        None,
        _schema(_field("lang", classification="pii"), _field("record_type")),
        _schema(_field("record_type")),
    ],
)
def test_an_unknown_private_or_missing_field_is_one_refusal(schema):
    with pytest.raises(ValidationError) as exc:
        resolve_public_filters({"lang": "en"}, schema)
    err = exc.value
    assert err.status_code == 422
    assert err.error_code == "VAL-001"
    assert err.details["field"] == "filters.lang"
    assert err.details["reason"] == "filter_field_not_filterable"
    expected = sorted(filterable_fields(schema))
    assert err.details["filterable_fields"] == expected
    # A client refusal: a warning, and the message names no field, so the
    # caller's text stays out of the handler's log line.
    assert err.log_level == "warning"
    assert "lang" not in err.message


def test_the_first_refused_field_in_name_order_is_reported():
    schema = _schema(_field("lang"))
    with pytest.raises(ValidationError) as exc:
        resolve_public_filters({"zeta": "x", "alpha": "y", "lang": "en"}, schema)
    assert exc.value.details["field"] == "filters.alpha"
