"""The measurement lists on Postgres (#3344).

``MeasurementService.list_metrics`` / ``list_observations``, and the two
surfaces over them (``list_measurement_metrics`` / ``list_measurements`` over
MCP, ``GET /contexts/{id}/measurements[/metrics]`` over REST):

* one summary row per exact (metric, unit), byte order, unitless first, the
  latest value by time then id;
* observations newest first, ties by id, several per day, equal timestamps and
  the unitless boundary across pages without a gap or a duplicate;
* unit modes, half-open time bounds, no default window, empty results;
* retention purges are reflected;
* REST and MCP return the same rows and interchangeable cursors;
* a caller who cannot read the context gets the uniform not-found on every
  page, with nothing of what is in it.

Every test works in its own contexts; the workspaces are deleted afterwards.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from auth.agent_scope import AgentScope, set_agent_scope
from auth.workspace_roles import WorkspaceRole
from models.agent import Agent
from models.auth import Context, User, Workspace, WorkspaceMember
from models.measurement import Measurement
from services.measurement_service import (
    CURSOR_MAX_CHARS,
    MeasurementFilter,
    MeasurementPage,
    MeasurementReadScope,
    MeasurementService,
    build_measurement_filter,
)
from utils.datetime import utcnow

pytestmark = pytest.mark.asyncio(loop_scope="session")

T0 = datetime(2026, 3, 10, 8, 0, 0)
SHARED = MeasurementReadScope(owner_user_id=None, binding=None)
NO_FILTER = MeasurementFilter()


@dataclass
class World:
    session: AsyncSession
    owner: str
    member: str
    outsider: str
    ws: UUID
    shared: UUID
    private: UUID
    foreign: UUID
    agent: UUID

    async def context(self) -> UUID:
        ctx = Context(
            id=uuid4(), workspace_id=self.ws, name=f"ms-{uuid4().hex[:10]}", created_by=self.owner
        )
        self.session.add(ctx)
        await self.session.commit()
        return ctx.id

    async def add(self, ctx: UUID, *rows: dict[str, Any]) -> list[UUID]:
        """Insert observations; defaults: ``weight`` / ``kg`` / 1.0 at ``T0``."""
        made = [
            Measurement(
                **{
                    "id": uuid4(),
                    "context_id": ctx,
                    "metric": "weight",
                    "unit": "kg",
                    "value": 1.0,
                    "measured_at": T0,
                    **row,
                }
            )
            for row in rows
        ]
        self.session.add_all(made)
        await self.session.commit()
        return [m.id for m in made]


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine) -> AsyncIterator[World]:
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid4().hex[:8]
    owner, member, outsider = f"ms-owner-{tag}", f"ms-member-{tag}", f"ms-out-{tag}"
    async with factory() as s:
        s.add_all(
            [
                User(email=f"{uid}@example.test", user_id=uid, name=uid, role="user")
                for uid in (owner, member, outsider)
            ]
        )
        await s.flush()
        ws, other = (
            Workspace(
                id=uuid4(),
                name=f"{name}-{tag}",
                plan_name="pro",
                owner_user_id=uid,
                daily_api_limit=50000,
                weekly_api_limit=250000,
            )
            for name, uid in (("ms", owner), ("ms-other", outsider))
        )
        s.add_all([ws, other])
        await s.flush()
        shared, private, foreign = (
            Context(
                id=uuid4(),
                workspace_id=wsid,
                name=f"{name}-{tag}",
                created_by=uid,
                is_private=is_private,
            )
            for name, wsid, uid, is_private in (
                ("shared", ws.id, owner, False),
                ("private", ws.id, owner, True),
                ("foreign", other.id, outsider, False),
            )
        )
        agent = Agent(workspace_id=ws.id, name=f"ms-agent-{tag}", owner_user_id=owner)
        s.add_all([shared, private, foreign, agent])
        await s.flush()
        s.add_all(
            [
                WorkspaceMember(workspace_id=ws.id, user_id=owner, role=WorkspaceRole.OWNER),
                WorkspaceMember(
                    workspace_id=ws.id,
                    user_id=member,
                    role=WorkspaceRole.VIEWER,
                    allowed_context_ids=[shared.id, private.id],
                ),
                WorkspaceMember(workspace_id=other.id, user_id=outsider, role=WorkspaceRole.OWNER),
            ]
        )
        await s.commit()
        workspaces = [ws.id, other.id]  # read before a rollback expires the rows
        w = World(
            session=s,
            owner=owner,
            member=member,
            outsider=outsider,
            ws=ws.id,
            shared=shared.id,
            private=private.id,
            foreign=foreign.id,
            agent=agent.id,
        )
        try:
            yield w
        finally:
            set_agent_scope(None)
            await s.rollback()
            await s.execute(delete(Workspace).where(Workspace.id.in_(workspaces)))
            await s.execute(delete(User).where(User.user_id.in_([owner, member, outsider])))
            await s.commit()


async def _drain(read, limit: int) -> list[dict[str, Any]]:
    """Every item, following ``next_cursor`` to the end."""
    items: list[dict[str, Any]] = []
    cursor = None
    for _ in range(200):
        page: MeasurementPage = await read(limit=limit, cursor=cursor)
        assert len(page.items) <= limit
        assert page.has_more is (page.next_cursor is not None)
        items += page.items
        cursor = page.next_cursor
        if cursor is None:
            return items
    raise AssertionError("paging does not end")


def _metrics(w: World, ctx: UUID, flt: MeasurementFilter = NO_FILTER):
    return lambda **kw: MeasurementService(w.session).list_metrics(ctx, flt, SHARED, **kw)


def _observations(w: World, ctx: UUID, **filters: Any):
    flt = build_measurement_filter(**filters)
    return lambda **kw: MeasurementService(w.session).list_observations(ctx, flt, SHARED, **kw)


# ---------------------------------------------------------------- the summary


async def test_metrics_one_row_per_exact_pair_in_byte_order(world: World) -> None:
    ctx = await world.context()
    await world.add(
        ctx,
        {"metric": "a", "unit": "x"},
        {"metric": "B", "unit": "x"},
        {"metric": "weight", "unit": "lb"},
        {"metric": "weight", "unit": "kg"},
        {"metric": "weight", "unit": "KG"},
        {"metric": "weight", "unit": None},
        {"metric": "weight", "unit": None},
    )
    page = await _metrics(world, ctx)()
    assert [(m["metric"], m["unit"], m["count"]) for m in page.items] == [
        ("B", "x", 1),
        ("a", "x", 1),
        ("weight", None, 2),
        ("weight", "KG", 1),
        ("weight", "kg", 1),
        ("weight", "lb", 1),
    ]
    assert page.next_cursor is None


async def test_metrics_latest_is_by_time_then_highest_id(world: World) -> None:
    ctx = await world.context()
    low, high = sorted([uuid4(), uuid4()])
    late = T0 + timedelta(days=1)
    await world.add(
        ctx,
        {"value": 70.5, "measured_at": T0},
        {"id": high, "value": 72.25, "measured_at": late},
        {"id": low, "value": 99.0, "measured_at": late},
    )
    (row,) = (await _metrics(world, ctx)()).items
    assert row == {
        "metric": "weight",
        "unit": "kg",
        "count": 3,
        "latest_value": 72.25,
        "latest_measured_at": late,
    }
    assert isinstance(row["latest_value"], float)


@pytest.mark.parametrize("limit", [1, 2, 3])
async def test_metrics_pages_cross_the_unitless_and_metric_boundaries(
    world: World, limit: int
) -> None:
    ctx = await world.context()
    pairs = [("A", None), ("A", "x"), ("b", None), ("c", "x"), ("c", "y"), ("d", None)]
    await world.add(ctx, *({"metric": m, "unit": u} for m, u in pairs))
    items = await _drain(_metrics(world, ctx), limit)
    assert [(i["metric"], i["unit"]) for i in items] == pairs


async def test_metrics_cursor_holds_the_longest_names(world: World) -> None:
    """64 + 32 characters that JSON escapes to six bytes each still fit a cursor."""
    ctx = await world.context()
    await world.add(
        ctx,
        {"metric": "\x01" * 64, "unit": "\x01" * 32},
        {"metric": "\U0001f600" * 64, "unit": "\U0001f600" * 32},
        {"metric": "\U0001f600" * 64, "unit": "\U0001f601" * 32},
    )
    page = await _metrics(world, ctx)(limit=1)
    assert page.next_cursor is not None and len(page.next_cursor) <= CURSOR_MAX_CHARS
    assert len(await _drain(_metrics(world, ctx), 1)) == 3


# ------------------------------------------------------------ the observations


async def test_observations_newest_first_without_details(world: World) -> None:
    ctx = await world.context()
    old, new = await world.add(
        ctx,
        {"value": 70.5, "details": {"note": "private free text"}},
        {"metric": "steps", "unit": None, "value": 9000, "measured_at": T0 + timedelta(hours=1)},
    )
    page = await _observations(world, ctx)()
    assert page.items == [
        {
            "id": str(new),
            "metric": "steps",
            "value": 9000.0,
            "unit": None,
            "measured_at": T0 + timedelta(hours=1),
            "memory_id": None,
        },
        {
            "id": str(old),
            "metric": "weight",
            "value": 70.5,
            "unit": "kg",
            "measured_at": T0,
            "memory_id": None,
        },
    ]


@pytest.mark.parametrize("limit", [1, 2, 5])
async def test_equal_timestamps_page_without_gap_or_duplicate(world: World, limit: int) -> None:
    ctx = await world.context()
    ids = await world.add(ctx, *({"value": i} for i in range(5)))
    older = await world.add(ctx, {"measured_at": T0 - timedelta(microseconds=1)})
    items = await _drain(_observations(world, ctx), limit)
    assert [i["id"] for i in items] == [str(i) for i in sorted(ids, reverse=True)] + [str(older[0])]


async def test_every_observation_of_one_day_is_returned(world: World) -> None:
    ctx = await world.context()
    await world.add(ctx, *({"value": h, "measured_at": T0 + timedelta(hours=h)} for h in range(6)))
    page = await _observations(world, ctx)()
    assert [i["value"] for i in page.items] == [5, 4, 3, 2, 1, 0]


async def test_no_filter_covers_everything_retained(world: World) -> None:
    """No default window and no 365-day cap, unlike recall_series."""
    ctx = await world.context()
    now = utcnow()
    await world.add(
        ctx, *({"value": i, "measured_at": now - timedelta(days=200 * i)} for i in range(7))
    )
    items = await _drain(_observations(world, ctx), 3)
    assert [i["value"] for i in items] == [0, 1, 2, 3, 4, 5, 6]


async def test_default_page_size_is_50_and_the_maximum_100(world: World) -> None:
    ctx = await world.context()
    await world.add(
        ctx, *({"metric": f"m{i:03}", "measured_at": T0 + timedelta(minutes=i)} for i in range(103))
    )
    for read in (_observations(world, ctx), _metrics(world, ctx)):
        assert len((await read()).items) == 50
        assert len((await read(limit=1000)).items) == 100
        assert len((await read(limit=0)).items) == 1


async def test_metric_and_unit_filters_are_exact(world: World) -> None:
    ctx = await world.context()
    await world.add(
        ctx,
        {"value": 1, "unit": "kg"},
        {"value": 2, "unit": "KG"},
        {"value": 3, "unit": None},
        {"value": 4, "metric": "Weight", "unit": "kg"},
    )

    async def values(**filters: Any) -> set[float]:
        return {i["value"] for i in (await _observations(world, ctx, **filters)()).items}

    assert await values() == {1, 2, 3, 4}
    assert await values(metric="weight") == {1, 2, 3}
    assert await values(metric="weight", unit_mode="all") == {1, 2, 3}
    assert await values(unit_mode="unitless") == {3}
    assert await values(unit="kg") == {1, 4}
    assert await values(unit_mode="exact", unit="KG") == {2}
    assert await values(metric="weight", unit="kg") == {1}


async def test_time_bounds_are_half_open_and_utc(world: World) -> None:
    ctx = await world.context()
    hour = timedelta(hours=1)
    await world.add(ctx, *({"value": i, "measured_at": T0 + i * hour} for i in range(4)))

    async def values(**filters: Any) -> list[float]:
        return [i["value"] for i in (await _observations(world, ctx, **filters)()).items]

    assert await values(start=T0 + hour, end=T0 + 3 * hour) == [2, 1]
    assert await values(start=T0 + 2 * hour) == [3, 2]
    assert await values(end=T0 + 2 * hour) == [1, 0]
    # The same instants written with an offset.
    tokyo = timezone(timedelta(hours=9))
    at = (T0 + hour).replace(tzinfo=UTC).astimezone(tokyo)
    assert await values(start=at, end=at + hour) == [1]


async def test_no_match_is_an_empty_page(world: World) -> None:
    empty = await world.context()
    assert await _metrics(world, empty)() == MeasurementPage(items=[], next_cursor=None)
    ctx = await world.context()
    await world.add(ctx, {})
    page = await _observations(world, ctx, metric="nothing")()
    assert page == MeasurementPage(items=[], next_cursor=None)


async def test_another_context_never_appears(world: World) -> None:
    one, two = await world.context(), await world.context()
    await world.add(one, {"metric": "mine", "value": 1})
    await world.add(two, {"metric": "other", "value": 2})
    assert [m["metric"] for m in (await _metrics(world, one)()).items] == ["mine"]
    assert [m["metric"] for m in (await _observations(world, one)()).items] == ["mine"]


async def test_a_retention_purge_is_reflected(world: World) -> None:
    from services.sleep.measurement_retention import MeasurementRetentionPhase

    ctx = await world.context()
    now = utcnow()
    await world.add(
        ctx,
        {"value": 1, "measured_at": now - timedelta(days=100)},
        {"value": 2, "measured_at": now - timedelta(days=1)},
        {"metric": "gone", "measured_at": now - timedelta(days=100)},
    )
    await MeasurementRetentionPhase(world.session).execute(
        MagicMock(sleep_measurement_retention_days=30), "u", None, str(ctx), MagicMock()
    )
    await world.session.commit()
    metrics = (await _metrics(world, ctx)()).items
    assert [(m["metric"], m["count"], m["latest_value"]) for m in metrics] == [("weight", 1, 2.0)]
    assert [i["value"] for i in (await _observations(world, ctx)()).items] == [2]


async def test_the_listing_index_serves_the_unfiltered_page(world: World) -> None:
    """The index gives the page its order: with sorting off, no Sort is left."""
    from sqlalchemy import text

    ctx = await world.context()
    async with world.session.begin_nested():
        for setting in ("seqscan", "bitmapscan", "sort"):
            await world.session.execute(text(f"SET LOCAL enable_{setting} = off"))
        plan = (
            (
                await world.session.execute(
                    text(
                        "EXPLAIN SELECT id FROM measurements WHERE context_id = :c"
                        " AND (measured_at, id) < (:at, :id)"
                        " ORDER BY measured_at DESC, id DESC LIMIT 51"
                    ),
                    {"c": ctx, "at": T0, "id": uuid4()},
                )
            )
            .scalars()
            .all()
        )
    joined = "\n".join(plan)
    assert "idx_measurements_context_measured_at_id" in joined
    assert "Sort" not in joined
    await world.session.rollback()


# ------------------------------------------------------------- the two surfaces

TOOLS = {"list_measurement_metrics": "/metrics", "list_measurements": ""}


@pytest.fixture
def surfaces(world: World):
    """MCP and REST over the world's own session, the real access checks included."""

    async def _db() -> AsyncIterator[AsyncSession]:
        yield world.session

    with (
        patch("db.base.get_db", new=_db),
        patch("mcp_server.tools._check_rate_limit", AsyncMock(return_value=(True, 0, 1000))),
    ):
        yield world


async def _mcp(
    w: World, tool: str, user: str, ctx: UUID, *, agent: AgentScope | None = None, **args: Any
) -> dict[str, Any]:
    from mcp_server.tools import execute_tool_call

    set_agent_scope(agent)
    try:
        result = await execute_tool_call(tool, {"context_id": str(ctx), **args}, user, w.ws)
    finally:
        set_agent_scope(None)
    return json.loads(result[0].text)


@contextlib.asynccontextmanager
async def _rest(w: World, user: str, *, key_workspace: UUID | None = None):
    import httpx

    import api.routes.measurements as routes
    from api.main import app
    from auth.dependencies import get_user_from_api_key_or_session

    async def _db() -> AsyncIterator[AsyncSession]:
        yield w.session

    app.dependency_overrides[routes.get_db] = _db
    app.dependency_overrides[get_user_from_api_key_or_session] = lambda: {
        "user_id": user,
        "api_key_workspace_id": key_workspace,
        "auth_type": "session",
    }
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


def _url(tool: str, ctx: UUID) -> str:
    return f"/api/v1/contexts/{ctx}/measurements{TOOLS[tool]}"


@pytest.mark.parametrize("tool", TOOLS)
async def test_rest_and_mcp_return_the_same_pages(surfaces: World, tool: str) -> None:
    ctx = surfaces.shared  # on the viewer's reach list
    await surfaces.add(
        ctx,
        {"unit": None},
        {"value": 2.5},
        {"unit": "lb", "measured_at": T0 + timedelta(days=1, microseconds=5)},
        {"metric": "steps", "unit": None, "value": 9000},
    )
    pages, cursor = 0, {}
    async with _rest(surfaces, surfaces.member) as client:
        while True:
            mcp = await _mcp(surfaces, tool, surfaces.member, ctx, limit=2, **cursor)
            r = await client.get(_url(tool, ctx), params={"limit": 2, **cursor})
            assert r.status_code == 200, r.text
            assert mcp.pop("status") == "success"
            # Same names, rows, order and timestamps, and the same cursor.
            assert r.json() == mcp
            pages += 1
            if not mcp["has_more"]:
                assert mcp["next_cursor"] is None
                break
            cursor = {"cursor": mcp["next_cursor"]}
    assert pages == 2


async def test_rest_and_mcp_filters_agree(surfaces: World) -> None:
    ctx = await surfaces.context()
    await surfaces.add(
        ctx,
        {"value": 1},
        {"value": 2, "unit": None},
        {"value": 3, "metric": "other"},
        {"value": 4, "measured_at": T0 + timedelta(hours=2)},
    )
    cases: list[tuple[dict[str, str], list[float]]] = [
        ({"metric": "weight", "unit": "kg"}, [4, 1]),
        ({"unit_mode": "unitless"}, [2]),
        ({"start": "2026-03-10T17:00:00+09:00", "end": "2026-03-10T10:00:00Z", "unit": "kg"}, []),
        ({"start": "2026-03-10T09:00:00"}, [4]),
        ({"start": "20260311"}, []),  # a basic-format date, not a Unix time
        ({"start": "20260310", "end": "20260311", "metric": "weight", "unit": "kg"}, [4, 1]),
        ({"metric": "nothing"}, []),
    ]
    async with _rest(surfaces, surfaces.owner) as client:
        for args, expected in cases:
            mcp = await _mcp(surfaces, "list_measurements", surfaces.owner, ctx, **args)
            rest = (await client.get(_url("list_measurements", ctx), params=args)).json()
            assert rest["measurements"] == mcp["measurements"], args
            values = [m["value"] for m in rest["measurements"]]
            if expected or args in ({"metric": "nothing"}, {"start": "20260311"}):
                assert values == expected, args
            else:  # the +09:00 start is 08:00Z, inclusive
                assert set(values) == {1.0, 3.0}


async def test_a_bad_cursor_or_filter_reads_the_same_on_both(surfaces: World) -> None:
    ctx, other = await surfaces.context(), await surfaces.context()
    await surfaces.add(ctx, {}, {})
    first = await _mcp(surfaces, "list_measurements", surfaces.owner, ctx, limit=1)
    token = first["next_cursor"]
    cases = [
        ("list_measurements", other, {"cursor": token}),
        ("list_measurement_metrics", ctx, {"cursor": token}),
        ("list_measurements", ctx, {"cursor": token, "metric": "weight"}),
        ("list_measurements", ctx, {"cursor": "garbage"}),
        ("list_measurements", ctx, {"cursor": ""}),
        ("list_measurements", ctx, {"start": "2026-03-10T00:00:00", "end": "2026-03-10T00:00:00"}),
        ("list_measurements", ctx, {"start": "1700000000"}),
        ("list_measurements", ctx, {"end": "not-a-date"}),
        ("list_measurements", ctx, {"unit_mode": "exact"}),
        ("list_measurements", ctx, {"unit_mode": "some"}),
        ("list_measurements", ctx, {"unit_mode": "all", "unit": "kg"}),
        ("list_measurements", ctx, {"metric": "a\x00b"}),
    ]
    async with _rest(surfaces, surfaces.owner) as client:
        for tool, target, args in cases:
            mcp = await _mcp(surfaces, tool, surfaces.owner, target, **args)
            r = await client.get(_url(tool, target), params=args)
            assert mcp["error"] == "validation_error", args
            assert r.status_code == 422, (args, r.text)
            assert r.json()["error"] == "VAL-001"
            assert r.json()["message"] == mcp["message"], args
        # The one difference: REST refuses an out-of-range limit, MCP clamps it.
        for limit in (0, 101):
            r = await client.get(_url("list_measurements", ctx), params={"limit": limit})
            assert r.status_code == 422
            mcp = await _mcp(surfaces, "list_measurements", surfaces.owner, ctx, limit=limit)
            assert mcp["status"] == "success"


@pytest.mark.parametrize("tool", TOOLS)
async def test_an_unreadable_context_is_not_found_on_every_page(surfaces: World, tool: str) -> None:
    """A valid cursor of the context changes nothing: access comes first."""
    w = surfaces
    secret = {"metric": "secret-metric", "unit": "sec-unit", "value": 4242.5}
    for ctx in (w.shared, w.private, w.foreign):
        await w.add(ctx, secret, {**secret, "unit": "sec-unit-2"})
    owners = {w.shared: w.owner, w.private: w.owner, w.foreign: w.outsider}
    unbound = AgentScope(agent_id=w.agent, enforcement_mode="enforce", workspace_id=w.ws)
    denied: list[tuple[str, UUID, AgentScope | None]] = [
        (w.outsider, w.shared, None),  # not a member
        (w.member, w.private, None),  # another person's private context, on the reach list
        (w.owner, w.foreign, None),  # another workspace
        (w.owner, uuid4(), None),  # no such context
        (w.owner, w.shared, unbound),  # an agent key with no binding to the context
    ]
    for user, ctx, agent in denied:
        cursors: list[dict[str, Any]] = [{}, {"cursor": "garbage"}]
        if ctx in owners:
            good = await _mcp(w, tool, owners[ctx], ctx, limit=1)
            assert good["next_cursor"], good
            cursors.append({"cursor": good["next_cursor"]})
        for extra in cursors:
            body = await _mcp(w, tool, user, ctx, agent=agent, **extra)
            assert body["error"] == "context_not_found", (user, extra, body)
            assert set(body) <= {"status", "error", "message", "context_id", "help"}
            async with _rest(w, user) as client:
                set_agent_scope(agent)
                try:
                    r = await client.get(_url(tool, ctx), params=extra)
                finally:
                    set_agent_scope(None)
            assert r.status_code == 404, r.text
            for text_ in (json.dumps(body), r.text):
                assert "secret" not in text_ and "4242" not in text_ and "sec-unit" not in text_


@pytest.mark.parametrize("tool", TOOLS)
async def test_a_key_scoped_to_another_workspace_is_not_found(surfaces: World, tool: str) -> None:
    async with _rest(surfaces, surfaces.owner, key_workspace=uuid4()) as client:
        assert (await client.get(_url(tool, surfaces.shared))).status_code == 404


@pytest.mark.parametrize("tool", TOOLS)
async def test_the_owner_reads_the_private_context(surfaces: World, tool: str) -> None:
    await surfaces.add(surfaces.private, {})
    body = await _mcp(surfaces, tool, surfaces.owner, surfaces.private)
    assert body["count"] == 1
    async with _rest(surfaces, surfaces.owner) as client:
        r = await client.get(_url(tool, surfaces.private))
    assert r.status_code == 200 and r.json()["count"] == 1
