"""#3091: the stored-turn pool gate against a real database.

Two turn writes at limit minus one: the second waits for the workspace row
lock the first took and, once the first committed its row, counts it and is
refused. A curated pool that is full does not refuse a turn gate, and a full
turn pool does not refuse the memory cap.

Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.memory import TURN_SOURCE, Memory
from services.quota_service import QuotaService
from tests.integration._turn_world import TurnWorld, backend_pid, wait_blocked
from utils.exceptions import QuotaExceededError

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine):
    w = TurnWorld(async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False))
    try:
        yield w
    finally:
        await w.cleanup()


def _limits(memory_limit: int, turn_limit: int):
    effective = MagicMock(
        get_effective_quotas=AsyncMock(
            return_value={"memory_limit": memory_limit, "turn_memory_limit": turn_limit}
        )
    )
    return patch("services.quota_service.EffectiveQuotaService", return_value=effective)


async def test_two_turn_writes_at_limit_minus_one(world: TurnWorld) -> None:
    owner = await world.user()
    ws = await world.workspace(owner)
    ctx = await world.context(ws, owner)
    await world.memory(ctx, turn=True)

    with _limits(100, 2):
        async with world.maker() as first, world.maker() as second:
            assert await QuotaService(first).check_turn_quota(ws, raise_on_exceeded=True) == (
                True,
                None,
            )
            first.add(
                Memory(
                    user_id=owner,
                    workspace_id=ws,
                    context_id=ctx,
                    summary="a turn",
                    content="c",
                    type="conversation",
                    client="pytest",
                    source=TURN_SOURCE,
                )
            )
            await first.flush()

            pid = await backend_pid(second)
            waiting = asyncio.ensure_future(
                QuotaService(second).check_turn_quota(ws, raise_on_exceeded=True)
            )
            await wait_blocked(world.maker, pid)
            await first.commit()
            with pytest.raises(QuotaExceededError) as exc:
                await waiting
            await second.rollback()
    assert exc.value.details["quota_type"] == "turn_memories"
    assert (exc.value.details["current"], exc.value.details["limit"]) == (2, 2)


async def test_the_two_pools_do_not_refuse_each_other(world: TurnWorld) -> None:
    owner = await world.user()
    ws = await world.workspace(owner)
    ctx = await world.context(ws, owner)
    await world.memory(ctx)
    await world.memory(ctx, turn=True)

    # Curated pool full (1/1), turn pool has room: the turn gate passes.
    with _limits(1, 5):
        async with world.maker() as db:
            assert await QuotaService(db).check_turn_quota(ws, raise_on_exceeded=True) == (
                True,
                None,
            )
            with pytest.raises(QuotaExceededError):
                await QuotaService(db).check_memory_quota(ws, raise_on_exceeded=True)
            await db.rollback()
    # Turn pool full (1/1), curated pool has room: the memory cap passes.
    with _limits(5, 1):
        async with world.maker() as db:
            assert await QuotaService(db).check_memory_quota(ws, raise_on_exceeded=True) == (
                True,
                None,
            )
            with pytest.raises(QuotaExceededError):
                await QuotaService(db).check_turn_quota(ws, raise_on_exceeded=True)
            await db.rollback()
