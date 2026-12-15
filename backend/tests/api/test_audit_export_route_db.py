"""``GET /api/v1/audit/export`` against Postgres (#3166).

The route runs the export service on the test database: the same envelope and
the same ``audit_export_read`` row as the CLI, committed before the first
line; an empty window stores none; ``max_rows`` pages with ``next_cursor``; the
audit reader token pages operation history of one workspace; and the token is
refused by every other route it is tried on.
"""

from __future__ import annotations

import json
import random
import secrets
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from api.main import app
from auth.dependencies import get_current_user_optional
from config.settings import get_settings
from db.base import get_db
from models.auth import AuditLog
from models.operation_history import OperationHistory
from services import audit_export
from services.audit_log_catalog import AUDIT_EXPORT_READ_ACTION

pytestmark = pytest.mark.asyncio(loop_scope="session")

URL = "/api/v1/audit/export"
ADMIN_SESSION = {"user_id": "1001", "email": "admin@example.com", "role": "admin"}
ADDRESS = "seeded-person@b.example"


@pytest.fixture
def maker(async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> async_sessionmaker:
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)

    async def _get_db() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    monkeypatch.setattr(audit_export, "get_db", _get_db)
    monkeypatch.setattr(audit_export, "SETTLE_SECONDS", 0)
    app.dependency_overrides[get_db] = _get_db
    return factory


@pytest.fixture
def token(monkeypatch: pytest.MonkeyPatch) -> str:
    value = secrets.token_hex(32)
    settings = get_settings()
    monkeypatch.setattr(settings, "system_admin_mode", "session")
    monkeypatch.setattr(settings, "audit_reader_token", value)
    monkeypatch.setattr(settings, "audit_reader_token_previous", "")
    monkeypatch.setattr(settings, "audit_reader_allowed_cidrs", "")
    return value


@pytest_asyncio.fixture
async def client(maker: async_sessionmaker) -> AsyncIterator[httpx.AsyncClient]:
    async with maker() as session:
        before = int(await session.scalar(select(func.coalesce(func.max(AuditLog.id), 0))))
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            yield http
    finally:
        app.dependency_overrides.clear()
        async with maker() as session:
            await session.execute(
                delete(AuditLog).where(
                    AuditLog.action == AUDIT_EXPORT_READ_ACTION, AuditLog.id > before
                )
            )
            await session.commit()


@pytest_asyncio.fixture
async def day(maker: async_sessionmaker) -> AsyncIterator[datetime]:
    """A day in 2004 for this test's ``audit_logs`` rows; deleted afterwards."""
    start = datetime(2004, 1, 1, tzinfo=UTC) + timedelta(days=random.randrange(3000))
    yield start
    async with maker() as session:
        await session.execute(
            delete(AuditLog).where(
                AuditLog.created_at >= start.replace(tzinfo=None),
                AuditLog.created_at < (start + timedelta(days=1)).replace(tzinfo=None),
            )
        )
        await session.commit()


async def _rows(maker: async_sessionmaker, start: datetime, count: int) -> list[int]:
    async with maker() as session:
        rows = [
            AuditLog(
                user_id="user-1",
                user_email=ADDRESS,
                action="context_exported",
                resource=f"context:{uuid4()}",
                user_metadata={"workspace_id": str(uuid4()), "memory_count": 1},
                ip_address="198.51.100.9",
                user_agent="seeded-agent/1.0",
                created_at=(start + timedelta(minutes=m)).replace(tzinfo=None),
            )
            for m in range(count)
        ]
        session.add_all(rows)
        await session.commit()
        return [row.id for row in rows]


async def _reads(maker: async_sessionmaker) -> list[AuditLog]:
    async with maker() as session:
        return list(
            (
                await session.execute(
                    select(AuditLog)
                    .where(
                        AuditLog.action == AUDIT_EXPORT_READ_ACTION,
                        AuditLog.created_at
                        > (datetime.now(UTC) - timedelta(minutes=10)).replace(tzinfo=None),
                    )
                    .order_by(AuditLog.id)
                )
            )
            .scalars()
            .all()
        )


def _window(start: datetime, trail: str = "audit_logs") -> dict[str, str]:
    return {
        "trail": trail,
        "from": start.isoformat(),
        "to": (start + timedelta(days=1)).isoformat(),
    }


def _lines(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines() if line]


def _bearer(value: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {value}"}


async def test_the_reader_token_exports_rows_and_stores_one_read_first(
    client: httpx.AsyncClient,
    maker: async_sessionmaker,
    day: datetime,
    token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = await _rows(maker, day, 3)
    before = {row.id for row in await _reads(maker)}
    stream = audit_export.export_batches
    seen_at_first_batch: list[int] = []

    async def _checked(*args: Any, **kwargs: Any) -> AsyncIterator[list[dict[str, Any]]]:
        # The read row is committed (another session sees it) before any line.
        seen_at_first_batch.extend(row.id for row in await _reads(maker) if row.id not in before)
        async for batch in stream(*args, **kwargs):
            yield batch

    monkeypatch.setattr(audit_export, "export_batches", _checked)
    response = await client.get(URL, params=_window(day), headers=_bearer(token))
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/x-ndjson")
    assert response.headers["cache-control"] == "no-store"
    lines = _lines(response.text)
    events, end = lines[:-1], lines[-1]
    assert [int(event["id"]) for event in events] == ids
    assert all(event["type"] == "event" and event["cursor"] for event in events)
    assert {event["schema"] for event in events} == {"kagura-audit-event/1"}
    assert end["type"] == "end" and end["complete"] is True and end["rows"] == 3
    assert end["next_cursor"] is None
    # Identifiers only: no address, IP address or user agent.
    for seeded in (ADDRESS, "198.51.100.9", "seeded-agent"):
        assert seeded not in response.text
    [read] = [row for row in await _reads(maker) if row.id not in before]
    assert seen_at_first_batch == [read.id]
    assert read.user_id == "audit_reader:0"
    assert read.user_email == "audit_reader:0"
    assert read.resource == "audit_export:audit_logs"
    assert read.user_metadata == {
        "trail": "audit_logs",
        "workspace_id": None,
        "categories": None,
        "from": day.isoformat().replace("+00:00", "Z"),
        "to": end["window_end"],
        "cursor_given": False,
        "max_rows": audit_export.DEFAULT_MAX_ROWS,
        "via": "audit_reader",
    }


async def test_an_empty_window_answers_the_end_line_and_stores_nothing(
    client: httpx.AsyncClient, maker: async_sessionmaker, day: datetime, token: str
) -> None:
    before = len(await _reads(maker))
    response = await client.get(URL, params=_window(day), headers=_bearer(token))
    assert response.status_code == 200
    [end] = _lines(response.text)
    assert end == {
        "type": "end",
        "window_end": (day + timedelta(days=1)).isoformat().replace("+00:00", "Z"),
        "next_cursor": None,
        "complete": True,
        "rows": 0,
    }
    assert len(await _reads(maker)) == before


async def test_max_rows_pages_with_next_cursor_and_the_same_window(
    client: httpx.AsyncClient, maker: async_sessionmaker, day: datetime, token: str
) -> None:
    ids = await _rows(maker, day, 3)
    before = {row.id for row in await _reads(maker)}
    first = await client.get(URL, params={**_window(day), "max_rows": "2"}, headers=_bearer(token))
    lines = _lines(first.text)
    assert [int(line["id"]) for line in lines[:-1]] == ids[:2]
    end = lines[-1]
    assert end["complete"] is False
    assert end["next_cursor"] == lines[-2]["cursor"]
    second = await client.get(
        URL,
        params={**_window(day), "max_rows": "2", "cursor": end["next_cursor"]},
        headers=_bearer(token),
    )
    lines = _lines(second.text)
    assert [int(line["id"]) for line in lines[:-1]] == ids[2:]
    assert lines[-1]["complete"] is True
    # A resume from the last line's cursor discloses nothing and stores nothing.
    third = await client.get(
        URL,
        params={**_window(day), "cursor": lines[-2]["cursor"]},
        headers=_bearer(token),
    )
    assert _lines(third.text)[-1]["rows"] == 0
    reads = [row for row in await _reads(maker) if row.id not in before]
    assert [row.user_metadata["cursor_given"] for row in reads] == [False, True]
    assert [row.user_metadata["max_rows"] for row in reads] == [2, 2]


async def test_a_session_admin_export_is_stored_with_via_session(
    client: httpx.AsyncClient,
    maker: async_sessionmaker,
    day: datetime,
    token: str,
) -> None:
    await _rows(maker, day, 1)
    before = {row.id for row in await _reads(maker)}

    async def _admin() -> dict:
        return dict(ADMIN_SESSION)

    app.dependency_overrides[get_current_user_optional] = _admin
    response = await client.get(URL, params={**_window(day), "category": "export"})
    assert response.status_code == 200, response.text
    assert _lines(response.text)[-1]["rows"] == 1
    [read] = [row for row in await _reads(maker) if row.id not in before]
    assert read.user_id == "1001"
    assert read.user_email == "admin@example.com"
    assert read.user_metadata["via"] == "session"
    assert read.user_metadata["categories"] == ["export"]


async def test_a_failing_read_row_answers_an_error_and_no_line(
    client: httpx.AsyncClient,
    maker: async_sessionmaker,
    day: datetime,
    token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy.exc import OperationalError

    await _rows(maker, day, 1)

    async def _fail(db: AsyncSession, *args: Any, **kwargs: Any) -> None:
        raise OperationalError("COMMIT", {}, Exception("down"))

    monkeypatch.setattr(audit_export, "record_export_read", _fail)
    response = await client.get(URL, params=_window(day), headers=_bearer(token))
    assert response.status_code == 503
    assert '"type":"event"' not in response.text


async def test_the_reader_token_pages_the_operation_history_of_one_workspace(
    client: httpx.AsyncClient, maker: async_sessionmaker, token: str
) -> None:
    workspace, other = uuid4(), uuid4()
    base = datetime(2004, 6, 1, tzinfo=UTC) + timedelta(days=random.randrange(300))
    rows = [
        {
            "id": uuid4(),
            "workspace_id": ws,
            "context_private": False,
            "occurred_at": base + timedelta(minutes=m),
            "principal_kind": "session",
            "surface": "web",
            "operation": "memory.updated",
            "target_type": "memory",
            "target_id": str(uuid4()),
            "outcome": "success",
            "count": 1,
            "changed_fields": ["summary"],
        }
        for ws, m in ((workspace, 1), (other, 2), (workspace, 3))
    ]
    table = OperationHistory.__table__
    async with maker() as session:
        full = [{column.name: row.get(column.name) for column in table.columns} for row in rows]
        await session.execute(insert(table), full)
        await session.commit()
    try:
        response = await client.get(
            URL,
            params={
                "trail": "operation_history",
                "workspace_id": str(workspace),
                "from": base.isoformat(),
                "to": (base + timedelta(hours=1)).isoformat(),
                "max_rows": "1",
            },
            headers=_bearer(token),
        )
        lines = _lines(response.text)
        assert lines[0]["workspace_id"] == str(workspace)
        assert lines[-1]["complete"] is False
        nxt = await client.get(
            URL,
            params={
                "trail": "operation_history",
                "workspace_id": str(workspace),
                "from": base.isoformat(),
                "to": (base + timedelta(hours=1)).isoformat(),
                "cursor": lines[-1]["next_cursor"],
            },
            headers=_bearer(token),
        )
        more = _lines(nxt.text)
        got = [UUID(line["id"]) for line in (lines[0], *more[:-1])]
        assert got == [rows[0]["id"], rows[2]["id"]]
        assert more[-1]["complete"] is True
    finally:
        async with maker() as session:
            await session.execute(
                delete(OperationHistory).where(
                    OperationHistory.workspace_id.in_([workspace, other])
                )
            )
            await session.commit()


@pytest.mark.parametrize("mode", ["session", "service", "off"])
@pytest.mark.parametrize(
    "url",
    [
        "/api/v1/admin/audit-logs",
        "/api/v1/admin/access-events",
        "/api/v1/admin/users",
        "/api/v1/workspaces/00000000-0000-4000-8000-000000000001/operation-history",
        "/api/v1/workspaces/00000000-0000-4000-8000-000000000001/access-events",
        "/api/v1/workspaces",
        "/api/v1/contexts",
        "/api/v1/me/sign-ins",
    ],
)
async def test_the_reader_token_is_refused_on_every_other_route(
    client: httpx.AsyncClient,
    token: str,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    url: str,
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "system_admin_mode", mode)
    monkeypatch.setattr(settings, "system_admin_service_token", secrets.token_hex(32))
    monkeypatch.setattr(settings, "system_admin_service_token_previous", "")
    monkeypatch.setattr(settings, "system_admin_service_allowed_cidrs", "")
    response = await client.get(url, headers=_bearer(token))
    # A refusal (401 / 403 / 404), never an answer and never a server error.
    assert response.status_code in (401, 403, 404), (url, response.status_code, response.text)
