"""``GET /contexts/{id}/measurements/series`` on Postgres, and the window of
``.../measurements/metrics`` (#3380).

* a selected unit is aggregated alone and never converted; without a selection
  the series is the one the ``recall_series`` MCP tool returns, and the reply
  says that the units were not separated;
* half-open window, UTC buckets, the default window, the 365-day cap;
* a refused argument reads the same on both surfaces, and so does a sum no
  float can hold;
* a context the caller cannot read is the uniform 404, whatever the arguments;
* the metric summary counts the observations of its half-open window, and a
  cursor continues only the window it came from.

The access checks and both surfaces are real (``test_measurement_listing_db``).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from auth.agent_scope import AgentScope, set_agent_scope
from tests.integration.test_measurement_listing_db import (  # noqa: F401
    T0,
    World,
    _mcp,
    _rest,
    surfaces,
    world,
)
from utils.datetime import utcnow

pytestmark = pytest.mark.asyncio(loop_scope="session")

DAY = timedelta(days=1)
WINDOW = {"start": "2026-03-01", "end": "2026-04-01"}


def _url(ctx: UUID) -> str:
    return f"/api/v1/contexts/{ctx}/measurements/series"


async def _read(client, ctx: UUID, **params: Any) -> dict[str, Any]:
    r = await client.get(_url(ctx), params={"metric": "weight", **params})
    assert r.status_code == 200, r.text
    return r.json()


def _buckets(body: dict[str, Any]) -> list[tuple[float, int]]:
    assert body["count"] == len(body["series"])
    return [(b["value"], b["count"]) for b in body["series"]]


async def test_a_selected_unit_is_not_mixed_with_the_others(surfaces: World) -> None:  # noqa: F811
    ctx = await surfaces.context()
    await surfaces.add(
        ctx,
        {"value": 70},
        {"value": 72},
        {"value": 150, "unit": "lb"},
        {"value": 1, "unit": None},
        {"value": 9000, "metric": "steps"},
    )
    cases: list[tuple[dict[str, str], tuple[str, str | None], list[tuple[float, int]]]] = [
        ({}, ("all", None), [(73.25, 4)]),
        ({"unit_mode": "all"}, ("all", None), [(73.25, 4)]),
        ({"unit": "kg"}, ("exact", "kg"), [(71.0, 2)]),
        ({"unit_mode": "exact", "unit": "lb"}, ("exact", "lb"), [(150.0, 1)]),
        ({"unit_mode": "unitless"}, ("unitless", None), [(1.0, 1)]),
        ({"unit": "KG"}, ("exact", "KG"), []),
    ]
    async with _rest(surfaces, surfaces.owner) as client:
        for selection, stated, buckets in cases:
            body = await _read(client, ctx, **WINDOW, **selection)
            assert (body["unit_mode"], body["unit"]) == stated, selection
            assert _buckets(body) == buckets, selection


@pytest.mark.parametrize("period", ["day", "week", "month"])
async def test_without_a_selection_rest_equals_the_mcp_series(
    surfaces: World,  # noqa: F811
    period: str,
) -> None:
    ctx = await surfaces.context()
    await surfaces.add(
        ctx,
        *(
            {
                "value": 70 + i * 1.5,
                "unit": ("kg", "lb", None)[i % 3],
                "measured_at": T0 + timedelta(days=i * 3 // 2, hours=i),
            }
            for i in range(12)
        ),
    )
    async with _rest(surfaces, surfaces.owner) as client:
        for agg in ("avg", "min", "max", "sum", "count", "last"):
            args = {"metric": "weight", "period": period, "agg": agg, **WINDOW}
            mcp = await _mcp(surfaces, "recall_series", surfaces.owner, ctx, **args)
            assert mcp.pop("status") == "success", mcp
            assert mcp["count"] >= 1
            rest = await _read(client, ctx, **args)
            assert (rest.pop("unit_mode"), rest.pop("unit")) == ("all", None)
            # Every other key, buckets and their time strings included.
            assert rest == mcp, agg


async def test_the_window_is_half_open_and_utc(surfaces: World) -> None:  # noqa: F811
    ctx = await surfaces.context()
    hour = timedelta(hours=1)
    # T0 is Tuesday 2026-03-10 08:00 UTC.
    await surfaces.add(ctx, *({"value": 2**i, "measured_at": T0 + i * hour} for i in range(4)))
    async with _rest(surfaces, surfaces.owner) as client:
        for bounds in (
            {"start": "2026-03-10T08:00:00Z", "end": "2026-03-10T10:00:00"},
            {"start": "2026-03-10T17:00:00+09:00", "end": "2026-03-10T19:00:00+09:00"},
        ):
            body = await _read(client, ctx, agg="sum", **bounds)
            assert body["series"] == [{"bucket": "2026-03-10T00:00:00Z", "value": 3.0, "count": 2}]
        for period, bucket in (("week", "2026-03-09"), ("month", "2026-03-01")):
            body = await _read(client, ctx, agg="sum", period=period, **WINDOW)
            assert body["series"] == [
                {"bucket": f"{bucket}T00:00:00Z", "value": 15.0, "count": 4}
            ], period


async def test_the_default_window_and_the_cap(surfaces: World) -> None:  # noqa: F811
    ctx = await surfaces.context()
    now = utcnow()
    await surfaces.add(
        ctx,
        {"value": 1, "measured_at": now - 10 * DAY},
        {"value": 2, "measured_at": now - 40 * DAY},
    )
    async with _rest(surfaces, surfaces.owner) as client:
        assert _buckets(await _read(client, ctx)) == [(1.0, 1)]
        start = datetime(2025, 1, 1)
        year = {"start": start.isoformat(), "end": (start + 365 * DAY).isoformat()}
        await _read(client, ctx, **year)
        wider = {**year, "end": (start + 365 * DAY + timedelta(seconds=1)).isoformat()}
        r = await client.get(_url(ctx), params={"metric": "weight", **wider})
    assert r.status_code == 422, r.text
    assert r.json()["message"] == "Window too wide: maximum lookback is 365 days"


async def test_a_refused_argument_reads_the_same_on_both(surfaces: World) -> None:  # noqa: F811
    ctx = await surfaces.context()
    async with _rest(surfaces, surfaces.owner) as client:
        for args in (
            {"period": "hour"},
            {"agg": "median"},
            {"start": "last week"},
            {"end": "1700000000"},
            {"start": "2026-03-10", "end": "2026-03-10"},
            {"metric": "m" * 65},
            {"start": "0001-01-01T00:00:00+09:00"},
            {"end": "9999-12-31T23:00:00-09:00"},
            {"end": "0001-01-05"},
        ):
            params = {"metric": "weight", **args}
            mcp = await _mcp(surfaces, "recall_series", surfaces.owner, ctx, **params)
            r = await client.get(_url(ctx), params=params)
            assert mcp["error"] == "validation_error", args
            assert r.status_code == 422, (args, r.text)
            assert r.json()["error"] == "VAL-001"
            assert r.json()["message"] == mcp["message"], args
        r = await client.get(_url(ctx), params={"metric": "weight", "unit_mode": "exact"})
    assert (r.status_code, r.json()["message"]) == (
        422,
        "'unit' is required when unit_mode is 'exact'",
    )


async def test_a_sum_out_of_the_float_range_is_refused_on_both(
    surfaces: World,  # noqa: F811
) -> None:
    ctx = await surfaces.context()
    await surfaces.add(
        ctx,
        {"metric": "big", "value": 1e308},
        {"metric": "big", "value": 1e308},
        # In range again: the total counts, not the way there.
        *({"metric": "back", "value": v} for v in (1e308, 1e308, -1e308)),
        # One bucket in range, one not.
        {"metric": "low", "value": 1, "measured_at": T0 - DAY},
        *({"metric": "low", "value": -1e308} for _ in range(2)),
    )
    refused = "sum is out of range for this window"
    async with _rest(surfaces, surfaces.owner) as client:
        for metric in ("big", "low"):
            args = {"metric": metric, "agg": "sum", **WINDOW}
            mcp = await _mcp(surfaces, "recall_series", surfaces.owner, ctx, **args)
            assert (mcp["error"], mcp["message"]) == ("validation_error", refused), metric
            r = await client.get(_url(ctx), params=args)
            assert r.status_code == 422, (metric, r.text)
            assert (r.json()["error"], r.json()["message"]) == ("VAL-001", refused), metric
        for metric, agg, value in (
            ("big", "avg", 1e308),
            ("big", "max", 1e308),
            ("big", "count", 2.0),
            ("back", "sum", 1e308),
        ):
            args = {"metric": metric, "agg": agg, **WINDOW}
            mcp = await _mcp(surfaces, "recall_series", surfaces.owner, ctx, **args)
            assert [b["value"] for b in mcp["series"]] == [value], (metric, agg)
            body = await _read(client, ctx, **args)
            assert [b["value"] for b in body["series"]] == [value], (metric, agg)


async def test_an_unreadable_context_is_not_found_before_the_arguments(
    surfaces: World,  # noqa: F811
) -> None:
    w = surfaces
    now = utcnow() - DAY
    secret = {"metric": "secret-metric", "unit": "sec-unit", "value": 4242.5, "measured_at": now}
    for ctx in (w.shared, w.private, w.foreign):
        await w.add(ctx, secret)
    unbound = AgentScope(agent_id=w.agent, enforcement_mode="enforce", workspace_id=w.ws)
    denied: list[tuple[str, UUID, AgentScope | None]] = [
        (w.outsider, w.shared, None),  # not a member
        (w.member, w.private, None),  # another person's private context, on the reach list
        (w.owner, w.foreign, None),  # another workspace
        (w.owner, uuid4(), None),  # no such context
        (w.owner, w.shared, unbound),  # an agent key with no binding to the context
    ]
    for user, ctx, agent in denied:
        for params in (
            {},
            {"metric": "secret-metric"},
            {"metric": "secret-metric", "period": "nope"},
        ):
            async with _rest(w, user) as client:
                set_agent_scope(agent)
                try:
                    r = await client.get(_url(ctx), params=params)
                finally:
                    set_agent_scope(None)
            assert r.status_code == 404, (user, params, r.text)
            assert not any(text in r.text for text in ("secret", "sec-unit", "4242"))


async def test_a_key_scoped_to_another_workspace_is_not_found(
    surfaces: World,  # noqa: F811
) -> None:
    async with _rest(surfaces, surfaces.owner, key_workspace=uuid4()) as client:
        r = await client.get(_url(surfaces.shared), params={"metric": "weight"})
    assert r.status_code == 404


async def test_the_owner_reads_the_private_context(surfaces: World) -> None:  # noqa: F811
    await surfaces.add(surfaces.private, {})
    async with _rest(surfaces, surfaces.owner) as client:
        assert _buckets(await _read(client, surfaces.private, **WINDOW)) == [(1.0, 1)]


async def test_a_viewer_reads_the_shared_context(surfaces: World) -> None:  # noqa: F811
    await surfaces.add(surfaces.shared, {})
    async with _rest(surfaces, surfaces.member) as client:
        assert _buckets(await _read(client, surfaces.shared, **WINDOW)) == [(1.0, 1)]


# ------------------------------------------------- the metric summary's window


async def _metrics(client, ctx: UUID, **params: Any) -> dict[str, Any]:
    r = await client.get(f"/api/v1/contexts/{ctx}/measurements/metrics", params=params)
    assert r.status_code == 200, r.text
    return r.json()


async def test_metrics_in_a_window(surfaces: World) -> None:  # noqa: F811
    ctx = await surfaces.context()
    await surfaces.add(
        ctx,
        *({"value": 70 + i, "measured_at": T0 + i * DAY} for i in range(3)),
        {"metric": "steps", "unit": None, "value": 9000, "measured_at": T0 + 5 * DAY},
    )
    async with _rest(surfaces, surfaces.owner) as client:
        window = {"start": (T0 + DAY).isoformat(), "end": (T0 + 2 * DAY).isoformat()}
        assert (await _metrics(client, ctx, **window))["metrics"] == [
            {
                "metric": "weight",
                "unit": "kg",
                "count": 1,
                "latest_value": 71.0,
                "latest_measured_at": "2026-03-11T08:00:00Z",
            }
        ]
        for bounds, expected in (
            ({}, [("steps", 1, 9000.0), ("weight", 3, 72.0)]),
            ({"start": window["end"]}, [("steps", 1, 9000.0), ("weight", 1, 72.0)]),
            ({"end": window["end"]}, [("weight", 2, 71.0)]),
            ({"start": "2027-01-01"}, []),
        ):
            body = await _metrics(client, ctx, **bounds)
            rows = [(m["metric"], m["count"], m["latest_value"]) for m in body["metrics"]]
            assert rows == expected, bounds


async def test_a_metrics_cursor_belongs_to_its_window(surfaces: World) -> None:  # noqa: F811
    ctx = await surfaces.context()
    await surfaces.add(
        ctx,
        *({"unit": unit} for unit in ("kg", "lb", None)),
        {"metric": "early", "measured_at": T0 - 30 * DAY},
        {"metric": "zz", "measured_at": T0 + 30 * DAY},
    )
    window = {"start": "2026-03-10", "end": "2026-03-11", "limit": 1}
    async with _rest(surfaces, surfaces.owner) as client:
        first = await _metrics(client, ctx, **window)
        pairs, page = [], first
        while True:
            pairs += [(m["metric"], m["unit"]) for m in page["metrics"]]
            if not page["has_more"]:
                break
            page = await _metrics(client, ctx, **window, cursor=page["next_cursor"])
        assert pairs == [("weight", None), ("weight", "kg"), ("weight", "lb")]

        unfiltered = await _metrics(client, ctx, limit=1)
        for params in (
            {"cursor": first["next_cursor"]},
            {**window, "end": "2026-03-12", "cursor": first["next_cursor"]},
            {**window, "cursor": unfiltered["next_cursor"]},
        ):
            r = await client.get(f"/api/v1/contexts/{ctx}/measurements/metrics", params=params)
            assert r.status_code == 422, (params, r.text)
            assert "same context and filters" in r.json()["message"]


async def test_metrics_window_arguments(surfaces: World) -> None:  # noqa: F811
    ctx = await surfaces.context()
    async with _rest(surfaces, surfaces.owner) as client:
        for params, message in (
            ({"start": "1700000000"}, "'start' is not a valid ISO 8601 datetime: '1700000000'"),
            ({"start": "2026-03-10", "end": "2026-03-10"}, "'start' must be before 'end'"),
        ):
            r = await client.get(f"/api/v1/contexts/{ctx}/measurements/metrics", params=params)
            assert (r.status_code, r.json()["message"]) == (422, message)
    mcp = await _mcp(
        surfaces, "list_measurement_metrics", surfaces.owner, ctx, start="2026-03-10T00:00:00"
    )
    assert mcp["error"] == "invalid_argument"
