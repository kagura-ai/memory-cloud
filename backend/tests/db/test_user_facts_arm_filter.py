"""#3068: the user facts lane's marked arm in the filter builders.

``_user_facts_arm`` is read by the Qdrant builder and by
``recall_row_predicates`` (which a lane row's supersede suggestion goes
through); the LanceDB builder deliberately does not read it (the lane keeps
``type='fact'`` there). The Qdrant builder ignores unknown keys silently, so a
forgotten handler would widen the search: each one is pinned here.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from qdrant_client.models import FieldCondition, Filter, MatchAny, MatchValue
from sqlalchemy.dialects import postgresql

from db.lance_store import build_lance_filter
from db.qdrant import _build_search_filter
from services.memory_listing import recall_row_predicates
from utils.resource_field_filter import RESOURCE_FIELDS_FILTER_KEY, RESOURCE_SCOPE_FILTER_KEY
from utils.tag_normalize import INTERNAL_RECALL_FILTER_KEYS, TAG_GROUPS_FILTER_KEY
from utils.user_facts_arm import USER_FACTS_ARM_FILTER_KEY, arm_author_ids

WS = "11111111-1111-4111-8111-111111111111"
CTX = "22222222-2222-4222-8222-222222222222"
ME = "local:admin"
LINKED = "google-oauth2|123"


def _arm(filters):
    built = _build_search_filter(WS, CTX, ME, is_shared_context=True, filters=filters)
    nested = [c for c in built.must if isinstance(c, Filter)]
    plain = [c for c in built.must if isinstance(c, FieldCondition)]
    return nested, plain


def test_the_arm_is_fact_or_a_marked_row_of_the_authors():
    nested, plain = _arm({USER_FACTS_ARM_FILTER_KEY: [LINKED, ME]})
    assert all(c.key != "type" for c in plain)
    (arm,) = nested
    fact, marked = arm.should
    assert fact == FieldCondition(key="type", match=MatchValue(value="fact"))
    assert marked.must == [
        FieldCondition(key="user_fact", match=MatchValue(value=True)),
        FieldCondition(key="user_id", match=MatchAny(any=sorted([ME, LINKED]))),
    ]


@pytest.mark.parametrize("value", [[], None, "u-1", [""], [1], {"a": 1}])
def test_a_malformed_arm_keeps_the_fact_arm_only(value):
    nested, plain = _arm({USER_FACTS_ARM_FILTER_KEY: value})
    assert nested == []
    assert FieldCondition(key="type", match=MatchValue(value="fact")) in plain


def test_without_the_key_nothing_changes():
    nested, plain = _arm({"type": "note"})
    assert nested == []
    assert [c for c in plain if c.key == "type"] == [
        FieldCondition(key="type", match=MatchValue(value="note"))
    ]


def test_the_arm_holds_in_a_private_context_next_to_the_author_filter():
    built = _build_search_filter(
        WS, CTX, ME, filters={USER_FACTS_ARM_FILTER_KEY: [ME]}, owner_ids=[ME, LINKED]
    )
    assert any(isinstance(c, Filter) for c in built.must)
    assert any(getattr(c, "key", None) == "user_id" for c in built.must)


def test_lance_does_not_read_the_arm():
    where = build_lance_filter(
        WS, CTX, ME, is_shared_context=True, filters={USER_FACTS_ARM_FILTER_KEY: [ME]}
    )
    assert "user_fact" not in where


def _sql(predicates) -> str:
    return " AND ".join(
        str(p.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
        for p in predicates
    )


def test_recall_row_predicates_carry_the_same_arm():
    sql = _sql(recall_row_predicates({USER_FACTS_ARM_FILTER_KEY: [LINKED, ME]}))
    assert "memories.type = 'fact' OR" in sql
    assert "memories.user_fact IS true" in sql
    assert "memories.user_fact_digest = memories.embedded_text_digest" in sql
    assert f"memories.user_id IN ('{LINKED}', '{ME}')" in sql
    # No hash is computed in SQL.
    assert "md5" not in sql.lower()


def test_recall_row_predicates_with_a_malformed_arm_keep_fact_only():
    sql = _sql(recall_row_predicates({USER_FACTS_ARM_FILTER_KEY: []}))
    assert sql == "memories.type = 'fact'"


def test_arm_author_ids():
    assert arm_author_ids({}) is None
    assert arm_author_ids(None) is None
    assert arm_author_ids({USER_FACTS_ARM_FILTER_KEY: ["b", "a", "b"]}) == ["a", "b"]
    assert arm_author_ids({USER_FACTS_ARM_FILTER_KEY: ["a", None]}) == []


def test_recall_strips_both_internal_keys_from_a_caller():
    assert {
        TAG_GROUPS_FILTER_KEY,
        USER_FACTS_ARM_FILTER_KEY,
        RESOURCE_FIELDS_FILTER_KEY,
        RESOURCE_SCOPE_FILTER_KEY,
    } == INTERNAL_RECALL_FILTER_KEYS


# ------------------------------------------------------ own_author_ids


@pytest.mark.asyncio
async def test_own_author_ids_widens_to_links_only_where_the_caller_opens_the_context():
    from services.search_service import own_author_ids

    async def links(_db, user_id):
        return frozenset({user_id, LINKED})

    ctx = uuid4()
    with (
        patch("services.search_service.linked_user_ids", links),
        patch("services.search_service.opens_contexts_as_self", AsyncMock(return_value=True)),
    ):
        assert await own_author_ids(None, ME, workspace_id=uuid4(), context_ids=[ctx]) == sorted(
            [ME, LINKED]
        )
    with (
        patch("services.search_service.linked_user_ids", links),
        patch("services.search_service.opens_contexts_as_self", AsyncMock(return_value=False)),
    ):
        assert await own_author_ids(None, ME, workspace_id=uuid4(), context_ids=[ctx]) == [ME]


@pytest.mark.asyncio
async def test_own_author_ids_without_links_reads_no_membership():
    from services.search_service import own_author_ids

    async def only_self(_db, user_id):
        return frozenset({user_id})

    gate = AsyncMock(return_value=True)
    with (
        patch("services.search_service.linked_user_ids", only_self),
        patch("services.search_service.opens_contexts_as_self", gate),
    ):
        assert await own_author_ids(None, ME, workspace_id=uuid4(), context_ids=[uuid4()]) == [ME]
    gate.assert_not_awaited()
