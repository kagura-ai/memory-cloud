"""``compile_memory_filters`` with ``tag_groups``: one array overlap per group, ANDed."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from services.memory_listing import compile_memory_filters, list_memories
from tests._tag_group_cases import CASES, EQUIVALENT, ROWS
from tests.services.test_memory_listing import _row, _scope
from utils.tag_normalize import TAG_GROUPS_FILTER_KEY


def _sql(filters: dict[str, Any]) -> list[str]:
    return [
        str(p.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
        for p in compile_memory_filters(filters)
    ]


def test_one_overlap_per_group():
    compiled = _sql({"tag_groups": [["A", "B", "A"], ["C"], ["A"]]})
    assert len(compiled) == 3
    assert all("memories.tags && " in p for p in compiled)
    assert [[t for t in "ABC" if f"'{t}'" in p] for p in compiled] == [["A", "B"], ["C"], ["A"]]


def test_one_group_is_the_any_filter():
    assert _sql({"tag_groups": [["A", "B"]]}) == _sql({"tags": ["A", "B"]})


def test_the_other_filters_stay():
    assert (
        len(_sql({"type": "note", "tag_groups": [["A"], ["B"]], "importance": {"gte": 0.5}})) == 4
    )


@pytest.mark.parametrize("value", [None, [], [[]], ["A"], [["A"], [""]], "A", '[["A"]]'])
def test_a_malformed_value_is_refused(value):
    with pytest.raises(ValueError, match="^tag_groups"):
        compile_memory_filters({"tag_groups": value})


@pytest.mark.parametrize(
    "flat", [{"tags": ["A"]}, {"tags": []}, {"tags_match": "any"}, {"tags_normalize": False}]
)
def test_not_beside_the_flat_keys(flat):
    for filters in ({"tag_groups": [["A"]], **flat}, {**flat, "tag_groups": [["A"]]}):
        with pytest.raises(ValueError, match="^tag_groups cannot be combined"):
            compile_memory_filters(filters)


def test_the_internal_key_stays_an_unknown_filter():
    for more in ({}, {"tag_groups": [["A"]]}, {"tags": ["A"]}):
        with pytest.raises(ValueError, match="unknown filter '_tag_groups'"):
            compile_memory_filters({TAG_GROUPS_FILTER_KEY: [["A"]], **more})


@pytest.mark.asyncio
async def test_the_shared_cases(db_session):
    ws, ctx = await _scope(db_session, "tg-owner", private=False)
    labels = {
        (await _row(db_session, "tg-owner", ws, ctx, tags=tags)).id: label
        for label, tags in ROWS.items()
    }

    async def select(filters: dict[str, Any]) -> list[str]:
        page = await list_memories(db_session, context_id=ctx, owner_user_id=None, filters=filters)
        assert page.total == len(page.rows)
        return sorted(labels[row.id] for row in page.rows)

    for case, (groups, expected) in CASES.items():
        assert await select({"tag_groups": groups}) == sorted(expected), case
    for case, (tags, match) in EQUIVALENT.items():
        assert await select({"tags": tags, "tags_match": match}) == sorted(CASES[case][1]), case
