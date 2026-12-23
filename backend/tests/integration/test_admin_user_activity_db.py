"""Activity per user and per day, on real Postgres (#3301).

Over HTTP against the real routes. The clock is fixed: "now" is 2026-03-10 03:30 UTC,
which is already 2026-03-10 12:30 in Tokyo and still 2026-03-09 23:30 in New York, two
days after New York's clocks went forward (2026-03-08).

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from time import monotonic
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from sqlalchemy import delete, event, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.main import memory_cloud_exception_handler
from api.routes import admin, admin_user_activity
from auth.dependencies import require_admin
from db.base import get_db
from models.auth import Context, UsageStats, User, Workspace
from models.memory import CONNECTOR_WRITE_SOURCE, TURN_SOURCE, Memory
from services import user_activity_service
from services.memory_origin import ADMIN_RECOVERY_SOURCE
from services.resource_indexer import INDEXER_SOURCE
from utils.exceptions import MemoryCloudException

pytestmark = pytest.mark.asyncio(loop_scope="session")

NOW = datetime(2026, 3, 10, 3, 30)
LIST = "/api/v1/admin/users/activity"


@pytest_asyncio.fixture(loop_scope="session")
async def maker(async_engine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)


@pytest.fixture(autouse=True)
def _fixed_clock(monkeypatch):
    monkeypatch.setattr(admin_user_activity, "utcnow", lambda: NOW)


class Data:
    """Rows of this test, removed after it."""

    def __init__(self, maker):
        self.maker = maker
        self.tag = secrets.token_hex(6)
        self.users: list[str] = []
        self.workspaces: list[UUID] = []

    @property
    def workspace_id(self) -> UUID:
        return self.workspaces[0]

    async def user(self, label: str, created_at: datetime = NOW - timedelta(days=200), **kw) -> str:
        user_id = f"act-{self.tag}-{label}"
        async with self.maker() as s:
            s.add(
                User(
                    user_id=user_id,
                    email=f"{user_id}@example.com",
                    name=kw.pop("name", label),
                    created_at=created_at,
                    **kw,
                )
            )
            await s.commit()
        self.users.append(user_id)
        return user_id

    async def workspace(self, deleted_at: datetime | None = None) -> UUID:
        workspace_id = uuid4()
        async with self.maker() as s:
            s.add(
                Workspace(
                    id=workspace_id,
                    name=f"act-{workspace_id}",
                    owner_user_id=f"o-{self.tag}",
                    deleted_at=deleted_at,
                )
            )
            await s.commit()
        self.workspaces.append(workspace_id)
        return workspace_id

    async def context(self, user_id: str, name: str) -> UUID:
        context_id = uuid4()
        async with self.maker() as s:
            s.add(
                Context(
                    id=context_id,
                    workspace_id=self.workspace_id,
                    name=f"{name}-{self.tag}",
                    created_by=user_id,
                )
            )
            await s.commit()
        return context_id

    async def memory(
        self,
        user_id: str,
        created_at: datetime,
        source: str = "mcp_remember",
        deleted_at: datetime | None = None,
        count: int = 1,
        workspace_id: UUID | None = None,
        context_id: UUID | None = None,
        text: str = "activity test row",
        summary: str | None = None,
    ) -> None:
        async with self.maker() as s:
            s.add_all(
                Memory(
                    user_id=user_id,
                    workspace_id=workspace_id or self.workspace_id,
                    context_id=context_id,
                    summary=summary or text,
                    content=text,
                    type="note",
                    client="test",
                    source=source,
                    created_at=created_at,
                    deleted_at=deleted_at,
                )
                for _ in range(count)
            )
            await s.commit()

    async def usage(self, user_id: str, created_at: datetime, endpoint: str = "mcp:recall") -> None:
        async with self.maker() as s:
            s.add(
                UsageStats(
                    user_id=user_id,
                    endpoint=endpoint,
                    method="MCP" if endpoint.startswith("mcp:") else "GET",
                    status_code=200,
                    created_at=created_at,
                    date=created_at.date(),
                )
            )
            await s.commit()


@pytest_asyncio.fixture(loop_scope="session")
async def data(maker) -> AsyncIterator[Data]:
    rows = Data(maker)
    await rows.workspace()
    yield rows
    async with maker() as s:
        await s.execute(delete(Memory).where(Memory.workspace_id.in_(rows.workspaces)))
        await s.execute(delete(Context).where(Context.workspace_id.in_(rows.workspaces)))
        await s.execute(delete(UsageStats).where(UsageStats.user_id.in_(rows.users)))
        await s.execute(delete(User).where(User.user_id.in_(rows.users)))
        await s.execute(delete(Workspace).where(Workspace.id.in_(rows.workspaces)))
        await s.commit()


@asynccontextmanager
async def _client(maker, *, is_admin: bool = True) -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()
    app.add_exception_handler(MemoryCloudException, memory_cloud_exception_handler)  # type: ignore[arg-type]
    # The order of api.main.
    app.include_router(admin_user_activity.router, prefix="/api/v1")
    app.include_router(admin.router, prefix="/api/v1")

    async def _db() -> AsyncIterator[AsyncSession]:
        async with maker() as s:
            yield s

    async def _admin() -> dict:
        if not is_admin:
            raise HTTPException(status_code=403)
        return {"user_id": "admin-3301", "email": "admin@example.com", "role": "admin"}

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[require_admin] = _admin
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


async def _get(maker, url: str, **params) -> dict:
    async with _client(maker) as client:
        answer = await client.get(url, params=params)
    assert answer.status_code == 200, answer.text
    assert answer.headers["cache-control"] == "no-store"
    return answer.json()


async def _all_items(maker, data: Data, **params) -> list[dict]:
    """This test's users in the order of the whole list."""
    items: list[dict] = []
    while True:
        page = await _get(maker, LIST, limit=200, offset=len(items), **params)
        items += page["items"]
        if len(items) >= page["total"]:
            return [item for item in items if item["user_id"] in data.users]


async def _item(maker, data: Data, user_id: str, **params) -> dict:
    return next(i for i in await _all_items(maker, data, **params) if i["user_id"] == user_id)


async def _days(maker, user_id: str, **params) -> dict[str, dict]:
    answer = await _get(maker, f"/api/v1/admin/users/{user_id}/activity", **params)
    return {day["date"]: day for day in answer["daily"]}


async def test_each_source_is_counted_in_its_own_number(maker, data):
    user = await data.user("sources")
    own_at = NOW - timedelta(days=9)
    await data.memory(user, own_at, count=2)
    await data.memory(user, own_at, source="web_ui")
    await data.memory(user, NOW - timedelta(days=2), INDEXER_SOURCE, count=3)
    await data.memory(user, NOW - timedelta(days=2), CONNECTOR_WRITE_SOURCE)
    await data.memory(user, NOW - timedelta(days=1), TURN_SOURCE, count=5)
    await data.memory(user, NOW - timedelta(hours=1), ADMIN_RECOVERY_SOURCE, count=7)
    await data.memory(user, NOW - timedelta(days=100), INDEXER_SOURCE)
    await data.memory(user, own_at, deleted_at=NOW - timedelta(days=3))

    item = await _item(maker, data, user)
    assert item["memories_added"] == 3
    assert item["memories_added_7d"] == 0
    assert item["memories_ingested"] == 4
    assert item["memories_ingested_total"] == 5
    assert item["turns_added"] == 5
    assert item["memories_total"] == 3 + 5 + 5 + 7
    # The recovery, the ingestion and the turns are newer, and do not count here.
    assert item["last_memory_at"] == own_at.isoformat() + "Z"
    assert item["last_active_at"] == (NOW - timedelta(days=1)).isoformat() + "Z"
    # The day of the own memories and the day of the turns.
    assert item["active_days"] == 2
    assert item["mcp_calls"] == 0
    assert len(item["daily"]) == 30
    assert item["daily"][-1] == {
        "date": "2026-03-10",
        "memories_added": 0,
        "memories_ingested": 0,
        "turns_added": 0,
    }

    days = await _days(maker, user)
    assert days["2026-03-01"]["memories_added"] == 3
    assert days["2026-03-01"]["active"] is True
    assert days["2026-03-08"]["memories_ingested"] == 4
    assert days["2026-03-08"]["active"] is False
    assert days["2026-03-09"]["turns_added"] == 5
    last = days["2026-03-10"]
    assert last["active"] is False
    assert last["memories_total"] == item["memories_total"]
    assert last["memories_ingested_total"] == item["memories_ingested_total"]
    assert last["turns_total"] == 5


async def test_a_day_total_holds_what_was_deleted_later(maker, data):
    user = await data.user("deleted")
    created = NOW - timedelta(days=5)  # 2026-03-05
    await data.memory(user, created, deleted_at=NOW - timedelta(days=2))
    await data.memory(user, created)
    await data.memory(user, NOW - timedelta(days=60), deleted_at=NOW - timedelta(days=50))
    await data.memory(user, NOW - timedelta(days=60), deleted_at=NOW - timedelta(days=4))

    days = await _days(maker, user)
    assert [days[f"2026-03-{d:02}"]["memories_total"] for d in range(4, 11)] == [
        1, 3, 2, 2, 1, 1, 1,
    ]  # fmt: skip
    # Added counts what is live now.
    assert days["2026-03-05"]["memories_added"] == 1


async def test_a_merged_context_counts_its_memories_once(maker, data):
    user = await data.user("merge")
    contexts = [await data.context(user, f"c{n}") for n in range(3)]
    created = NOW - timedelta(days=8)  # 2026-03-02
    # Merged from the first into the second, then into the third, then deleted there.
    for context_id, back in zip(contexts, (5, 3, 1), strict=True):
        await data.memory(
            user, created, deleted_at=NOW - timedelta(days=back), context_id=context_id
        )
    # Merged once and still there.
    await data.memory(
        user,
        created - timedelta(hours=1),
        deleted_at=NOW - timedelta(days=5),
        context_id=contexts[0],
    )
    await data.memory(user, created - timedelta(hours=1), context_id=contexts[1])

    days = await _days(maker, user)
    assert [days[f"2026-03-{d:02}"]["memories_total"] for d in range(1, 11)] == [
        0, 2, 2, 2, 2, 2, 2, 2, 1, 1,
    ]  # fmt: skip
    assert (await _item(maker, data, user))["memories_total"] == 1


async def test_a_deleted_row_of_a_merged_batch_stays_in_the_past(maker, data):
    user = await data.user("batch")
    source, target = await data.context(user, "source"), await data.context(user, "target")
    created = NOW - timedelta(days=8)  # 2026-03-02, one instant for the whole batch
    merged = NOW - timedelta(days=4)  # 2026-03-06
    # Deleted before the merge, so never copied.
    await data.memory(
        user, created, INDEXER_SOURCE, NOW - timedelta(days=6), context_id=source, text="doc 7"
    )
    # Copied; the copy's summary was edited afterwards.
    await data.memory(user, created, INDEXER_SOURCE, merged, context_id=source, text="doc 8")
    await data.memory(
        user, created, INDEXER_SOURCE, context_id=target, text="doc 8", summary="doc 8, edited"
    )
    days = await _days(maker, user)
    for field in ("memories_total", "memories_ingested_total"):
        assert [days[f"2026-03-{d:02}"][field] for d in range(1, 8)] == [0, 2, 2, 1, 1, 1, 1]


async def test_a_deleted_workspace_ends_its_memories(maker, data):
    user = await data.user("workspace")
    gone = await data.workspace(deleted_at=NOW - timedelta(days=2))
    created = NOW - timedelta(days=4)  # 2026-03-06
    await data.memory(user, created, workspace_id=gone, count=3)
    await data.memory(user, created - timedelta(days=1))

    item = await _item(maker, data, user)
    assert (item["memories_total"], item["memories_added"]) == (1, 1)
    assert item["last_memory_at"] == (created - timedelta(days=1)).isoformat() + "Z"
    days = await _days(maker, user)
    assert [days[f"2026-03-{d:02}"]["memories_total"] for d in range(5, 11)] == [1, 4, 4, 1, 1, 1]
    assert days["2026-03-06"]["memories_added"] == 0


async def test_a_memory_written_after_its_workspace_was_deleted(maker, data):
    user = await data.user("late")
    gone = await data.workspace(deleted_at=NOW - timedelta(days=6))
    await data.memory(user, NOW - timedelta(days=2), workspace_id=gone, count=3)
    await data.memory(
        user, NOW - timedelta(days=2), ADMIN_RECOVERY_SOURCE, NOW - timedelta(days=1), 2, gone
    )
    await data.memory(user, NOW - timedelta(days=8))
    days = await _days(maker, user)
    assert [days[f"2026-03-{d:02}"]["memories_total"] for d in range(1, 11)] == [0] + [1] * 9
    assert (await _item(maker, data, user))["memories_total"] == 1


@pytest.mark.parametrize("url", [LIST, "/api/v1/admin/users/{user}/activity"])
async def test_a_slow_read_is_stopped(maker, data, monkeypatch, async_engine, url):
    user = await data.user("slow")
    monkeypatch.setattr(user_activity_service, "QUERY_BUDGET_MS", 200)
    # Every statement on a user's memories waits longer than that.
    monkeypatch.setattr(user_activity_service, "_IS_OWN", func.pg_sleep(literal(5)).is_not(None))
    await data.memory(user, NOW - timedelta(days=1))
    async with _client(maker) as client:
        started = monotonic()
        answer = await client.get(url.format(user=user))
    assert (answer.status_code, answer.json()["error"]) == (503, "user_activity_query_timeout")
    assert monotonic() - started < 3
    # The connection goes back to the pool without the timeout.
    async with async_engine.connect() as conn:
        assert await conn.scalar(select(func.current_setting("statement_timeout"))) == "0"


async def test_a_used_up_budget_runs_no_statement(maker, data, monkeypatch):
    monkeypatch.setattr(user_activity_service, "QUERY_BUDGET_MS", 0)
    async with _client(maker) as client:
        answer = await client.get(LIST)
    assert answer.status_code == 503


async def test_usage_counts_only_the_accounts_own_requests(maker, data):
    user = await data.user("usage")
    await data.usage(user, NOW - timedelta(days=1))
    await data.usage(user, NOW - timedelta(days=1), "mcp:remember")
    await data.usage(user, NOW - timedelta(days=3), "/api/v1/memory/list")
    await data.usage(user, NOW - timedelta(days=4), "/api/v1/public/x/search")
    await data.usage(user, NOW - timedelta(days=4), "/api/v1/resources/abc/events")
    await data.usage(user, NOW - timedelta(days=4), "/api/v1/resources/abc/events/batch")

    item = await _item(maker, data, user)
    assert (item["mcp_calls"], item["active_days"]) == (2, 1)
    assert item["last_active_at"] == (NOW - timedelta(days=1)).isoformat() + "Z"
    assert item["last_memory_at"] is None
    days = await _days(maker, user)
    assert days["2026-03-09"]["mcp_calls"] == 2
    assert days["2026-03-09"]["active"] is True
    assert days["2026-03-07"]["web_requests"] == 1
    assert days["2026-03-07"]["active"] is False
    assert days["2026-03-06"]["web_requests"] == 0
    assert days["2026-03-06"]["mcp_calls"] == 0


async def test_last_active_at_reaches_before_the_window(maker, data):
    user = await data.user("long-ago")
    await data.usage(user, NOW - timedelta(days=120))
    await data.usage(user, NOW - timedelta(days=119), "/api/v1/memory/list")
    item = await _item(maker, data, user)
    assert item["last_active_at"] == (NOW - timedelta(days=120)).isoformat() + "Z"
    assert (item["mcp_calls"], item["active_days"]) == (0, 0)


async def test_an_account_without_activity(maker, data):
    user = await data.user("empty", name=None)
    item = await _item(maker, data, user)
    assert item["name"] is None
    assert item["last_memory_at"] is None
    assert item["last_active_at"] is None
    assert (item["memories_total"], item["active_days"]) == (0, 0)
    assert len(await _days(maker, user)) == 30


async def test_days_follow_the_time_zone(maker, data):
    user = await data.user("tokyo")
    await data.memory(user, datetime(2026, 3, 9, 14, 59, 59))  # 23:59:59 in Tokyo
    await data.memory(user, datetime(2026, 3, 9, 15, 0), count=2)  # 00:00 the next day
    await data.usage(user, datetime(2026, 3, 9, 15, 0))

    utc = await _days(maker, user)
    assert (utc["2026-03-09"]["memories_added"], utc["2026-03-10"]["memories_added"]) == (3, 0)
    tokyo = await _days(maker, user, timezone="Asia/Tokyo")
    assert (tokyo["2026-03-09"]["memories_added"], tokyo["2026-03-10"]["memories_added"]) == (1, 2)
    assert (tokyo["2026-03-09"]["mcp_calls"], tokyo["2026-03-10"]["mcp_calls"]) == (0, 1)


async def test_days_across_a_clock_change(maker, data):
    user = await data.user("new-york")
    # 2026-03-08 in New York runs from 05:00 UTC to 04:00 UTC the next day: 23 hours.
    for at, count in (
        (datetime(2026, 3, 8, 4, 59), 1),
        (datetime(2026, 3, 8, 5, 0), 2),
        (datetime(2026, 3, 9, 3, 59), 4),
        (datetime(2026, 3, 9, 4, 0), 8),
    ):
        await data.memory(user, at, count=count)
    days = await _days(maker, user, timezone="America/New_York", days=7)
    assert list(days) == [f"2026-03-{d:02}" for d in range(3, 10)]  # today is the 9th there
    assert [days[f"2026-03-{d:02}"]["memories_added"] for d in (7, 8, 9)] == [1, 6, 8]


async def test_rows_outside_the_window(maker, data):
    user = await data.user("edges")
    first = datetime(2026, 3, 4)  # the first of 7 UTC days
    await data.memory(user, first)
    await data.memory(user, first - timedelta(seconds=1), count=2)
    await data.memory(user, NOW + timedelta(seconds=1), count=4)
    await data.usage(user, first)
    await data.usage(user, first - timedelta(seconds=1))
    await data.usage(user, NOW + timedelta(seconds=1))

    item = await _item(maker, data, user, days=7)
    assert (item["memories_added"], item["memories_total"], item["mcp_calls"]) == (1, 3, 1)
    days = await _days(maker, user, days=7)
    assert days["2026-03-04"]["memories_total"] == 3
    assert sum(day["mcp_calls"] for day in days.values()) == 1


async def test_the_answers_say_what_they_cover(maker, data):
    user = await data.user("window")
    listed = await _get(maker, LIST, days=90, timezone="Asia/Tokyo", limit=1)
    window = {"from": "2025-12-11", "to": "2026-03-10", "timezone": "Asia/Tokyo"}
    assert listed["window"] == window
    assert listed["as_of"] == NOW.isoformat() + "Z"
    assert (listed["limit"], listed["offset"]) == (1, 0)
    assert len(listed["items"][0]["daily"]) == 90
    one = await _get(maker, f"/api/v1/admin/users/{user}/activity", days=90, timezone="Asia/Tokyo")
    assert (one["window"], one["as_of"]) == (window, listed["as_of"])
    assert one["user"] == {
        "user_id": user,
        "email": f"{user}@example.com",
        "name": "window",
        "created_at": (NOW - timedelta(days=200)).isoformat() + "Z",
    }


async def _sorted_users(data: Data) -> dict[str, str]:
    """a: old and many; b: recent and few; c: nothing; d: only MCP calls."""
    ids = {
        label: await data.user(label, NOW - timedelta(days=100 + n))
        for n, label in enumerate("abcd")
    }
    await data.memory(ids["a"], NOW - timedelta(days=20), count=3)
    await data.memory(ids["a"], NOW - timedelta(days=60), INDEXER_SOURCE, count=5)
    await data.memory(ids["b"], NOW - timedelta(days=1), count=1)
    await data.memory(ids["b"], NOW - timedelta(days=2), TURN_SOURCE)
    # The same day as b's memory: one active day, not two.
    await data.usage(ids["b"], NOW - timedelta(days=1))
    for back in (1, 2, 3):
        await data.usage(ids["d"], NOW - timedelta(days=back))
    return ids


@pytest.mark.parametrize(
    ("sort", "desc", "asc"),
    [
        ("last_memory_at", "bacd", "abcd"),  # c and d have none: last in both orders
        ("memories_added", "abcd", "cdba"),
        ("memories_total", "abcd", "cdba"),
        ("active_days", "dbac", "cabd"),
        ("created_at", "abcd", "dcba"),
    ],
)
async def test_sorting(maker, data, sort, desc, asc):
    ids = await _sorted_users(data)
    by_id = {user_id: label for label, user_id in ids.items()}
    for order, expected in (("desc", desc), ("asc", asc)):
        items = await _all_items(maker, data, sort=sort, order=order)
        assert "".join(by_id[i["user_id"]] for i in items) == expected, order
        values = [i[sort] for i in items if i[sort] is not None]
        assert values == sorted(values, reverse=order == "desc")


async def test_pages_with_equal_values_neither_repeat_nor_skip(maker, data):
    for n in range(7):
        await data.user(f"tie{n}")
    seen: list[str] = []
    while True:
        page = await _get(maker, LIST, sort="memories_total", limit=3, offset=len(seen))
        seen += [item["user_id"] for item in page["items"]]
        if not page["items"]:
            break
    assert len(seen) == len(set(seen)) == page["total"]
    assert [u for u in seen if u in data.users] == sorted(data.users)


async def test_the_number_of_statements_does_not_follow_the_page(maker, data, async_engine):
    for n in range(4):
        await data.memory(await data.user(f"q{n}"), NOW - timedelta(days=1))

    async def statements(limit: int) -> int:
        seen: list[str] = []

        def record(conn, cursor, statement, *_):
            seen.append(statement)

        event.listen(async_engine.sync_engine, "before_cursor_execute", record)
        try:
            page = await _get(maker, LIST, limit=limit)
        finally:
            event.remove(async_engine.sync_engine, "before_cursor_execute", record)
        assert len(page["items"]) == limit
        return len(seen)

    assert await statements(1) == await statements(4)


async def test_an_unknown_user(maker, data):
    async with _client(maker) as client:
        answer = await client.get(f"/api/v1/admin/users/nobody-{data.tag}/activity")
    assert answer.status_code == 404
    assert answer.json()["error"] == "RES-001"


async def test_only_an_admin_reads(maker, data):
    user = await data.user("gate")
    async with _client(maker, is_admin=False) as client:
        for url in (LIST, f"/api/v1/admin/users/{user}/activity"):
            assert (await client.get(url)).status_code == 403


@pytest.mark.parametrize(
    ("url", "params"),
    [
        (LIST, {"days": 14}),
        (LIST, {"days": 0}),
        (LIST, {"sort": "email"}),
        (LIST, {"order": "up"}),
        (LIST, {"timezone": "Asia/Edo"}),
        (LIST, {"timezone": ""}),
        (LIST, {"timezone": "UTC\u0000"}),
        (LIST, {"limit": 201}),
        (LIST, {"limit": 0}),
        (LIST, {"offset": -1}),
        (LIST, {"offset": 2**63}),
        ("/api/v1/admin/users/x/activity", {"days": 6}),
        ("/api/v1/admin/users/x/activity", {"days": 91}),
        ("/api/v1/admin/users/x/activity", {"timezone": "+09:00"}),
        ("/api/v1/admin/users/x%00/activity", {}),
    ],
)
async def test_invalid_values(maker, url, params):
    async with _client(maker) as client:
        assert (await client.get(url, params=params)).status_code == 422


async def test_any_window_length_of_one_user(maker, data):
    user = await data.user("length")
    for days in (7, 45, 90):
        assert len(await _days(maker, user, days=days)) == days
