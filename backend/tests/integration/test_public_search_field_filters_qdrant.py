"""Integration: the public search's field filter against a live Qdrant (#3261).

Resource points are built as the indexer builds them (``_project_payload`` +
``build_resource_point``) for the feed kinds ``product``, ``faq`` and
``page`` with an owner-declared ``lang``, next to one ordinary memory point
and one resource point of another context. ``SearchService.hybrid_search``
runs for real against PostgreSQL and a throwaway collection (only the query
embedding is doubled) with the internal ``_resource_fields`` filter the route
passes, in ``hybrid``, ``semantic`` and ``keyword`` mode.

The collection starts without the ``metadata.record_type`` index, so the
first pass covers rows indexed before the index existed; the same searches
are then repeated after the late-index pass built it.

Skipped when ``QDRANT_URL`` is unreachable (and by ``db_session`` when
Postgres is). Run with::

    make test-integration
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
import pytest_asyncio
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import PointStruct, SparseVector

from db import qdrant as qdrant_module
from db.qdrant import (
    KAGURA_MEMORIES_BM25_VECTOR_NAME,
    KAGURA_MEMORIES_VECTOR_NAME,
    RESOURCE_RECORD_TYPE_FIELD,
    _create_missing_payload_indexes,
    ensure_kagura_memories_collection,
    get_collection_name,
)
from models.auth import Context, Workspace, WorkspaceMember, WorkspaceRole
from services.resource_indexer import ResourceIndexer, build_resource_point
from services.search_service import SearchService
from utils.resource_field_filter import RESOURCE_FIELDS_FILTER_KEY
from utils.sparse_vector import build_resource_sparse_vector

pytestmark = pytest.mark.asyncio

_DIM = 8
_OWNER = "filter_owner"
_RESOURCE = "catalog"
_MODES = ("hybrid", "semantic", "keyword")
_SCHEMA = SimpleNamespace(
    field_definitions=[
        {"name": "title", "type": "text", "index_hint": "fulltext,vector"},
        {"name": "record_type", "type": "text", "index_hint": ""},
        {"name": "lang", "type": "text", "index_hint": "facet"},
        {"name": "note", "type": "text", "classification": "internal", "index_hint": "facet"},
        # Declared text, but nothing checks a written value against the type.
        {"name": "year", "type": "text", "index_hint": "facet"},
    ]
)
# doc_id -> (record_type, lang); every title shares the query word.
_ROWS: dict[str, tuple[str, str | list[str]]] = {
    "p1": ("product", "en"),
    "p2": ("product", "ja"),
    "f1": ("faq", "en"),
    "f2": ("faq", "ja"),
    "g1": ("page", ["en", "ja"]),
}


def _qdrant_url() -> str:
    return os.getenv("QDRANT_URL", "http://localhost:6333")


def _vector(seed: int) -> list[float]:
    return [1.0] + [((seed * 7 + i) % 5) / 10 for i in range(_DIM - 1)]


class _Embed:
    """The query embedding: a fixed vector, no provider call."""

    provider = "test"
    model = "it-field-filter"
    dimensions = _DIM

    async def embed_with_usage(self, *_a: Any, **_k: Any) -> tuple[list[float], int]:
        return _vector(0), 0

    async def resolve_paid_by(self, *_a: Any, **_k: Any) -> str:
        return "platform"


@pytest_asyncio.fixture(loop_scope="session")
async def qdrant(monkeypatch) -> AsyncIterator[AsyncQdrantClient]:
    """A live client, also installed as the module client ``db.qdrant`` uses."""
    client = AsyncQdrantClient(url=_qdrant_url(), timeout=5)
    try:
        await client.get_collections()
    except Exception as exc:  # noqa: BLE001 — intentional broad skip guard
        await client.close()
        pytest.skip(f"Qdrant unreachable at {_qdrant_url()}: {exc}")
    monkeypatch.setattr(qdrant_module, "_qdrant_client", client)
    yield client
    await client.close()


def _resource_point(context: Any, doc_id: str, fields: dict[str, Any], seed: int) -> PointStruct:
    projected = ResourceIndexer._project_payload(None, fields, _SCHEMA)  # type: ignore[arg-type]
    return build_resource_point(
        context=context,
        resource_id=_RESOURCE,
        doc_id=doc_id,
        version=1,
        content=projected["fulltext_content"],
        projected=projected,
        embedding=_vector(seed),
        updated_at=datetime(2026, 12, 1),
        memory_id=uuid4(),
        user_id=_OWNER,
        memory_type="resource_data",
        tags=[],
    )


def _memory_point(context: Any) -> PointStruct:
    """An ordinary memory of the context: no ``metadata`` key at all."""
    content = "title: widget handbook note"
    indices, values = build_resource_sparse_vector(content, None)
    memory_id = str(uuid4())
    return PointStruct(
        id=memory_id,
        vector={
            KAGURA_MEMORIES_VECTOR_NAME: _vector(99),
            KAGURA_MEMORIES_BM25_VECTOR_NAME: SparseVector(indices=indices, values=values),
        },
        payload={
            "workspace_id": str(context.workspace_id),
            "context_id": str(context.id),
            "user_id": _OWNER,
            "summary": content,
            "content": content,
            "type": "note",
            "tags": [],
            "memory_id": memory_id,
        },
    )


@pytest_asyncio.fixture(loop_scope="session")
async def seeded(db_session, qdrant: AsyncQdrantClient) -> AsyncIterator[dict[str, Any]]:
    collection = get_collection_name(f"it-field-filter-{uuid4().hex[:10]}", _DIM)
    await ensure_kagura_memories_collection(_DIM, collection)
    # Rows indexed before the index existed: start without it.
    await qdrant.delete_payload_index(collection, RESOURCE_RECORD_TYPE_FIELD, wait=True)
    workspace = Workspace(id=uuid4(), name="Field Filter Test", owner_user_id=_OWNER)
    db_session.add(workspace)
    await db_session.flush()
    db_session.add(
        WorkspaceMember(workspace_id=workspace.id, user_id=_OWNER, role=WorkspaceRole.OWNER)
    )
    contexts = [
        Context(
            id=uuid4(),
            workspace_id=workspace.id,
            name=f"ff_{uuid4().hex[:8]}",
            display_name="Field Filter",
            created_by=_OWNER,
            is_private=False,
            is_public=True,
        )
        for _ in range(2)
    ]
    db_session.add_all(contexts)
    await db_session.flush()
    mine, other = contexts
    points = [
        _resource_point(
            mine,
            doc_id,
            {
                "title": f"widget {kind} {doc_id}",
                "record_type": kind,
                "lang": lang,
                "note": "hidden",
            },
            seed,
        )
        for seed, (doc_id, (kind, lang)) in enumerate(_ROWS.items(), start=1)
    ]
    points.append(_memory_point(mine))
    # Another context's faq row: never returned for this context.
    points.append(
        _resource_point(
            other, "x1", {"title": "widget faq x1", "record_type": "faq", "lang": "en"}, 9
        )
    )
    await qdrant.upsert(collection, points=points, wait=True)
    try:
        yield {"collection": collection, "context": mine, "other": other, "db": db_session}
    finally:
        await qdrant.delete_collection(collection)


async def _docs(seeded: dict[str, Any], mode: str, fields: dict[str, list[str]]) -> set[str]:
    context = seeded["context"]
    with patch(
        "services.search_service.resolve_routing_from_config",
        lambda *_a, **_k: (seeded["collection"], _Embed()),
    ):
        hits = await SearchService(seeded["db"]).hybrid_search(
            query="widget",
            user_id=_OWNER,
            workspace_id=str(context.workspace_id),
            context_id=str(context.id),
            k=20,
            use_rerank=False,
            search_mode=mode,  # type: ignore[arg-type]
            filters={RESOURCE_FIELDS_FILTER_KEY: fields},
        )
    payloads = [h.get("payload") or {} for h in hits]
    assert all(p.get("context_id") == str(context.id) for p in payloads)
    return {str(p.get("doc_id")) for p in payloads}


_CASES: list[tuple[dict[str, list[str]], set[str]]] = [
    ({"record_type": ["faq"]}, {"f1", "f2"}),
    ({"record_type": ["faq", "page"]}, {"f1", "f2", "g1"}),
    ({"record_type": ["product", "faq"], "lang": ["en"]}, {"p1", "f1"}),
    ({"lang": ["ja"]}, {"p2", "f2", "g1"}),
    ({"record_type": ["FAQ"]}, set()),
    ({"record_type": ["review"]}, set()),
    # Not public: never written to metadata, so nothing matches.
    ({"note": ["hidden"]}, set()),
]


async def _assert_all_modes(seeded: dict[str, Any]) -> None:
    for mode in _MODES:
        for fields, expected in _CASES:
            assert await _docs(seeded, mode, fields) == expected, (mode, fields)


async def test_unfiltered_baseline_holds_every_row_of_the_context(seeded) -> None:
    context = seeded["context"]
    with patch(
        "services.search_service.resolve_routing_from_config",
        lambda *_a, **_k: (seeded["collection"], _Embed()),
    ):
        hits = await SearchService(seeded["db"]).hybrid_search(
            query="widget",
            user_id=_OWNER,
            workspace_id=str(context.workspace_id),
            context_id=str(context.id),
            k=20,
            use_rerank=False,
            search_mode="hybrid",
        )
    docs = {str((h.get("payload") or {}).get("doc_id")) for h in hits}
    # Five resource rows and the memory (doc_id None).
    assert docs == {*_ROWS, "None"}


async def test_filters_match_only_their_rows_before_and_after_the_index(
    seeded, qdrant: AsyncQdrantClient
) -> None:
    collection = seeded["collection"]
    info = await qdrant.get_collection(collection)
    assert RESOURCE_RECORD_TYPE_FIELD not in (info.payload_schema or {})

    await _assert_all_modes(seeded)

    created = await _create_missing_payload_indexes(
        qdrant, collection, set(info.payload_schema or {})
    )
    assert created == [RESOURCE_RECORD_TYPE_FIELD]
    for _ in range(100):
        schema = (await qdrant.get_collection(collection)).payload_schema or {}
        entry = schema.get(RESOURCE_RECORD_TYPE_FIELD)
        if entry is not None and (entry.points or 0) >= len(_ROWS) + 1:
            break
        await asyncio.sleep(0.05)
    else:
        pytest.fail("metadata.record_type index was not built")

    await _assert_all_modes(seeded)


async def test_a_memory_id_of_another_context_is_never_returned(seeded) -> None:
    for mode in _MODES:
        docs = await _docs(seeded, mode, {"record_type": ["faq"], "lang": ["en"]})
        assert docs == {"f1"}
        assert "x1" not in docs


async def test_a_value_stored_as_a_number_never_matches_its_string(
    seeded, qdrant: AsyncQdrantClient
) -> None:
    """Values match as strings only: a declared-text field written as a JSON
    number keeps the number in ``metadata`` and is not matched by its digits
    (the request takes strings only)."""
    context = seeded["context"]
    await qdrant.upsert(
        seeded["collection"],
        points=[
            _resource_point(
                context, "y1", {"title": "widget page y1", "record_type": "page", "year": 2024}, 11
            ),
            _resource_point(
                context,
                "y2",
                {"title": "widget page y2", "record_type": "page", "year": "2024"},
                12,
            ),
        ],
        wait=True,
    )
    with patch(
        "services.search_service.resolve_routing_from_config",
        lambda *_a, **_k: (seeded["collection"], _Embed()),
    ):
        hits = await SearchService(seeded["db"]).hybrid_search(
            query="widget",
            user_id=_OWNER,
            workspace_id=str(context.workspace_id),
            context_id=str(context.id),
            k=20,
            use_rerank=False,
            search_mode="hybrid",
        )
    years = {
        str(p.get("doc_id")): (p.get("metadata") or {}).get("year")
        for p in ((h.get("payload") or {}) for h in hits)
        if str(p.get("doc_id")) in {"y1", "y2"}
    }
    assert years == {"y1": 2024, "y2": "2024"}
    for mode in _MODES:
        assert await _docs(seeded, mode, {"year": ["2024"]}) == {"y2"}, mode
