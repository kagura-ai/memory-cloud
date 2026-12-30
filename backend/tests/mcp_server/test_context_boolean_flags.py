"""The MCP context tools refuse a value that is no boolean for a boolean setting (#3395).

``is_public`` and ``is_locked`` are NOT NULL columns. ``update_context`` assigned
what it was given: a null or a string failed at the commit, as an unexpected
server error or as a resource ID conflict, and the number 1 published a context
past the guards that look for ``true``. ``create_context`` failed in the same
way for ``is_private``. Real PostgreSQL, through the dispatcher, which turns
the strings "true" and "false" into booleans and passes everything else on.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mcp_server.tools import execute_tool_call
from models.auth import Context
from tests.integration._fixed_settings import (
    EVERY_FEATURE,
    KINDS,
    ROOM_WITHOUT_SHARED,
    Pair,
    add_pick,
    make_pair,
    stored,
)
from tests.integration._kind_checks import KindWorld, kind_world  # noqa: F401
from tests.integration._slot_world import SlotWorld

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(loop_scope="session")
async def slot_world(async_engine):
    world = SlotWorld(async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False))
    yield world
    await world.cleanup()


NO_BOOLEANS = [None, "maybe", [], {}, 0, 1, 1.0, 5]


async def call(maker: Any, tool: str, args: dict[str, Any], user_id: str, workspace_id: Any):
    async def get_db():
        async with maker() as db:
            yield db

    with (
        patch("db.base.get_db", new=get_db),
        patch("mcp_server.tools.context._log_tool_usage", new=AsyncMock()),
        patch("services.context_service.ContextService._ensure_context_collection", AsyncMock()),
    ):
        result = await execute_tool_call(tool, args, user_id, workspace_id)
    return json.loads(result[0].text)


def refusal(flag: str, help_text: str) -> dict[str, Any]:
    return {
        "status": "error",
        "error": "invalid_argument",
        "message": f"{flag} must be true or false.",
        "argument": flag,
        "help": help_text,
    }


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize("value", NO_BOOLEANS, ids=repr)
@pytest.mark.parametrize("flag", ["is_public", "is_locked"])
async def test_a_flag_that_is_no_boolean_is_an_invalid_argument(
    kind_world: KindWorld,  # noqa: F811
    flag: str,
    value: object,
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
    before = await stored(kind_world.maker, kind_world.standard)
    answer = await call(
        kind_world.maker,
        "update_context",
        {"context_id": str(context_id), "display_name": "Not applied", flag: value},
        kind_world.owner,
        kind_world.standard,
    )
    assert answer == refusal(flag, f"Leave {flag} out to keep its value.")
    assert await stored(kind_world.maker, kind_world.standard) == before


@pytest.mark.parametrize("kind", KINDS)
async def test_the_number_one_publishes_nothing(slot_world: SlotWorld, kind: str) -> None:
    """On a plan that may publish: the picks of the context stay, and so does it."""
    pair: Pair = await make_pair(slot_world, EVERY_FEATURE)
    await add_pick(pair, kind)
    before = await stored(pair.maker, pair.workspaces[kind])
    answer = await call(
        pair.maker,
        "update_context",
        {"context_id": str(pair.contexts[kind]), "is_public": 1},
        pair.owner,
        pair.workspaces[kind],
    )
    assert answer == refusal("is_public", "Leave is_public out to keep its value.")
    assert await stored(pair.maker, pair.workspaces[kind]) == before


async def test_the_flags_are_read_after_the_access_to_the_context(
    slot_world: SlotWorld,
    kind_world: KindWorld,  # noqa: F811
) -> None:
    """The answer about the context comes first, as without the flag."""
    outsider = await slot_world.user("outsider")
    context_id = str(kind_world.standard_context)
    for given, user_id, error in (
        (context_id, outsider, "context_not_found"),
        (str(uuid4()), kind_world.owner, "context_not_found"),
        ("not-a-uuid", kind_world.owner, "invalid_context_id"),
    ):
        answer = await call(
            kind_world.maker,
            "update_context",
            {"context_id": given, "is_locked": None},
            user_id,
            kind_world.standard,
        )
        assert answer["error"] == error


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("value", [v for v in NO_BOOLEANS if v is not None], ids=repr)
async def test_create_context_refuses_an_is_private_that_is_no_boolean(
    slot_world: SlotWorld, value: object, kind: str
) -> None:
    pair = await make_pair(slot_world, EVERY_FEATURE)
    before = await stored(pair.maker, pair.workspaces[kind])
    answer = await call(
        pair.maker,
        "create_context",
        {"name": "new-one", "is_private": value},
        pair.owner,
        pair.workspaces[kind],
    )
    assert answer == refusal("is_private", "Leave is_private out for a private context.")
    assert await stored(pair.maker, pair.workspaces[kind]) == before


@pytest.mark.parametrize("kind", KINDS)
async def test_create_context_reads_a_null_is_private_as_left_out(
    slot_world: SlotWorld, kind: str
) -> None:
    """A private context, on a plan without shared contexts too."""
    pair = await make_pair(slot_world, ROOM_WITHOUT_SHARED)
    answer = await call(
        pair.maker,
        "create_context",
        {"name": "new-one", "is_private": None},
        pair.owner,
        pair.workspaces[kind],
    )
    assert answer["status"] == "success", answer
    contexts = (await stored(pair.maker, pair.workspaces[kind]))["contexts"]
    assert [row["is_private"] for row in contexts] == [True, True]
