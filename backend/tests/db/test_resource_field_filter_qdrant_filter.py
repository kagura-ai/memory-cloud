"""#3261: the field filter of the public search in the store filter builders.

The Qdrant builder turns ``_resource_fields`` into one ``metadata.<field>``
``MatchAny`` per field, appended to ``must`` next to the isolation
conditions: OR within a field, AND across fields. The LanceDB builder has no
``metadata`` column and refuses the key (a silently dropped filter would
widen the search). Recall strips the key from a caller's filters.
"""

from __future__ import annotations

import pytest
from qdrant_client.models import FieldCondition, MatchAny, MatchValue

from db.lance_store import build_lance_filter
from db.qdrant import _build_search_filter
from utils.resource_field_filter import RESOURCE_FIELDS_FILTER_KEY
from utils.tag_normalize import INTERNAL_RECALL_FILTER_KEYS

WS = "11111111-1111-4111-8111-111111111111"
CTX = "22222222-2222-4222-8222-222222222222"
OWNER = "owner-user"


def _must(filters):
    built = _build_search_filter(WS, CTX, OWNER, is_shared_context=True, filters=filters)
    assert built is not None
    return built.must


def _isolation():
    return [
        FieldCondition(key="workspace_id", match=MatchValue(value=WS)),
        FieldCondition(key="context_id", match=MatchValue(value=CTX)),
    ]


def test_one_field_is_one_match_any_on_its_metadata_key():
    must = _must({RESOURCE_FIELDS_FILTER_KEY: {"record_type": ["page", "faq"]}})
    assert must == [
        *_isolation(),
        FieldCondition(key="metadata.record_type", match=MatchAny(any=["faq", "page"])),
    ]


def test_fields_are_and_values_are_or():
    must = _must({RESOURCE_FIELDS_FILTER_KEY: {"record_type": ["faq"], "lang": ["en", "ja"]}})
    assert must[2:] == [
        FieldCondition(key="metadata.lang", match=MatchAny(any=["en", "ja"])),
        FieldCondition(key="metadata.record_type", match=MatchAny(any=["faq"])),
    ]


def test_the_isolation_conditions_stay_in_a_private_context():
    built = _build_search_filter(
        WS, CTX, OWNER, filters={RESOURCE_FIELDS_FILTER_KEY: {"lang": ["en"]}}
    )
    keys = [c.key for c in built.must]
    assert keys == ["workspace_id", "context_id", "user_id", "metadata.lang"]


def test_it_composes_with_the_other_filters():
    must = _must({"type": "resource_data", RESOURCE_FIELDS_FILTER_KEY: {"lang": ["en"]}})
    assert FieldCondition(key="type", match=MatchValue(value="resource_data")) in must
    assert FieldCondition(key="metadata.lang", match=MatchAny(any=["en"])) in must


@pytest.mark.parametrize("filters", [None, {}, {"type": "note"}])
def test_without_the_key_the_filter_is_todays(filters):
    built = _build_search_filter(WS, CTX, OWNER, is_shared_context=True, filters=filters)
    assert not any(str(c.key).startswith("metadata.") for c in built.must)


@pytest.mark.parametrize(
    "value",
    [{}, {"record_type": []}, {"record_type": [1]}, {"a.b": ["v"]}, ["faq"], "faq", None],
)
def test_a_malformed_value_raises(value):
    with pytest.raises(ValueError):
        _build_search_filter(
            WS, CTX, OWNER, is_shared_context=True, filters={RESOURCE_FIELDS_FILTER_KEY: value}
        )


def test_lance_refuses_the_key():
    with pytest.raises(ValueError):
        build_lance_filter(
            WS,
            CTX,
            OWNER,
            is_shared_context=True,
            filters={RESOURCE_FIELDS_FILTER_KEY: {"record_type": ["faq"]}},
        )


def test_lance_without_the_key_is_unchanged():
    assert build_lance_filter(WS, CTX, OWNER, is_shared_context=True, filters={"type": "x"}) == (
        f"workspace_id = '{WS}' AND context_id = '{CTX}' AND type = 'x'"
    )


def test_recall_strips_the_key_from_a_caller():
    assert RESOURCE_FIELDS_FILTER_KEY in INTERNAL_RECALL_FILTER_KEYS


def test_a_chunk_point_of_a_resource_row_carries_the_filtered_key():
    """Chunk points copy their row's payload, ``metadata`` included, so a field
    filter matches them too; the dense search collapses them to their row."""
    from utils.content_chunks import build_chunk_payload

    row = {
        "workspace_id": WS,
        "context_id": CTX,
        "metadata": {"record_type": "faq", "lang": "en"},
        "summary_tokens": "t",
    }
    chunk = build_chunk_payload(
        row, memory_id="33333333-3333-4333-8333-333333333333", chunk_index=0, chunk_text="x"
    )
    assert chunk["metadata"] == {"record_type": "faq", "lang": "en"}
    assert "summary_tokens" not in chunk
