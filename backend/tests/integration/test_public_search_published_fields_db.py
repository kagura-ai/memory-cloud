"""The REST public search returns the published resource's public fields only.

``POST /api/v1/public/{context_id}/search`` driven end to end against the test
database and a real vector store (Qdrant at ``QDRANT_URL``, and LanceDB in a
temporary directory), in every search mode. Only the embedding call and the
request gates (buckets, budget, capacity, slot, usage log) are stubbed.

The context publishes a resource whose document was indexed while its
``cost`` field was public; the resource's latest schema (version 2) no longer
classifies it as public. A member's hand-written note in the same context
names the same product. The search returns the document only, with the fields
version 2 classifies as public, and nothing else of the row or its point.

Skipped when Qdrant is unreachable (the Qdrant case) or Postgres is (by
``db_session``). Writes to throwaway, uniquely named collections, deleted
afterwards; the rows are rolled back with the session.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from qdrant_client import AsyncQdrantClient

from api.routes import public_search as route
from api.routes.public_search import PublicSearchRequest, public_search
from config.settings import get_settings
from db import qdrant as qdrant_module
from db.qdrant import (
    KAGURA_MEMORIES_BM25_VECTOR_NAME,
    KAGURA_MEMORIES_VECTOR_NAME,
    add_memory_to_qdrant,
    ensure_kagura_memories_collection,
)
from db.vector_store import get_active_store, reset_vector_store
from models.auth import Context, User, Workspace, WorkspaceMember, WorkspaceRole
from models.memory import Memory
from models.resource import Resource, ResourceSchema
from services.memory_service import build_memory_point
from services.public_search_filters import SearchFilterRefusedError
from services.resource_indexer import (
    build_resource_point,
    project_resource_payload,
    resource_document_text,
    resource_point_id,
)

_DIM = 8
_VECTOR = [0.1] * _DIM

SEARCH_MODES = ("hybrid", "semantic", "keyword")

PRODUCT = {
    "external_id": "sku-9",
    "title": "Trail shoe",
    "brand": "Acme",
    "cost": 4321,
    "price": 9900,
}

PUBLISHED_KEYS = {
    "doc_id",
    "resource_id",
    "version",
    "updated_at",
    "type",
    "tags",
    "facets",
    "sortable",
    "metadata",
}


def _definitions(*, cost: str) -> list[dict[str, Any]]:
    return [
        {"name": "external_id", "classification": "public"},
        {"name": "title", "description": "Title", "index_hint": "fulltext"},
        {"name": "brand", "type": "text", "classification": "public", "index_hint": "facet"},
        {
            "name": "cost",
            "description": "Unit cost",
            "classification": cost,
            "index_hint": "fulltext,facet,sort",
        },
        {"name": "price", "classification": "public", "index_hint": "sort"},
    ]


def _qdrant_url() -> str:
    return os.getenv("QDRANT_URL", "http://localhost:6333")


@pytest_asyncio.fixture(loop_scope="session", params=["qdrant", "lance"])
async def collection(request, monkeypatch, tmp_path) -> AsyncIterator[str]:
    """A throwaway collection on the backend the test is parametrized with."""
    name = f"kagura_memories_it_pubfields_{uuid4().hex[:12]}"
    if request.param == "lance":
        monkeypatch.setattr(get_settings(), "vector_backend", "lance")
        monkeypatch.setattr(get_settings(), "lance_db_path", str(tmp_path / "lance"))
        reset_vector_store()
        try:
            await ensure_kagura_memories_collection(_DIM, name)
            yield name
        finally:
            reset_vector_store()
        return
    client = AsyncQdrantClient(url=_qdrant_url(), timeout=5)
    try:
        await client.get_collections()
    except Exception as exc:  # noqa: BLE001 - intentional broad skip guard
        await client.close()
        pytest.skip(f"Qdrant unreachable at {_qdrant_url()}: {exc}")
    monkeypatch.setattr(qdrant_module, "_qdrant_client", client)
    await ensure_kagura_memories_collection(_DIM, name)
    try:
        yield name
    finally:
        await client.delete_collection(name)
        await client.close()


@pytest_asyncio.fixture(loop_scope="session")
async def published(db_session, collection) -> SimpleNamespace:
    """A public context publishing a resource: one document and a member's note."""
    db = db_session
    uid = f"pubfields_{uuid4().hex[:10]}"
    owner = User(
        user_id=uid,
        email=f"{uid}@search.example",
        name=uid,
        role="user",
        is_initial_admin=False,
        auth_method="oauth",
    )
    db.add(owner)
    await db.flush()
    workspace = Workspace(id=uuid4(), name="Published", owner_user_id=uid, plan_name="pro")
    db.add(workspace)
    await db.flush()
    db.add(WorkspaceMember(workspace_id=workspace.id, user_id=uid, role=WorkspaceRole.OWNER))
    slug = f"cat-{uuid4().hex[:8]}"
    resource = Resource(id=uuid4(), workspace_id=workspace.id, resource_id=slug, created_by=uid)
    db.add(resource)
    await db.flush()
    db.add_all(
        [
            ResourceSchema(
                resource_pk=resource.id,
                resource_id=slug,
                schema_version=1,
                field_definitions=_definitions(cost="public"),
            ),
            ResourceSchema(
                resource_pk=resource.id,
                resource_id=slug,
                schema_version=2,
                field_definitions=_definitions(cost="internal"),
            ),
        ]
    )
    context = Context(
        id=uuid4(),
        workspace_id=workspace.id,
        name=f"pub_{uuid4().hex[:8]}",
        display_name="Published",
        created_by=uid,
        is_public=True,
        is_private=False,
        resource_id=slug,
    )
    db.add(context)
    await db.flush()

    now = datetime(2026, 11, 2, 9, 0, 0)
    # The document, indexed under version 1 (``cost`` public then).
    projected = project_resource_payload(PRODUCT, _definitions(cost="public"))
    content = resource_document_text(projected, "sku-9")
    doc = Memory(
        id=uuid4(),
        workspace_id=workspace.id,
        context_id=context.id,
        user_id=uid,
        summary=f"[{slug}] sku-9 v1",
        context_summary=content,
        content=json.dumps(PRODUCT),
        type="resource_data",
        scope="persistent",
        client="resource-indexer",
        source="resource_ingest",
        importance=0.5,
        embedding_status="success",
        tags=["sale"],
        details={"resource_id": slug, "doc_id": "sku-9", "version": 1},
        summary_embedding_id=resource_point_id(slug, "sku-9", 1),
        created_at=now,
        updated_at=now,
    )
    # A member's note in the same context: not a document of the resource.
    note = Memory(
        id=uuid4(),
        workspace_id=workspace.id,
        context_id=context.id,
        user_id=uid,
        summary="Trail shoe supplier terms",
        context_summary="supplier notes",
        content="Trail shoe supplier terms: unit cost 4321, renegotiate in spring.",
        type="note",
        scope="persistent",
        client="cli",
        importance=0.9,
        embedding_status="success",
        tags=["internal"],
        details={},
        created_at=now,
        updated_at=now,
    )
    db.add_all([doc, note])
    await db.flush()

    point = build_resource_point(
        context=context,
        resource_id=slug,
        doc_id="sku-9",
        version=1,
        content=content,
        projected=projected,
        embedding=_VECTOR,
        updated_at=datetime(2026, 11, 1, tzinfo=UTC),
        memory_id=doc.id,
        tags=["sale"],
        memory_type="resource_data",
        context_summary=content,
    )
    vectors: dict[str, Any] = point.vector  # type: ignore[assignment]
    sparse = vectors[KAGURA_MEMORIES_BM25_VECTOR_NAME]
    stored = dict(point.payload or {})
    await add_memory_to_qdrant(
        user_id=uid,
        memory_id=point.id,  # type: ignore[arg-type]
        vector=vectors[KAGURA_MEMORIES_VECTOR_NAME],
        payload=dict(stored),
        workspace_id=str(workspace.id),
        context_id=str(context.id),
        sparse_indices=list(sparse.indices),
        sparse_values=list(sparse.values),
        collection_name=collection,
    )
    note_payload, note_indices, note_values = build_memory_point(note)
    await add_memory_to_qdrant(
        user_id=uid,
        memory_id=note.id,
        vector=_VECTOR,
        payload=note_payload,
        workspace_id=str(workspace.id),
        context_id=str(context.id),
        sparse_indices=note_indices,
        sparse_values=note_values,
        collection_name=collection,
    )
    return SimpleNamespace(
        db=db,
        owner=uid,
        workspace=workspace,
        context=context,
        doc=doc,
        note=note,
        stored=stored,
        collection=collection,
    )


async def _search(
    published: SimpleNamespace, search_mode: str, filters: dict[str, Any] | None = None
):
    embed = MagicMock()
    embed.embed_with_usage = AsyncMock(return_value=(list(_VECTOR), 0))
    with (
        patch(
            "services.search_service.resolve_routing_from_config",
            return_value=(published.collection, embed),
        ),
        patch.object(route, "check_public_search_rate_limit", AsyncMock(return_value=True)),
        patch.object(route, "public_usage_budget_limit", lambda: None),
        patch.object(route, "ensure_not_capacity_locked", AsyncMock()),
        patch.object(route, "ensure_slot_active", AsyncMock()),
        patch.object(route, "log_usage", AsyncMock()),
    ):
        return await public_search(
            context_id=published.context.id,
            request=PublicSearchRequest(
                query="Trail shoe", limit=10, search_mode=search_mode, filters=filters
            ),
            api_key=None,
            db=published.db,
        )


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("search_mode", SEARCH_MODES)
async def test_the_search_returns_the_document_with_its_public_fields_only(
    published, search_mode: str
) -> None:
    # The stored point still carries what the latest schema no longer publishes.
    assert published.stored["metadata"]["cost"] == 4321
    assert "Unit cost: 4321" in published.stored["content"]

    response = await _search(published, search_mode)

    body = response.model_dump()
    # The member's note is not returned; the document is.
    assert [r["memory_id"] for r in body["results"]] == [str(published.doc.id)]
    assert body["count"] == 1
    assert body["schema_version"] == 2
    (result,) = body["results"]
    metadata = result["metadata"]
    assert set(metadata) == PUBLISHED_KEYS
    assert metadata["doc_id"] == "sku-9"
    assert metadata["resource_id"] == published.context.resource_id
    assert metadata["version"] == 1
    assert metadata["tags"] == ["sale"]
    assert metadata["metadata"] == {
        "external_id": "sku-9",
        "title": "Trail shoe",
        "brand": "Acme",
        "price": 9900,
    }
    assert metadata["facets"] == {"brand": "Acme"}
    assert metadata["sortable"] == {"price": 9900}
    assert result["content"] == "Title: Trail shoe"
    # The request's own context id is in the envelope; the results name none.
    text = json.dumps(body["results"])
    for value in (
        "4321",
        published.owner,
        str(published.workspace.id),
        str(published.context.id),
        "point_id_source",
        "indexed_at",
        "context_summary",
        "_tokens",
        "supplier",
    ):
        assert value not in text


async def _add_other_resource_document(published: SimpleNamespace) -> Memory:
    """A document of another resource, written into the same context.

    Its fields match the filter below; it is not a document of the resource
    the context publishes.
    """
    db = published.db
    other_slug = f"other-{uuid4().hex[:8]}"
    fields = {"external_id": "sku-77", "title": "Trail shoe", "brand": "Acme", "cost": 1111}
    projected = project_resource_payload(fields, _definitions(cost="public"))
    content = resource_document_text(projected, "sku-77")
    row = Memory(
        id=uuid4(),
        workspace_id=published.workspace.id,
        context_id=published.context.id,
        user_id=published.owner,
        summary=f"[{other_slug}] sku-77 v1",
        context_summary=content,
        content=json.dumps(fields),
        type="resource_data",
        scope="persistent",
        client="resource-indexer",
        source="resource_ingest",
        importance=0.5,
        embedding_status="success",
        tags=["sale"],
        details={"resource_id": other_slug, "doc_id": "sku-77", "version": 1},
        summary_embedding_id=resource_point_id(other_slug, "sku-77", 1),
    )
    db.add(row)
    await db.flush()
    point = build_resource_point(
        context=published.context,
        resource_id=other_slug,
        doc_id="sku-77",
        version=1,
        content=content,
        projected=projected,
        embedding=_VECTOR,
        updated_at=datetime(2026, 11, 1, tzinfo=UTC),
        memory_id=row.id,
        tags=["sale"],
        memory_type="resource_data",
        context_summary=content,
    )
    vectors: dict[str, Any] = point.vector  # type: ignore[assignment]
    sparse = vectors[KAGURA_MEMORIES_BM25_VECTOR_NAME]
    await add_memory_to_qdrant(
        user_id=published.owner,
        memory_id=point.id,  # type: ignore[arg-type]
        vector=vectors[KAGURA_MEMORIES_VECTOR_NAME],
        payload=dict(point.payload or {}),
        workspace_id=str(published.workspace.id),
        context_id=str(published.context.id),
        sparse_indices=list(sparse.indices),
        sparse_values=list(sparse.values),
        collection_name=published.collection,
    )
    return row


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("search_mode", SEARCH_MODES)
async def test_a_filtered_search_returns_the_published_documents_public_fields_only(
    published, search_mode: str
) -> None:
    """Field filters and the published-fields view together.

    A filter on a public facet field keeps the published resource's document
    and returns it with the public fields of the latest schema only. A row of
    another resource in the same context matches the filter and is not
    returned; the member's note matches no filter. A field the latest schema
    no longer classifies as public is refused, although the stored point
    still carries it.
    """
    if get_active_store() is not None:
        # Filters need the Qdrant vector store.
        with pytest.raises(SearchFilterRefusedError) as refused:
            await _search(published, search_mode, {"brand": "Acme"})
        assert refused.value.details["reason"] == "filters_not_supported"
        return

    other = await _add_other_resource_document(published)
    # Unfiltered, the other resource's document is not returned either.
    unfiltered = (await _search(published, search_mode)).model_dump()
    assert [r["memory_id"] for r in unfiltered["results"]] == [str(published.doc.id)]

    response = await _search(published, search_mode, {"brand": ["Acme"]})

    body = response.model_dump()
    assert [r["memory_id"] for r in body["results"]] == [str(published.doc.id)]
    assert body["count"] == 1
    assert body["schema_version"] == 2
    (result,) = body["results"]
    metadata = result["metadata"]
    assert set(metadata) == PUBLISHED_KEYS
    assert metadata["doc_id"] == "sku-9"
    assert metadata["resource_id"] == published.context.resource_id
    assert metadata["metadata"] == {
        "external_id": "sku-9",
        "title": "Trail shoe",
        "brand": "Acme",
        "price": 9900,
    }
    assert metadata["facets"] == {"brand": "Acme"}
    assert metadata["sortable"] == {"price": 9900}
    assert result["content"] == "Title: Trail shoe"
    text = json.dumps(body["results"])
    for value in ("4321", "1111", "sku-77", str(other.id), "supplier", published.owner):
        assert value not in text

    # A value no published document has: no results.
    none = (await _search(published, search_mode, {"brand": "Other"})).model_dump()
    assert none["results"] == []
    assert none["count"] == 0

    # ``cost`` is stored on the point but not public in the latest schema.
    with pytest.raises(SearchFilterRefusedError) as refused:
        await _search(published, search_mode, {"cost": "4321"})
    assert refused.value.details == {
        "field": "filters.cost",
        "reason": "filter_field_not_filterable",
        "filterable_fields": ["brand"],
    }


# A vector below the query's: the notes below (``_VECTOR``) rank above it.
_LOW_VECTOR = [0.1] * 4 + [0.02] * 4


async def _add_document(
    published: SimpleNamespace, doc_id: str, *, vector: list[float] = _LOW_VECTOR
) -> Memory:
    """One more document of the published resource, indexed as the indexer writes it."""
    db = published.db
    slug = published.context.resource_id
    fields = {**PRODUCT, "external_id": doc_id}
    projected = project_resource_payload(fields, _definitions(cost="public"))
    content = resource_document_text(projected, doc_id)
    row = Memory(
        id=uuid4(),
        workspace_id=published.workspace.id,
        context_id=published.context.id,
        user_id=published.owner,
        summary=f"[{slug}] {doc_id} v1",
        context_summary=content,
        content=json.dumps(fields),
        type="resource_data",
        scope="persistent",
        client="resource-indexer",
        source="resource_ingest",
        importance=0.5,
        embedding_status="success",
        tags=["sale"],
        details={"resource_id": slug, "doc_id": doc_id, "version": 1},
        summary_embedding_id=resource_point_id(slug, doc_id, 1),
    )
    db.add(row)
    await db.flush()
    point = build_resource_point(
        context=published.context,
        resource_id=slug,
        doc_id=doc_id,
        version=1,
        content=content,
        projected=projected,
        embedding=vector,
        updated_at=datetime(2026, 11, 1, tzinfo=UTC),
        memory_id=row.id,
        tags=["sale"],
        memory_type="resource_data",
        context_summary=content,
    )
    vectors: dict[str, Any] = point.vector  # type: ignore[assignment]
    sparse = vectors[KAGURA_MEMORIES_BM25_VECTOR_NAME]
    await add_memory_to_qdrant(
        user_id=published.owner,
        memory_id=point.id,  # type: ignore[arg-type]
        vector=vectors[KAGURA_MEMORIES_VECTOR_NAME],
        payload=dict(point.payload or {}),
        workspace_id=str(published.workspace.id),
        context_id=str(published.context.id),
        sparse_indices=list(sparse.indices),
        sparse_values=list(sparse.values),
        collection_name=published.collection,
    )
    return row


async def _add_memory_point(
    published: SimpleNamespace, row: Memory, *, vector: list[float] = _VECTOR
) -> None:
    """A point under the row's own id, with the payload of a plain memory."""
    payload, indices, values = build_memory_point(row)
    await add_memory_to_qdrant(
        user_id=published.owner,
        memory_id=row.id,
        vector=vector,
        payload=payload,
        workspace_id=str(published.workspace.id),
        context_id=str(published.context.id),
        sparse_indices=indices,
        sparse_values=values,
        collection_name=published.collection,
    )


async def _add_notes(published: SimpleNamespace, count: int) -> None:
    """Members' notes that match the query better than any document."""
    db = published.db
    notes = [
        Memory(
            id=uuid4(),
            workspace_id=published.workspace.id,
            context_id=published.context.id,
            user_id=published.owner,
            summary=f"Trail shoe trail shoe {i}",
            context_summary="Trail shoe",
            content=f"Trail shoe trail shoe trail shoe note {i}.",
            type="note",
            scope="persistent",
            client="cli",
            importance=0.9,
            embedding_status="success",
            tags=["internal"],
            details={},
        )
        for i in range(count)
    ]
    db.add_all(notes)
    await db.flush()
    for note in notes:
        await _add_memory_point(published, note)


async def _search_limit(published: SimpleNamespace, search_mode: str, limit: int):
    embed = MagicMock()
    embed.embed_with_usage = AsyncMock(return_value=(list(_VECTOR), 0))
    with (
        patch(
            "services.search_service.resolve_routing_from_config",
            return_value=(published.collection, embed),
        ),
        patch.object(route, "check_public_search_rate_limit", AsyncMock(return_value=True)),
        patch.object(route, "public_usage_budget_limit", lambda: None),
        patch.object(route, "ensure_not_capacity_locked", AsyncMock()),
        patch.object(route, "ensure_slot_active", AsyncMock()),
        patch.object(route, "log_usage", AsyncMock()),
    ):
        return await public_search(
            context_id=published.context.id,
            request=PublicSearchRequest(query="Trail shoe", limit=limit, search_mode=search_mode),
            api_key=None,
            db=published.db,
        )


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("search_mode", SEARCH_MODES)
async def test_documents_fill_the_limit_past_higher_ranked_notes(
    published, search_mode: str
) -> None:
    """Only the published resource's points compete in the search.

    Forty notes match the query better than the documents; the search still
    answers ``limit`` documents, as many as the resource has that match.
    """
    await _add_notes(published, 40)
    added = [await _add_document(published, f"sku-{n}") for n in range(10, 13)]
    documents = {str(published.doc.id), *(str(row.id) for row in added)}

    body = (await _search_limit(published, search_mode, 3)).model_dump()

    ids = [r["memory_id"] for r in body["results"]]
    assert body["count"] == 3
    assert len(ids) == 3
    assert set(ids) <= documents
    for result in body["results"]:
        assert result["metadata"]["facets"] == {"brand": "Acme"}
    assert "supplier" not in json.dumps(body["results"])

    # A limit above the documents answers each of them once.
    everything = (await _search_limit(published, search_mode, 10)).model_dump()
    assert sorted(r["memory_id"] for r in everything["results"]) == sorted(documents)


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("search_mode", SEARCH_MODES)
async def test_a_row_with_a_point_of_its_own_answers_with_its_public_fields(
    published, search_mode: str
) -> None:
    """A document whose row also has a point under its own id.

    That point carries a memory's payload and ranks above the document's
    point; the result is still the document with its public fields.
    """
    row = await _add_document(published, "sku-20")
    await _add_memory_point(published, row)

    body = (await _search_limit(published, search_mode, 10)).model_dump()

    by_id = {r["memory_id"]: r for r in body["results"]}
    assert len(by_id) == len(body["results"])
    result = by_id[str(row.id)]
    assert result["metadata"]["doc_id"] == "sku-20"
    assert result["metadata"]["facets"] == {"brand": "Acme"}
    assert result["metadata"]["sortable"] == {"price": 9900}
    assert result["metadata"]["metadata"] == {
        "external_id": "sku-20",
        "title": "Trail shoe",
        "brand": "Acme",
        "price": 9900,
    }
    assert result["content"] == "Title: Trail shoe"


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("search_mode", SEARCH_MODES)
async def test_only_rows_whose_point_is_their_documents_resource_point_are_served(
    published, search_mode: str
) -> None:
    """The rule public MCP serves by, on the REST search.

    A note written with ``remember(external_id=<slug>)`` carries the slug and
    has a point under its own id; an indexer row whose details key was edited
    still names the point of the key it was indexed under, and that point is
    in the collection. Neither is returned; the documents are.
    """
    db = published.db
    slug = published.context.resource_id
    note = Memory(
        id=uuid4(),
        workspace_id=published.workspace.id,
        context_id=published.context.id,
        user_id=published.owner,
        summary="Trail shoe slug note",
        context_summary="Trail shoe",
        content="Trail shoe slug note: written by hand.",
        type="note",
        scope="persistent",
        client="cli",
        importance=0.9,
        embedding_status="success",
        tags=["internal"],
        details={"resource_id": slug},
    )
    note.summary_embedding_id = note.id
    db.add(note)
    await db.flush()
    await _add_memory_point(published, note)
    edited = await _add_document(published, "sku-5", vector=_VECTOR)
    edited.details = {**edited.details, "doc_id": "sku-5-edited"}
    await db.flush()
    await db.refresh(edited)
    assert edited.resource_doc_id == "sku-5-edited"

    body = (await _search_limit(published, search_mode, 10)).model_dump()

    ids = [r["memory_id"] for r in body["results"]]
    assert ids == [str(published.doc.id)]
    text = json.dumps(body["results"])
    for value in (str(note.id), str(edited.id), "slug note", "sku-5"):
        assert value not in text


async def _write_document_point(
    published: SimpleNamespace,
    row: Memory,
    fields: dict[str, Any],
    *,
    version: int,
    vector: list[float],
) -> None:
    """The point the resource indexer writes for one version of ``row``'s document."""
    slug = published.context.resource_id
    projected = project_resource_payload(fields, _definitions(cost="public"))
    point = build_resource_point(
        context=published.context,
        resource_id=slug,
        doc_id=fields["external_id"],
        version=version,
        content=resource_document_text(projected, fields["external_id"]),
        projected=projected,
        embedding=vector,
        updated_at=datetime(2026, 11, version, tzinfo=UTC),
        memory_id=row.id,
        tags=["sale"],
        memory_type="resource_data",
    )
    vectors: dict[str, Any] = point.vector  # type: ignore[assignment]
    sparse = vectors[KAGURA_MEMORIES_BM25_VECTOR_NAME]
    await add_memory_to_qdrant(
        user_id=published.owner,
        memory_id=point.id,  # type: ignore[arg-type]
        vector=vectors[KAGURA_MEMORIES_VECTOR_NAME],
        payload=dict(point.payload or {}),
        workspace_id=str(published.workspace.id),
        context_id=str(published.context.id),
        sparse_indices=list(sparse.indices),
        sparse_values=list(sparse.values),
        collection_name=published.collection,
    )


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("search_mode", SEARCH_MODES)
async def test_a_previous_point_of_a_row_is_not_served(published, search_mode: str) -> None:
    """A row the indexer re-pointed to a new version; the previous point is still stored.

    The previous point (version 1, kept for the orphan sweep) carries the
    row's id as its ``memory_id`` and the old field values, and ranks above
    the row's current point (version 2) in every mode. The search answers the
    row once, with the current point's values and version only.
    """
    db = published.db
    doc = published.doc
    slug = published.context.resource_id
    current = {**PRODUCT, "title": "Road shoe", "price": 12900}
    doc.details = {"resource_id": slug, "doc_id": "sku-9", "version": 2}
    doc.summary_embedding_id = resource_point_id(slug, "sku-9", 2)
    doc.summary = f"[{slug}] sku-9 v2"
    doc.content = json.dumps(current)
    await db.flush()
    await db.refresh(doc)
    assert doc.resource_version == 2
    # The version-1 point written by the fixture stays in the collection.
    assert published.stored["memory_id"] == str(doc.id)
    assert published.stored["metadata"]["price"] == 9900
    await _write_document_point(published, doc, current, version=2, vector=_LOW_VECTOR)

    body = (await _search_limit(published, search_mode, 10)).model_dump()

    assert [r["memory_id"] for r in body["results"]] == [str(doc.id)]
    (result,) = body["results"]
    metadata = result["metadata"]
    assert metadata["version"] == 2
    assert metadata["metadata"] == {
        "external_id": "sku-9",
        "title": "Road shoe",
        "brand": "Acme",
        "price": 12900,
    }
    assert metadata["sortable"] == {"price": 12900}
    assert metadata["updated_at"].startswith("2026-11-02")
    assert result["content"] == "Title: Road shoe"
    text = json.dumps(body["results"])
    for value in ("9900", "Trail shoe", "4321"):
        assert value not in text
