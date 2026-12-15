"""#3190: MCP tool calls never wait for a second connection while holding one.

A handler holds its session until it returns. The usage row used to be written
from inside the handler on a second pooled connection, so once every
connection of the pool was held by a handler, each of them waited for a second
one that never came, until the pool timeout. The usage rows are now written by
``execute_tool_call`` after the handler has released its session.

Runs more concurrent tool calls than the pool holds (a small ``QueuePool`` of
its own) through the real dispatcher and handlers, and checks that no call
waits out the pool timeout and that every call still writes its usage row.
Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from auth.workspace_roles import WorkspaceRole
from mcp_server.tools._capacity_gate import invalidate_capacity_candidate_cache
from models.auth import Context, UsageStats, User, Workspace, WorkspaceMember
from models.memory import Memory
from tests.conftest import TEST_DATABASE_URL

pytestmark = pytest.mark.asyncio(loop_scope="session")

# Three connections in all; a call that waits this long for one fails.
POOL_SIZE = 2
MAX_OVERFLOW = 1
POOL_TIMEOUT_S = 5.0
# Four times the pool: enough for every connection to be held by a handler.
CALLS = 12


@dataclass
class World:
    factory: async_sessionmaker
    user: str
    ws: UUID
    ctx: UUID


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine) -> AsyncIterator[World]:
    """A user owning a workspace with one context of three memories, and the
    application's session factory on a small pool of its own."""
    import db.base as db_base

    tag = uuid4().hex[:8]
    user = f"pool-3190-{tag}"
    setup = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    async with setup() as s:
        s.add(User(email=f"{user}@example.test", user_id=user, name=user, role="user"))
        await s.flush()
        ws = Workspace(
            id=uuid4(),
            name=f"pool-3190-{tag}",
            plan_name="pro",
            owner_user_id=user,
            daily_api_limit=50000,
            weekly_api_limit=250000,
        )
        s.add(ws)
        await s.flush()
        ctx = Context(
            id=uuid4(), workspace_id=ws.id, name=f"c-{tag}", created_by=user, is_private=False
        )
        s.add(ctx)
        await s.flush()
        s.add(WorkspaceMember(workspace_id=ws.id, user_id=user, role=WorkspaceRole.OWNER))
        for i in range(3):
            s.add(
                Memory(
                    id=uuid4(),
                    workspace_id=ws.id,
                    context_id=ctx.id,
                    user_id=user,
                    summary=f"pool note {i}",
                    content=f"body {i}",
                    type="note",
                    scope="persistent",
                    client="test",
                    importance=0.5,
                    embedding_status="success",
                    tags=[],
                    source_type="manual",
                )
            )
        await s.execute(
            text("UPDATE users SET current_workspace_id = :ws WHERE user_id = :u"),
            {"ws": ws.id, "u": user},
        )
        await s.commit()

    small = create_async_engine(
        TEST_DATABASE_URL,
        pool_size=POOL_SIZE,
        max_overflow=MAX_OVERFLOW,
        pool_timeout=POOL_TIMEOUT_S,
    )
    factory = async_sessionmaker(small, class_=AsyncSession, expire_on_commit=False)
    previous = db_base.async_session_factory
    db_base.async_session_factory = factory
    invalidate_capacity_candidate_cache()
    try:
        with patch("mcp_server.tools._check_rate_limit", AsyncMock(return_value=(True, 0, 1000))):
            yield World(factory=factory, user=user, ws=ws.id, ctx=ctx.id)
    finally:
        db_base.async_session_factory = previous
        await small.dispose()
        invalidate_capacity_candidate_cache()
        async with setup() as s:
            for stmt in (
                delete(UsageStats).where(UsageStats.user_id == user),
                delete(Memory).where(Memory.workspace_id == ws.id),
                text("UPDATE users SET current_workspace_id = NULL WHERE user_id = :u").bindparams(
                    u=user
                ),
                delete(Workspace).where(Workspace.id == ws.id),
                delete(User).where(User.user_id == user),
            ):
                await s.execute(stmt)
                await s.commit()


async def _call(tool: str, args: dict[str, Any], w: World) -> dict[str, Any]:
    from mcp_server.tools import execute_tool_call

    result = await execute_tool_call(tool, args, w.user, w.ws)
    return json.loads(result[0].text)


async def _usage_rows(w: World, endpoint: str) -> int:
    async with w.factory() as s:
        return int(
            (
                await s.execute(
                    select(func.count())
                    .select_from(UsageStats)
                    .where(UsageStats.user_id == w.user, UsageStats.endpoint == endpoint)
                )
            ).scalar_one()
        )


async def test_more_concurrent_calls_than_the_pool_holds(world: World) -> None:
    """Twelve concurrent calls on three connections: none waits out the pool
    timeout, every one succeeds and every one writes its usage row."""
    before_list = await _usage_rows(world, "mcp:list")
    before_contexts = await _usage_rows(world, "mcp:list_contexts")

    calls = [
        _call("list", {"context_id": str(world.ctx)}, world)
        if i % 2 == 0
        else _call("list_contexts", {}, world)
        for i in range(CALLS)
    ]
    started = time.monotonic()
    bodies = await asyncio.wait_for(asyncio.gather(*calls), timeout=4 * POOL_TIMEOUT_S)
    elapsed = time.monotonic() - started

    assert all(body.get("status") == "success" for body in bodies), bodies
    lists = [b for i, b in enumerate(bodies) if i % 2 == 0]
    assert all(b["count"] == 3 for b in lists), lists
    # A call that waited for a connection it could not get took the whole
    # pool timeout; twelve short reads on three connections take far less.
    assert elapsed < POOL_TIMEOUT_S, f"calls waited on the pool for {elapsed:.1f}s"
    assert await _usage_rows(world, "mcp:list") - before_list == CALLS // 2
    assert await _usage_rows(world, "mcp:list_contexts") - before_contexts == CALLS // 2


async def test_usage_row_written_when_the_handler_raises(world: World) -> None:
    """A handler that logs its usage and then fails: the row is still written
    after the call (the dispatcher turns the failure into an error reply)."""
    from mcp_server.tools import _helpers

    before = await _usage_rows(world, "mcp:list")

    real = _helpers._log_tool_usage

    async def log_then_fail(*args: Any, **kwargs: Any) -> None:
        await real(*args, **kwargs)
        raise RuntimeError("handler failure after logging")

    with patch("mcp_server.tools.listing._log_tool_usage", new=log_then_fail):
        body = await _call("list", {"context_id": str(world.ctx)}, world)

    assert body.get("status") != "success", body
    assert await _usage_rows(world, "mcp:list") - before == 1


async def test_concurrent_session_starts(world: World) -> None:
    """``bootstrap`` reads the plan headroom and the service notices, and
    claims the notices, in sessions of their own: it ends its own read
    transaction first, so twelve concurrent session starts on three
    connections never wait out the pool timeout."""
    before = await _usage_rows(world, "mcp:bootstrap")

    started = time.monotonic()
    bodies = await asyncio.wait_for(
        asyncio.gather(
            *(_call("bootstrap", {"context_id": str(world.ctx)}, world) for _ in range(CALLS))
        ),
        timeout=4 * POOL_TIMEOUT_S,
    )
    elapsed = time.monotonic() - started

    assert all(body.get("status") == "success" for body in bodies), bodies
    assert all(body.get("context_id") == str(world.ctx) for body in bodies), bodies[0]
    assert elapsed < POOL_TIMEOUT_S, f"calls waited on the pool for {elapsed:.1f}s"
    assert await _usage_rows(world, "mcp:bootstrap") - before == CALLS
