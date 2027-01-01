"""The OAuth paths without a host profile and with a listed one, on PostgreSQL (#3405).

Every path of ``_oauth_profile_pins.CASES`` answers, reads, writes and locks as
recorded there, in both states a deployment can be in. The helpers and the
literals are in that module.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text

import db.base
import db.redis
from tests.auth._host_profiles import use_profiles
from tests.integration._oauth_profile_pins import (
    CASES,
    EXPECTED,
    EXPECTED_LISTED,
    STATES,
    BothEngines,
    World,
    expected,
    oauth_world,
)

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(120)]


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine, monkeypatch) -> AsyncIterator[World]:
    async with oauth_world(async_engine, monkeypatch) as built:
        yield built


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("case", sorted(CASES))
async def test_the_path_is_as_recorded(world: World, monkeypatch, state: str, case: str) -> None:
    use_profiles(monkeypatch, *STATES[state])
    assert await CASES[case](world) == expected(state, case)


async def test_every_case_has_a_literal() -> None:
    assert set(CASES) == set(EXPECTED)
    assert set(EXPECTED_LISTED) <= set(EXPECTED)


async def test_the_recorder_sees_both_engines(world: World) -> None:
    with BothEngines(*world.engines) as recorder:
        async for session in db.base.get_db():
            await session.execute(text("SELECT 1 AS first"))
        with world.sync_factory() as session:
            session.execute(text("SELECT 2 AS second"))
        async for session in db.base.get_db():
            await session.execute(text("SELECT 3 AS third"))
    assert recorder.statements == ["SELECT 1 AS first", "SELECT 2 AS second", "SELECT 3 AS third"]


async def test_the_recorder_sees_both_redis_clients(world: World) -> None:
    world.store.commands.clear()
    world.store.get("probe")
    assert world.store.commands == [("get", "probe")]

    client = db.redis.get_redis_client()
    await client.get("probe")
    async with client.pipeline(transaction=True) as pipe:
        pipe.incr("counter")
        assert await pipe.execute() == [1]
    assert world.redis.commands == [("get", "probe"), ("incr", "counter")]
