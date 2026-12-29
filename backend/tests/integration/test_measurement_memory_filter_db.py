"""``memory_id`` on ``GET /contexts/{id}/measurements``, on Postgres (#3380).

The observations stored with one memory, joined to the other filters before
paging. An id the caller cannot read in the context is an empty list, the same
whatever the reason; the ``list_measurements`` MCP tool does not take it.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from auth.agent_scope import AgentScope, set_agent_scope
from models.agent import Agent
from models.schemas import ForgetRequest
from services.agent_binding_service import AgentBindingService
from services.memory_service import MemoryService
from tests.integration._surfaces import Surfaces
from tests.integration._turn_world import TurnWorld
from tests.integration.test_measurement_parent_visibility_db import (  # noqa: F401
    T0,
    _no_vectors,
    _observe,
    _setup,
    surfaces,
    world,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

HOUR = timedelta(hours=1)
NOTHING = {"measurements": [], "count": 0, "has_more": False, "next_cursor": None}


def _url(ctx: UUID) -> str:
    return f"/api/v1/contexts/{ctx}/measurements"


async def _get(client, ctx: UUID, **params: Any) -> dict[str, Any]:
    r = await client.get(_url(ctx), params=params)
    assert r.status_code == 200, r.text
    return r.json()


async def _drain(client, ctx: UUID, **params: Any) -> list[dict[str, Any]]:
    """Every row, one page per row."""
    rows: list[dict[str, Any]] = []
    cursor: dict[str, str] = {}
    while True:
        body = await _get(client, ctx, limit=1, **params, **cursor)
        rows += body["measurements"]
        if not body["has_more"]:
            return rows
        cursor = {"cursor": body["next_cursor"]}


async def test_memory_id_lists_that_memorys_observations(
    world: TurnWorld,  # noqa: F811
    surfaces: Surfaces,  # noqa: F811
) -> None:
    owner, ws, ctx = await _setup(world)
    mine, other = await world.memory(ctx), await world.memory(ctx)
    ids = await _observe(
        world, ctx, mine, *({"value": i, "measured_at": T0 + i * HOUR} for i in range(3))
    )
    await _observe(world, ctx, other, {"value": 50}, {"value": 51, "measured_at": T0 + HOUR})
    await _observe(world, ctx, None, {"value": 90, "measured_at": T0 + HOUR})
    async with surfaces.rest(owner, ws) as client:
        body = await _get(client, ctx, memory_id=str(mine))
        assert [m["id"] for m in body["measurements"]] == [str(i) for i in reversed(ids)]
        assert {m["memory_id"] for m in body["measurements"]} == {str(mine)}
        assert await _drain(client, ctx, memory_id=str(mine)) == body["measurements"]

        first = await _get(client, ctx, memory_id=str(mine), limit=1)
        for params in ({}, {"memory_id": str(other)}):
            r = await client.get(_url(ctx), params={**params, "cursor": first["next_cursor"]})
            assert r.status_code == 422, r.text
            assert "same context and filters" in r.json()["message"]


async def test_memory_id_joins_the_other_filters(
    world: TurnWorld,  # noqa: F811
    surfaces: Surfaces,  # noqa: F811
) -> None:
    owner, ws, ctx = await _setup(world)
    mine = await world.memory(ctx, tags=["a", "b"])
    other = await world.memory(ctx, tags=["a", "c"])
    for memory, base in ((mine, 0), (other, 10)):
        await _observe(
            world,
            ctx,
            memory,
            {"value": base + 1},
            {"value": base + 2, "unit": "lb"},
            {"value": base + 3, "metric": "steps", "unit": None},
            {"value": base + 4, "measured_at": T0 + 2 * HOUR},
        )
    async with surfaces.rest(owner, ws) as client:
        for filters, expected in (
            ({"metric": "weight"}, {1, 2, 4}),
            ({"unit": "kg"}, {1, 4}),
            ({"unit_mode": "unitless"}, {3}),
            ({"start": (T0 + HOUR).isoformat()}, {4}),
            ({"end": (T0 + HOUR).isoformat(), "metric": "weight"}, {1, 2}),
            ({"tags": "a"}, {1, 2, 3, 4}),
            ({"tags": "c"}, set()),
        ):
            rows = await _drain(client, ctx, memory_id=str(mine), **filters)
            assert sorted(m["value"] for m in rows) == sorted(expected), filters


async def test_a_memory_the_caller_cannot_read_lists_nothing(
    world: TurnWorld,  # noqa: F811
    surfaces: Surfaces,  # noqa: F811
) -> None:
    owner, ws, ctx = await _setup(world)
    elsewhere_ctx = await world.context(ws, owner, is_private=False)
    private_ctx = await world.context(ws, owner, is_private=True)
    stranger = await world.user("vis-x")

    elsewhere = await world.memory(elsewhere_ctx)
    await _observe(world, elsewhere_ctx, elsewhere)
    trashed = await world.memory(ctx)
    await _observe(world, ctx, trashed, {"value": 7})
    theirs = await world.memory(private_ctx, user_id=stranger)
    await _observe(world, private_ctx, theirs)
    fact, secret = await world.memory(ctx, type="fact"), await world.memory(ctx, type="secret")
    await _observe(world, ctx, fact, {"value": 1})
    await _observe(world, ctx, secret, {"value": 2})
    async with world.maker() as db:
        agent = Agent(workspace_id=ws, name=f"vis-{uuid4().hex[:8]}", owner_user_id=owner)
        db.add(agent)
        await db.flush()
        await AgentBindingService(db).create_binding(
            agent=agent,
            context_id=ctx,
            created_by=owner,
            can_read=True,
            write_policy="direct",
            is_default=True,
            allowed_memory_types=["fact"],
        )
        await db.commit()
    scope = AgentScope(agent_id=agent.id, enforcement_mode="enforce")

    async with surfaces.rest(owner, ws) as client:

        async def read(target: UUID, memory: UUID, agent: AgentScope | None = None) -> dict:
            set_agent_scope(agent)
            try:
                return await _get(client, target, memory_id=str(memory))
            finally:
                set_agent_scope(None)

        assert (await read(ctx, trashed))["count"] == 1
        async with world.maker() as db:
            await MemoryService(db).forget(ForgetRequest(memory_id=trashed), owner)
        for target, memory, bound in (
            (ctx, uuid4(), None),  # no such memory
            (ctx, elsewhere, None),  # of another context
            (ctx, trashed, None),
            (private_ctx, theirs, None),  # another person's, in a private context
            (ctx, secret, scope),  # hidden by the agent's binding
        ):
            assert await read(target, memory, bound) == NOTHING, memory
        # Each of them holds a row somebody else, or the caller unbound, can read.
        assert (await read(elsewhere_ctx, elsewhere))["count"] == 1
        assert (await read(ctx, secret))["count"] == 1
        assert (await read(ctx, fact, scope))["count"] == 1
        async with world.maker() as db:
            await MemoryService(db).restore_forgotten(trashed, owner)
        assert [m["value"] for m in (await read(ctx, trashed))["measurements"]] == [7]


async def test_memory_id_on_an_unreadable_context_is_not_found(
    world: TurnWorld,  # noqa: F811
    surfaces: Surfaces,  # noqa: F811
) -> None:
    _owner, ws, ctx = await _setup(world)
    memory = await world.memory(ctx)
    await _observe(world, ctx, memory)
    outsider = await world.user("vis-out")
    async with surfaces.rest(outsider, ws) as client:
        for value in (str(memory), "nope"):
            r = await client.get(_url(ctx), params={"memory_id": value})
            assert r.status_code == 404, r.text


async def test_the_mcp_tool_does_not_take_it(
    world: TurnWorld,  # noqa: F811
    surfaces: Surfaces,  # noqa: F811
) -> None:
    owner, ws, ctx = await _setup(world)
    memory = await world.memory(ctx)
    body = await surfaces.mcp("list_measurements", owner, ws, ctx, memory_id=str(memory))
    assert body["error"] == "invalid_argument"
