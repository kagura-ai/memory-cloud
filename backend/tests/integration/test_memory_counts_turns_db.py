"""#3091: the turn-row class and the count split, against a real database.

The plans of the turn counts and of a retention-shaped scan name the partial
index ``idx_memories_turns_live`` (``enable_seqscan`` is off in the test's
transaction, so a small table does not hide the plan).

Rows are flushed, never committed: the session's rollback leaves the
database as it found it. Not executed in the local unit run (needs the DB).
"""

from __future__ import annotations

from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from models.auth import Context, Workspace
from models.memory import TURN_SOURCE, Memory, turn_row_predicate
from utils.datetime import utcnow

pytestmark = pytest.mark.asyncio

_USER = "memory-counts-turns-user"
_INDEX = "idx_memories_turns_live"


async def _workspace(db: AsyncSession) -> Workspace:
    workspace = Workspace(id=uuid4(), name=f"turns-{uuid4().hex[:8]}", owner_user_id=_USER)
    db.add(workspace)
    await db.flush()
    return workspace


async def _context(db: AsyncSession, workspace: Workspace) -> Context:
    context = Context(
        id=uuid4(),
        workspace_id=workspace.id,
        name=f"turns_{uuid4().hex[:8]}",
        display_name="Turns",
        created_by=_USER,
    )
    db.add(context)
    await db.flush()
    return context


def _memory(context: Context, *, turn: bool = False, deleted: bool = False, **fields) -> Memory:
    values = {
        "id": uuid4(),
        "user_id": _USER,
        "workspace_id": context.workspace_id,
        "context_id": context.id,
        "summary": "a summary",
        "content": "c",
        "type": "conversation" if turn else "note",
        "client": "pytest",
    }
    if turn:
        values["source"] = TURN_SOURCE
    if deleted:
        values["deleted_at"] = utcnow()
    values.update(fields)
    return Memory(**values)


async def _plan(db: AsyncSession, stmt) -> str:
    """The plan of ``stmt`` with its values inlined (test-made uuids and times)."""
    compiled = stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    await db.execute(text("SET LOCAL enable_seqscan = off"))
    conn = await db.connection()
    rows = await conn.exec_driver_sql(f"EXPLAIN {compiled}")
    return "\n".join(r[0] for r in rows.all())


async def _seed_for_plans(db: AsyncSession) -> tuple[UUID, UUID]:
    workspace = await _workspace(db)
    context = await _context(db, workspace)
    db.add_all(
        [_memory(context) for _ in range(5)]
        + [_memory(context, turn=True) for _ in range(3)]
        + [_memory(context, turn=True, deleted=True)]
    )
    await db.flush()
    await db.execute(text("ANALYZE memories"))
    return workspace.id, context.id


class TestPlansUseTheIndex:
    async def test_the_workspace_turn_count(self, db_session: AsyncSession):
        ws, _ctx = await _seed_for_plans(db_session)
        stmt = (
            select(func.count())
            .select_from(Memory)
            .where(Memory.workspace_id == ws, Memory.deleted_at.is_(None), turn_row_predicate())
        )
        assert _INDEX in await _plan(db_session, stmt)

    async def test_the_context_turn_count(self, db_session: AsyncSession):
        ws, ctx = await _seed_for_plans(db_session)
        stmt = (
            select(func.count())
            .select_from(Memory)
            .where(
                Memory.workspace_id == ws,
                Memory.context_id == ctx,
                Memory.deleted_at.is_(None),
                turn_row_predicate(),
            )
        )
        assert _INDEX in await _plan(db_session, stmt)

    async def test_a_retention_shaped_scan(self, db_session: AsyncSession):
        ws, ctx = await _seed_for_plans(db_session)
        stmt = (
            select(Memory.id)
            .where(
                Memory.workspace_id == ws,
                Memory.context_id == ctx,
                Memory.created_at < utcnow() + timedelta(days=1),
                Memory.deleted_at.is_(None),
                turn_row_predicate(),
            )
            .order_by(Memory.created_at)
            .limit(100)
        )
        assert _INDEX in await _plan(db_session, stmt)
