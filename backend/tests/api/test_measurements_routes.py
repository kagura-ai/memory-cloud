"""Route-surface tests for the measurement lists (#3344), service and access mocked.

- the access dependency resolves the context with the key's workspace and the
  capacity lock, propagates a denial, and hands the access facts on;
- both routes depend on it;
- the service's plain ``ValueError`` is a 422 ``VAL-001``; any other failure,
  a ``ValueError`` subclass included, is a 500 without its text;
- ``start`` / ``end`` are read as on MCP: ISO 8601 only, the same messages.

Rows, REST/MCP parity and access isolation are covered on Postgres in
``tests/integration/test_measurement_listing_db.py``.
"""

from __future__ import annotations

import inspect
import json
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from api.routes import measurements as routes
from services.capacity_lock import CapacityPolicy
from services.measurement_service import MeasurementPage, MeasurementReadScope
from utils.exceptions import AuthorizationError, NotFoundException, ValidationError

CTX = uuid4()
KEY_WS = uuid4()
ACCESS = MeasurementReadScope(owner_user_id=None, binding=None)
NO_FILTERS = {"metric": None, "unit_mode": None, "unit": None, "start": None, "end": None}
ROUTES = [
    pytest.param(routes.list_measurement_metrics, "list_metrics", {}, id="metrics"),
    pytest.param(routes.list_measurements, "list_observations", NO_FILTERS, id="observations"),
]


@pytest.fixture
def service():
    empty = AsyncMock(return_value=MeasurementPage(items=[], next_cursor=None))
    return MagicMock(list_metrics=empty, list_observations=empty)


async def _access(perm, db=None):
    return await routes.get_measurement_access(
        context_id=CTX,
        user={"user_id": "u", "api_key_workspace_id": KEY_WS},
        db=db or AsyncMock(),
        perm=perm,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [True, False])
async def test_access_resolves_the_context(private):
    perm = MagicMock(
        resolve_context_for_workspace_read=AsyncMock(return_value=MagicMock(is_private=private))
    )
    binding = object()
    with patch.object(routes, "binding_memory_sql_predicate", AsyncMock(return_value=binding)):
        access = await _access(perm)
    assert access.owner_user_id == ("u" if private else None)
    assert access.binding is binding
    perm.resolve_context_for_workspace_read.assert_awaited_once_with(
        "u", CTX, key_workspace_id=KEY_WS, capacity=CapacityPolicy.BLOCKED
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("denial", [NotFoundException("Context"), AuthorizationError()])
async def test_a_denial_propagates(denial):
    perm = MagicMock(resolve_context_for_workspace_read=AsyncMock(side_effect=denial))
    with pytest.raises(type(denial)):
        await _access(perm)


@pytest.mark.parametrize(("route", "method", "defaults"), ROUTES)
def test_both_routes_depend_on_the_access_check(route, method, defaults):
    parameter = inspect.signature(route).parameters["access"]
    assert parameter.default.dependency is routes.get_measurement_access


@pytest.mark.asyncio
@pytest.mark.parametrize(("route", "method", "defaults"), ROUTES)
class TestBothLists:
    async def test_reads_one_page(self, route, method, defaults, service):
        response = await route(
            context_id=CTX, access=ACCESS, limit=7, cursor="c", service=service, **defaults
        )
        assert (response.count, response.has_more, response.next_cursor) == (0, False, None)
        call = getattr(service, method).await_args
        assert (call.args[0], call.args[2]) == (CTX, ACCESS)
        assert call.kwargs == {"limit": 7, "cursor": "c"}

    async def test_caller_error_is_422(self, route, method, defaults, service):
        setattr(service, method, AsyncMock(side_effect=ValueError("cursor must be ...")))
        with pytest.raises(ValidationError) as exc:
            await route(
                context_id=CTX, access=ACCESS, limit=50, cursor="x", service=service, **defaults
            )
        assert (exc.value.status_code, exc.value.message) == (422, "cursor must be ...")

    async def test_server_failure_is_500(self, route, method, defaults, service):
        for error in (
            UnicodeDecodeError("utf-8", b"\xff", 0, 1, "secret-value"),
            RuntimeError("secret-value"),
        ):
            setattr(service, method, AsyncMock(side_effect=error))
            with pytest.raises(HTTPException) as exc:
                await route(
                    context_id=CTX,
                    access=ACCESS,
                    limit=50,
                    cursor=None,
                    service=service,
                    **defaults,
                )
            assert exc.value.status_code == 500
            assert "secret-value" not in str(exc.value.detail)


@pytest.mark.asyncio
async def test_a_bad_filter_is_422_and_reads_nothing(service):
    with pytest.raises(ValidationError, match="unit_mode"):
        await routes.list_measurements(
            context_id=CTX,
            access=ACCESS,
            limit=50,
            cursor=None,
            service=service,
            **{**NO_FILTERS, "unit_mode": "exact"},
        )
    service.list_observations.assert_not_awaited()


async def _get(service, params):
    """One HTTP request, so the framework's own reading of the query runs."""
    import httpx

    from api.main import app

    app.dependency_overrides[routes.get_measurement_access] = lambda: ACCESS
    app.dependency_overrides[routes.get_measurement_service] = lambda: service
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as client:
            return await client.get(f"/api/v1/contexts/{CTX}/measurements", params=params)
    finally:
        app.dependency_overrides.pop(routes.get_measurement_access)
        app.dependency_overrides.pop(routes.get_measurement_service)


async def _mcp(service, params):
    """The reply of the MCP twin to the same arguments."""
    from mcp_server.tools.measurement import handle_list_measurements

    async def get_db():
        yield AsyncMock()

    module = "mcp_server.tools.measurement"
    with (
        patch("db.base.get_db", new=get_db),
        patch(f"{module}._resolve_context_for_read", AsyncMock()),
        patch(f"{module}._read_scope", AsyncMock(return_value=ACCESS)),
        patch("services.measurement_service.MeasurementService", return_value=service),
    ):
        (block,) = await handle_list_measurements({"context_id": str(CTX), **params}, "u", None)
    return json.loads(block.text)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["start", "end"])
@pytest.mark.parametrize(
    ("raw", "read_as"),
    [
        ("20260310", datetime(2026, 3, 10)),
        ("2026-03-10T09:00:00+09:00", datetime(2026, 3, 10)),
        ("2026-03-10T09:00:00", datetime(2026, 3, 10, 9)),
    ],
)
async def test_a_time_bound_is_read_as_on_mcp(field, raw, read_as, service):
    response = await _get(service, {field: raw})
    assert response.status_code == 200, response.text
    assert (await _mcp(service, {field: raw}))["status"] == "success"
    rest, mcp = (c.args[1] for c in service.list_observations.await_args_list)
    assert rest == mcp
    assert getattr(rest, field) == read_as


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["start", "end"])
@pytest.mark.parametrize("raw", ["1700000000", "1700000000.5", "not-a-date", ""])
async def test_a_bound_that_is_not_iso_8601_is_refused_as_on_mcp(field, raw, service):
    response = await _get(service, {field: raw})
    mcp = await _mcp(service, {field: raw})
    assert response.status_code == 422, response.text
    assert (response.json()["error"], mcp["error"]) == ("VAL-001", "validation_error")
    message = f"'{field}' is not a valid ISO 8601 datetime: {raw!r}"
    assert response.json()["message"] == mcp["message"] == message
    service.list_observations.assert_not_awaited()
