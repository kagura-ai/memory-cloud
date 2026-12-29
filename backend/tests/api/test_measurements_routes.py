"""Route-surface tests for the measurement reads (#3344, #3380), service and access mocked.

- the access dependency resolves the context with the key's workspace and the
  capacity lock, propagates a denial, and hands the access facts on;
- every route depends on it;
- the service's plain ``ValueError`` is a 422 ``VAL-001``; any other failure,
  a ``ValueError`` subclass included, is a 500 without its text;
- ``start`` / ``end`` are read as on MCP: ISO 8601 only, the same messages;
- the series route hands the resolved unit selection on and states it.

Rows, REST/MCP parity and access isolation are covered on Postgres in
``tests/integration/test_measurement_listing_db.py`` and
``tests/integration/test_measurement_series_rest_db.py``.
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
    return MagicMock(
        list_metrics=empty,
        list_observations=empty,
        recall_series=AsyncMock(
            return_value=[{"bucket": datetime(2026, 3, 9), "value": 71.2, "count": 3}]
        ),
    )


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


@pytest.mark.parametrize(
    "route",
    [routes.list_measurement_metrics, routes.list_measurements, routes.read_measurement_series],
)
def test_every_route_depends_on_the_access_check(route):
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


async def _get(service, params, path=""):
    """One HTTP request, so the framework's own reading of the query runs."""
    import httpx

    from api.main import app

    app.dependency_overrides[routes.get_measurement_access] = lambda: ACCESS
    app.dependency_overrides[routes.get_measurement_service] = lambda: service
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as client:
            return await client.get(f"/api/v1/contexts/{CTX}/measurements{path}", params=params)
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


@pytest.mark.asyncio
async def test_metrics_take_a_window(service):
    read = {"context_id": CTX, "access": ACCESS, "service": service, "cursor": None}
    await routes.list_measurement_metrics(
        start="2026-03-10T09:00:00+09:00", end="2026-03-11", **read
    )
    flt = service.list_metrics.await_args.args[1]
    assert (flt.start, flt.end) == (datetime(2026, 3, 10), datetime(2026, 3, 11))
    service.list_metrics.reset_mock()
    with pytest.raises(ValidationError, match="'end' is not a valid ISO 8601 datetime"):
        await routes.list_measurement_metrics(end="tomorrow", **read)
    service.list_metrics.assert_not_awaited()


@pytest.mark.asyncio
async def test_observations_take_a_memory_id(service):
    memory = uuid4()
    await routes.list_measurements(
        context_id=CTX, access=ACCESS, service=service, cursor=None, memory_id=memory, **NO_FILTERS
    )
    assert service.list_observations.await_args.args[1].memory_id == memory
    service.list_observations.reset_mock()
    assert (await _get(service, {"memory_id": "nope"})).status_code == 422
    service.list_observations.assert_not_awaited()


# ------------------------------------------------------------------ the series


async def _series(service, **params):
    return await routes.read_measurement_series(
        context_id=CTX, access=ACCESS, service=service, **{"metric": "weight", **params}
    )


@pytest.mark.asyncio
async def test_series_reads_one_window(service):
    response = await _series(service, period="week", agg="max", unit="kg", start="2026-03-01")
    service.recall_series.assert_awaited_once_with(
        CTX,
        "weight",
        ACCESS,
        period="week",
        agg="max",
        start=datetime(2026, 3, 1),
        end=None,
        unit_mode="exact",
        unit="kg",
    )
    assert (response.metric, response.period, response.agg) == ("weight", "week", "max")
    assert [b.model_dump() for b in response.series] == service.recall_series.return_value
    assert response.count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("selection", "stated"),
    [
        ({}, ("all", None)),
        ({"unit": "kg"}, ("exact", "kg")),
        ({"unit_mode": "unitless"}, ("unitless", None)),
    ],
)
async def test_series_states_the_unit_selection(selection, stated, service):
    response = await _series(service, **selection)
    assert (response.unit_mode, response.unit) == stated
    call = service.recall_series.await_args.kwargs
    assert (call["unit_mode"], call["unit"]) == stated


@pytest.mark.asyncio
async def test_series_caller_error_is_422(service):
    service.recall_series.side_effect = ValueError("Window too wide: ...")
    with pytest.raises(ValidationError) as exc:
        await _series(service)
    assert (exc.value.status_code, exc.value.message) == (422, "Window too wide: ...")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [UnicodeDecodeError("utf-8", b"\xff", 0, 1, "secret-value"), RuntimeError("secret-value")],
)
async def test_series_server_failure_is_500(error, service):
    service.recall_series.side_effect = error
    with pytest.raises(HTTPException) as exc:
        await _series(service)
    assert exc.value.status_code == 500
    assert "secret-value" not in str(exc.value.detail)


@pytest.mark.asyncio
async def test_series_bad_unit_selection_is_422_and_reads_nothing(service):
    with pytest.raises(ValidationError, match="'unit' is required when unit_mode is 'exact'"):
        await _series(service, unit_mode="exact")
    service.recall_series.assert_not_awaited()


@pytest.mark.asyncio
async def test_series_over_http(service):
    response = await _get(service, {"metric": "weight", "period": "week"}, "/series")
    assert response.status_code == 200, response.text
    assert response.json() == {
        "metric": "weight",
        "period": "week",
        "agg": "avg",
        "unit_mode": "all",
        "unit": None,
        "series": [{"bucket": "2026-03-09T00:00:00Z", "value": 71.2, "count": 3}],
        "count": 1,
    }
    service.recall_series.reset_mock()

    assert (await _get(service, {}, "/series")).status_code == 422
    refused = await _get(service, {"metric": "weight", "start": "1700000000"}, "/series")
    assert refused.status_code == 422
    assert refused.json()["message"] == ("'start' is not a valid ISO 8601 datetime: '1700000000'")
    service.recall_series.assert_not_awaited()
