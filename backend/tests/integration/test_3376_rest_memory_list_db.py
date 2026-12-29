"""``GET /api/v1/memory/list`` on Postgres (#3376): order, date filters, item fields.

The whole app over HTTP on the test's own session. The order and the date
bounds are the MCP list's (``services.memory_listing.list_memories``), and the
measurement count is what the measurement lane lists for the same caller.

Not executed in the local unit run: needs the DB container.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest
from sqlalchemy import event, text

from models.measurement import Measurement
from services.measurement_service import (
    MeasurementReadScope,
    MeasurementService,
    build_measurement_filter,
)
from services.memory_listing import list_memories
from tests.integration.test_3022_never_delivered_db import (  # noqa: F401
    _client,
    _context,
    _delete_committed_rows,
    _principal,
    _row,
    _user,
    _workspace,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

URL = "/api/v1/memory/list"
KEY = "measurement_count"
T0 = datetime(2026, 3, 10, 8, 0, 0)
T1 = T0 + timedelta(hours=1)
T2 = T0 + timedelta(hours=2)
OLD_KEYS = {
    "id",
    "summary",
    "type",
    "scope",
    "importance",
    "created_at",
    "updated_at",
    "location",
    "observed_at",
    "source_ref",
}


async def _scope(db, *members: str, private: bool = False) -> tuple[str, UUID, UUID]:
    owner = await _user(db, "rl")
    ws = await _workspace(db, owner, *members)
    return owner, ws, await _context(db, ws, owner, private=private)


async def _observe(db, ctx: UUID, memory_id: UUID | None, count: int = 1) -> None:
    db.add_all(
        Measurement(
            context_id=ctx, memory_id=memory_id, metric="weight", value=float(i), measured_at=T0
        )
        for i in range(count)
    )
    await db.flush()


async def _get(client, **params: Any) -> dict:
    r = await client.get(URL, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _ids(body: dict) -> list[UUID]:
    return [UUID(item["id"]) for item in body["memories"]]


async def _walk(client, limit: int, **params: Any) -> list[UUID]:
    """Every id over the offset pages, checking ``total`` and ``has_more`` on each."""
    seen: list[UUID] = []
    while True:
        body = await _get(client, limit=limit, offset=len(seen), **params)
        seen += _ids(body)
        assert body["has_more"] is (len(seen) < body["total"])
        assert len(body["memories"]) == limit or not body["has_more"]
        if not body["has_more"]:
            assert body["total"] == len(seen)
            return seen


@contextmanager
def _measurement_statements(db) -> Iterator[list[str]]:
    executed: list[str] = []

    def listener(_conn, _cursor, statement, _params, _context, _executemany):
        if "measurements" in statement:
            executed.append(statement)

    engine = db.bind.sync_engine
    event.listen(engine, "before_cursor_execute", listener)
    try:
        yield executed
    finally:
        event.remove(engine, "before_cursor_execute", listener)


# ------------------------------------------------------------------- the order


@pytest.mark.parametrize("with_context", [True, False])
async def test_rows_of_one_instant_are_paged_once_each(db_session, with_context):
    db = db_session
    owner, ws, ctx = await _scope(db)
    seed = [
        (at, await _row(db, owner, ws, ctx, created_at=at)) for at in [T1] * 4 + [T0, T2] + [T1] * 3
    ]
    await db.commit()
    newest_first = [memory_id for _at, memory_id in sorted(seed, reverse=True)]
    params = {"context_id": str(ctx)} if with_context else {}

    async with _client(db, _principal(owner)) as c:
        for limit in (2, 3, 500):
            assert await _walk(c, limit, **params) == newest_first


async def test_the_trigger_order_pages_once_each_too(db_session):
    db = db_session
    owner, ws, ctx = await _scope(db)
    seed = [
        (
            start,
            await _row(
                db,
                owner,
                ws,
                ctx,
                type="time",
                delivery_mode="on_trigger",
                details={"trigger": {"from": start, "until": "2027-01-31T00:00:00"}},
            ),
        )
        for start in ["2027-01-02T00:00:00"] * 5 + ["2027-01-01T00:00:00"]
    ]
    await db.commit()

    async with _client(db, _principal(owner)) as c:
        ids = await _walk(c, 2, context_id=str(ctx), order_by="trigger_from")
    assert ids == [memory_id for _start, memory_id in sorted(seed)]


async def test_the_order_agrees_with_the_old_one_where_it_was_defined(db_session):
    db = db_session
    owner, ws, ctx = await _scope(db)
    seed = {
        minutes: await _row(db, owner, ws, ctx, created_at=T0 + timedelta(minutes=minutes))
        for minutes in (3, 1, 4, 0, 2)
    }
    await db.commit()

    async with _client(db, _principal(owner)) as c:
        body = await _get(c, context_id=str(ctx))
    assert _ids(body) == [seed[minutes] for minutes in (4, 3, 2, 1, 0)]
    page = await list_memories(
        db, context_id=ctx, owner_user_id=None, order_by="created_at", direction="desc", limit=100
    )
    assert _ids(body) == [row.id for row in page.rows]


# ------------------------------------------------------------------- the dates


async def test_created_bounds_include_the_start_and_exclude_the_end(db_session):
    db = db_session
    owner, ws, ctx = await _scope(db)
    r0 = await _row(db, owner, ws, ctx, created_at=T0)
    r1 = await _row(db, owner, ws, ctx, created_at=T1)
    r2 = await _row(db, owner, ws, ctx, created_at=T2)
    midnight = await _row(db, owner, ws, ctx, created_at=datetime(2026, 3, 12))
    await db.commit()
    t1, t2 = T1.isoformat(), T2.isoformat()

    async with _client(db, _principal(owner)) as c:
        for bounds, expected in (
            ({"created_after": t1}, [midnight, r2, r1]),
            ({"created_before": t1}, [r0]),
            ({"created_after": t1, "created_before": t2}, [r1]),
            ({"created_after": t2, "created_before": t1}, []),
            # 18:00 at +09:00 is 09:00 UTC, the instant of r1.
            ({"created_after": "2026-03-10T18:00:00+09:00"}, [midnight, r2, r1]),
            ({"created_before": "2026-03-10T18:00:00+09:00"}, [r0]),
            # A date is midnight UTC.
            ({"created_after": "2026-03-12"}, [midnight]),
            ({"created_after": "2026-03-10", "created_before": "2026-03-12"}, [r2, r1, r0]),
        ):
            body = await _get(c, context_id=str(ctx), **bounds)
            assert _ids(body) == expected, bounds
            assert body["total"] == len(expected), bounds


async def test_observed_bounds_follow_the_event_time(db_session):
    db = db_session
    owner, ws, ctx = await _scope(db)
    day, hour, next_day = [
        await _row(db, owner, ws, ctx, details={"observed_at": value})
        for value in ("2024-03-07", "2024-03-07T10:00:00Z", "2024-03-08")
    ]
    await _row(db, owner, ws, ctx, summary="no event time")
    await db.commit()

    async with _client(db, _principal(owner)) as c:
        for bounds, expected in (
            ({"observed_after": "2024-03-07"}, {day, hour, next_day}),
            ({"observed_before": "2024-03-08"}, {day, hour}),
            (
                {"observed_after": "2024-03-07T10:00:00Z", "observed_before": "2024-03-08"},
                {hour},
            ),
        ):
            body = await _get(c, context_id=str(ctx), **bounds)
            assert set(_ids(body)) == expected, bounds
            assert body["total"] == len(expected), bounds


async def test_the_bounds_are_the_mcp_list_rule(db_session):
    db = db_session
    owner, ws, ctx = await _scope(db)
    for i in range(8):
        details = {"observed_at": f"2024-03-0{1 + i // 2}"} if i % 4 else None
        await _row(
            db, owner, ws, ctx, created_at=T0 + timedelta(hours=6 * (i // 2)), details=details
        )
    await db.commit()

    sizes = []
    async with _client(db, _principal(owner)) as c:
        for bounds in (
            {"created_after": "2026-03-10T14:00:00", "created_before": "2026-03-11T02:00:00Z"},
            {"created_before": "2026-03-11"},
            {"observed_after": "2024-03-02"},
            {"observed_after": "2024-03-01", "observed_before": "2024-03-03T00:00:00+09:00"},
            {"created_after": "2026-03-10T14:00:00", "observed_before": "2024-03-04"},
        ):
            body = await _get(c, context_id=str(ctx), **bounds)
            page = await list_memories(
                db,
                context_id=ctx,
                owner_user_id=None,
                filters=bounds,
                order_by="created_at",
                direction="desc",
                limit=100,
            )
            assert _ids(body) == [row.id for row in page.rows], bounds
            assert body["total"] == page.total, bounds
            sizes.append(page.total)
    # Every set of bounds selects some rows and leaves some out.
    assert all(0 < size < 8 for size in sizes), sizes


async def test_total_and_has_more_describe_the_filtered_set(db_session):
    db = db_session
    owner, ws, ctx = await _scope(db)

    async def add(at: datetime, tag: str, summary: str, source_ref: str | None) -> UUID:
        return await _row(
            db,
            owner,
            ws,
            ctx,
            created_at=at,
            tags=[tag],
            summary=summary,
            source_ref=source_ref,
        )

    known = "msrc_" + "A" * 22
    a = await add(T1, "x", "alpha", None)
    b = await add(T1, "x", "beta", known)
    d = await add(T1, "y", "alpha", known)
    e = await add(T1, "y", "beta", None)
    await add(T0, "x", "alpha", None)
    await add(T2, "x", "alpha", None)
    await db.commit()
    window = {"context_id": str(ctx), "created_after": T1.isoformat()}
    window["created_before"] = T2.isoformat()

    async with _client(db, _principal(owner)) as c:
        for more, expected in (
            ({}, {a, b, d, e}),
            ({"tags": "x"}, {a, b}),
            ({"q": "ALPHA"}, {a, d}),
            ({"source_ref": "unknown"}, {a, e}),
        ):
            body = await _get(c, **window, **more)
            assert set(_ids(body)) == expected, more
            assert body["total"] == len(expected), more
            assert body["has_more"] is False
            assert set(await _walk(c, 1, **window, **more)) == expected

        first = await _get(c, **window, tags="x", limit=1)
        last = await _get(c, **window, tags="x", limit=1, offset=1)
    assert (first["total"], first["has_more"]) == (2, True)
    assert (last["total"], last["has_more"]) == (2, False)


# ------------------------------------------------------------------ the fields


async def test_items_carry_tags_context_delivery_mode_and_the_count(db_session):
    db = db_session
    owner, ws, ctx = await _scope(db)
    full = await _row(db, owner, ws, ctx, tags=["a", "b"], delivery_mode="always")
    bare = await _row(db, owner, ws, ctx, tags=None)
    await _observe(db, ctx, full, 2)
    # Belongs to no memory, so to no item.
    await _observe(db, ctx, None)
    await db.commit()

    async with _client(db, _principal(owner)) as c:
        items = {UUID(m["id"]): m for m in (await _get(c, context_id=str(ctx)))["memories"]}
    assert set(items) == {full, bare}
    new_keys = {"tags", "context_id", "delivery_mode"}
    assert set(items[full]) == OLD_KEYS | new_keys | {KEY}
    assert set(items[bare]) == OLD_KEYS | new_keys

    assert items[full]["tags"] == ["a", "b"]
    assert items[full]["delivery_mode"] == "always"
    assert items[full][KEY] == 2
    assert items[bare]["tags"] == []
    assert items[bare]["delivery_mode"] == "on_recall"
    for item in items.values():
        assert item["context_id"] == str(ctx)
        assert item["location"] is None
        assert item["observed_at"] is None


async def test_the_context_less_view_counts_each_row_in_its_own_context(db_session):
    db = db_session
    member = await _user(db, "rlm")
    owner, ws, first = await _scope(db, member)
    second = await _context(db, ws, owner, private=False)
    here = await _row(db, owner, ws, first)
    there = await _row(db, owner, ws, second)
    theirs = await _row(db, member, ws, first)
    await _observe(db, first, here, 1)
    await _observe(db, second, there, 3)
    await _observe(db, first, theirs, 2)
    # A row that names the memory from another context is not this memory's.
    await _observe(db, second, here, 4)
    await db.commit()

    async with _client(db, _principal(owner)) as c:
        body = await _get(c)
    assert {UUID(m["id"]): (m["context_id"], m[KEY]) for m in body["memories"]} == {
        here: (str(first), 1),
        there: (str(second), 3),
    }
    assert body["total"] == 2


@pytest.mark.parametrize("with_context", [True, False])
async def test_one_measurement_statement_per_page(db_session, with_context):
    db = db_session
    owner, ws, ctx = await _scope(db)
    for i in range(25):
        row = await _row(db, owner, ws, ctx, created_at=T0 + timedelta(minutes=i))
        await _observe(db, ctx, row, 1 + i % 3)
    await db.commit()
    params = {"context_id": str(ctx)} if with_context else {}

    async with _client(db, _principal(owner)) as c:
        for limit, shown in ((1, 1), (50, 25)):
            with _measurement_statements(db) as executed:
                body = await _get(c, limit=limit, **params)
            assert len(body["memories"]) == shown
            assert all(m[KEY] for m in body["memories"])
            assert len(executed) == 1, executed
        with _measurement_statements(db) as executed:
            assert (await _get(c, created_after="2099-01-01", **params))["memories"] == []
        assert executed == []


@pytest.mark.parametrize("private", [False, True])
async def test_the_count_is_what_the_measurement_list_shows(db_session, private):
    db = db_session
    member = await _user(db, "rlm")
    owner, ws, ctx = await _scope(db, member, private=private)
    writers = [owner] if private else [owner, member]
    rows = [await _row(db, author, ws, ctx) for author in writers for _ in range(3)]
    for i, row in enumerate(rows):
        await _observe(db, ctx, row, i % 3)
    await _observe(db, ctx, None, 2)
    await db.commit()

    for caller in writers:
        page = await MeasurementService(db).list_observations(
            ctx,
            build_measurement_filter(),
            MeasurementReadScope(owner_user_id=caller if private else None, binding=None),
        )
        shown = Counter(item["memory_id"] for item in page.items)
        async with _client(db, _principal(caller)) as c:
            body = await _get(c, context_id=str(ctx))
        assert {UUID(m["id"]): m.get(KEY) for m in body["memories"]} == {
            row: shown[str(row)] or None for row in rows
        }
        # The lane showed them, so the comparison is not of two empty sets.
        assert sum(shown[str(row)] for row in rows) == 3 * len(writers)


async def test_a_failed_count_leaves_the_page_intact(db_session):
    db = db_session
    owner, ws, ctx = await _scope(db)
    row = await _row(db, owner, ws, ctx)
    await _observe(db, ctx, row, 2)
    await db.commit()

    async with _client(db, _principal(owner)) as c:
        with patch(
            "services.measurement_service._count_statement", return_value=text("SELECT 1/0")
        ):
            failed = await _get(c, context_id=str(ctx))
        body = await _get(c, context_id=str(ctx))
    assert _ids(failed) == [row]
    assert failed["total"] == 1
    assert KEY not in failed["memories"][0]
    assert body["memories"][0][KEY] == 2


# ----------------------------------------------------------------- the refusals


async def test_an_unreadable_context_is_404_whatever_the_filters(db_session):
    db = db_session
    member = await _user(db, "rlm")
    outsider = await _user(db, "rlo")
    owner, ws, ctx = await _scope(db, member, private=True)
    await _row(db, owner, ws, ctx)
    await db.commit()
    bad = {"created_after": "garbage"}

    for caller in (member, outsider):
        bodies = []
        for more in ({}, {"created_after": "2026-01-01", "observed_before": "2026-01-01"}, bad):
            async with _client(db, _principal(caller)) as c:
                r = await c.get(URL, params={"context_id": str(ctx), **more})
            assert r.status_code == 404, r.text
            bodies.append(r.json())
        assert bodies[0] == bodies[1] == bodies[2]

    for params in ({"context_id": str(ctx), **bad}, bad):
        async with _client(db, _principal(owner)) as c:
            r = await c.get(URL, params=params)
        assert r.status_code == 422, r.text
        assert r.json()["error"] == "VAL-001"
        assert r.json()["details"]["field"] == "created_after"
