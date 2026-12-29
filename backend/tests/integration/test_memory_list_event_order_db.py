"""``order_by=event_start`` and ``direction`` on ``GET /api/v1/memory/list``, on
Postgres (#3380).

The order is the MCP list's: the key in its direction, memories without an
event date last in both, then the id in the same direction, so the offset pages
hold every row once. The whole app over HTTP on the test's own session.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest

from services.memory_listing import list_memories
from tests.integration.test_3022_never_delivered_db import (  # noqa: F401
    _client,
    _delete_committed_rows,
    _principal,
    _row,
    _user,
)
from tests.integration.test_3376_rest_memory_list_db import (
    T0,
    URL,
    _event,
    _get,
    _ids,
    _scope,
    _walk,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest.mark.parametrize("with_context", [True, False])
@pytest.mark.parametrize("direction", [None, "desc", "asc"])
async def test_event_order_pages_once_each_with_undated_rows_last(
    db_session, direction: str | None, with_context: bool
):
    db = db_session
    owner, ws, ctx = await _scope(db)
    dated: list[tuple[str, UUID]] = []
    undated: list[UUID] = []
    # Undated rows are written between the dated ones, and are the newest.
    for i, day in enumerate(
        ["2024-03-05", None, "2024-03-01", "2024-03-05", None, "2024-04-01", "2024-03-05", None]
    ):
        details: dict[str, Any] | None = None
        if day is not None:
            details = _event(day)
        elif i == 4:
            details = {"observed_at": "2024-03-20"}  # an event time is not an event date
        at = T0 + timedelta(hours=i, days=0 if day else 1)
        memory_id = await _row(db, owner, ws, ctx, details=details, created_at=at)
        if day is None:
            undated.append(memory_id)
        else:
            dated.append((day, memory_id))
    await db.commit()
    down = direction != "asc"
    expected = [memory_id for _day, memory_id in sorted(dated, reverse=down)]
    expected += sorted(undated, reverse=down)
    params: dict[str, str] = {"order_by": "event_start"}
    if direction is not None:
        params["direction"] = direction
    if with_context:
        params["context_id"] = str(ctx)

    async with _client(db, _principal(owner)) as c:
        for limit in (2, 3, 500):
            assert await _walk(c, limit, **params) == expected, limit
    if with_context:
        page = await list_memories(
            db,
            context_id=ctx,
            owner_user_id=None,
            order_by="event_start",
            direction=direction or "desc",
            limit=100,
        )
        assert [row.id for row in page.rows] == expected


async def test_event_order_with_an_event_window_lists_dated_rows_only(db_session):
    db = db_session
    owner, ws, ctx = await _scope(db)
    _before, spans, one_day, starts_in, _after, _undated = [
        await _row(db, owner, ws, ctx, details=details)
        for details in (
            _event("2024-02-01", "2024-02-28"),
            _event("2024-02-20", "2024-03-02"),
            _event("2024-03-10"),
            _event("2024-03-31", "2024-04-05"),
            _event("2024-04-01"),
            None,
        )
    ]
    await db.commit()
    window = {"event_after": "2024-03-01", "event_before": "2024-04-01"}
    async with _client(db, _principal(owner)) as c:
        for direction, expected in (
            ("asc", [spans, one_day, starts_in]),
            ("desc", [starts_in, one_day, spans]),
        ):
            params = {
                "context_id": str(ctx),
                "order_by": "event_start",
                "direction": direction,
                **window,
            }
            body = await _get(c, **params)
            assert _ids(body) == expected
            assert (body["total"], body["has_more"]) == (3, False)
            assert await _walk(c, 1, **params) == expected


async def test_direction_on_the_other_keys(db_session):
    db = db_session
    owner, ws, ctx = await _scope(db)
    plain = [
        await _row(db, owner, ws, ctx, created_at=T0 + timedelta(hours=i // 2)) for i in range(4)
    ]
    timed = [
        await _row(
            db,
            owner,
            ws,
            ctx,
            type="time",
            delivery_mode="on_trigger",
            created_at=T0 + timedelta(hours=5),
            details={"trigger": {"from": start, "until": "2027-01-31T00:00:00"}},
        )
        for start in ("2027-01-02T00:00:00", "2027-01-03T00:00:00", "2027-01-01T00:00:00")
    ]
    await db.commit()
    second, third, first = timed
    params = {"context_id": str(ctx)}
    async with _client(db, _principal(owner)) as c:
        default = await _walk(c, 2, **params)
        assert set(default) == {*plain, *timed}
        assert await _walk(c, 2, **params, direction="asc") == default[::-1]

        by_trigger = {**params, "order_by": "trigger_from"}
        soonest = [first, second, third, *sorted(plain)]
        assert await _walk(c, 2, **by_trigger) == soonest
        latest = [third, second, first, *sorted(plain, reverse=True)]
        assert await _walk(c, 2, **by_trigger, direction="desc") == latest


async def test_refused_order_values(db_session):
    db = db_session
    owner, _ws, ctx = await _scope(db)
    await db.commit()
    async with _client(db, _principal(owner)) as c:
        for params in (
            {"direction": "up"},
            {"direction": ""},
            {"order_by": "updated_at"},
            {"order_by": ""},
        ):
            r = await c.get(URL, params={"context_id": str(ctx), **params})
            assert r.status_code == 422, (params, r.text)


async def test_an_unreadable_context_is_still_not_found(db_session):
    db = db_session
    owner, ws, ctx = await _scope(db)
    await _row(db, owner, ws, ctx, details=_event("2024-03-05"))
    stranger = await _user(db, "rlx")
    await db.commit()
    async with _client(db, _principal(stranger)) as c:
        r = await c.get(URL, params={"context_id": str(ctx), "order_by": "event_start"})
    assert r.status_code == 404, r.text
