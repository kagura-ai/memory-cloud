"""#3077: the ORM runs against a schema that still has the selector columns.

The recall LLM selector is removed and ``ContextSearchConfig`` no longer maps
``llm_selector_enabled`` / ``llm_selector_enabled_at``, but this release ships
no revision that drops them: the previous release maps both, and its
search-config reads would fail between the migration and the traffic switch.
Here, on a database migrated to head:

1. both columns are still there, with the shape f06 gave them;
2. an ORM insert that does not name them succeeds (server default false,
   NULL stamp);
3. a value an earlier release stored is left as it is by a repository update.

The release that drops the columns replaces this file by the drop revision's
test.

Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import asyncio
import os
import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from config.database import to_async_database_url
from models.config import ContextSearchConfig
from models.schemas import ContextSearchConfigUpdate
from repositories.config_repository import ContextSearchConfigRepository
from tests.integration.test_alembic_migrations import (
    _DEFAULT_TEST_URL,
    _reset_alembic_state,
    _sync_engine,
    _upgrade_to,
)


def _columns(conn) -> dict[str, tuple[str, str, str | None]]:
    rows = conn.execute(
        text(
            "SELECT column_name, is_nullable, data_type, column_default "
            "FROM information_schema.columns "
            "WHERE table_name = 'context_search_configs' "
            "AND column_name IN ('llm_selector_enabled', 'llm_selector_enabled_at')"
        )
    ).all()
    return {name: (nullable, data_type, default) for name, nullable, data_type, default in rows}


def _stored(conn, context_id: uuid.UUID) -> tuple:
    return tuple(
        conn.execute(
            text(
                "SELECT llm_selector_enabled, llm_selector_enabled_at, fetch_factor "
                "FROM context_search_configs WHERE context_id = :id"
            ),
            {"id": context_id},
        ).one()
    )


async def _orm(context_id: uuid.UUID, *, update: bool) -> None:
    url = to_async_database_url(os.getenv("TEST_DATABASE_URL", _DEFAULT_TEST_URL))
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            if not update:
                session.add(
                    ContextSearchConfig(
                        context_id=context_id,
                        embedding_model="text-embedding-3-small",
                        embedding_dimensions=512,
                    )
                )
                await session.flush()
                await session.commit()
                return
            await ContextSearchConfigRepository(session).update(
                context_id,
                ContextSearchConfigUpdate(
                    semantic_weight=0.6,
                    bm25_weight=0.4,
                    fetch_factor=5,
                    use_rerank=False,
                    reranker_provider="voyage",
                    reranker_model="rerank-2",
                ),
            )
    finally:
        await engine.dispose()


def test_the_orm_leaves_the_unmapped_columns_alone() -> None:
    _reset_alembic_state()
    engine = _sync_engine()
    workspace_id = uuid.uuid4()
    context_id = uuid.uuid4()
    try:
        _upgrade_to("head")
        with engine.begin() as conn:
            columns = _columns(conn)
            assert set(columns) == {"llm_selector_enabled", "llm_selector_enabled_at"}
            nullable, data_type, default = columns["llm_selector_enabled"]
            assert (nullable, data_type) == ("NO", "boolean")
            assert default is not None and "false" in default
            assert columns["llm_selector_enabled_at"][:2] == ("YES", "timestamp with time zone")
            conn.execute(
                text(
                    "INSERT INTO workspaces (id, name, owner_user_id, plan_name) "
                    "VALUES (:id, :name, 'test-3077', 'free')"
                ),
                {"id": workspace_id, "name": f"t3077-{workspace_id.hex[:8]}"},
            )
            conn.execute(
                text(
                    "INSERT INTO contexts (id, workspace_id, name, created_by) "
                    "VALUES (:id, :ws, :name, 'test-3077')"
                ),
                {"id": context_id, "ws": workspace_id, "name": f"t3077-{context_id.hex[:8]}"},
            )

        asyncio.run(_orm(context_id, update=False))
        with engine.connect() as conn:
            assert _stored(conn, context_id)[:2] == (False, None)

        # A flag an earlier release stored stays as it is.
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE context_search_configs SET llm_selector_enabled = true "
                    "WHERE context_id = :id"
                ),
                {"id": context_id},
            )
        asyncio.run(_orm(context_id, update=True))
        with engine.connect() as conn:
            enabled, _stamp, fetch_factor = _stored(conn, context_id)
            assert (enabled, fetch_factor) == (True, 5)
    finally:
        try:
            with engine.begin() as conn:
                conn.execute(
                    text("DELETE FROM context_search_configs WHERE context_id = :id"),
                    {"id": context_id},
                )
                conn.execute(text("DELETE FROM contexts WHERE id = :id"), {"id": context_id})
                conn.execute(text("DELETE FROM workspaces WHERE id = :id"), {"id": workspace_id})
        finally:
            engine.dispose()
