"""#3091: ``update_context(store_turns=...)`` and the block on MCP, on Postgres.

25. #3104: ``store_turns=true`` is refused (``permission_denied`` naming the
    web setting) and nothing of the call is applied (also ``display_name``,
    ``is_public``, ``resource_id``); ``store_turns_ack`` is no argument of the
    tool any more. ``false`` turns it off with the off message, also for the
    creator whose workspace role is viewer; the google view and an agent
    credential are refused; ``is_public=true`` on an "on" context is a
    conflict with ``store_turns_on`` and the ``display_name`` of the same call
    is not applied.
26. The google view leaves the block out of a reply.

Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
import pytest_asyncio
from mcp.types import TextContent
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.auth import Context
from services import turn_store
from tests.integration._turn_world import TurnWorld

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine):
    w = TurnWorld(async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False))
    try:
        yield w
    finally:
        await w.cleanup()


@pytest.fixture(autouse=True)
def available():
    with (
        patch.object(turn_store, "deployment_enabled", return_value=True),
        patch("services.user_fact_mark.mark_enabled", return_value=True),
    ):
        yield


def _get_db(world: TurnWorld):
    async def get_db() -> AsyncIterator[AsyncSession]:
        async with world.maker() as db:
            yield db

    return get_db


async def _update(world: TurnWorld, user: str, ws: UUID, **args) -> dict:
    from mcp_server.tools.context import handle_update_context

    with (
        patch("db.base.get_db", new=_get_db(world)),
        patch("mcp_server.tools.context._log_tool_usage", new=AsyncMock()),
    ):
        (block,) = await handle_update_context(args, user, ws)
    return json.loads(block.text)


async def _setup(world: TurnWorld) -> tuple[str, UUID, UUID]:
    owner = await world.user()
    ws = await world.workspace(owner)
    ctx = await world.context(ws, owner, display_name="Before")
    return owner, ws, ctx


async def _row(world: TurnWorld, ctx: UUID) -> Context:
    async with world.maker() as db:
        row = await db.get(Context, ctx)
        assert row is not None
        return row


async def _turn_on(world: TurnWorld, ctx: UUID) -> None:
    """On, as a web session leaves it (the MCP tool cannot turn it on)."""
    from sqlalchemy import update

    await world.execute(update(Context).where(Context.id == ctx).values(store_turns=True))


@pytest.mark.parametrize(
    "extra",
    [{}, {"display_name": "After"}, {"is_public": True}, {"resource_id": "turns-slug"}],
    ids=["alone", "display_name", "public", "resource"],
)
async def test_turning_on_is_refused(world: TurnWorld, extra) -> None:
    owner, ws, ctx = await _setup(world)
    reply = await _update(world, owner, ws, context_id=str(ctx), store_turns=True, **extra)
    assert reply["error"] == "permission_denied", reply
    assert "web UI" in reply["message"]
    assert "turn it off" in reply["message"]
    row = await _row(world, ctx)
    assert (row.store_turns, row.is_public, row.resource_id, row.display_name) == (
        False,
        False,
        None,
        "Before",
    )


async def test_the_ack_is_no_argument_any_more() -> None:
    from mcp_server.tools._arg_coercion import find_unknown_arguments

    unknown = find_unknown_arguments(
        "update_context", {"context_id": "x", "store_turns": True, "store_turns_ack": "3"}
    )
    assert unknown is not None
    assert unknown["unknown_arguments"] == ["store_turns_ack"]


async def test_turning_off(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    await _turn_on(world, ctx)
    off = await _update(world, owner, ws, context_id=str(ctx), store_turns=False)
    assert off["status"] == "success", off
    assert "New conversation turns are refused from now on" in off["message"]
    assert "stay until you delete them" in off["message"]
    assert "store_turns" not in off
    assert (await _row(world, ctx)).store_turns is False


async def test_a_viewer_creator_can_turn_it_off(world: TurnWorld) -> None:
    """#3104: the person whose private context it is can always withdraw."""
    owner = await world.user()
    ws = await world.workspace(owner)
    viewer = await world.user()
    await world.member(ws, viewer, role="viewer")
    ctx = await world.context(ws, viewer, display_name="Before")
    await _turn_on(world, ctx)

    refused = await _update(world, viewer, ws, context_id=str(ctx), display_name="After")
    assert refused["error"] == "permission_denied"
    off = await _update(world, viewer, ws, context_id=str(ctx), store_turns=False)
    assert off["status"] == "success", off
    assert (await _row(world, ctx)).store_turns is False


async def test_the_google_view_is_refused(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    await _turn_on(world, ctx)
    with patch("mcp_server.tools._google_profile.google_mode_active", return_value=True):
        reply = await _update(world, owner, ws, context_id=str(ctx), store_turns=False)
    assert reply["error"] == "validation_error"
    assert reply["message"] == "store_turns cannot be changed on this connection."
    assert (await _row(world, ctx)).store_turns is True


async def test_an_agent_credential_is_refused(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    await _turn_on(world, ctx)
    with patch.object(turn_store, "_agent_scope", return_value=object()):
        reply = await _update(world, owner, ws, context_id=str(ctx), store_turns=False)
    assert reply["error"] == "permission_denied"
    assert (await _row(world, ctx)).store_turns is True


async def test_public_on_an_on_context_is_a_conflict(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    await _turn_on(world, ctx)
    reply = await _update(
        world, owner, ws, context_id=str(ctx), is_public=True, display_name="After"
    )
    assert reply["error"] == "conflict", reply
    assert reply["reason"] == "store_turns_on"
    row = await _row(world, ctx)
    assert (row.is_public, row.display_name) == (False, "Before")


async def test_the_google_view_drops_the_block() -> None:
    from mcp_server.tools._google_profile import scrub_google_reply

    payload = {"status": "success", "context": {"id": "x", "store_turns": {"enabled": True}}}
    for tool in ("get_context_info", "bootstrap"):
        (out,) = scrub_google_reply(tool, [TextContent(type="text", text=json.dumps(payload))])
        assert "store_turns" not in json.loads(out.text)["context"]
