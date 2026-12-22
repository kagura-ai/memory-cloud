"""What the REST public search runs for every caller (#3035).

``POST /api/v1/public/{context_id}/search``, driven directly with a fake
session that records the order of its calls:

- reranking is closed for every caller (``use_rerank`` is accepted, ignored
  and deprecated in the schema);
- a bound key's use is committed right after the context check, before the
  workspace is loaded; a key refused at attribution or by the context check
  commits nothing, and the anonymous path gains no commit;
- each row is answered once, and only the context's live rows: the
  search fetches twice ``limit``, repeats are dropped, one read in a
  savepoint keeps the rows of the context that are not deleted, the list is
  cut to ``limit``; when that read fails the de-duplicated results are
  served unfiltered;
- the four rate-limit refusals say which limit refused, and a search the
  workspace cannot run for now answers 503 without a reason;
- the completed and failed lines carry the stage timings, the embedding
  cache hit and the fusion.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import structlog
from fastapi import HTTPException

from api.routes import public_search as route
from api.routes.public_search import PublicSearchRequest, public_search
from models.auth import Context, Workspace
from models.sync_feed_schemas import SCHEMA_V2
from services.resource_indexer import resource_point_id
from utils.exceptions import APIKeyError, AuthorizationError, NotFoundException

OWNER_ID = "owner-user"


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _Nested:
    def __init__(self, db: _FakeDB) -> None:
        self._db = db

    async def __aenter__(self) -> _Nested:
        self._db.calls.append("savepoint")
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        self._db.calls.append("savepoint_rollback" if exc_type else "savepoint_release")
        return False


class _FakeDB:
    """A request session: ``get``, ``commit``, ``begin_nested`` and ``execute``."""

    def __init__(self, *, context: Any, workspace: Any) -> None:
        self.context = context
        self.workspace = workspace
        self.calls: list[str] = []
        self.rows: list[Any] = []
        self.execute_error: Exception | None = None
        self.statements: list[Any] = []

    async def get(self, model: type, _id: Any) -> Any:
        self.calls.append(f"get:{model.__name__}")
        return {Context: self.context, Workspace: self.workspace}.get(model)

    async def commit(self) -> None:
        self.calls.append("commit")

    async def rollback(self) -> None:
        self.calls.append("rollback")

    def begin_nested(self) -> _Nested:
        return _Nested(self)

    async def execute(self, statement: Any, *_a: Any, **_k: Any) -> _Result:
        self.calls.append("execute")
        self.statements.append(statement)
        if self.execute_error is not None:
            raise self.execute_error
        return _Result(self.rows)


def _context(**overrides: Any) -> SimpleNamespace:
    fields: dict[str, Any] = {
        "id": uuid4(),
        "workspace_id": uuid4(),
        "is_public": True,
        "resource_id": None,
        "name": "pub",
        "deleted_at": None,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


class _Rig:
    """The route with every gate and service patched; only the db is real-ish."""

    def __init__(self, *, plan: str = "pro", context: Any = None) -> None:
        # A context that publishes a resource: only its documents are served.
        self.context = context if context is not None else _context(resource_id="catalog")
        self.workspace = Workspace(
            id=self.context.workspace_id, name="w", plan_name=plan, owner_user_id=OWNER_ID
        )
        self.db = _FakeDB(context=self.context, workspace=self.workspace)
        self.hits: list[dict[str, Any]] = []
        self.search = MagicMock()
        self.search.return_value.hybrid_search = AsyncMock(side_effect=self._search)
        self.log_usage = AsyncMock()
        self.attribution = AsyncMock(return_value=None)
        self.bound_bucket = AsyncMock()
        self.anon_bucket = AsyncMock(return_value=True)
        # The resource's latest schema; ``None``: the resource has none.
        self.schema: Any = None
        self.schema_lookup = AsyncMock(side_effect=lambda *_a, **_k: self.schema)

    async def _search(self, **_kwargs: Any) -> list[dict[str, Any]]:
        self.db.calls.append("search")
        return list(self.hits)

    def bound(self, key_id: int = 7) -> SimpleNamespace:
        key = SimpleNamespace(id=key_id, user_id=OWNER_ID, bound_context_id=self.context.id)
        self.attribution.return_value = key
        return key

    async def run(
        self,
        *,
        limit: int = 3,
        use_rerank: bool = False,
        api_key: str | None = None,
        **extra: Any,
    ):
        if self.attribution.return_value is not None and api_key is None:
            api_key = "kagura_bound"
        with (
            patch.object(route, "check_pre_auth_rate_limit", AsyncMock()),
            patch.object(route, "_resolve_public_attribution", self.attribution),
            patch.object(route, "check_bound_key_rate_limit", self.bound_bucket),
            patch.object(route, "check_public_search_rate_limit", self.anon_bucket),
            patch.object(route, "public_usage_budget_limit", lambda: None),
            patch.object(route, "ensure_not_capacity_locked", AsyncMock()),
            patch.object(route, "ensure_slot_active", AsyncMock()),
            patch.object(route, "SearchService", self.search),
            patch.object(route, "log_usage", self.log_usage),
            patch.object(route, "get_latest_schema", self.schema_lookup),
        ):
            return await public_search(
                context_id=self.context.id,
                request=PublicSearchRequest(query="q", limit=limit, use_rerank=use_rerank, **extra),
                api_key=api_key,
                db=self.db,  # type: ignore[arg-type]
            )

    @property
    def search_kwargs(self) -> dict[str, Any]:
        return self.search.return_value.hybrid_search.await_args.kwargs


# ---------------------------------------------------------------------------
# Reranking is closed for every caller
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [False, True])
async def test_no_caller_reranks_even_when_it_asks(bound: bool) -> None:
    rig = _Rig()
    if bound:
        rig.bound()
    response = await rig.run(use_rerank=True)
    assert response.status == "success"
    assert rig.search_kwargs["use_rerank"] is False


def test_use_rerank_is_deprecated_and_ignored_in_the_schema() -> None:
    field = PublicSearchRequest.model_fields["use_rerank"]
    assert field.default is False
    assert field.deprecated is True
    assert field.description == "Ignored: the public search never reranks."
    # A client that still sends it is not refused.
    assert PublicSearchRequest(query="q", use_rerank=True).use_rerank is True


# ---------------------------------------------------------------------------
# A bound key's use is committed after the context check
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_bound_key_commits_after_the_context_and_before_the_workspace() -> None:
    rig = _Rig()
    rig.bound()
    await rig.run()
    calls = rig.db.calls
    assert calls.count("commit") == 1
    assert calls.index("get:Context") < calls.index("commit") < calls.index("get:Workspace")
    assert calls.index("commit") < calls.index("search")


@pytest.mark.asyncio
async def test_a_bound_key_refused_by_its_own_bucket_keeps_the_commit() -> None:
    """The key was used: its last-used time stays committed (documented)."""
    from utils.exceptions import RateLimitError

    rig = _Rig()
    rig.bound()
    rig.bound_bucket.side_effect = RateLimitError("over", retry_after=60)
    with pytest.raises(RateLimitError):
        await rig.run()
    assert rig.db.calls.count("commit") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("context", "error"),
    [
        (None, NotFoundException),
        (_context(is_public=False), AuthorizationError),
    ],
)
async def test_a_bound_key_refused_by_the_context_check_commits_nothing(
    context: Any, error: type[Exception]
) -> None:
    rig = _Rig()
    rig.bound()
    rig.db.context = context
    with pytest.raises(error):
        await rig.run()
    assert "commit" not in rig.db.calls


@pytest.mark.asyncio
async def test_a_key_refused_at_attribution_commits_nothing() -> None:
    rig = _Rig()
    rig.attribution.side_effect = APIKeyError("Invalid or expired API key")
    with pytest.raises(APIKeyError):
        await rig.run(api_key="kagura_stale")
    assert rig.db.calls == []


@pytest.mark.asyncio
async def test_the_anonymous_path_gains_no_commit() -> None:
    rig = _Rig()
    await rig.run()
    assert "commit" not in rig.db.calls


@pytest.mark.asyncio
async def test_a_missing_workspace_after_the_commit_is_still_the_500() -> None:
    rig = _Rig()
    rig.bound()
    rig.db.workspace = None
    with pytest.raises(HTTPException) as exc:
        await rig.run()
    assert exc.value.status_code == 500
    assert rig.db.calls.count("commit") == 1


# ---------------------------------------------------------------------------
# Each row once, only the context's live rows
# ---------------------------------------------------------------------------


def _hit(memory_id: str, *, point_id: str | None = None, score: float = 0.5) -> dict[str, Any]:
    """A search hit: a resource point carries the row id in its payload."""
    payload: dict[str, Any] = {"summary": f"s-{memory_id[:6]}"}
    if point_id is not None:
        payload["memory_id"] = memory_id
    return {"id": point_id or memory_id, "score": score, "payload": payload}


def _row(memory_id: str, doc_id: str | None = None, **overrides: Any) -> SimpleNamespace:
    """A row the read returns: one of the published resource's documents.

    Written by the resource indexer: its point is the document's resource point.
    """
    from datetime import datetime
    from uuid import UUID

    doc_id = doc_id if doc_id is not None else f"doc-{memory_id[:8]}"
    fields: dict[str, Any] = {
        "id": UUID(memory_id),
        "resource_doc_id": doc_id,
        "resource_id": "catalog",
        "resource_version": 1,
        "summary_embedding_id": resource_point_id("catalog", doc_id, 1),
        "summary": f"[catalog] {doc_id} v1",
        "type": "resource_data",
        "tags": [],
        "updated_at": datetime(2026, 11, 2),
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _ids(response: Any) -> list[str]:
    return [r.memory_id for r in response.results]


def _event(logs: list[dict[str, Any]], name: str) -> dict[str, Any]:
    matches = [entry for entry in logs if entry["event"] == name]
    assert len(matches) == 1, f"expected one {name!r}, got {logs!r}"
    return matches[0]


def _caller(rig: _Rig, bound: bool) -> None:
    if bound:
        rig.bound()


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [False, True])
async def test_the_search_fetches_twice_the_limit(bound: bool) -> None:
    rig = _Rig()
    _caller(rig, bound)
    await rig.run(limit=7)
    assert rig.search_kwargs["k"] == 14


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [False, True])
async def test_a_repeated_row_is_answered_once_at_its_first_position(bound: bool) -> None:
    rig = _Rig()
    _caller(rig, bound)
    a, b = str(uuid4()), str(uuid4())
    row_a, row_b = _row(a), _row(b)
    # Each row hit through its current resource point and through its own id.
    point_a, point_b = str(row_a.summary_embedding_id), str(row_b.summary_embedding_id)
    rig.hits = [_hit(a, point_id=point_a), _hit(b), _hit(a), _hit(b, point_id=point_b)]
    rig.db.rows = [row_a, row_b]
    response = await rig.run(limit=5)
    assert _ids(response) == [a, b]
    assert response.count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [False, True])
async def test_rows_the_read_does_not_return_are_dropped(bound: bool) -> None:
    """Another context's row, a tombstoned row: the read does not return them."""
    rig = _Rig()
    _caller(rig, bound)
    live, gone, foreign = str(uuid4()), str(uuid4()), str(uuid4())
    rig.hits = [_hit(gone), _hit(live), _hit(foreign)]
    rig.db.rows = [_row(live)]
    with structlog.testing.capture_logs() as logs:
        response = await rig.run(limit=5)
    assert _ids(response) == [live]
    assert response.count == 1
    assert _event(logs, "public_search_completed")["results_dropped"] == 2
    assert _event(logs, "public_search_completed")["result_count"] == 1


def _schema(definitions: list[dict[str, Any]], version: int = 1) -> SimpleNamespace:
    """A resource schema row: its field definitions and version."""
    return SimpleNamespace(field_definitions=definitions, schema_version=version)


def _indexed_record(
    memory_id: str,
    record: dict[str, Any],
    definitions: list[dict[str, Any]] | None = None,
    *,
    version: int = 1,
    **row_metadata: Any,
) -> dict[str, Any]:
    """A hit on the point the resource indexer writes for one record.

    ``definitions`` is the schema the point was indexed with (default: the
    version-2 feed schema); ``version`` the document version it was indexed
    under; ``row_metadata`` the row's tags / type / context_summary / location
    the indexer copies onto the point.
    """
    from datetime import UTC, datetime
    from uuid import UUID

    from services.resource_indexer import (
        ResourceIndexer,
        build_resource_point,
        resource_document_text,
    )

    projected = ResourceIndexer._project_payload(
        None,  # type: ignore[arg-type]  # the projection reads no instance state
        record,
        _schema(definitions or SCHEMA_V2.stored_definitions()),  # type: ignore[arg-type]
    )
    point = build_resource_point(
        context=SimpleNamespace(workspace_id=uuid4(), id=uuid4(), created_by=uuid4()),  # type: ignore[arg-type]
        resource_id="catalog",
        doc_id=record["external_id"],
        version=version,
        content=resource_document_text(projected, record["external_id"]),
        projected=projected,
        embedding=[0.1] * 8,
        updated_at=datetime(2026, 11, 1, tzinfo=UTC),
        memory_id=UUID(memory_id),
        **row_metadata,
    )
    return {"id": str(point.id), "score": 0.5, "payload": dict(point.payload or {})}


@pytest.mark.asyncio
async def test_a_review_row_carries_its_kind_in_the_result_metadata() -> None:
    """#3055 (C3): a review is marked as one wherever it is shown; here by its record_type."""
    rig = _Rig()
    review, product = str(uuid4()), str(uuid4())
    rig.hits = [
        _indexed_record(review, {"record_type": "review", "external_id": "r-1", "body": "Fine."}),
        _indexed_record(
            product,
            {
                "record_type": "product",
                "external_id": "sku-1",
                "title": "Trail shoe",
                "url": "https://example.com/p/1",
            },
        ),
    ]
    rig.db.rows = [_row(review, "r-1"), _row(product, "sku-1")]
    rig.schema = _schema(SCHEMA_V2.stored_definitions())
    response = await rig.run()
    assert _ids(response) == [review, product]
    kinds = [r["metadata"]["metadata"]["record_type"] for r in response.model_dump()["results"]]
    assert kinds == ["review", "product"]


@pytest.mark.asyncio
async def test_the_read_is_one_statement_in_a_savepoint_scoped_to_the_context() -> None:
    rig = _Rig()
    a = str(uuid4())
    rig.hits = [_hit(a)]
    rig.db.rows = [_row(a)]
    await rig.run()
    i = rig.db.calls.index("savepoint")
    assert rig.db.calls[i : i + 3] == ["savepoint", "execute", "savepoint_release"]
    assert rig.db.calls.count("execute") == 1
    compiled = rig.db.statements[0].compile()
    sql = str(compiled)
    for column in (
        "memories.id IN",
        "memories.workspace_id =",
        "memories.context_id =",
        "memories.resource_id =",
        "memories.deleted_at IS NULL",
        # A row the resource indexer wrote: the full key, a point not its own id.
        "memories.resource_doc_id IS NOT NULL",
        "memories.resource_version IS NOT NULL",
        "memories.summary_embedding_id != memories.id",
        "memories.summary_embedding_id",
    ):
        assert column in sql
    params = compiled.params
    assert rig.context.workspace_id in params.values()
    assert rig.context.id in params.values()
    # Only the rows of the context's published resource.
    assert rig.context.resource_id in params.values()


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [False, True])
async def test_a_row_whose_point_is_not_its_documents_resource_point_is_dropped(
    bound: bool,
) -> None:
    """The rule public MCP serves by (``scope.is_published_document``).

    A note named by the slug (``remember(external_id=<slug>)``: its point is its
    own id) and an indexer row whose details key was edited (it names the old
    key's point) are not served, whatever the read returns.
    """
    from uuid import UUID

    rig = _Rig()
    _caller(rig, bound)
    doc, note, edited = str(uuid4()), str(uuid4()), str(uuid4())
    rig.hits = [_hit(note), _hit(edited), _hit(doc)]
    rig.db.rows = [
        _row(
            note, None, resource_doc_id=None, resource_version=None, summary_embedding_id=UUID(note)
        ),
        _row(edited, "sku-5", resource_doc_id="sku-5-edited"),
        _row(doc, "sku-1"),
    ]
    response = await rig.run(limit=5)
    assert _ids(response) == [doc]
    assert response.count == 1


@pytest.mark.asyncio
async def test_a_memory_id_that_is_not_a_uuid_is_dropped() -> None:
    rig = _Rig()
    a = str(uuid4())
    rig.hits = [{"id": "not-a-row", "score": 0.9, "payload": {}}, _hit(a)]
    rig.db.rows = [_row(a)]
    response = await rig.run()
    assert _ids(response) == [a]


@pytest.mark.asyncio
async def test_no_uuid_result_means_no_read_and_no_result() -> None:
    rig = _Rig()
    rig.hits = [{"id": "not-a-row", "score": 0.9, "payload": {}}]
    response = await rig.run()
    assert response.results == []
    assert "execute" not in rig.db.calls


@pytest.mark.asyncio
async def test_the_list_is_cut_to_the_limit_after_the_filter() -> None:
    rig = _Rig()
    ids = [str(uuid4()) for _ in range(6)]
    rig.hits = [_hit(i) for i in ids]
    rig.db.rows = [_row(i) for i in ids if i != ids[0]]
    with structlog.testing.capture_logs() as logs:
        response = await rig.run(limit=3)
    assert _ids(response) == ids[1:4]
    assert response.count == 3
    # The cut to ``limit`` is not a drop: only the filter removed one.
    assert _event(logs, "public_search_completed")["results_dropped"] == 1


@pytest.mark.asyncio
async def test_no_read_when_the_search_returned_nothing() -> None:
    rig = _Rig()
    with structlog.testing.capture_logs() as logs:
        response = await rig.run()
    assert response.results == []
    assert response.count == 0
    assert "execute" not in rig.db.calls
    assert "savepoint" not in rig.db.calls
    assert _event(logs, "public_search_completed")["results_dropped"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [False, True])
async def test_a_failed_read_returns_no_results(bound: bool) -> None:
    """Without the read nothing tells a published document from another row."""
    rig = _Rig()
    _caller(rig, bound)
    ids = [str(uuid4()) for _ in range(4)]
    rig.hits = [_hit(ids[0]), _hit(ids[0]), *(_hit(i) for i in ids[1:])]
    rig.db.execute_error = RuntimeError("connection reset: secret-dsn-text")
    with structlog.testing.capture_logs() as logs:
        response = await rig.run(limit=3)
    assert response.results == []
    assert response.count == 0
    assert response.status == "success"
    warning = _event(logs, "public_search_filter_unread")
    assert warning["log_level"] == "warning"
    assert set(warning) == {"event", "log_level", "error_type"}
    assert warning["error_type"] == "RuntimeError"
    assert "secret-dsn-text" not in repr(logs)
    assert "savepoint_rollback" in rig.db.calls
    assert _event(logs, "public_search_completed")["results_dropped"] == 5


# ---------------------------------------------------------------------------
# Which limit refused
# ---------------------------------------------------------------------------


def _counter(value: int):
    async def _incr(_key: str, amount: int = 1, ttl: int = 60) -> int:
        return value

    return _incr


def _window(value: int):
    """The pre-key bucket's counter (#3054: a returnable window slot)."""
    from db.redis import WindowSlot

    async def _take(key: str, ttl: int = 60) -> WindowSlot:
        return WindowSlot(key=key, count=value, expires_at_ms=None)

    return _take


def test_a_rate_limit_error_without_a_reason_has_no_reason_key() -> None:
    from utils.exceptions import RateLimitError

    plain = RateLimitError("over", retry_after=60)
    assert plain.details == {"retry_after": 60}
    assert plain.error_code == "RATE-001"
    with_reason = RateLimitError("over", retry_after=60, reason="key_limit")
    assert with_reason.details == {"retry_after": 60, "reason": "key_limit"}
    assert with_reason.retry_after == 60


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("check", "args", "count", "reason"),
    [
        ("check_public_search_rate_limit", (uuid4(),), 51, "anonymous_limit"),
        ("check_pre_auth_rate_limit", (uuid4(),), 201, "pre_auth_limit"),
        ("check_bound_key_rate_limit", (7, 100), 101, "key_limit"),
        ("check_bound_key_rate_limit", (7, 0), 1, "key_not_provisioned"),
    ],
)
async def test_each_refusal_names_its_limit(
    check: str, args: tuple[Any, ...], count: int, reason: str
) -> None:
    from utils.exceptions import RateLimitError

    with (
        patch.object(route, "incrby_counter", _counter(count)),
        patch.object(route, "take_window_slot", _window(count)),
        pytest.raises(RateLimitError) as exc,
    ):
        await getattr(route, check)(*args)
    assert exc.value.error_code == "RATE-001"
    assert exc.value.status_code == 429
    assert exc.value.details["reason"] == reason
    assert exc.value.retry_after == 60


@pytest.mark.asyncio
async def test_the_pre_auth_refusal_names_its_limit_on_search_and_info() -> None:
    from api.routes.public_search import get_public_context_info
    from utils.exceptions import RateLimitError

    context_id = uuid4()
    for call in (
        lambda: public_search(
            context_id=context_id,
            request=PublicSearchRequest(query="q"),
            api_key="kagura_x",
            db=MagicMock(),
        ),
        lambda: get_public_context_info(context_id=context_id, api_key="kagura_x", db=MagicMock()),
    ):
        with (
            patch.object(route, "take_window_slot", _window(201)),
            pytest.raises(RateLimitError) as exc,
        ):
            await call()
        assert exc.value.details["reason"] == "pre_auth_limit"


@pytest.mark.asyncio
async def test_the_reason_reaches_the_client_body() -> None:
    import json

    from api.main import memory_cloud_exception_handler
    from utils.exceptions import RateLimitError

    response = await memory_cloud_exception_handler(
        MagicMock(url=SimpleNamespace(path="/api/v1/public/x/search")),
        RateLimitError("over", retry_after=60, reason="anonymous_limit"),
    )
    body = json.loads(bytes(response.body))
    assert response.status_code == 429
    assert body["error"] == "RATE-001"
    assert body["details"] == {"retry_after": 60, "reason": "anonymous_limit"}


# ---------------------------------------------------------------------------
# A search the workspace cannot run for now is a 503, without a reason
# ---------------------------------------------------------------------------


def _spend_cap() -> Exception:
    from utils.exceptions import EmbeddingSpendCapExceeded

    return EmbeddingSpendCapExceeded(
        "Daily embedding spend cap reached ($1.2345/day)",
        period="daily",
        cap_usd=1.2345,
        current_usd=6.789,
        workspace_id=str(uuid4()),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [False, True])
async def test_the_spend_stop_is_a_503_without_a_reason_or_figure(bound: bool) -> None:
    import json

    from api.main import memory_cloud_exception_handler
    from utils.exceptions import TemporarilyUnavailableError

    rig = _Rig()
    _caller(rig, bound)
    rig.search.return_value.hybrid_search = AsyncMock(side_effect=_spend_cap())
    with (
        structlog.testing.capture_logs() as logs,
        pytest.raises(TemporarilyUnavailableError) as exc,
    ):
        await rig.run()
    err = exc.value
    assert err.status_code == 503
    assert err.error_code == "temporarily_unavailable"
    assert err.details == {}
    assert err.response_headers == {"Retry-After": "300"}
    assert err.__cause__ is None and err.__suppress_context__ is True
    assert rig.log_usage.await_args.kwargs["status_code"] == 503
    failed = _event(logs, "public_search_failed")
    assert failed["reason"] == "embedding_spend_cap"
    assert failed["log_level"] == "error"

    with structlog.testing.capture_logs() as handler_logs:
        response = await memory_cloud_exception_handler(
            MagicMock(url=SimpleNamespace(path="/api/v1/public/x/search")), err
        )
    body = bytes(response.body).decode()
    assert json.loads(body)["details"] == {}
    assert response.headers["retry-after"] == "300"
    everything = body + json.dumps(logs, default=str) + json.dumps(handler_logs, default=str)
    for figure in ("1.2345", "6.789", "spend cap", "QUOTA-002"):
        assert figure not in everything


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["content_size", "plain"])
async def test_other_failures_keep_the_500(error: str) -> None:
    from utils.exceptions import ContentSizeExceededError

    rig = _Rig()
    raised = (
        ContentSizeExceededError(actual=10, limit=5) if error == "content_size" else RuntimeError()
    )
    rig.search.return_value.hybrid_search = AsyncMock(side_effect=raised)
    with structlog.testing.capture_logs() as logs, pytest.raises(HTTPException) as exc:
        await rig.run()
    assert exc.value.status_code == 500
    assert exc.value.__cause__ is raised
    assert rig.log_usage.await_args.kwargs["status_code"] == 500
    assert "reason" not in _event(logs, "public_search_failed")


# ---------------------------------------------------------------------------
# Stage timings and the embedding-cache hit on both lines
# ---------------------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _timed_search(clock: _Clock, seen: list[Any], *, fail: Exception | None = None):
    async def _search(**kwargs: Any) -> list[dict[str, Any]]:
        timings = kwargs["timings"]
        seen.append(timings)
        timings.fusion = "rrf"
        with timings.stage("embed"):
            clock.now += 0.012
        timings.embed_cache_hit = True
        with timings.stage("qdrant"):
            clock.now += 0.030
        clock.now += 0.005
        if fail is not None:
            raise fail
        return []

    return _search


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [False, True])
async def test_the_completed_line_carries_the_stage_timings(bound: bool) -> None:
    from services.recall_timings import RecallTimings

    rig = _Rig()
    _caller(rig, bound)
    clock, seen = _Clock(), []
    rig.search.return_value.hybrid_search = AsyncMock(side_effect=_timed_search(clock, seen))
    with (
        patch.object(route, "RecallTimings", lambda: RecallTimings(clock=clock)),
        structlog.testing.capture_logs() as logs,
    ):
        await rig.run()
    assert len(seen) == 1 and rig.search_kwargs["timings"] is seen[0]
    line = _event(logs, "public_search_completed")
    assert line["duration_ms"] == 47
    assert line["embed_ms"] == 12
    assert line["qdrant_ms"] == 30
    assert line["other_ms"] == 5
    assert "rerank_ms" not in line
    assert line["embed_cache_hit"] is True
    assert line["fusion"] == "rrf"
    assert "query" not in line


@pytest.mark.asyncio
@pytest.mark.parametrize("cannot_run", [False, True])
async def test_the_failed_line_carries_the_stage_timings(cannot_run: bool) -> None:
    from services.recall_timings import RecallTimings

    rig = _Rig()
    clock, seen = _Clock(), []
    failure = _spend_cap() if cannot_run else RuntimeError("boom")
    rig.search.return_value.hybrid_search = AsyncMock(
        side_effect=_timed_search(clock, seen, fail=failure)
    )
    with (
        patch.object(route, "RecallTimings", lambda: RecallTimings(clock=clock)),
        structlog.testing.capture_logs() as logs,
        pytest.raises(Exception),  # noqa: B017 - the 500 or the 503, both pinned above
    ):
        await rig.run()
    line = _event(logs, "public_search_failed")
    assert line["duration_ms"] == 47
    assert line["embed_ms"] == 12
    assert line["qdrant_ms"] == 30
    assert line["embed_cache_hit"] is True
    assert line["fusion"] == "rrf"


@pytest.mark.asyncio
async def test_a_search_that_never_ran_logs_no_fusion() -> None:
    rig = _Rig()
    with structlog.testing.capture_logs() as logs:
        await rig.run()
    line = _event(logs, "public_search_completed")
    assert line["fusion"] is None
    assert "duration_ms" in line and "other_ms" in line
    assert "embed_cache_hit" not in line


# ---------------------------------------------------------------------------
# Per-request hybrid weights (#3149)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_weights_reach_the_search_and_the_response() -> None:
    rig = _Rig()
    response = await rig.run(semantic_weight=0.3, bm25_weight=0.7)
    assert rig.search_kwargs["hybrid_weights"] == (0.3, 0.7)
    assert response.model_dump()["hybrid_weights"] == {
        "semantic_weight": 0.3,
        "bm25_weight": 0.7,
        "fusion": "weighted",
    }


@pytest.mark.asyncio
async def test_without_weights_the_response_is_unchanged() -> None:
    rig = _Rig()
    response = await rig.run()
    assert rig.search_kwargs["hybrid_weights"] is None
    assert "hybrid_weights" not in response.model_dump()
    assert "hybrid_weights" not in response.model_dump_json()


@pytest.mark.parametrize(
    "extra",
    [
        {"semantic_weight": 0.8},
        {"semantic_weight": 0.8, "bm25_weight": 0.3},
        {"semantic_weight": 0.8, "bm25_weight": 0.2, "search_mode": "semantic"},
    ],
)
def test_a_bad_weight_pair_is_refused_at_the_schema(extra) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        PublicSearchRequest(query="q", **extra)


# ---------------------------------------------------------------------------
# Only the published resource's documents, only their public fields
# ---------------------------------------------------------------------------

SEARCH_MODES = ("hybrid", "semantic", "keyword")

# The result metadata a published document answers with, and nothing else.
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


def _definitions(*, cost: str = "public") -> list[dict[str, Any]]:
    """A product schema; ``cost`` is the classification of its ``cost`` field."""
    return [
        {"name": "external_id", "classification": "public"},
        {"name": "title", "description": "Title", "index_hint": "fulltext"},
        {"name": "brand", "classification": "public", "index_hint": "facet"},
        {
            "name": "cost",
            "description": "Unit cost",
            "classification": cost,
            "index_hint": "fulltext,facet,sort",
        },
        {"name": "price", "classification": "public", "index_hint": "sort"},
    ]


PRODUCT = {
    "external_id": "sku-9",
    "title": "Trail shoe",
    "brand": "Acme",
    "cost": 4321,
    "price": 9900,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("search_mode", SEARCH_MODES)
async def test_a_document_answers_with_its_published_fields_only(search_mode: str) -> None:
    rig = _Rig()
    doc = str(uuid4())
    rig.hits = [
        _indexed_record(
            doc,
            PRODUCT,
            _definitions(),
            tags=["sale"],
            memory_type="resource_data",
            context_summary="Title: Trail shoe",
            location={"lat": 35.0, "lon": 139.0},
        )
    ]
    stored = rig.hits[0]["payload"]
    # The point stores more than a public reader may see.
    for key in ("user_id", "workspace_id", "context_id", "indexed_at", "point_id_source"):
        assert key in stored
    rig.db.rows = [_row(doc, "sku-9", tags=["sale"])]
    rig.schema = _schema(_definitions())

    response = await rig.run(search_mode=search_mode)

    (result,) = response.model_dump()["results"]
    assert result["memory_id"] == doc
    assert set(result["metadata"]) == PUBLISHED_KEYS
    assert result["metadata"]["doc_id"] == "sku-9"
    assert result["metadata"]["resource_id"] == "catalog"
    assert result["metadata"]["version"] == 1
    assert result["metadata"]["tags"] == ["sale"]
    assert result["metadata"]["type"] == "resource_data"
    assert result["metadata"]["facets"] == {"brand": "Acme", "cost": 4321}
    assert result["metadata"]["sortable"] == {"cost": 4321, "price": 9900}
    assert result["metadata"]["metadata"] == PRODUCT
    assert result["content"] == stored["content"]
    body = response.model_dump_json()
    for value in (
        stored["user_id"],
        stored["workspace_id"],
        stored["context_id"],
        stored["point_id_source"],
        "context_summary",
        "139.0",
        "indexed_at",
        "_tokens",
    ):
        assert value not in body


@pytest.mark.asyncio
@pytest.mark.parametrize("search_mode", SEARCH_MODES)
async def test_a_field_a_newer_schema_made_non_public_is_not_served(search_mode: str) -> None:
    rig = _Rig()
    doc = str(uuid4())
    # Indexed while ``cost`` was public; the point keeps it.
    rig.hits = [_indexed_record(doc, PRODUCT, _definitions())]
    stored = rig.hits[0]["payload"]
    assert stored["metadata"]["cost"] == 4321
    assert stored["facets"]["cost"] == 4321
    assert stored["sortable"]["cost"] == 4321
    assert "Unit cost: 4321" in stored["content"]
    rig.db.rows = [_row(doc, "sku-9")]
    rig.schema = _schema(_definitions(cost="internal"), version=2)

    response = await rig.run(search_mode=search_mode)

    (result,) = response.model_dump()["results"]
    assert "cost" not in result["metadata"]["metadata"]
    assert "cost" not in result["metadata"]["facets"]
    assert "cost" not in result["metadata"]["sortable"]
    assert result["metadata"]["metadata"] == {
        "external_id": "sku-9",
        "title": "Trail shoe",
        "brand": "Acme",
        "price": 9900,
    }
    assert result["content"] == "Title: Trail shoe"
    assert "4321" not in response.model_dump_json()
    assert response.schema_version == 2


@pytest.mark.asyncio
async def test_a_resource_without_a_schema_serves_no_fields() -> None:
    rig = _Rig()
    doc = str(uuid4())
    rig.hits = [_indexed_record(doc, PRODUCT, _definitions())]
    rig.db.rows = [_row(doc, "sku-9")]
    rig.schema = None

    response = await rig.run()

    (result,) = response.model_dump()["results"]
    assert result["metadata"]["metadata"] == {}
    assert result["metadata"]["facets"] == {}
    assert result["metadata"]["sortable"] == {}
    assert result["content"] == "Document ID: sku-9"


@pytest.mark.asyncio
async def test_a_row_whose_point_has_no_document_fields_answers_with_its_summary() -> None:
    """A row of the resource whose point carries a memory's payload, not a document's."""
    rig = _Rig()
    row_id = str(uuid4())
    rig.hits = [
        {
            "id": row_id,
            "score": 0.7,
            "payload": {
                "summary": "stored summary",
                "content": "the stored body",
                "content_tokens": "the stored body",
                "summary_tokens": "stored summary",
                "importance": 0.9,
                "scope": "persistent",
                "client": "cli",
                "user_id": "member-1",
                "workspace_id": str(rig.context.workspace_id),
                "context_summary": "ctx summary",
            },
        }
    ]
    rig.db.rows = [_row(row_id, "doc-7", summary="[catalog] doc-7 v1")]
    rig.schema = _schema(_definitions())

    response = await rig.run()

    (result,) = response.model_dump()["results"]
    assert result["content"] == "[catalog] doc-7 v1"
    assert set(result["metadata"]) == PUBLISHED_KEYS
    assert result["metadata"]["metadata"] == {}
    body = response.model_dump_json()
    for value in ("the stored body", "member-1", "ctx summary", "importance", "_tokens"):
        assert value not in body


@pytest.mark.asyncio
async def test_a_row_hit_through_both_points_answers_with_its_document_fields() -> None:
    """The row's own point ranks first; the document point's fields are served.

    The row keeps the position and score of its first (best-ranked) hit; its
    fields come from the hit whose payload holds the document's ``metadata``.
    """
    rig = _Rig()
    doc, other = str(uuid4()), str(uuid4())
    document = _indexed_record(doc, PRODUCT, _definitions())
    document["score"] = 0.4
    rig.hits = [
        {"id": doc, "score": 0.9, "payload": {"summary": "[catalog] sku-9 v1"}},
        _hit(other, score=0.6),
        document,
    ]
    rig.db.rows = [_row(doc, "sku-9"), _row(other, "sku-1")]
    rig.schema = _schema(_definitions())

    response = await rig.run(limit=5)

    assert _ids(response) == [doc, other]
    result = response.model_dump()["results"][0]
    assert result["score"] == 0.9
    assert result["metadata"]["metadata"] == PRODUCT
    assert result["metadata"]["facets"] == {"brand": "Acme", "cost": 4321}
    assert result["metadata"]["updated_at"] == document["payload"]["updated_at"]
    assert result["content"] == document["payload"]["content"]


CURRENT_PRODUCT = {**PRODUCT, "title": "Road shoe", "price": 12900}


def _repointed_row(doc: str) -> SimpleNamespace:
    """A row the indexer re-pointed to version 2 of ``sku-9``."""
    return _row(
        doc,
        "sku-9",
        resource_version=2,
        summary_embedding_id=resource_point_id("catalog", "sku-9", 2),
        summary="[catalog] sku-9 v2",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [False, True])
async def test_a_previous_point_of_a_row_is_not_served(bound: bool) -> None:
    """The row's version-1 point is still stored and ranks first.

    Its payload names the row (``memory_id``) and holds the old field values.
    Only the row's current point (``summary_embedding_id``, version 2) is a
    hit on the row: the row keeps that hit's position and score and answers
    with its values.
    """
    rig = _Rig()
    _caller(rig, bound)
    doc, other = str(uuid4()), str(uuid4())
    previous = _indexed_record(doc, PRODUCT, _definitions())
    previous["score"] = 0.9
    current = _indexed_record(doc, CURRENT_PRODUCT, _definitions(), version=2)
    current["score"] = 0.4
    assert previous["payload"]["memory_id"] == current["payload"]["memory_id"] == doc
    rig.hits = [previous, _hit(other, score=0.6), current]
    rig.db.rows = [_repointed_row(doc), _row(other, "sku-1")]
    rig.schema = _schema(_definitions())

    response = await rig.run(limit=5)

    assert _ids(response) == [other, doc]
    result = response.model_dump()["results"][1]
    assert result["score"] == 0.4
    assert result["metadata"]["version"] == 2
    assert result["metadata"]["metadata"] == CURRENT_PRODUCT
    assert result["metadata"]["sortable"] == {"cost": 4321, "price": 12900}
    assert result["content"] == current["payload"]["content"]
    assert "Trail shoe" not in response.model_dump_json()
    assert "9900" not in response.model_dump_json()


@pytest.mark.asyncio
async def test_a_row_hit_only_through_a_previous_point_is_not_served() -> None:
    rig = _Rig()
    doc = str(uuid4())
    previous = _indexed_record(doc, PRODUCT, _definitions())
    rig.hits = [previous]
    rig.db.rows = [_repointed_row(doc)]
    rig.schema = _schema(_definitions())

    response = await rig.run()

    assert response.results == []
    assert response.count == 0


@pytest.mark.asyncio
async def test_a_point_under_the_rows_own_id_never_supplies_its_document_fields() -> None:
    """A point under the row's id ranks the row; its stored fields are not served.

    The row's own-id point (left from before the indexer took the row over)
    holds a ``metadata`` dict of old values. The row keeps that hit's position
    and score, as public MCP recall does; the fields come from the row's
    current point only.
    """
    rig = _Rig()
    doc = str(uuid4())
    own = _indexed_record(doc, PRODUCT, _definitions())
    own["id"] = doc
    own["score"] = 0.9
    current = _indexed_record(doc, CURRENT_PRODUCT, _definitions(), version=2)
    current["score"] = 0.4
    rig.hits = [own, current]
    rig.db.rows = [_repointed_row(doc)]
    rig.schema = _schema(_definitions())

    response = await rig.run()

    (result,) = response.model_dump()["results"]
    assert result["memory_id"] == doc
    assert result["score"] == 0.9
    assert result["metadata"]["metadata"] == CURRENT_PRODUCT
    assert result["content"] == current["payload"]["content"]


@pytest.mark.asyncio
async def test_a_row_hit_only_through_its_own_id_answers_with_its_summary() -> None:
    """Without its current point among the hits, a row serves no stored fields."""
    rig = _Rig()
    doc = str(uuid4())
    own = _indexed_record(doc, PRODUCT, _definitions())
    own["id"] = doc
    rig.hits = [own]
    rig.db.rows = [_repointed_row(doc)]
    rig.schema = _schema(_definitions())

    response = await rig.run()

    (result,) = response.model_dump()["results"]
    assert result["content"] == "[catalog] sku-9 v2"
    assert result["metadata"]["metadata"] == {}
    assert result["metadata"]["version"] == 2
    assert "Trail shoe" not in response.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [False, True])
async def test_a_public_context_without_a_resource_returns_no_results(bound: bool) -> None:
    """As on public MCP, where only a resource can be published: nothing is served."""
    rig = _Rig(context=_context(resource_id=None))
    _caller(rig, bound)
    a = str(uuid4())
    rig.hits = [_hit(a)]
    rig.db.rows = [_row(a, resource_id=None)]

    response = await rig.run()

    assert response.results == []
    assert response.count == 0
    assert response.resource_id is None
    # No row is read: nothing could be served.
    assert "execute" not in rig.db.calls
    rig.schema_lookup.assert_not_awaited()


def test_the_result_metadata_is_a_closed_model() -> None:
    from api.routes.public_search import PublicSearchResultMetadata

    assert set(PublicSearchResultMetadata.model_fields) == PUBLISHED_KEYS
    with pytest.raises(ValueError):
        PublicSearchResultMetadata(user_id="u")  # type: ignore[call-arg]


# ----------------------------------------------------------------------------
# /info: the published resource's public field definitions only
# ----------------------------------------------------------------------------


def _info_db(resource_id: str | None = "catalog"):
    workspace_id = uuid4()
    context = SimpleNamespace(
        id=uuid4(),
        workspace_id=workspace_id,
        is_public=True,
        resource_id=resource_id,
        name="pub",
        display_name=None,
        description=None,
        created_at=None,
        deleted_at=None,
    )
    workspace = Workspace(id=workspace_id, name="w", plan_name="pro", owner_user_id=OWNER_ID)

    async def _get(model, _id):
        return {Context: context, Workspace: workspace}[model]

    db = MagicMock()
    db.get = AsyncMock(side_effect=_get)
    return db, context


INFO_DEFINITIONS = [
    {
        "name": "title",
        "type": "text",
        "description": "Product title",
        "index_hint": "fulltext,vector",
        "example": "Trail shoe",
        "required": True,
        "owner_note": "an arbitrary stored key",
    },
    {"name": "price", "type": "number", "classification": "public", "unit": "JPY"},
    {
        "name": "supplier_margin",
        "type": "number",
        "classification": "confidential",
        "description": "Negotiated margin with ACME",
        "example": "0.42",
        "enum_values": ["ACME", "Globex"],
    },
    {"name": "buyer_email", "type": "text", "classification": "pii", "description": "Buyer"},
    {"name": "sku_cost", "type": "number", "classification": "internal", "description": "Cost"},
]


@pytest.mark.asyncio
async def test_info_lists_only_the_public_field_definitions() -> None:
    from datetime import datetime

    from api.routes.public_search import get_public_context_info

    db, context = _info_db()
    schema = SimpleNamespace(
        schema_version=3,
        field_definitions=INFO_DEFINITIONS,
        updated_at=datetime(2026, 11, 1, 9, 0, 0),
    )
    with patch.object(route, "get_latest_schema", AsyncMock(return_value=schema)):
        body = await get_public_context_info(context_id=context.id, api_key=None, db=db)
    assert body["schema"]["version"] == 3
    assert body["schema"]["field_definitions"] == [
        {
            "name": "title",
            "type": "text",
            "description": "Product title",
            "index_hint": "fulltext,vector",
            "example": "Trail shoe",
            "required": True,
        },
        {"name": "price", "type": "number", "classification": "public", "unit": "JPY"},
    ]
    text = repr(body)
    for withheld in (
        "supplier_margin",
        "ACME",
        "0.42",
        "Globex",
        "buyer_email",
        "sku_cost",
        "owner_note",
        "confidential",
        "pii",
        "internal",
    ):
        assert withheld not in text, withheld


@pytest.mark.asyncio
async def test_info_keeps_a_feed_schema_whole() -> None:
    from datetime import datetime

    from api.routes.public_search import get_public_context_info

    db, context = _info_db()
    definitions = SCHEMA_V2.stored_definitions()
    schema = SimpleNamespace(
        schema_version=2, field_definitions=definitions, updated_at=datetime(2026, 11, 1)
    )
    with patch.object(route, "get_latest_schema", AsyncMock(return_value=schema)):
        body = await get_public_context_info(context_id=context.id, api_key=None, db=db)
    assert body["schema"]["field_definitions"] == definitions
