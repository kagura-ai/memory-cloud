"""Public tool handlers and their projections, on fake rows (#2675).

The response key sets are asserted exactly: a field added to a projection is a
deliberate change to the public contract, never an accident.
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import fields
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest

from mcp_server.public import tools
from mcp_server.public.publication import ServingEndpoint
from mcp_server.public.tools import PublicArgumentError
from models.memory import Memory
from models.sync_feed_schemas import SCHEMA_V2
from services.resource_indexer import resource_point_id

ENDPOINT = ServingEndpoint(
    id=uuid4(),
    public_id="pmcp_" + "B" * 22,
    workspace_id=uuid4(),
    context_id=uuid4(),
    resource_pk=uuid4(),
    resource_id="catalog",
    public_name="Product catalog",
    public_description="Public product data.",
    public_usage_guide="Search by product name.",
    context_name="catalog",
    owner_user_id="owner-1",
)


def _memory(**over: Any) -> Memory:
    """A document row as the resource indexer writes it: its point is the resource point."""
    doc_id = over.pop("doc_id", "sku-1")
    m = Memory(
        id=over.pop("id", uuid4()),
        workspace_id=ENDPOINT.workspace_id,
        context_id=ENDPOINT.context_id,
        user_id="owner-1",
        summary=over.pop("summary", "A product"),
        content=over.pop("content", "Full product text"),
        type="fact",
        importance=0.9,
        scope="persistent",
        client="resource-indexer",
        tags=over.pop("tags", ["shoes"]),
        details={"resource_id": "catalog", "doc_id": doc_id, "version": 1, "secret": "internal"},
        summary_embedding_id=resource_point_id("catalog", doc_id, 1),
        source_uri=over.pop("source_uri", "https://example.test/p/1"),
        created_at=datetime(2026, 11, 1, 12, 0, 0),
        updated_at=over.pop("updated_at", datetime(2026, 11, 2, 12, 0, 0)),
    )
    # The generated columns, as the database computes them from ``details``.
    m.resource_id = "catalog"
    m.resource_doc_id = doc_id
    m.resource_version = 1
    m.observed_at = over.pop("observed_at", None)
    m.event_start = over.pop("event_start", None)
    m.event_end = over.pop("event_end", None)
    assert not over, over
    return m


def _slug_note() -> Memory:
    """A note ``remember(external_id="catalog")`` writes: named by the slug, its point its own id."""
    m = _memory(summary="slug-named note", doc_id="note-1")
    m.details = {"resource_id": "catalog", "note": "hand-written"}
    m.resource_doc_id = None
    m.resource_version = None
    m.summary_embedding_id = m.id
    return m


def _edited_row() -> Memory:
    """An indexer row whose ``details`` key was edited: it names the old key's point."""
    m = _memory(summary="edited key row", doc_id="sku-5")
    m.details = {**m.details, "doc_id": "sku-5-edited"}
    m.resource_doc_id = "sku-5-edited"
    return m


def _row(**fields: Any) -> SimpleNamespace:
    """An explore row (seed or neighbour) of an indexer-written document."""
    doc_id = fields["resource_doc_id"]
    return SimpleNamespace(
        **fields,
        resource_id="catalog",
        resource_version=1,
        summary_embedding_id=resource_point_id("catalog", doc_id, 1),
    )


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    def scalars(self):
        return iter(self.rows)

    def scalar_one_or_none(self):
        return self.rows[0] if self.rows else None

    def first(self):
        return self.rows[0] if self.rows else None

    def all(self):
        return list(self.rows)


@pytest.fixture
def session(monkeypatch):
    db = MagicMock()
    db.statements = []
    db.queue: list[list[Any]] = []

    async def execute(stmt, *args, **kwargs):
        db.statements.append(stmt)
        return _Result(db.queue.pop(0) if db.queue else [])

    db.execute = execute

    @contextlib.asynccontextmanager
    async def _session():
        yield db

    monkeypatch.setattr(tools, "_read_session", _session)
    # recall's cost-row commit is exercised on the database (integration test).
    monkeypatch.setattr(tools, "_recall_session", _session)
    return db


def _sql(stmt) -> str:
    return str(stmt.compile(compile_kwargs={"literal_binds": False}))


def _assert_predicate(stmt) -> None:
    sql = _sql(stmt)
    for fragment in (
        "memories.workspace_id = ",
        "memories.context_id = ",
        "memories.resource_id = ",
        "memories.deleted_at IS NULL",
        # A row the resource indexer wrote: the full key, a point not its own id.
        "memories.resource_doc_id IS NOT NULL",
        "memories.resource_version IS NOT NULL",
        "memories.summary_embedding_id IS NOT NULL",
        "memories.summary_embedding_id != memories.id",
    ):
        assert fragment in sql, (fragment, sql)


def _body(result) -> dict[str, Any]:
    return json.loads(result.content[0].text)


@pytest.fixture
def search(monkeypatch) -> AsyncMock:
    mock = AsyncMock(return_value=[])
    monkeypatch.setattr("services.search_service.SearchService.hybrid_search", mock)
    return mock


# ----------------------------------------------------------------------------
# recall
# ----------------------------------------------------------------------------


RECALL_ITEM_KEYS = {
    "memory_id",
    "doc_id",
    "summary",
    "score",
    "type",
    "tags",
    "source_url",
    "created_at",
    "updated_at",
}


async def test_recall_projects_only_rows_the_predicate_returns(session, search) -> None:
    keep, dropped = _memory(), _memory(summary="private note")
    search.return_value = [
        {"id": str(dropped.id), "score": 0.99, "payload": {"summary": "private note"}},
        {"id": str(keep.id), "score": 0.81234, "payload": {"secret": "x"}},
    ]
    session.queue.append([keep])  # the predicate re-read drops the other id
    result = await tools.public_recall(ENDPOINT, {"query": "shoes"})
    body = _body(result)
    assert set(body) == {"status", "count", "results"}
    assert body["count"] == 1
    item = body["results"][0]
    assert set(item) == RECALL_ITEM_KEYS
    assert item == {
        "memory_id": str(keep.id),
        "doc_id": "sku-1",
        "summary": "A product",
        "score": 0.8123,
        "type": "fact",
        "tags": ["shoes"],
        "source_url": "https://example.test/p/1",
        "created_at": "2026-11-01T12:00:00Z",
        "updated_at": "2026-11-02T12:00:00Z",
    }
    assert "private note" not in result.content[0].text
    assert result.outcome == "success"
    assert result.result_count == 1
    _assert_predicate(session.statements[0])
    kwargs = search.await_args.kwargs
    assert kwargs["user_id"] == "owner-1"
    assert kwargs["workspace_id"] == str(ENDPOINT.workspace_id)
    assert kwargs["context_id"] == str(ENDPOINT.context_id)
    assert kwargs["use_rerank"] is False
    assert kwargs["k"] == 10  # twice k: a row hit twice is served once (#2953)
    # Only the published resource's points compete for the fetched slots.
    assert kwargs["filters"] == {"_resource_scope": ENDPOINT.resource_id}


async def test_recall_resolves_resource_point_ids_to_their_rows(session, search) -> None:
    """#2953: a resource hit carries the point id (summary_embedding_id), not memories.id."""
    from services.resource_indexer import resource_point_id

    row = _memory()
    row.summary_embedding_id = resource_point_id("catalog", "sku-1", 1)
    search.return_value = [
        {"id": str(row.summary_embedding_id), "score": 0.9, "payload": {}},
        {"id": str(row.id), "score": 0.5, "payload": {}},  # the same row twice: served once
    ]
    session.queue.append([row])
    body = _body(await tools.public_recall(ENDPOINT, {"query": "shoes"}))
    assert body["count"] == 1
    assert body["results"][0]["memory_id"] == str(row.id)  # never the point id
    assert body["results"][0]["score"] == 0.9
    sql = _sql(session.statements[0])
    assert "memories.summary_embedding_id IN" in sql and "memories.id IN" in sql
    _assert_predicate(session.statements[0])


async def test_recall_serves_no_row_through_a_previous_point(session, search) -> None:
    """A row re-pointed to version 2: its version-1 point names no row.

    The previous point's payload still carries the row's id; the hit is
    resolved by its point id only (``scope.documents_by_point``, the rule the
    REST public search uses too), so the row ranks at its current point.
    """
    from services.resource_indexer import resource_point_id

    row, other = _memory(), _memory(doc_id="sku-2")
    row.resource_version = 2
    row.summary_embedding_id = resource_point_id("catalog", "sku-1", 2)
    previous = resource_point_id("catalog", "sku-1", 1)
    search.return_value = [
        {"id": str(previous), "score": 0.95, "payload": {"memory_id": str(row.id)}},
        {"id": str(other.summary_embedding_id), "score": 0.9, "payload": {}},
        {"id": str(row.summary_embedding_id), "score": 0.5, "payload": {}},
    ]
    session.queue.append([row, other])
    body = _body(await tools.public_recall(ENDPOINT, {"query": "shoes"}))
    assert [(r["memory_id"], r["score"]) for r in body["results"]] == [
        (str(other.id), 0.9),
        (str(row.id), 0.5),
    ]


async def test_recall_fills_k_when_a_row_is_hit_twice(session, search) -> None:
    """#2953: a row hit by its point and its id is served once; the margin fills k."""
    rows = [_memory(doc_id=f"sku-{i}") for i in range(3)]
    search.return_value = [
        {"id": str(rows[0].summary_embedding_id), "score": 0.9},
        {"id": str(rows[0].id), "score": 0.8},
        {"id": str(rows[1].id), "score": 0.7},
        {"id": str(rows[2].id), "score": 0.6},
    ]
    session.queue.append(rows)
    body = _body(await tools.public_recall(ENDPOINT, {"query": "q", "k": 2}))
    assert [r["memory_id"] for r in body["results"]] == [str(rows[0].id), str(rows[1].id)]


async def test_recall_optional_fields_are_omitted(session, search) -> None:
    bare = _memory(tags=[], source_uri="file:///etc/passwd", updated_at=None)
    observed = _memory(
        source_uri="javascript:alert(1)",
        observed_at="2026-10-01T00:00:00Z",
        event_start="2026-09-27",
        event_end="2026-09-28",
    )
    search.return_value = [
        {"id": str(bare.id), "score": 0.5},
        {"id": str(observed.id), "score": 0.4},
    ]
    session.queue.append([bare, observed])
    body = _body(await tools.public_recall(ENDPOINT, {"query": "q"}))
    first, second = body["results"]
    assert set(first) == {
        "memory_id",
        "doc_id",
        "summary",
        "score",
        "type",
        "created_at",
        "updated_at",
    }
    assert first["updated_at"] is None
    assert "source_url" not in second
    assert second["observed_at"] == "2026-10-01T00:00:00Z"
    # The event's own days: the two dates, no weekday on the public rows.
    assert (second["event_start"], second["event_end"]) == ("2026-09-27", "2026-09-28")
    assert "event_weekday" not in second


@pytest.mark.parametrize(
    ("uri", "shown"),
    [
        ("https://example.test/a", True),
        ("http://example.test/a?x=1", True),
        ("HTTPS://example.test/a", True),
        ("ftp://example.test/a", False),
        ("s3://bucket/key", False),
        ("/relative/path", False),
        ("https:///no-host", False),
        ("", False),
        (None, False),
    ],
)
def test_source_url_only_for_http(uri, shown) -> None:
    assert (tools._source_url(uri) is not None) is shown


async def test_recall_tags_filter_all_and_rechecked(session, search) -> None:
    m = _memory(tags=["shoes", "red"])
    search.return_value = [{"id": str(m.id), "score": 0.5}]
    session.queue.append([m])
    await tools.public_recall(ENDPOINT, {"query": "q", "tags": ["shoes", "red"], "k": 3})
    assert search.await_args.kwargs["filters"] == {
        "_resource_scope": ENDPOINT.resource_id,
        "tags": ["shoes", "red"],
        "tags_match": "all",
    }
    assert search.await_args.kwargs["k"] == 6  # 2 * k (#2953)
    assert "memories.tags @> " in _sql(session.statements[0])


async def test_recall_cuts_at_max_chars(session, search) -> None:
    rows = [_memory(summary="s" * 4_000) for _ in range(5)]
    search.return_value = [{"id": str(m.id), "score": 0.9 - i / 10} for i, m in enumerate(rows)]
    session.queue.append(rows)
    body = _body(await tools.public_recall(ENDPOINT, {"query": "q", "max_chars": 10_000}))
    assert body["truncated"] is True
    assert body["count"] == len(body["results"]) == 2
    assert [r["memory_id"] for r in body["results"]] == [str(rows[0].id), str(rows[1].id)]


async def test_recall_reports_degradation_without_detail(session, search) -> None:
    m = _memory()

    async def degraded(**kwargs):
        kwargs["degradation"].update(
            degraded=True, reason="embedding_unavailable", detail="provider key sk-123 rejected"
        )
        return [{"id": str(m.id), "score": 0.3}]

    search.side_effect = degraded
    session.queue.append([m])
    result = await tools.public_recall(ENDPOINT, {"query": "q"})
    body = _body(result)
    assert body["degraded"] is True
    assert body["degraded_reason"] == "embedding_unavailable"
    assert "sk-123" not in result.content[0].text
    assert result.outcome == "degraded"


async def test_recall_with_no_hits_reads_nothing(session, search) -> None:
    body = _body(await tools.public_recall(ENDPOINT, {"query": "q"}))
    assert body == {"status": "success", "count": 0, "results": []}
    assert session.statements == []


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"query": ""},
        {"query": "   "},
        {"query": "q" * 501},
        {"query": 7},
        {"query": "q", "k": 21},
        {"query": "q", "k": 0},
        {"query": "q", "k": True},
        {"query": "q", "search_mode": "rerank"},
        {"query": "q", "tags": ["t"] * 11},
        {"query": "q", "tags": ["t" * 101]},
        {"query": "q", "tags": "shoes"},
        {"query": "q", "max_chars": 9_999},
        {"query": "q", "max_chars": 40_001},
    ],
)
async def test_recall_caps(args, session, search) -> None:
    with pytest.raises(PublicArgumentError):
        await tools.public_recall(ENDPOINT, args)
    search.assert_not_awaited()


# ----------------------------------------------------------------------------
# reference
# ----------------------------------------------------------------------------

# The published resource's latest field definitions (``body`` and ``name``
# public, the others not; ``public`` is the default classification).
DEFINITIONS = [
    {"name": "body", "type": "text", "index_hint": "fulltext"},
    {"name": "name", "type": "text", "classification": "public"},
    {"name": "cost_price", "type": "number", "classification": "confidential"},
    {"name": "email", "type": "text", "classification": "pii"},
    {"name": "note", "type": "text", "classification": "internal"},
]


def _doc(**fields: Any) -> str:
    return json.dumps(fields, ensure_ascii=False)


def _queue_reference(session, memory: Memory, definitions=DEFINITIONS) -> None:
    """One reference read: the row, then the resource's latest field definitions."""
    session.queue.append([memory])
    session.queue.append([definitions] if definitions is not None else [])


async def test_reference_projection_is_exact(session) -> None:
    m = _memory(content=_doc(body="hello world"))
    _queue_reference(session, m)
    result = await tools.public_reference(ENDPOINT, {"memory_id": str(m.id)})
    body = _body(result)
    assert set(body) == {"status", "memory"}
    assert set(body["memory"]) == {
        "memory_id",
        "doc_id",
        "summary",
        "type",
        "tags",
        "source_url",
        "created_at",
        "updated_at",
        "content",
        "content_offset",
        "content_total_chars",
        "content_truncated",
        "content_next_offset",
    }
    assert json.loads(body["memory"]["content"]) == {"body": "hello world"}
    assert body["memory"]["content_truncated"] is False
    assert "internal" not in result.content[0].text  # details never leave
    _assert_predicate(session.statements[0])
    assert result.result_count == 1
    assert result.continuation is False


async def test_reference_pages_content_and_continues(session) -> None:
    text = _doc(body="".join(chr(ord("a") + i % 26) for i in range(30_000)))
    m = _memory(content=text)
    _queue_reference(session, m)
    first = _body(await tools.public_reference(ENDPOINT, {"memory_id": str(m.id)}))["memory"]
    assert first["content_truncated"] is True
    nxt = first["content_next_offset"]
    assert 0 < nxt < len(text)
    assert first["content"] == text[:nxt]
    _queue_reference(session, m)
    second = await tools.public_reference(
        ENDPOINT, {"memory_id": str(m.id), "content_offset": nxt, "max_chars": 40_000}
    )
    page = _body(second)["memory"]
    assert page["content"] == text[nxt:]
    assert page["content_truncated"] is False
    assert second.continuation is True
    # Every page re-reads the row through the predicate, then the schema.
    assert len(session.statements) == 4
    for stmt in session.statements[::2]:
        _assert_predicate(stmt)


async def test_reference_content_holds_only_the_public_fields(session) -> None:
    m = _memory(
        content=_doc(
            name="Trail shoe",
            cost_price=41.5,
            email="buyer@example.test",
            note="Supplier ACME",
            undeclared="Not in the schema",
            body="A light shoe.",
        )
    )
    _queue_reference(session, m)
    result = await tools.public_reference(ENDPOINT, {"memory_id": str(m.id)})
    memory = _body(result)["memory"]
    assert json.loads(memory["content"]) == {"name": "Trail shoe", "body": "A light shoe."}
    assert memory["content_total_chars"] == len(memory["content"])
    text = result.content[0].text
    for withheld in ("cost_price", "41.5", "buyer@example.test", "ACME", "undeclared"):
        assert withheld not in text, withheld


async def test_reference_reads_the_latest_schema_of_the_published_resource(session) -> None:
    m = _memory(content=_doc(name="Trail shoe"))
    _queue_reference(session, m)
    await tools.public_reference(ENDPOINT, {"memory_id": str(m.id)})
    sql = _sql(session.statements[1])
    assert "resource_schemas.field_definitions" in sql
    assert "resource_schemas.resource_pk = " in sql
    assert "ORDER BY resource_schemas.schema_version DESC" in sql
    params = session.statements[1].compile().params
    assert ENDPOINT.resource_pk in params.values()


async def test_reference_offset_counts_in_the_public_content(session) -> None:
    m = _memory(content=_doc(cost_price=1234567, name="ab"))
    public = _doc(name="ab")
    _queue_reference(session, m)
    result = await tools.public_reference(
        ENDPOINT, {"memory_id": str(m.id), "content_offset": len(public) - 3}
    )
    assert _body(result)["memory"]["content"] == public[-3:]
    _queue_reference(session, m)
    past = await tools.public_reference(
        ENDPOINT, {"memory_id": str(m.id), "content_offset": len(public) + 1}
    )
    assert _body(past)["content_total_chars"] == len(public)


@pytest.mark.parametrize(
    ("content", "definitions"),
    [
        ("A plain text, not a document.", DEFINITIONS),
        ('["a", "list"]', DEFINITIONS),
        ("{not json", DEFINITIONS),
        (None, DEFINITIONS),
        (_doc(name="Trail shoe"), None),  # the resource has no schema
        (_doc(name="Trail shoe"), []),
    ],
)
async def test_reference_without_a_projectable_document_returns_no_content(
    content, definitions, session
) -> None:
    m = _memory(content=content)
    _queue_reference(session, m, definitions)
    result = await tools.public_reference(ENDPOINT, {"memory_id": str(m.id)})
    memory = _body(result)["memory"]
    assert memory["content"] == ""
    assert memory["content_total_chars"] == 0
    assert memory["summary"] == "A product"
    assert result.result_count == 1


async def test_reference_offset_past_the_end(session) -> None:
    m = _memory(content=_doc(body="short"))
    _queue_reference(session, m)
    total = len(_doc(body="short"))
    result = await tools.public_reference(
        ENDPOINT, {"memory_id": str(m.id), "content_offset": total + 1}
    )
    body = _body(result)
    assert body["error"] == "invalid_argument"
    assert body["content_total_chars"] == total
    assert result.outcome == "invalid_request"


async def test_reference_miss_is_one_message(session) -> None:
    unknown = uuid4()
    result = await tools.public_reference(
        ENDPOINT, {"memory_id": str(unknown), "content_offset": 5}
    )
    assert _body(result) == {
        "status": "error",
        "error": "memory_not_found",
        "message": f"Memory not found on this endpoint: {unknown}",
        "help": "Use a memory_id returned by recall or explore on this endpoint.",
    }
    assert getattr(result.content, "is_error", False) is True
    # A miss reads no schema.
    assert len(session.statements) == 1


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"memory_id": "not-a-uuid"},
        {"memory_id": 5},
        {"memory_id": str(UUID(int=1)), "content_offset": -1},
        {"memory_id": str(UUID(int=1)), "content_offset": "10"},
        {"memory_id": str(UUID(int=1)), "max_chars": 50_000},
    ],
)
async def test_reference_caps(args, session) -> None:
    with pytest.raises(PublicArgumentError):
        await tools.public_reference(ENDPOINT, args)
    assert session.statements == []


# ----------------------------------------------------------------------------
# explore
# ----------------------------------------------------------------------------


def _n(summary: str, edge_type: str = "co_activation") -> tools._Neighbour:
    return tools._Neighbour(uuid4(), f"doc-{summary}", summary, edge_type)


async def test_explore_projection_and_hops(session, monkeypatch) -> None:
    seed_id = uuid4()
    session.queue.append(
        [_row(id=seed_id, resource_doc_id="doc-seed", summary="seed", feed_content=None)]
    )
    a, b, c = _n("a"), _n("b", "semantic_similarity"), _n("c")
    calls: list[tuple[list[UUID], list[UUID], int]] = []

    async def neighbours(db, endpoint, frontier, exclude, limit):
        calls.append((list(frontier), list(exclude), limit))
        return ([a, b], False, []) if len(calls) == 1 else ([c], False, [])

    monkeypatch.setattr(tools, "_neighbours", neighbours)
    result = await tools.public_explore(ENDPOINT, {"memory_id": str(seed_id), "depth": 2})
    body = _body(result)
    assert set(body) == {"status", "exploration"}
    assert set(body["exploration"]) == {"seed", "related", "returned"}
    assert body["exploration"]["seed"] == {
        "memory_id": str(seed_id),
        "doc_id": "doc-seed",
        "summary": "seed",
    }
    related = body["exploration"]["related"]
    assert [set(r) for r in related] == [{"memory_id", "doc_id", "summary", "hop", "edge_type"}] * 3
    assert [(r["summary"], r["hop"]) for r in related] == [("a", 1), ("b", 1), ("c", 2)]
    assert related[1]["edge_type"] == "semantic_similarity"
    assert "weight" not in result.content[0].text
    # Hop 2 walks only from the hop-1 entries that passed the predicate.
    assert calls[0] == ([seed_id], [seed_id], 10)
    assert calls[1] == ([a.memory_id, b.memory_id], [seed_id, a.memory_id, b.memory_id], 8)
    _assert_predicate(session.statements[0])
    assert result.result_count == 3


async def test_explore_depth_one_does_not_walk_further(session, monkeypatch) -> None:
    seed_id = uuid4()
    session.queue.append(
        [_row(id=seed_id, resource_doc_id="doc-seed", summary="seed", feed_content=None)]
    )
    hop = AsyncMock(return_value=([_n(str(i)) for i in range(3)], True, []))
    monkeypatch.setattr(tools, "_neighbours", hop)
    body = _body(await tools.public_explore(ENDPOINT, {"memory_id": str(seed_id), "limit": 3}))
    assert hop.await_count == 1
    assert body["exploration"]["returned"] == 3
    assert body["exploration"]["truncated"] is True


async def test_explore_marks_a_short_page_truncated_when_more_may_match(
    session, monkeypatch
) -> None:
    """The neighbour read stopped at its bound: a short page still says more may exist."""
    seed_id = uuid4()
    session.queue.append(
        [_row(id=seed_id, resource_doc_id="doc-seed", summary="seed", feed_content=None)]
    )
    hop = AsyncMock(return_value=([_n("only")], True, []))
    monkeypatch.setattr(tools, "_neighbours", hop)
    body = _body(await tools.public_explore(ENDPOINT, {"memory_id": str(seed_id), "limit": 3}))
    assert body["exploration"]["returned"] == 1
    assert body["exploration"]["truncated"] is True


async def test_explore_does_not_walk_hop_two_from_a_short_truncated_hop_one(
    session, monkeypatch
) -> None:
    """Hop 1 stopped at the read bound: hop 2 is not walked, the reply says more may exist.

    The bounded reads may not have reached every direct neighbour, so a walk
    from the served hop-1 rows could list one of them as hop 2, ahead of
    stronger hop-1 rows the reads never got to.
    """
    seed_id = uuid4()
    session.queue.append(
        [_row(id=seed_id, resource_doc_id="doc-seed", summary="seed", feed_content=None)]
    )
    g1 = _n("g1")
    calls: list[int] = []

    async def neighbours(db, endpoint, frontier, exclude, limit):
        calls.append(limit)
        return ([g1], True, []) if len(calls) == 1 else ([_n("hop2")], False, [])

    monkeypatch.setattr(tools, "_neighbours", neighbours)
    body = _body(
        await tools.public_explore(ENDPOINT, {"memory_id": str(seed_id), "depth": 2, "limit": 3})
    )
    assert calls == [3]
    related = body["exploration"]["related"]
    assert [(r["summary"], r["hop"]) for r in related] == [("g1", 1)]
    assert body["exploration"]["truncated"] is True


async def test_explore_hop_two_skips_the_rows_hop_one_dropped(session, monkeypatch) -> None:
    """Rows hop 1 read and dropped are not read again by hop 2."""
    seed_id = uuid4()
    session.queue.append(
        [_row(id=seed_id, resource_doc_id="doc-seed", summary="seed", feed_content=None)]
    )
    a = _n("a")
    dropped = [uuid4(), uuid4()]
    calls: list[tuple[list[UUID], list[UUID], int]] = []

    async def neighbours(db, endpoint, frontier, exclude, limit):
        calls.append((list(frontier), list(exclude), limit))
        return ([a], False, dropped) if len(calls) == 1 else ([_n("b")], False, [])

    monkeypatch.setattr(tools, "_neighbours", neighbours)
    body = _body(
        await tools.public_explore(ENDPOINT, {"memory_id": str(seed_id), "depth": 2, "limit": 3})
    )
    assert calls[1] == ([a.memory_id], [seed_id, a.memory_id, *dropped], 2)
    assert [(r["summary"], r["hop"]) for r in body["exploration"]["related"]] == [
        ("a", 1),
        ("b", 2),
    ]


async def test_explore_without_more_matches_is_not_truncated(session, monkeypatch) -> None:
    seed_id = uuid4()
    session.queue.append(
        [_row(id=seed_id, resource_doc_id="doc-seed", summary="seed", feed_content=None)]
    )
    hop = AsyncMock(return_value=([_n("only")], False, []))
    monkeypatch.setattr(tools, "_neighbours", hop)
    body = _body(await tools.public_explore(ENDPOINT, {"memory_id": str(seed_id), "limit": 3}))
    assert body["exploration"]["returned"] == 1
    assert "truncated" not in body["exploration"]


async def test_explore_unknown_seed(session, monkeypatch) -> None:
    hop = AsyncMock()
    monkeypatch.setattr(tools, "_neighbours", hop)
    missing = uuid4()
    result = await tools.public_explore(ENDPOINT, {"memory_id": str(missing)})
    assert _body(result)["error"] == "memory_not_found"
    hop.assert_not_awaited()


@pytest.mark.parametrize(
    "args",
    [
        {"memory_id": str(UUID(int=1)), "depth": 3},
        {"memory_id": str(UUID(int=1)), "depth": 0},
        {"memory_id": str(UUID(int=1)), "limit": 26},
        {"memory_id": str(UUID(int=1)), "limit": 101},
        {"memory_id": "x"},
    ],
)
async def test_explore_caps(args, session) -> None:
    with pytest.raises(PublicArgumentError):
        await tools.public_explore(ENDPOINT, args)


async def test_neighbour_query_applies_the_predicate_and_the_endpoint_edges() -> None:
    captured: list[Any] = []

    class _Db:
        async def execute(self, stmt):
            captured.append(stmt)
            return _Result([])

    await tools._neighbours(_Db(), ENDPOINT, [UUID(int=1)], [UUID(int=1)], 5)
    sql = _sql(captured[0])
    _assert_predicate(captured[0])
    assert "neural_memory_edges.workspace_id = " in sql
    assert "neural_memory_edges.context_id = " in sql
    assert "row_number() OVER (PARTITION BY" in sql
    assert "weight" not in sql.split("FROM", 1)[0].split("SELECT", 1)[1]


# ----------------------------------------------------------------------------
# list_tags
# ----------------------------------------------------------------------------


async def test_list_tags_projection_and_scope(session, monkeypatch) -> None:
    agg = AsyncMock(
        return_value=[
            {"tag": "shoes", "count": 3, "last_used_at": datetime(2026, 1, 1)},
            {"tag": "red", "count": 1, "last_used_at": None},
        ]
    )
    monkeypatch.setattr("services.context_service.aggregate_context_tags", agg)
    result = await tools.public_list_tags(ENDPOINT, {"limit": 1, "sort": "alpha"})
    body = _body(result)
    assert body == {
        "status": "success",
        "tags": [{"tag": "shoes", "count": 3}],
        "total": 1,
        "has_more": True,
    }
    kwargs = agg.await_args.kwargs
    assert kwargs["workspace_id"] == ENDPOINT.workspace_id
    assert kwargs["context_id"] == ENDPOINT.context_id
    assert kwargs["resource_id"] == "catalog"
    assert kwargs["limit"] == 2
    assert kwargs["sort"] == "alpha"
    assert kwargs["q"] is None


@pytest.mark.parametrize(
    "args",
    [
        {"limit": 101},
        {"limit": 0},
        {"min_count": 0},
        {"min_count": 10_001},
        {"sort": "random"},
        {"prefix": "p" * 101},
        {"prefix": 3},
        {"with_tags": ["t"] * 11},
    ],
)
async def test_list_tags_caps(args, session) -> None:
    with pytest.raises(PublicArgumentError):
        await tools.public_list_tags(ENDPOINT, args)


# ----------------------------------------------------------------------------
# get_context_info
# ----------------------------------------------------------------------------


async def test_get_context_info_is_the_approved_text_only() -> None:
    result = await tools.public_get_context_info(ENDPOINT, {})
    body = _body(result)
    assert set(body) == {"status", "endpoint", "resource", "context"}
    assert body["endpoint"] == {
        "public_id": ENDPOINT.public_id,
        "name": "Product catalog",
        "description": "Public product data.",
        "usage_guide": "Search by product name.",
    }
    assert body["resource"] == {"resource_id": "catalog"}
    assert body["context"] == {"id": str(ENDPOINT.context_id), "name": "catalog"}
    text = result.content[0].text.lower()
    for word in (
        "workspace",
        "stats",
        "search_config",
        "embedding",
        "guardrails",
        "instructions",
        "is_locked",
        "summary",
    ):
        assert word not in text, word


async def test_get_context_info_omits_empty_text() -> None:
    from dataclasses import replace

    bare = replace(ENDPOINT, public_description=None, public_usage_guide=None)
    body = _body(await tools.public_get_context_info(bare, {}))
    assert set(body["endpoint"]) == {"public_id", "name"}


# ----------------------------------------------------------------------------
# Feed records (#3032): title or question, URL and kind of an unedited record
# ----------------------------------------------------------------------------

FEED_LABEL = "[catalog] sync:0f3a v1"
# A feed installation's stored field definitions: every record field public.
FEED_DEFINITIONS = SCHEMA_V2.stored_definitions()
PRODUCT_RECORD = {
    "record_type": "product",
    "external_id": "sku-9",
    "title": "Trail\nshoe",
    "url": "https://example.com/p/9",
    "description": "A light shoe.",
}
FAQ_RECORD = {
    "record_type": "faq",
    "external_id": "faq-1",
    "question": "How do I return a shoe?",
    "answer": "Within 30 days.",
    "url": "https://example.com/faq/returns",
}


def _feed_row(record: dict[str, Any], *, version: int = 1, source: str = "resource_ingest", **over):
    m = _memory(
        summary=over.pop("summary", FEED_LABEL),
        content=json.dumps(record, ensure_ascii=False),
        source_uri=over.pop("source_uri", None),
        **over,
    )
    m.type = "resource_data"
    m.source = source
    m.version = version
    return m


async def test_recall_projects_feed_records_and_leaves_other_rows(session, search) -> None:
    product = _feed_row(PRODUCT_RECORD, doc_id="sku-9")
    faq = _feed_row(FAQ_RECORD, doc_id="faq-1", tags=[])
    edited = _feed_row(PRODUCT_RECORD, version=2, doc_id="sku-9e")
    hand = _feed_row(PRODUCT_RECORD, source="remember", doc_id="sku-9h")
    plain = _memory(doc_id="doc-plain")
    rows = [product, faq, edited, hand, plain]
    search.return_value = [{"id": str(m.id), "score": 0.9 - i / 10} for i, m in enumerate(rows)]
    session.queue.append(rows)
    body = _body(await tools.public_recall(ENDPOINT, {"query": "shoe"}))
    first, second, third, fourth, fifth = body["results"]
    assert set(first) == RECALL_ITEM_KEYS
    assert list(first) == list(tools._project(plain, 0.5))  # key order unchanged
    assert (first["summary"], first["type"], first["source_url"]) == (
        "Trail shoe",
        "product",
        "https://example.com/p/9",
    )
    assert (second["summary"], second["type"], second["source_url"]) == (
        "How do I return a shoe?",
        "faq",
        "https://example.com/faq/returns",
    )
    # Edited and hand-written rows, and a plain row: exactly today's output.
    for item, row in ((third, edited), (fourth, hand), (fifth, plain)):
        assert item["summary"] == row.summary
        assert item["type"] == row.type
        assert item.get("source_url") == tools._source_url(row.source_uri)
    assert (third["summary"], third["type"]) == (FEED_LABEL, "resource_data")
    assert "source_url" not in third
    assert fifth == {
        "memory_id": str(plain.id),
        "doc_id": "doc-plain",
        "summary": "A product",
        "score": 0.5,
        "type": "fact",
        "tags": ["shoes"],
        "source_url": "https://example.test/p/1",
        "created_at": "2026-11-01T12:00:00Z",
        "updated_at": "2026-11-02T12:00:00Z",
    }


async def test_recall_feed_record_without_its_own_url_keeps_the_row_url(session, search) -> None:
    record = {k: v for k, v in FAQ_RECORD.items() if k != "url"}
    with_uri = _feed_row(record, source_uri="https://example.com/source")
    without = _feed_row(record)
    search.return_value = [
        {"id": str(with_uri.id), "score": 0.9},
        {"id": str(without.id), "score": 0.8},
    ]
    session.queue.append([with_uri, without])
    first, second = _body(await tools.public_recall(ENDPOINT, {"query": "q"}))["results"]
    assert first["source_url"] == "https://example.com/source"
    assert "source_url" not in second
    assert first["type"] == second["type"] == "faq"


async def test_recall_feed_label_is_cut_and_fits_from_the_projection(session, search) -> None:
    long_title = "word " * 300
    rows = [
        _feed_row({**PRODUCT_RECORD, "title": long_title}, summary="s" * 4_000, doc_id=f"sku-{i}")
        for i in range(5)
    ]
    search.return_value = [{"id": str(m.id), "score": 0.9 - i / 10} for i, m in enumerate(rows)]
    session.queue.append(rows)
    body = _body(await tools.public_recall(ENDPOINT, {"query": "q", "max_chars": 10_000}))
    # The stored summaries would not fit (see test_recall_cuts_at_max_chars); the
    # projected, cut labels do.
    assert body["count"] == 5
    assert "truncated" not in body
    summary = body["results"][0]["summary"]
    assert len(summary) <= 500
    assert summary.endswith("\u2026")
    assert "\n" not in summary


async def test_reference_head_carries_the_record_and_content_is_stored(session) -> None:
    row = _feed_row(PRODUCT_RECORD)
    _queue_reference(session, row, FEED_DEFINITIONS)
    memory = _body(await tools.public_reference(ENDPOINT, {"memory_id": str(row.id)}))["memory"]
    assert (memory["summary"], memory["type"], memory["source_url"]) == (
        "Trail shoe",
        "product",
        "https://example.com/p/9",
    )
    assert memory["content"] == row.content
    assert json.loads(memory["content"]) == PRODUCT_RECORD
    assert memory["content_truncated"] is False


async def test_explore_seed_and_neighbours_carry_the_label(session, monkeypatch) -> None:
    seed_id = uuid4()
    session.queue.append(
        [
            _row(
                id=seed_id,
                resource_doc_id="faq-1",
                summary=FEED_LABEL,
                feed_content=json.dumps(FAQ_RECORD),
            )
        ]
    )
    rows = [
        _row(
            id=uuid4(),
            resource_doc_id="sku-9",
            summary=FEED_LABEL,
            edge_type="co_activation",
            feed_content=json.dumps(PRODUCT_RECORD),
        ),
        _row(
            id=uuid4(),
            resource_doc_id="doc-plain",
            summary="plain summary",
            edge_type="co_activation",
            feed_content="not a record",
        ),
        _row(
            id=uuid4(),
            resource_doc_id="doc-null",
            summary="edited summary",
            edge_type="co_activation",
            feed_content=None,
        ),
    ]
    session.queue.append(rows)
    body = _body(await tools.public_explore(ENDPOINT, {"memory_id": str(seed_id)}))
    exploration = body["exploration"]
    assert exploration["seed"] == {
        "memory_id": str(seed_id),
        "doc_id": "faq-1",
        "summary": "How do I return a shoe?",
    }
    assert [r["summary"] for r in exploration["related"]] == [
        "Trail shoe",
        "plain summary",
        "edited summary",
    ]
    assert [set(r) for r in exploration["related"]] == [
        {"memory_id", "doc_id", "summary", "hop", "edge_type"}
    ] * 3
    seed_sql = _sql(session.statements[0])
    assert "CASE WHEN" in seed_sql and "octet_length(memories.content)" in seed_sql
    _assert_predicate(session.statements[0])


# ----------------------------------------------------------------------------
# A review is marked on every surface that shows it (#3055, decision C3)
# ----------------------------------------------------------------------------

REVIEW_RECORD = {
    "record_type": "review",
    "external_id": "r-1",
    "body": "Stopped working after a week.",
    "title": "Disappointing",
    "url": "https://example.com/reviews/r-1",
}
# Only ``body`` is required: no title and no product name, so no label (C5).
UNTITLED_REVIEW = {"record_type": "review", "external_id": "r-2", "body": "Fine."}


async def test_recall_and_reference_mark_a_review_with_or_without_a_label(session, search) -> None:
    titled = _feed_row(REVIEW_RECORD, doc_id="r-1")
    untitled = _feed_row(UNTITLED_REVIEW, doc_id="r-2", source_uri="https://example.com/source")
    search.return_value = [
        {"id": str(titled.id), "score": 0.9},
        {"id": str(untitled.id), "score": 0.8},
    ]
    session.queue.append([titled, untitled])
    first, second = _body(await tools.public_recall(ENDPOINT, {"query": "q"}))["results"]
    assert (first["summary"], first["type"], first["source_url"]) == (
        "Disappointing",
        "review",
        "https://example.com/reviews/r-1",
    )
    # The stored label, never the body; still a review.
    assert (second["summary"], second["type"], second["source_url"]) == (
        FEED_LABEL,
        "review",
        "https://example.com/source",
    )
    assert set(second) == set(first) == RECALL_ITEM_KEYS
    _queue_reference(session, untitled, FEED_DEFINITIONS)
    memory = _body(await tools.public_reference(ENDPOINT, {"memory_id": str(untitled.id)}))[
        "memory"
    ]
    assert (memory["summary"], memory["type"]) == (FEED_LABEL, "review")
    assert memory["content"] == untitled.content


async def test_explore_marks_a_review_seed_and_review_neighbours_only(session) -> None:
    seed_id = uuid4()
    session.queue.append(
        [
            _row(
                id=seed_id,
                resource_doc_id="r-1",
                summary=FEED_LABEL,
                feed_content=json.dumps(REVIEW_RECORD),
            )
        ]
    )
    rows = [
        _row(
            id=uuid4(),
            resource_doc_id=doc_id,
            summary=FEED_LABEL,
            edge_type="co_activation",
            feed_content=content,
        )
        for doc_id, content in (
            ("r-2", json.dumps(UNTITLED_REVIEW)),
            ("sku-9", json.dumps(PRODUCT_RECORD)),
            ("faq-1", json.dumps(FAQ_RECORD)),
            ("doc-plain", "not a record"),
            ("doc-edited", None),
        )
    ]
    session.queue.append(rows)
    exploration = _body(await tools.public_explore(ENDPOINT, {"memory_id": str(seed_id)}))[
        "exploration"
    ]
    assert exploration["seed"] == {
        "memory_id": str(seed_id),
        "doc_id": "r-1",
        "summary": "Disappointing",
        "type": "review",
    }
    related = exploration["related"]
    assert related[0] == {
        "memory_id": str(rows[0].id),
        "doc_id": "r-2",
        "summary": FEED_LABEL,
        "type": "review",
        "hop": 1,
        "edge_type": "co_activation",
    }
    # Products, FAQs and other rows: exactly the fields they had before.
    assert [set(r) for r in related[1:]] == [
        {"memory_id", "doc_id", "summary", "hop", "edge_type"}
    ] * 4
    assert [r["summary"] for r in related[1:]] == [
        "Trail shoe",
        "How do I return a shoe?",
        FEED_LABEL,
        FEED_LABEL,
    ]


def test_explore_names_type_in_its_tool_description() -> None:
    from mcp_server.public.definitions import PUBLIC_TOOL_DEFINITIONS

    explore = next(d for d in PUBLIC_TOOL_DEFINITIONS if d["name"] == "explore")
    description = explore["description"]
    assert "seed: {memory_id, doc_id, summary, type?}" in description
    assert "related: [{memory_id, doc_id, summary, type?, hop, edge_type}]" in description
    assert "type is set for a review only." in description


async def test_neighbour_query_reads_the_gated_feed_content() -> None:
    captured: list[Any] = []

    class _Db:
        async def execute(self, stmt):
            captured.append(stmt)
            return _Result([])

    await tools._neighbours(_Db(), ENDPOINT, [UUID(int=1)], [UUID(int=1)], 5)
    sql = _sql(captured[0])
    _assert_predicate(captured[0])
    assert "CASE WHEN (memories.source = " in sql
    assert "memories.version = " in sql
    assert "octet_length(memories.content) <= " in sql
    assert "THEN memories.content END AS feed_content" in sql
    # The summary and a review's type are resolved where the row is read.
    assert [f.name for f in fields(tools._Neighbour)] == [
        "memory_id",
        "doc_id",
        "summary",
        "edge_type",
        "type",
    ]


# ----------------------------------------------------------------------------
# One rule for "a published document": the row the resource indexer wrote, whose
# point is the resource point (``owns_resource_point``)
# ----------------------------------------------------------------------------


def test_public_rows_is_the_indexer_row_rule() -> None:
    from mcp_server.public.scope import public_rows

    sql = _sql(public_rows(ENDPOINT))
    for fragment in (
        "memories.resource_id = ",
        "memories.resource_doc_id IS NOT NULL",
        "memories.resource_version IS NOT NULL",
        "memories.summary_embedding_id != memories.id",
    ):
        assert fragment in sql, (fragment, sql)


@pytest.mark.parametrize(
    ("make", "served"),
    [(_memory, True), (_slug_note, False), (_edited_row, False)],
    ids=["indexer-row", "slug-note", "edited-key"],
)
def test_is_published_document(make, served: bool) -> None:
    from mcp_server.public.scope import is_published_document

    assert is_published_document(make()) is served


async def test_recall_serves_only_rows_whose_point_is_the_resource_point(session, search) -> None:
    """A row the read returns is served only when its point is its document's point."""
    keep, note, edited = _memory(), _slug_note(), _edited_row()
    search.return_value = [
        {"id": str(note.id), "score": 0.99},
        {"id": str(edited.summary_embedding_id), "score": 0.98},
        {"id": str(keep.summary_embedding_id), "score": 0.5},
    ]
    session.queue.append([note, edited, keep])
    result = await tools.public_recall(ENDPOINT, {"query": "q"})
    body = _body(result)
    assert [r["memory_id"] for r in body["results"]] == [str(keep.id)]
    assert "slug-named note" not in result.content[0].text
    assert "edited key row" not in result.content[0].text


@pytest.mark.parametrize("make", [_slug_note, _edited_row], ids=["slug-note", "edited-key"])
async def test_reference_does_not_serve_a_row_outside_the_rule(session, make) -> None:
    row = make()
    _queue_reference(session, row)
    result = await tools.public_reference(ENDPOINT, {"memory_id": str(row.id)})
    assert _body(result)["error"] == "memory_not_found"
    assert len(session.statements) == 1  # no schema read for a miss


async def test_explore_does_not_start_from_a_row_outside_the_rule(session, monkeypatch) -> None:
    hop = AsyncMock()
    monkeypatch.setattr(tools, "_neighbours", hop)
    seed = _row(id=uuid4(), resource_doc_id="sku-5", summary="seed", feed_content=None)
    seed.resource_doc_id = "sku-5-edited"
    session.queue.append([seed])
    result = await tools.public_explore(ENDPOINT, {"memory_id": str(seed.id)})
    assert _body(result)["error"] == "memory_not_found"
    hop.assert_not_awaited()


async def test_neighbours_skip_rows_outside_the_rule_and_still_fill_the_page() -> None:
    """A dropped neighbour is excluded and the read repeated, so the page still tells more."""
    good = [
        _row(id=uuid4(), resource_doc_id=f"sku-{i}", summary=f"n{i}", edge_type="related_to")
        for i in range(3)
    ]
    edited = _row(id=uuid4(), resource_doc_id="sku-9", summary="edited", edge_type="related_to")
    edited.resource_doc_id = "sku-9-edited"
    for row in (*good, edited):
        row.feed_content = None
    reads = [[good[0], edited], [good[0], good[1]]]
    captured: list[Any] = []

    class _Db:
        async def execute(self, stmt):
            captured.append(stmt)
            return _Result(reads.pop(0))

    seed = UUID(int=1)
    found, more, skipped = await tools._neighbours(_Db(), ENDPOINT, [seed], [seed], 1)
    assert [n.memory_id for n in found] == [good[0].id]
    assert skipped == [edited.id]
    assert more is True
    assert len(captured) == 2
    # The repeated read leaves the dropped row out.
    params = captured[1].compile().params
    assert any(isinstance(v, (list, tuple)) and edited.id in v for v in params.values())
    for stmt in captured:
        _assert_predicate(stmt)


async def test_neighbours_read_once_when_the_last_page_drops_a_row() -> None:
    """Fewer rows than ``limit + 1``: nothing more matched, no second read."""
    good = _row(id=uuid4(), resource_doc_id="sku-1", summary="n1", edge_type="related_to")
    edited = _row(id=uuid4(), resource_doc_id="sku-9", summary="e", edge_type="related_to")
    edited.resource_doc_id = "sku-9-edited"
    good.feed_content = edited.feed_content = None
    captured: list[Any] = []

    class _Db:
        async def execute(self, stmt):
            captured.append(stmt)
            return _Result([good, edited])

    seed = UUID(int=1)
    found, more, _ = await tools._neighbours(_Db(), ENDPOINT, [seed], [seed], 5)
    assert [n.memory_id for n in found] == [good.id]
    assert more is False
    assert len(captured) == 1


def _dropped_rows(count: int) -> list[SimpleNamespace]:
    """Rows ``public_rows`` lets through but ``is_published_document`` drops (an edited key)."""
    rows = []
    for _ in range(count):
        row = _row(id=uuid4(), resource_doc_id="sku-x", summary="e", edge_type="related_to")
        row.resource_doc_id = "sku-x-edited"
        row.feed_content = None
        rows.append(row)
    return rows


class _RankedDb:
    """A neighbour read over a fixed ranking: skips the excluded ids, honours the window."""

    def __init__(self, ranking: list[SimpleNamespace]) -> None:
        self.ranking = ranking
        self.statements: list[Any] = []

    async def execute(self, stmt):
        self.statements.append(stmt)
        excluded = {
            item
            for value in stmt.compile().params.values()
            if isinstance(value, (list, tuple))
            for item in value
        }
        rows = [row for row in self.ranking if row.id not in excluded]
        return _Result(rows[: stmt._limit])


def _served_rows(count: int) -> list[SimpleNamespace]:
    rows = [
        _row(id=uuid4(), resource_doc_id=f"sku-{i}", summary=f"n{i}", edge_type="related_to")
        for i in range(count)
    ]
    for row in rows:
        row.feed_content = None
    return rows


async def test_neighbours_reach_a_public_row_below_many_dropped_rows() -> None:
    """``limit=1``, 20 dropped rows ranked above 5 public ones: the strongest public one, 2 reads."""
    dropped, good = _dropped_rows(20), _served_rows(5)
    db = _RankedDb([*dropped, *good])
    seed = UUID(int=1)
    found, more, skipped = await tools._neighbours(db, ENDPOINT, [seed], [seed], 1)
    assert [n.memory_id for n in found] == [good[0].id]
    assert more is True  # four more public neighbours
    assert len(db.statements) == 2
    assert [stmt._limit for stmt in db.statements] == [2, 2 + tools._NEIGHBOUR_DROP_BUDGET]
    assert set(skipped) == {row.id for row in dropped}
    for stmt in db.statements:
        _assert_predicate(stmt)


async def test_neighbours_below_many_dropped_rows_end_without_more() -> None:
    """The second read reaches the end of the ranking: the page is all there is."""
    dropped, good = _dropped_rows(20), _served_rows(1)
    db = _RankedDb([*dropped, *good])
    seed = UUID(int=1)
    found, more, _ = await tools._neighbours(db, ENDPOINT, [seed], [seed], 1)
    assert [n.memory_id for n in found] == [good[0].id]
    assert more is False
    assert len(db.statements) == 2


async def test_neighbours_bound_their_reads_past_the_drop_budget() -> None:
    """More dropped rows than the budget: two reads, a short page, and more may match.

    Without a bound each full window of dropped rows would be skipped and the
    read repeated, one round trip per window.
    """
    budget = tools._NEIGHBOUR_DROP_BUDGET
    dropped, good = _dropped_rows(budget + 10), _served_rows(3)
    db = _RankedDb([*dropped, *good])
    seed = UUID(int=1)
    found, more, _ = await tools._neighbours(db, ENDPOINT, [seed], [seed], 3)
    assert found == []
    assert more is True
    assert len(db.statements) == 2
    assert [stmt._limit for stmt in db.statements] == [4, 4 + budget]
    for stmt in db.statements:
        _assert_predicate(stmt)


async def test_neighbours_fill_the_page_past_a_few_dropped_rows() -> None:
    """A dropped row or two in the first window: the next, larger read fills the page."""
    good = [
        _row(id=uuid4(), resource_doc_id=f"sku-{i}", summary=f"n{i}", edge_type="related_to")
        for i in range(4)
    ]
    for row in good:
        row.feed_content = None
    dropped = _dropped_rows(3)
    reads = [[good[0], *dropped], good]
    captured: list[Any] = []

    class _Db:
        async def execute(self, stmt):
            captured.append(stmt)
            return _Result(reads.pop(0))

    seed = UUID(int=1)
    found, more, _ = await tools._neighbours(_Db(), ENDPOINT, [seed], [seed], 3)
    assert [n.memory_id for n in found] == [g.id for g in good[:3]]
    assert more is True
    assert len(captured) == 2


# ----------------------------------------------------------------------------
# recall: per-request hybrid weights (#3149)
# ----------------------------------------------------------------------------


async def test_recall_weights_reach_the_search_and_the_reply(session, search) -> None:
    body = _body(
        await tools.public_recall(
            ENDPOINT, {"query": "q", "semantic_weight": 0.2, "bm25_weight": 0.8}
        )
    )
    assert search.await_args.kwargs["hybrid_weights"] == (0.2, 0.8)
    assert body["hybrid_weights"] == {
        "semantic_weight": 0.2,
        "bm25_weight": 0.8,
        "fusion": "weighted",
    }


async def test_recall_without_weights_adds_nothing(session, search) -> None:
    body = _body(await tools.public_recall(ENDPOINT, {"query": "q"}))
    assert search.await_args.kwargs["hybrid_weights"] is None
    assert "hybrid_weights" not in body


@pytest.mark.parametrize(
    "args",
    [
        {"semantic_weight": 0.8},
        {"bm25_weight": 0.2},
        {"semantic_weight": 0.8, "bm25_weight": 0.3},
        {"semantic_weight": 2, "bm25_weight": -1},
        {"semantic_weight": "0.8", "bm25_weight": "0.2"},
        {"semantic_weight": 0.8, "bm25_weight": 0.2, "search_mode": "keyword"},
    ],
)
async def test_recall_refuses_a_bad_weight_pair(args, session, search) -> None:
    with pytest.raises(PublicArgumentError):
        await tools.public_recall(ENDPOINT, {"query": "q", **args})
    search.assert_not_awaited()
