"""Which row a public search hit names (``mcp_server.public.scope``).

Public MCP ``recall`` and the REST public search both resolve a hit through
these helpers: a hit names a published document only through the row's id or
the row's current resource point (``summary_embedding_id``). Any other point
names no row, whatever its payload says; the stored document fields come from
the current point only.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

from mcp_server.public.scope import (
    documents_by_point,
    is_document_point,
    rows_named_by_points,
)
from services.resource_indexer import resource_point_id


def _row(doc_id: str = "sku-9", version: int = 2, **overrides: Any) -> SimpleNamespace:
    """A published document: the indexer's row of ``doc_id`` at ``version``."""
    fields: dict[str, Any] = {
        "id": uuid4(),
        "resource_id": "catalog",
        "resource_doc_id": doc_id,
        "resource_version": version,
        "summary_embedding_id": resource_point_id("catalog", doc_id, version),
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def test_a_document_is_named_by_its_id_and_its_current_point() -> None:
    row = _row()
    index = documents_by_point([row])
    assert index == {row.id: row, row.summary_embedding_id: row}


def test_a_previous_version_point_names_no_row() -> None:
    row = _row(version=2)
    index = documents_by_point([row])
    assert resource_point_id("catalog", "sku-9", 1) not in index


def test_a_row_that_is_not_a_published_document_is_left_out() -> None:
    edited = _row(resource_doc_id="sku-9-edited")  # names the old key's point
    note = _row(resource_doc_id=None, resource_version=None)
    note.summary_embedding_id = note.id
    kept = _row("sku-1")
    assert documents_by_point([edited, note, kept]) == {
        kept.id: kept,
        kept.summary_embedding_id: kept,
    }


def test_only_the_current_point_is_the_document_point() -> None:
    row = _row()
    assert is_document_point(row, row.summary_embedding_id)
    assert not is_document_point(row, row.id)
    assert not is_document_point(row, resource_point_id("catalog", "sku-9", 1))
    assert not is_document_point(row, None)


def test_the_read_selects_rows_by_id_or_by_current_point() -> None:
    ids = [UUID(int=1), UUID(int=2)]
    sql = str(rows_named_by_points(ids).compile())
    assert "memories.id IN" in sql
    assert "memories.summary_embedding_id IN" in sql
    assert " OR " in sql
