"""#3317: which rows count as missing their point, and which contexts are walked.

The pass against Postgres, Qdrant and LanceDB, with its races and the embedding
sweep after it, is in tests/integration/test_missing_points_db.py.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

from services.resource_indexer import resource_point_id
from tasks import missing_points as task

CONTEXT = uuid4()
OTHER = str(uuid4())
SLUG = "docs"


def _row(**values: Any) -> task._Row:
    row_id = values.pop("id", uuid4())
    return task._Row(
        **{
            "id": row_id,
            "summary_embedding_id": row_id,
            "resource_id": None,
            "resource_doc_id": None,
            "resource_version": None,
            "updated_at": None,
            "embedding_attempted_at": datetime(2026, 1, 1),
            **values,
        }
    )


def _resource(**values: Any) -> task._Row:
    return _row(
        **{
            "summary_embedding_id": resource_point_id(SLUG, "d1", 1),
            "resource_id": SLUG,
            "resource_doc_id": "d1",
            "resource_version": 1,
            **values,
        }
    )


def _verdict(row: task._Row, points: dict, *, slug: str | None = SLUG, lance: bool = False) -> str:
    return task._verdict(row, points, CONTEXT, slug, lance=lance)


def test_a_plain_row_owns_the_point_under_its_id():
    row = _row()
    assert _verdict(row, {str(row.id): str(CONTEXT)}) == "present"
    assert _verdict(row, {}) == "missing"
    never_named = _row(summary_embedding_id=None)
    assert _verdict(never_named, {str(never_named.id): str(CONTEXT)}) == "present"


def test_a_point_recall_cannot_match_to_the_context_is_missing():
    """The re-queued row's upsert replaces the whole payload."""
    row = _row()
    assert _verdict(row, {str(row.id): OTHER}) == "missing"
    assert _verdict(row, {str(row.id): None}) == "missing"


def test_a_row_that_names_a_point_it_does_not_own_is_present_under_either_id():
    """An indexed row whose ``details`` were edited: the pipeline writes the row id."""
    named = resource_point_id(SLUG, "d1", 1)
    row = _resource(resource_doc_id="edited")
    assert not row.owns_resource_point
    assert set(row.point_ids) == {str(named), str(row.id)}
    assert _verdict(row, {str(named): str(CONTEXT)}) == "present"
    assert _verdict(row, {str(row.id): str(CONTEXT)}) == "present"
    assert _verdict(row, {str(named): OTHER}) == "missing"
    assert _verdict(row, {}) == "missing"


def test_a_resource_point_belongs_to_the_holder_of_the_slug():
    row = _resource()
    point = str(row.summary_embedding_id)
    assert row.point_ids == (point,)
    assert _verdict(row, {point: str(CONTEXT)}) == "present"
    assert _verdict(row, {}) == "missing"
    # A point under the row id is not the document's point.
    assert _verdict(row, {str(row.id): str(CONTEXT)}) == "missing"
    # Another context's document, or a released slug: the holder repair's rows.
    assert _verdict(row, {point: OTHER}) == "resource"
    assert _verdict(row, {}, slug=None) == "resource"
    assert _verdict(row, {}, slug="renamed") == "resource"


def test_the_lancedb_store_holds_no_resource_points():
    assert _verdict(_resource(), {}, lance=True) == "resource"
    assert _verdict(_row(), {}, lance=True) == "missing"


def _plan(**values: Any) -> task.MissingPoints:
    return task.MissingPoints(dry_run=True, **values)


def test_a_run_that_found_no_point_at_all_is_refused_above_the_threshold():
    most = task.MAX_MISSING_WITHOUT_ANY_POINT
    assert most == 20
    assert task.store_refusal(_plan(rows=most, missing=most)) is None
    refusal = task.store_refusal(_plan(rows=most + 1, missing=most + 1))
    assert refusal is not None and "QDRANT_URL" in refusal and "--store-was-lost" in refusal
    # Rows that are not compared (resource rows left) do not hide an empty store.
    assert task.store_refusal(_plan(rows=30, missing=21, resource_rows_left=9))


def test_a_store_that_holds_some_point_is_not_refused():
    assert task.store_refusal(_plan(rows=500, missing=499, points_found=1)) is None


def test_one_absent_collection_is_refused_whatever_the_counts():
    report = task.ContextReport(CONTEXT, rows=1, missing=1, absent_collection="kagura_memories_x")
    refusal = task.store_refusal(_plan(rows=90, missing=1, points_found=89, reports=[report]))
    assert refusal is not None
    assert "kagura_memories_x" in refusal and "KAGURA_LANCE_DB_PATH" in refusal


def _db() -> MagicMock:
    db = MagicMock()
    db.rollback = AsyncMock()
    db.commit = AsyncMock()
    db.scalar = AsyncMock(return_value=None)
    return db


async def test_a_limited_run_names_the_last_context_and_counts_the_ones_left():
    contexts = [uuid4(), uuid4(), uuid4()]

    async def scan(db, context_id: UUID, result, report, **kwargs) -> None:
        if context_id == contexts[0]:
            raise task._ContextLeft("migrating")
        if context_id == contexts[1]:
            report.missing = 2
            result.missing += 2

    with (
        patch.object(task, "_contexts", AsyncMock(return_value=(contexts, True))),
        patch.object(task, "_scan_context", side_effect=scan),
    ):
        result = await task.run_missing_points(_db(), limit=3)

    assert (result.contexts, result.missing, result.migrating_contexts) == (3, 2, 1)
    assert [(r.context_id, r.missing, r.left) for r in result.reports] == [
        (contexts[0], 0, "migrating"),
        (contexts[1], 2, None),
    ]
    assert (result.stopped, result.last_context) == ("limit", contexts[2])


@pytest.mark.parametrize(
    ("holding", "expected"), [((), False), (("kagura_memories_b_8",), True), (("routed",), False)]
)
async def test_only_a_second_collection_means_a_migration(holding, expected):
    async def has_points(name: str, context_id: str) -> bool:
        return name in holding

    with (
        patch.object(
            task,
            "list_memory_collections",
            AsyncMock(return_value=["kagura_memories_b_8", "routed"]),
        ),
        patch.object(task, "collection_has_context_points", side_effect=has_points),
    ):
        assert await task._under_migration(CONTEXT, "routed") is expected
