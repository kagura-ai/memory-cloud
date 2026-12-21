"""Field filters on the REST public search (#3261).

``POST /api/v1/public/{context_id}/search`` takes ``filters: {"<field>":
"<value>" | ["v1", "v2"]}`` on fields the context's schema makes filterable
(``services.public_search_filters``). Driven directly with a fake session and
every gate patched, as ``test_public_search_results.py`` does:

- no filter (absent, ``null``, ``{}``) is today's search, call for call,
  scoped to the published resource's points (``_resource_scope``);
- a filter reaches the search as the internal ``_resource_fields`` key, and
  the schema is loaded once, before the search;
- the body shape is bounded by the request model (422 ``VAL-001`` with the
  input not echoed);
- a field the schema does not make filterable is refused before the search
  with one reason, after the rate bucket and before the budget charge;
- the LanceDB backend refuses filters;
- the response shape does not change.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import structlog
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic import ValidationError as PydanticValidationError

from api.routes import public_search as route
from api.routes.public_search import PublicSearchRequest, public_search
from db.base import get_db
from models.auth import Context, Workspace
from models.sync_feed_schemas import SCHEMA_V2
from utils.exceptions import MemoryCloudException, RateLimitError, ValidationError

OWNER_ID = "owner-user"


def _facet(name: str, **overrides: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "name": name,
        "type": "text",
        "description": name,
        "classification": "public",
        "index_hint": "facet",
    }
    d.update(overrides)
    return d


OWNER_SCHEMA = SimpleNamespace(
    schema_version=3,
    field_definitions=[
        _facet("lang"),
        _facet("record_type"),
        _facet("secret", classification="pii"),
        _facet("title", index_hint="fulltext,vector"),
    ],
)
FEED_SCHEMA = SimpleNamespace(
    schema_version=SCHEMA_V2.version, field_definitions=SCHEMA_V2.stored_definitions()
)


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _Nested:
    async def __aenter__(self) -> _Nested:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeDB:
    def __init__(self, *, context: Any, workspace: Any) -> None:
        self.context = context
        self.workspace = workspace
        self.calls: list[str] = []

    async def get(self, model: type, _id: Any) -> Any:
        self.calls.append(f"get:{model.__name__}")
        return {Context: self.context, Workspace: self.workspace}.get(model)

    async def commit(self) -> None:
        self.calls.append("commit")

    def begin_nested(self) -> _Nested:
        return _Nested()

    async def execute(self, *_a: Any, **_k: Any) -> _Result:
        self.calls.append("execute")
        return _Result([])


class _Rig:
    def __init__(self, *, schema: Any = OWNER_SCHEMA, resource_id: str | None = "catalog") -> None:
        self.context = SimpleNamespace(
            id=uuid4(),
            workspace_id=uuid4(),
            is_public=True,
            resource_id=resource_id,
            name="pub",
            deleted_at=None,
        )
        self.workspace = Workspace(
            id=self.context.workspace_id, name="w", plan_name="pro", owner_user_id=OWNER_ID
        )
        self.db = _FakeDB(context=self.context, workspace=self.workspace)
        self.schema = schema
        self.search = MagicMock()
        self.search.return_value.hybrid_search = AsyncMock(side_effect=self._search)
        self.load_schema = AsyncMock(side_effect=self._schema)
        self.attribution = AsyncMock(return_value=None)
        self.bound_bucket = AsyncMock()
        self.anon_bucket = AsyncMock(return_value=True)
        self.charge = AsyncMock(side_effect=self._charge)
        self.store: Any = None

    async def _search(self, **_kwargs: Any) -> list[dict[str, Any]]:
        self.db.calls.append("search")
        return []

    async def _schema(self, *_a: Any, **_k: Any) -> Any:
        self.db.calls.append("schema")
        return self.schema

    async def _charge(self, *_a: Any, **_k: Any) -> None:
        self.db.calls.append("charge")

    def bound(self) -> _Rig:
        self.attribution.return_value = SimpleNamespace(
            id=7, user_id=OWNER_ID, bound_context_id=self.context.id
        )
        return self

    @contextmanager
    def patched(self) -> Iterator[None]:
        with (
            patch.object(route, "check_pre_auth_rate_limit", AsyncMock()),
            patch.object(route, "_resolve_public_attribution", self.attribution),
            patch.object(route, "check_bound_key_rate_limit", self.bound_bucket),
            patch.object(route, "check_public_search_rate_limit", self.anon_bucket),
            patch.object(route, "_charge_public_usage_budget", self.charge),
            patch.object(route, "ensure_not_capacity_locked", AsyncMock()),
            patch.object(route, "ensure_slot_active", AsyncMock()),
            patch.object(route, "SearchService", self.search),
            patch.object(route, "get_latest_schema", self.load_schema),
            patch.object(route, "get_active_store", lambda: self.store),
            patch.object(route, "log_usage", AsyncMock()),
        ):
            yield

    async def run(self, **extra: Any):
        bound = self.attribution.return_value is not None
        with self.patched():
            return await public_search(
                context_id=self.context.id,
                request=PublicSearchRequest.model_validate({"query": "q", "limit": 3, **extra}),
                api_key="kagura_bound" if bound else None,
                db=self.db,  # type: ignore[arg-type]
            )

    @property
    def search_kwargs(self) -> dict[str, Any]:
        return self.search.return_value.hybrid_search.await_args.kwargs


# ---------------------------------------------------------------------------
# No filter is today's search
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{}, {"filters": None}, {"filters": {}}])
async def test_no_filter_is_todays_search(extra: dict[str, Any]) -> None:
    baseline = _Rig()
    await baseline.run()
    rig = _Rig()
    response = await rig.run(**extra)
    assert response.status == "success"
    # Only the published resource's points are searched, filter or not.
    assert rig.search_kwargs["filters"] == {"_resource_scope": "catalog"}
    assert set(rig.search_kwargs) == set(baseline.search_kwargs)
    assert rig.db.calls == baseline.db.calls
    # The schema is read once, after the search, as before.
    assert rig.db.calls.count("schema") == 1
    assert rig.db.calls.index("search") < rig.db.calls.index("schema")


@pytest.mark.asyncio
async def test_no_filter_logs_no_filter_fields() -> None:
    with structlog.testing.capture_logs() as logs:
        await _Rig().run()
    (line,) = [e for e in logs if e["event"] == "public_search_request"]
    assert "filter_fields" not in line


@pytest.mark.asyncio
async def test_a_context_without_a_resource_searches_without_a_scope() -> None:
    rig = _Rig(resource_id=None)
    await rig.run()
    assert "filters" not in rig.search_kwargs


# ---------------------------------------------------------------------------
# A filter reaches the search
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [False, True])
async def test_a_filter_reaches_the_search_as_the_internal_key(bound: bool) -> None:
    rig = _Rig()
    if bound:
        rig.bound()
    response = await rig.run(filters={"record_type": ["page", "faq", "page"], "lang": "en"})
    assert response.status == "success"
    assert rig.search_kwargs["filters"] == {
        "_resource_scope": "catalog",
        "_resource_fields": {"lang": ["en"], "record_type": ["faq", "page"]},
    }
    calls = rig.db.calls
    assert calls.count("schema") == 1
    assert calls.index("schema") < calls.index("search")
    assert response.schema_version == 3


@pytest.mark.asyncio
async def test_a_registered_feed_schema_filters_on_record_type() -> None:
    rig = _Rig(schema=FEED_SCHEMA)
    await rig.run(filters={"record_type": "faq"})
    assert rig.search_kwargs["filters"] == {
        "_resource_scope": "catalog",
        "_resource_fields": {"record_type": ["faq"]},
    }


@pytest.mark.asyncio
async def test_the_request_line_counts_fields_and_names_none() -> None:
    with structlog.testing.capture_logs() as logs:
        await _Rig().run(filters={"record_type": "faq", "lang": "en"})
    (line,) = [e for e in logs if e["event"] == "public_search_request"]
    assert line["filter_fields"] == 2
    text = json.dumps(logs, default=str)
    assert "faq" not in text and '"en"' not in text


@pytest.mark.asyncio
async def test_the_response_shape_does_not_change() -> None:
    plain = await _Rig().run()
    filtered = await _Rig().run(filters={"lang": "en"})
    assert set(filtered.model_dump()) == set(plain.model_dump())


def test_an_unknown_top_level_key_is_still_accepted() -> None:
    assert PublicSearchRequest.model_validate({"query": "q", "unknown": 1}).filters is None


# ---------------------------------------------------------------------------
# The shape is bounded by the request model
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "filters",
    [
        {f"f{i}": "v" for i in range(5)},
        {"lang": [f"v{i}" for i in range(17)]},
        {"lang": []},
        {"lang": ""},
        {"lang": [""]},
        {"lang": "x" * 257},
        {"lang": 1},
        {"lang": 1.5},
        {"lang": True},
        {"lang": None},
        {"lang": {"a": "b"}},
        {"lang": [1]},
        {"lang": [["en"]]},
        {"": "v"},
        {"x" * 101: "v"},
        ["lang"],
        "lang",
    ],
)
def test_a_bad_shape_is_refused_by_the_model(filters: Any) -> None:
    with pytest.raises(PydanticValidationError):
        PublicSearchRequest.model_validate({"query": "q", "filters": filters})


def test_the_bounds_themselves_are_accepted() -> None:
    filters = {f"f{i}": [f"v{j}" for j in range(16)] for i in range(4)}
    filters["f0"] = ["x" * 256]
    assert PublicSearchRequest.model_validate({"query": "q", "filters": filters}).filters


def _http_app(db: Any = None) -> FastAPI:
    """The route behind the API's own exception handlers, on ``db``."""
    from api.main import memory_cloud_exception_handler, request_validation_exception_handler

    app = FastAPI()
    app.add_exception_handler(RequestValidationError, request_validation_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(MemoryCloudException, memory_cloud_exception_handler)  # type: ignore[arg-type]
    app.include_router(route.router, prefix="/api/v1")

    async def _db():
        yield db

    app.dependency_overrides[get_db] = _db
    return app


def test_a_bad_shape_over_http_is_val_001_without_the_input() -> None:
    app = _http_app()
    marker = "MARKER-3261-value"
    with TestClient(app) as client:
        r = client.post(
            f"/api/v1/public/{uuid4()}/search",
            json={"query": "q", "filters": {"lang": [marker, 7]}},
        )
    assert r.status_code == 422
    body = r.json()
    assert body["error"] == "VAL-001"
    assert all(e["loc"][:3] == ["body", "filters", "lang"] for e in body["details"]["errors"])
    assert marker not in r.text


# ---------------------------------------------------------------------------
# A field that is not filterable is refused before the search
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize(
    ("schema", "resource_id", "field", "allowed"),
    [
        (OWNER_SCHEMA, "catalog", "colour", ["lang", "record_type"]),
        (OWNER_SCHEMA, "catalog", "secret", ["lang", "record_type"]),
        (OWNER_SCHEMA, "catalog", "title", ["lang", "record_type"]),
        (None, "catalog", "lang", []),
        (OWNER_SCHEMA, None, "lang", []),
        (FEED_SCHEMA, "catalog", "lang", ["record_type"]),
    ],
)
async def test_a_field_that_is_not_filterable_is_one_refusal(
    bound: bool, schema: Any, resource_id: str | None, field: str, allowed: list[str]
) -> None:
    rig = _Rig(schema=schema, resource_id=resource_id)
    if bound:
        rig.bound()
    with pytest.raises(ValidationError) as exc:
        await rig.run(filters={field: "x"})
    err = exc.value
    assert (err.status_code, err.error_code) == (422, "VAL-001")
    assert err.details == {
        "field": f"filters.{field}",
        "reason": "filter_field_not_filterable",
        "filterable_fields": allowed,
    }
    assert "search" not in rig.db.calls
    assert "charge" not in rig.db.calls
    # The request still counted against its per-minute bucket.
    bucket = rig.bound_bucket if bound else rig.anon_bucket
    bucket.assert_awaited_once()
    # A context without a resource reads no schema.
    assert rig.db.calls.count("schema") == (0 if resource_id is None else 1)


@pytest.mark.parametrize(
    ("store", "filters", "details"),
    [
        (
            None,
            {"MARKER-3261-name": "x"},
            {
                "field": "filters.MARKER-3261-name",
                "reason": "filter_field_not_filterable",
                "filterable_fields": ["lang", "record_type"],
            },
        ),
        (object(), {"lang": "en"}, {"field": "filters", "reason": "filters_not_supported"}),
    ],
)
def test_a_refused_filter_over_http_is_the_documented_body_and_a_warning(
    store: Any, filters: dict[str, Any], details: dict[str, Any]
) -> None:
    """The 422 body the docs promise, logged as a client refusal: at warning
    level and without the caller's field name (the request line counts the
    fields and names none)."""
    rig = _Rig()
    rig.store = store
    with rig.patched(), structlog.testing.capture_logs() as logs:
        with TestClient(_http_app(rig.db)) as client:
            r = client.post(
                f"/api/v1/public/{rig.context.id}/search",
                json={"query": "q", "limit": 3, "filters": filters},
            )
    assert r.status_code == 422
    body = r.json()
    assert body["error"] == "VAL-001"
    assert body["details"] == details
    assert "search" not in rig.db.calls and "charge" not in rig.db.calls
    (line,) = [e for e in logs if e["event"] == "exception_occurred"]
    assert line["log_level"] == "warning"
    assert "MARKER-3261" not in json.dumps(logs, default=str)


@pytest.mark.asyncio
async def test_a_rate_limited_filtered_request_reads_no_schema() -> None:
    rig = _Rig()
    rig.anon_bucket.side_effect = RateLimitError("over", retry_after=60, reason="anonymous_limit")
    with pytest.raises(RateLimitError):
        await rig.run(filters={"lang": "en"})
    assert "schema" not in rig.db.calls


@pytest.mark.asyncio
async def test_an_admitted_filter_is_charged_after_the_check() -> None:
    rig = _Rig()
    await rig.run(filters={"lang": "en"})
    calls = rig.db.calls
    assert calls.index("schema") < calls.index("charge") < calls.index("search")


@pytest.mark.asyncio
async def test_lance_refuses_filters_before_the_schema() -> None:
    rig = _Rig()
    rig.store = object()
    with pytest.raises(ValidationError) as exc:
        await rig.run(filters={"lang": "en"})
    assert exc.value.details == {"reason": "filters_not_supported", "field": "filters"}
    assert "schema" not in rig.db.calls and "search" not in rig.db.calls


@pytest.mark.asyncio
async def test_lance_without_filters_searches_as_before() -> None:
    rig = _Rig()
    rig.store = object()
    response = await rig.run()
    assert response.status == "success"
