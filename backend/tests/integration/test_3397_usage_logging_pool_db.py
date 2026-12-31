"""#3397: a request never waits for a second connection to log its usage.

The usage row used to be written while the request's own session was still
open, so once every connection of the pool was held by a request, each of them
waited for a second one until the pool timeout and its row was lost. The row
is now written after the request has given its connection back.

Requests run on a pool of two connections of their own.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI, Request
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import db.base as db_base
from api import main
from api.middleware.correlation import CorrelationMiddleware
from api.middleware.request_logger import RequestLoggingMiddleware
from api.routes import auth as auth_routes
from auth.session import SESSION_COOKIE_NAME
from config import rate_limits
from config.plan_tiers import PlanName
from db.base import get_db
from models.auth import UsageStats, User
from services import request_limits
from tests.auth._host_profiles import recording_store
from tests.auth._mfa_policy import no_policy_db, set_policy
from tests.conftest import TEST_DATABASE_URL
from utils.datetime import utcnow

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(60)]

POOL_TIMEOUT_S = 3.0

Maker = async_sessionmaker[AsyncSession]


@pytest_asyncio.fixture(loop_scope="session")
async def maker(async_engine, monkeypatch) -> AsyncIterator[Maker]:
    """The application's session factory, on a pool of two connections."""
    small = create_async_engine(
        TEST_DATABASE_URL, pool_size=2, max_overflow=0, pool_timeout=POOL_TIMEOUT_S
    )
    factory = async_sessionmaker(small, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(db_base, "async_session_factory", factory)
    yield factory
    await small.dispose()


@pytest_asyncio.fixture(loop_scope="session")
async def user_id(maker: Maker) -> AsyncIterator[str]:
    uid = f"u_{uuid4().hex[:10]}"
    async with maker() as db:
        db.add(User(user_id=uid, email=f"{uid}@example.org", role="user"))
        await db.commit()
    yield uid
    async with maker() as db:
        await db.execute(delete(UsageStats).where(UsageStats.user_id == uid))
        await db.execute(delete(User).where(User.user_id == uid))
        await db.commit()


async def _rows(maker: Maker, uid: str) -> list[UsageStats]:
    async with maker() as db:
        found = await db.scalars(select(UsageStats).where(UsageStats.user_id == uid))
        return list(found)


async def _gather(app: Any, path: str, count: int, **kwargs: Any) -> tuple[list[int], float]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://app.example.org"
    ) as client:
        started = time.monotonic()
        answers = await asyncio.gather(*(client.get(path, **kwargs) for _ in range(count)))
        return [a.status_code for a in answers], time.monotonic() - started


async def test_two_concurrent_requests_on_two_connections(maker: Maker, user_id: str) -> None:
    app = FastAPI()
    both_hold_one = asyncio.Barrier(2)

    @app.get("/api/v1/probe")
    async def probe(request: Request, db: AsyncSession = Depends(get_db)) -> dict[str, str]:
        request.state.user_id = user_id
        await db.execute(text("SELECT 1"))
        await both_hold_one.wait()
        return {}

    app.add_middleware(RequestLoggingMiddleware)
    app.add_middleware(CorrelationMiddleware)

    before = utcnow()
    statuses, elapsed = await _gather(app, "/api/v1/probe", 2)
    after = utcnow()

    assert statuses == [200, 200]
    assert elapsed < POOL_TIMEOUT_S, f"a request waited on the pool for {elapsed:.1f}s"
    rows = await _rows(maker, user_id)
    assert len(rows) == 2
    for row in rows:
        assert (row.endpoint, row.method, row.status_code) == ("/api/v1/probe", "GET", 200)
        assert row.response_time_ms is not None and row.response_time_ms >= 0
        assert before <= row.created_at <= after
        assert row.date == row.created_at.date()
        assert (row.workspace_id, row.context_id, row.api_key_id) == (None, None, None)


def _sign_in(monkeypatch, user_id: str) -> dict[str, str]:
    """A signed-in browser of ``user_id``: the request headers."""
    set_policy(monkeypatch, "off")
    no_policy_db(monkeypatch)
    manager, _redis = recording_store(monkeypatch, 3600)
    monkeypatch.setattr(main, "_session_middleware_manager", manager)
    monkeypatch.setattr(auth_routes, "_session_manager", manager)
    sid = manager.create_session(
        {
            "sub": user_id,
            "user_id": user_id,
            "email": f"{user_id}@example.org",
            "name": "A",
            "role": "user",
        },
        amr="pwd",
    )
    return {"cookie": f"{SESSION_COOKIE_NAME}={sid}"}


async def test_a_burst_of_session_requests_through_the_application(
    monkeypatch, maker: Maker, user_id: str
) -> None:
    headers = _sign_in(monkeypatch, user_id)

    statuses, elapsed = await _gather(main.app, "/api/v1/auth/accounts", 6, headers=headers)

    assert statuses == [200] * 6
    assert elapsed < POOL_TIMEOUT_S, f"a request waited on the pool for {elapsed:.1f}s"
    rows = await _rows(maker, user_id)
    assert [(r.endpoint, r.status_code) for r in rows] == [("/api/v1/auth/accounts", 200)] * 6


async def test_a_burst_over_the_request_limit_is_logged_as_answered(
    monkeypatch, maker: Maker, user_id: str
) -> None:
    """The limiter reads the plan before the route, the row is written after both."""
    headers = _sign_in(monkeypatch, user_id)
    monkeypatch.setitem(rate_limits.TIER_RATE_LIMITS, PlanName.FREE, rate_limits.RateLimitConfig(2))
    # One clock minute for the whole burst.
    now = utcnow()
    monkeypatch.setattr(request_limits, "utcnow", lambda: now)

    statuses, elapsed = await _gather(main.app, "/api/v1/auth/accounts", 6, headers=headers)

    assert sorted(statuses) == [200] * 2 + [429] * 4
    assert elapsed < POOL_TIMEOUT_S, f"a request waited on the pool for {elapsed:.1f}s"
    assert sorted(r.status_code for r in await _rows(maker, user_id)) == sorted(statuses)
