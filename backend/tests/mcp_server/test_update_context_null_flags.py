"""MCP ``update_context`` refuses a null for a boolean setting (#3395).

``is_public`` and ``is_locked`` are NOT NULL columns: a null was assigned and
failed at the commit, as an unexpected server error, or as a resource ID
conflict on a public context that holds one. Real PostgreSQL, through the
dispatcher: nothing before the handler stops a null.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mcp_server.tools import execute_tool_call
from models.auth import Context
from tests.integration._kind_checks import KindWorld, kind_world  # noqa: F401
from tests.integration._slot_world import SlotWorld

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(loop_scope="session")
async def slot_world(async_engine):
    world = SlotWorld(async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False))
    yield world
    await world.cleanup()


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize("flag", ["is_public", "is_locked"])
async def test_a_null_flag_is_an_invalid_argument(
    kind_world: KindWorld,  # noqa: F811
    flag: str,
    published: bool,
) -> None:
    context_id = kind_world.standard_context
    if published:
        async with kind_world.maker() as db:
            await db.execute(
                update(Context)
                .where(Context.id == context_id)
                .values(is_private=False, is_public=True, resource_id=f"null-{context_id.hex}")
            )
            await db.commit()

    async def row() -> dict:
        async with kind_world.maker() as db:
            context = await db.get(Context, context_id)
            return {c.key: getattr(context, c.key) for c in Context.__table__.columns}

    async def get_db():
        async with kind_world.maker() as db:
            yield db

    before = await row()
    with patch("db.base.get_db", new=get_db):
        with patch("mcp_server.tools.context._log_tool_usage", new=AsyncMock()):
            result = await execute_tool_call(
                "update_context",
                {"context_id": str(context_id), "display_name": "Not applied", flag: None},
                kind_world.owner,
                kind_world.standard,
            )
    assert json.loads(result[0].text) == {
        "status": "error",
        "error": "invalid_argument",
        "message": f"{flag} must be true or false, not null.",
        "argument": flag,
        "help": f"Leave {flag} out to keep its value.",
    }
    assert await row() == before
