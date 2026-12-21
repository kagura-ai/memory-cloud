"""The public reads' resource scope in the store filter builders.

The REST public search and public MCP recall search the published resource's
points only: they pass the context's ``resource_id`` slug under
``_resource_scope``. A resource point carries the slug as its ``resource_id``
payload key (``build_resource_point``); a plain memory's point has no such
key, so it never competes for the fetched slots.

- Qdrant: one ``resource_id`` ``MatchValue`` in ``must``, on both legs (the
  dense and the keyword search share ``_build_search_filter``).
- LanceDB: the payload lives in ``payload_json``; a ``LIKE`` prefilter on the
  serialized key narrows the search inside the store, and an exact check of
  the parsed payload (``filter_results_by_resource_scope``) is the rule.
- Recall strips the key from a caller's filters.
"""

from __future__ import annotations

import json

import pytest
from qdrant_client.models import FieldCondition, MatchValue

from db.lance_store import build_lance_filter, filter_results_by_resource_scope
from db.qdrant import _build_search_filter
from utils.resource_field_filter import (
    RESOURCE_FIELDS_FILTER_KEY,
    RESOURCE_SCOPE_FILTER_KEY,
    extract_resource_scope,
)
from utils.tag_normalize import INTERNAL_RECALL_FILTER_KEYS

WS = "11111111-1111-4111-8111-111111111111"
CTX = "22222222-2222-4222-8222-222222222222"
OWNER = "owner-user"


def test_the_key_is_internal_looking():
    assert RESOURCE_SCOPE_FILTER_KEY == "_resource_scope"


@pytest.mark.parametrize("filters", [None, {}, {"type": "note"}, "not-a-dict"])
def test_absent_key_is_no_scope(filters):
    assert extract_resource_scope(filters) is None


def test_the_scope_is_the_slug():
    assert extract_resource_scope({RESOURCE_SCOPE_FILTER_KEY: "catalog"}) == "catalog"


@pytest.mark.parametrize("value", [None, "", 7, ["catalog"], {"id": "catalog"}, "x" * 256])
def test_a_malformed_scope_raises(value):
    with pytest.raises(ValueError):
        extract_resource_scope({RESOURCE_SCOPE_FILTER_KEY: value})


def test_recall_strips_the_key_from_a_caller():
    assert RESOURCE_SCOPE_FILTER_KEY in INTERNAL_RECALL_FILTER_KEYS


# ---------------------------------------------------------------------------
# Qdrant
# ---------------------------------------------------------------------------


def test_qdrant_scopes_to_the_resource_id_payload_key():
    built = _build_search_filter(
        WS, CTX, OWNER, is_shared_context=True, filters={RESOURCE_SCOPE_FILTER_KEY: "catalog"}
    )
    assert built is not None
    assert built.must == [
        FieldCondition(key="workspace_id", match=MatchValue(value=WS)),
        FieldCondition(key="context_id", match=MatchValue(value=CTX)),
        FieldCondition(key="resource_id", match=MatchValue(value="catalog")),
    ]


def test_qdrant_scope_composes_with_field_filters_and_tags():
    built = _build_search_filter(
        WS,
        CTX,
        OWNER,
        is_shared_context=True,
        filters={
            RESOURCE_SCOPE_FILTER_KEY: "catalog",
            RESOURCE_FIELDS_FILTER_KEY: {"lang": ["en"]},
            "tags": ["shoes"],
            "tags_match": "all",
        },
    )
    assert built is not None
    keys = [getattr(c, "key", None) for c in built.must]
    assert "resource_id" in keys
    assert "metadata.lang" in keys
    assert "tags" in keys


def test_qdrant_without_the_key_has_no_scope():
    built = _build_search_filter(WS, CTX, OWNER, is_shared_context=True, filters={"type": "x"})
    assert built is not None
    assert all(getattr(c, "key", None) != "resource_id" for c in built.must)


def test_qdrant_refuses_a_malformed_scope():
    with pytest.raises(ValueError):
        _build_search_filter(
            WS, CTX, OWNER, is_shared_context=True, filters={RESOURCE_SCOPE_FILTER_KEY: ""}
        )


# ---------------------------------------------------------------------------
# LanceDB
# ---------------------------------------------------------------------------


def test_lance_prefilters_on_the_serialized_key():
    where = build_lance_filter(
        WS, CTX, OWNER, is_shared_context=True, filters={RESOURCE_SCOPE_FILTER_KEY: "catalog"}
    )
    assert where == (
        f"workspace_id = '{WS}' AND context_id = '{CTX}' "
        'AND payload_json LIKE \'%"resource_id": "catalog"%\''
    )


def test_the_lance_prefilter_matches_the_stored_serialization():
    """``payload_json`` is written with ``json.dumps(..., ensure_ascii=False)``."""
    stored = json.dumps({"summary": "x", "resource_id": "cat-1_a"}, ensure_ascii=False)
    assert '"resource_id": "cat-1_a"' in stored


def test_lance_does_not_prefilter_a_slug_outside_the_slug_pattern():
    """Such a value is checked on the parsed payload only (no LIKE escaping needed)."""
    where = build_lance_filter(
        WS, CTX, OWNER, is_shared_context=True, filters={RESOURCE_SCOPE_FILTER_KEY: "Cat%'x"}
    )
    assert "payload_json" not in where


def test_lance_without_the_key_is_unchanged():
    assert build_lance_filter(WS, CTX, OWNER, is_shared_context=True, filters={"type": "x"}) == (
        f"workspace_id = '{WS}' AND context_id = '{CTX}' AND type = 'x'"
    )


def test_lance_still_refuses_field_filters_with_a_scope():
    with pytest.raises(ValueError):
        build_lance_filter(
            WS,
            CTX,
            OWNER,
            is_shared_context=True,
            filters={
                RESOURCE_SCOPE_FILTER_KEY: "catalog",
                RESOURCE_FIELDS_FILTER_KEY: {"a": ["b"]},
            },
        )


def test_the_lance_post_check_keeps_the_resource_points_only():
    rows = [
        {"id": "a", "payload": {"resource_id": "catalog", "metadata": {}}},
        {"id": "b", "payload": {"summary": "a note"}},
        # A LIKE wildcard match (``_``) or a nested key: not the point's own key.
        {"id": "c", "payload": {"resource_id": "catalogX"}},
        {"id": "d", "payload": {"metadata": {"resource_id": "catalog"}}},
        {"id": "e", "payload": None},
    ]
    assert [r["id"] for r in filter_results_by_resource_scope(rows, "catalog")] == ["a"]
