"""#3091: ``update_context(store_turns=...)`` and the block on MCP, on Postgres.

25. ``store_turns=true`` without the version: the notice reply, nothing in the
    call applied (also ``display_name``); with it: success, the block and
    ``also_changed``; false: success with the off message; ``store_turns_ack``
    alone or with ``display_name`` only: ``validation_error``, never
    ``no_changes``; the google view and an agent credential are refused;
    ``is_public=true`` on an "on" context is a conflict with ``store_turns_on``
    and the ``display_name`` of the same call is not applied; turning it on in
    the call that sets ``is_public`` or a ``resource_id`` is a conflict with
    ``store_turns_private_only`` and nothing of the call is applied.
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


async def test_the_notice_then_the_change(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    notice = await _update(
        world, owner, ws, context_id=str(ctx), store_turns=True, display_name="After"
    )
    assert notice["status"] == "notice"
    assert notice["notice_version"] == turn_store.TURN_NOTICE_VERSION == "2"
    assert "Turning this on stores" in notice["notice"]
    row = await _row(world, ctx)
    assert (row.store_turns, row.display_name) == (False, "Before")

    done = await _update(
        world,
        owner,
        ws,
        context_id=str(ctx),
        store_turns=True,
        store_turns_ack=turn_store.TURN_NOTICE_VERSION,
    )
    assert done["status"] == "success", done
    assert done["store_turns"]["enabled"] is True and done["store_turns"]["send"] is True
    assert done["also_changed"] == ["user_facts_lane"]
    assert (await _row(world, ctx)).store_turns is True

    off = await _update(world, owner, ws, context_id=str(ctx), store_turns=False)
    assert off["status"] == "success"
    assert "Stored turns stay until their retention period ends" in off["message"]
    assert "store_turns" not in off
    assert (await _row(world, ctx)).store_turns is False


@pytest.mark.parametrize("extra", [{}, {"display_name": "After"}])
async def test_an_ack_alone_is_a_validation_error(world: TurnWorld, extra) -> None:
    owner, ws, ctx = await _setup(world)
    reply = await _update(
        world,
        owner,
        ws,
        context_id=str(ctx),
        store_turns_ack=turn_store.TURN_NOTICE_VERSION,
        **extra,
    )
    assert reply["error"] == "validation_error"
    assert (await _row(world, ctx)).display_name == "Before"


async def test_the_google_view_is_refused(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    with patch("mcp_server.tools._google_profile.google_mode_active", return_value=True):
        reply = await _update(
            world,
            owner,
            ws,
            context_id=str(ctx),
            store_turns=True,
            store_turns_ack=turn_store.TURN_NOTICE_VERSION,
        )
    assert reply["error"] == "validation_error"
    assert reply["message"] == "store_turns cannot be changed on this connection."
    assert (await _row(world, ctx)).store_turns is False


async def test_an_agent_credential_is_refused(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    with patch.object(turn_store, "_agent_scope", return_value=object()):
        reply = await _update(
            world,
            owner,
            ws,
            context_id=str(ctx),
            store_turns=True,
            store_turns_ack=turn_store.TURN_NOTICE_VERSION,
        )
    assert reply["error"] == "permission_denied"
    assert (await _row(world, ctx)).store_turns is False


async def test_public_on_an_on_context_is_a_conflict(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    await _update(
        world,
        owner,
        ws,
        context_id=str(ctx),
        store_turns=True,
        store_turns_ack=turn_store.TURN_NOTICE_VERSION,
    )
    reply = await _update(
        world, owner, ws, context_id=str(ctx), is_public=True, display_name="After"
    )
    assert reply["error"] == "conflict", reply
    assert reply["reason"] == "store_turns_on"
    row = await _row(world, ctx)
    assert (row.is_public, row.display_name) == (False, "Before")


@pytest.mark.parametrize(
    "extra", [{"is_public": True}, {"resource_id": "turns-slug"}], ids=["public", "resource"]
)
async def test_turning_on_with_public_or_a_resource_id_in_one_call(world: TurnWorld, extra) -> None:
    owner, ws, ctx = await _setup(world)
    reply = await _update(
        world,
        owner,
        ws,
        context_id=str(ctx),
        store_turns=True,
        store_turns_ack=turn_store.TURN_NOTICE_VERSION,
        display_name="After",
        **extra,
    )
    assert reply["error"] == "conflict", reply
    assert reply["reason"] == "store_turns_private_only"
    row = await _row(world, ctx)
    assert (row.store_turns, row.is_public, row.resource_id, row.display_name) == (
        False,
        False,
        None,
        "Before",
    )


async def test_the_google_view_drops_the_block() -> None:
    from mcp_server.tools._google_profile import scrub_google_reply

    payload = {"status": "success", "context": {"id": "x", "store_turns": {"enabled": True}}}
    for tool in ("get_context_info", "bootstrap"):
        (out,) = scrub_google_reply(tool, [TextContent(type="text", text=json.dumps(payload))])
        assert "store_turns" not in json.loads(out.text)["context"]
