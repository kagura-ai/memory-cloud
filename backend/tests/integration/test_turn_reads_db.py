"""#3091: the reads leave stored conversation turns out unless asked, on Postgres.

23. ``GET /memory/list``: turn rows absent by default with and without
    ``context_id``; present with ``include_turns=true`` and with
    ``type=conversation``; ``total`` agrees with the page.
26. ``get_context_info``: ``stats.turn_memories`` and the ``store_turns``
    block (absent while off).
27. ``list`` (MCP): default, ``filters.include_turns``, ``filters.type``, a
    non-boolean value; ``changes_since`` window lane and the ``by_me`` lane:
    default and ``include_turns``.
24. The plan route: the turn count, the two quotas and ``store_turns_available``.

Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.auth import Context
from models.memory import TURN_SOURCE, Memory
from models.schemas import RememberRequest
from services import turn_store
from services.memory_listing import changes_in_session, changes_since, list_memories
from services.memory_service import MemoryService
from services.write_provenance import SessionPrincipal
from tests.integration._turn_world import TurnWorld
from utils.datetime import utcnow

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine):
    w = TurnWorld(async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False))
    try:
        yield w
    finally:
        await w.cleanup()


async def _setup(world: TurnWorld) -> tuple[str, UUID, UUID, UUID, UUID]:
    owner = await world.user()
    ws = await world.workspace(owner)
    ctx = await world.context(ws, owner)
    note = await world.memory(ctx, user_id=owner)
    turn = await world.memory(ctx, turn=True, user_id=owner)
    return owner, ws, ctx, note, turn


def _get_db(world: TurnWorld):
    async def get_db() -> AsyncIterator[AsyncSession]:
        async with world.maker() as db:
            yield db
            await db.commit()

    return get_db


@contextlib.asynccontextmanager
async def _client(world: TurnWorld, user_id: str):
    import httpx

    import api.routes.memory as memory_routes
    from api.main import app
    from db.base import get_db as orig_get_db

    for fn in {orig_get_db, memory_routes.get_db}:
        app.dependency_overrides[fn] = _get_db(world)
    principal = {"user_id": user_id, "sub": user_id, "email": f"{user_id}@example.com"}
    try:
        with patch("auth.dependencies.get_current_user", AsyncMock(return_value=principal)):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://t"
            ) as client:
                yield client
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------- 23


@pytest.mark.parametrize("with_context", [True, False])
async def test_the_rest_list(world: TurnWorld, with_context: bool) -> None:
    owner, _ws, ctx, note, turn = await _setup(world)
    base = {"context_id": str(ctx)} if with_context else {}
    async with _client(world, owner) as c:
        default = (await c.get("/api/v1/memory/list", params=base)).json()
        everything = (
            await c.get("/api/v1/memory/list", params={**base, "include_turns": "true"})
        ).json()
        typed = (await c.get("/api/v1/memory/list", params={**base, "type": "conversation"})).json()
    ids = lambda body: {m["id"] for m in body["memories"]}  # noqa: E731
    assert ids(default) == {str(note)} and default["total"] == 1
    assert ids(everything) == {str(note), str(turn)} and everything["total"] == 2
    assert ids(typed) == {str(turn)} and typed["total"] == 1


# ---------------------------------------------------------------- 27


async def _mcp(handler, args: dict, world: TurnWorld, user: str, ws: UUID) -> dict:
    with (
        patch("db.base.get_db", new=_get_db(world)),
        patch(f"{handler.__module__}._log_tool_usage", new=AsyncMock()),
    ):
        (block,) = await handler(args, user, ws)
    return json.loads(block.text)


async def test_the_mcp_list(world: TurnWorld) -> None:
    from mcp_server.tools.listing import handle_list

    owner, ws, ctx, note, turn = await _setup(world)

    async def ids(filters=None) -> set[str]:
        args = {"context_id": str(ctx)}
        if filters is not None:
            args["filters"] = filters
        body = await _mcp(handle_list, args, world, owner, ws)
        assert body["status"] == "success", body
        return {m["memory_id"] if "memory_id" in m else m["id"] for m in body["memories"]}

    assert await ids() == {str(note)}
    assert await ids({"include_turns": True}) == {str(note), str(turn)}
    assert await ids({"type": "conversation"}) == {str(turn)}
    assert await ids({"type": ["conversation", "note"]}) == {str(note), str(turn)}
    bad = await _mcp(
        handle_list,
        {"context_id": str(ctx), "filters": {"include_turns": "yes"}},
        world,
        owner,
        ws,
    )
    assert bad["error"] == "validation_error"
    unknown = await _mcp(
        handle_list, {"context_id": str(ctx), "filters": {"nope": 1}}, world, owner, ws
    )
    assert unknown["error"] == "validation_error"


async def test_the_change_window(world: TurnWorld) -> None:
    owner, _ws, ctx, note, turn = await _setup(world)
    since = utcnow() - timedelta(hours=1)
    async with world.maker() as db:
        default = await changes_since(
            db, context_id=ctx, owner_user_id=owner, since=since, until=None
        )
        everything = await changes_since(
            db, context_id=ctx, owner_user_id=owner, since=since, until=None, include_turns=True
        )
        page = await list_memories(db, context_id=ctx, owner_user_id=owner)
    assert {c.memory_id for c in default.changes} == {note}
    assert {c.memory_id for c in everything.changes} == {note, turn}
    assert [r.id for r in page.rows] == [note]


async def test_the_session_lane(world: TurnWorld) -> None:
    owner = await world.user()
    ws = await world.workspace(owner)
    ctx = await world.context(ws, owner)
    await world.execute(update(Context).where(Context.id == ctx).values(store_turns=True))
    with (
        patch.object(turn_store, "deployment_enabled", return_value=True),
        patch("services.user_fact_mark.mark_enabled", return_value=True),
        patch("services.memory_service.process_pending_embedding", new=AsyncMock()),
    ):
        async with world.maker() as db:
            turn = await MemoryService(db).remember(
                RememberRequest(
                    summary="The user asked a question.", content="t", type="conversation"
                ),
                owner,
                current_context_id=ctx,
            )
        async with world.maker() as db:
            note = await MemoryService(db).remember(
                RememberRequest(summary="A note about the release.", content="n", type="note"),
                owner,
                current_context_id=ctx,
            )
    principal = SessionPrincipal(actor_user_id=owner, agent_id=None)
    since = utcnow() - timedelta(hours=1)
    async with world.maker() as db:
        default = await changes_in_session(
            db,
            context_id=ctx,
            session_id=None,
            principal=principal,
            owner_user_id=owner,
            since=since,
            until=None,
        )
        everything = await changes_in_session(
            db,
            context_id=ctx,
            session_id=None,
            principal=principal,
            owner_user_id=owner,
            since=since,
            until=None,
            include_turns=True,
        )
    assert {c.memory_id for c in default.changes} == {note.memory_id}
    assert {c.memory_id for c in everything.changes} == {note.memory_id, turn.memory_id}


# ---------------------------------------------------------------- 26


async def test_get_context_info(world: TurnWorld) -> None:
    from mcp_server.tools.context import handle_get_context_info

    owner, ws, ctx, _note, _turn = await _setup(world)
    body = await _mcp(handle_get_context_info, {"context_id": str(ctx)}, world, owner, ws)
    assert body["stats"]["turn_memories"] == 1
    # #3098: the turn has no verdict yet.
    assert body["stats"]["turns_unjudged"] == 1
    assert "store_turns" not in body["context"]
    await world.execute(
        update(Memory)
        .where(Memory.context_id == ctx, Memory.source == TURN_SOURCE)
        .values(user_fact=False)
    )
    body = await _mcp(handle_get_context_info, {"context_id": str(ctx)}, world, owner, ws)
    assert body["stats"]["turn_memories"] == 1
    assert "turns_unjudged" not in body["stats"]
    await world.execute(update(Context).where(Context.id == ctx).values(store_turns=True))
    body = await _mcp(handle_get_context_info, {"context_id": str(ctx)}, world, owner, ws)
    assert body["context"]["store_turns"] == {
        "enabled": True,
        "send": False,
        "reason": "deployment",
        "type": "conversation",
        "retention_days": turn_store.retention_default_days(),
    }


# ---------------------------------------------------------------- 24


async def test_the_plan_route(world: TurnWorld) -> None:
    from api.routes.workspace_plan import get_workspace_plan

    owner, ws, _ctx, _note, _turn = await _setup(world)
    async with world.maker() as db:
        info = await get_workspace_plan(str(ws), {"user_id": owner}, db)
    assert info.turn_memory_count == 1
    assert info.usage["memories"] == 1
    assert info.store_turns_available is False
    assert info.quotas.turn_memory_limit > 0
    assert info.quotas.turns_per_day > 0
