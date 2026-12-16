"""A context's first search config load under concurrency (#3197), on Postgres.

A context with no ``context_search_configs`` row gets one from the first
recall (``ContextSearchConfigRepository.create_or_get`` via
``SearchService._get_search_config``). Concurrent first recalls each tried to
INSERT it; the losers hit the unique index, fell back to the defaults and left
their session needing a rollback, so the rest of the recall failed.

Not executed in the local unit run — needs the DB container.

These tests commit, so each deletes what it wrote.
"""

from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.auth import Context, User, Workspace
from models.config import ContextSearchConfig
from repositories.config_repository import ContextSearchConfigRepository
from services.search_service import SearchService

_WORKERS = 8

_created: list[tuple[str, UUID]] = []


@pytest.fixture(autouse=True)
async def _delete_committed_rows(db_session):
    _created.clear()
    yield
    owners = [owner for owner, _ in _created]
    workspaces = [ws_id for _, ws_id in _created]
    contexts = select(Context.id).where(Context.workspace_id.in_(workspaces))
    await db_session.rollback()
    await db_session.execute(
        delete(ContextSearchConfig).where(ContextSearchConfig.context_id.in_(contexts))
    )
    await db_session.execute(delete(Context).where(Context.workspace_id.in_(workspaces)))
    await db_session.execute(delete(Workspace).where(Workspace.id.in_(workspaces)))
    await db_session.execute(delete(User).where(User.user_id.in_(owners)))
    await db_session.commit()
    _created.clear()


async def _fresh_context(db: AsyncSession) -> UUID:
    """A committed context with no search config row."""
    owner = f"cfg3197_{uuid4().hex[:8]}"
    db.add(User(email=f"{owner}@test.example", user_id=owner, name=owner, role="user"))
    await db.flush()
    ws = Workspace(
        id=uuid4(),
        name=f"cfg3197-ws-{uuid4().hex[:8]}",
        plan_name="pro",
        owner_user_id=owner,
        daily_api_limit=5000,
        weekly_api_limit=25000,
    )
    db.add(ws)
    await db.flush()
    _created.append((owner, ws.id))
    ctx = Context(
        id=uuid4(),
        workspace_id=ws.id,
        name=f"cfg3197-ctx-{uuid4().hex[:8]}",
        created_by=owner,
        is_private=False,
    )
    db.add(ctx)
    await db.commit()
    return ctx.id


async def _config_rows(db: AsyncSession, context_id: UUID) -> int:
    result = await db.execute(
        select(func.count())
        .select_from(ContextSearchConfig)
        .where(ContextSearchConfig.context_id == context_id)
    )
    return int(result.scalar_one())


async def test_concurrent_first_loads_all_succeed_with_one_row(
    async_engine, db_session, monkeypatch
):
    context_id = await _fresh_context(db_session)
    assert await _config_rows(db_session, context_id) == 0

    # Every worker reads "no row" before any of them inserts, so the race is
    # forced rather than left to scheduling.
    barrier = asyncio.Barrier(_WORKERS)
    waited: set[int] = set()
    original = ContextSearchConfigRepository.get_by_context

    async def _get_then_wait(self, cid):
        config = await original(self, cid)
        if config is None and id(self.db) not in waited:
            waited.add(id(self.db))
            await barrier.wait()
        return config

    monkeypatch.setattr(ContextSearchConfigRepository, "get_by_context", _get_then_wait)

    maker = async_sessionmaker(async_engine, expire_on_commit=False)

    async def _first_load() -> ContextSearchConfig:
        async with maker() as session:
            config = await SearchService(session)._get_search_config(str(context_id))
            # The rest of the recall keeps using the same session.
            assert (await session.execute(text("SELECT 1"))).scalar_one() == 1
            return config

    results = await asyncio.gather(
        *(_first_load() for _ in range(_WORKERS)), return_exceptions=True
    )

    errors = [r for r in results if isinstance(r, BaseException)]
    assert not errors, errors
    # Each load got the stored row, not the in-memory fallback.
    assert all(isinstance(r, ContextSearchConfig) for r in results), results
    assert len({r.id for r in results}) == 1
    assert await _config_rows(db_session, context_id) == 1


async def test_failed_first_load_leaves_the_session_usable(db_session):
    # No such context: the insert fails on the context foreign key.
    missing = uuid4()

    config = await SearchService(db_session)._get_search_config(str(missing))

    assert not isinstance(config, ContextSearchConfig)
    assert config.fetch_factor == 5
    assert (await db_session.execute(text("SELECT 1"))).scalar_one() == 1
    assert await _config_rows(db_session, missing) == 0
