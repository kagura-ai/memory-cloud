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
    """A context with many ordinary rows and a few turns.

    The ordinary rows are what makes the plan stable: with a handful of rows
    the planner prices the turn index and the workspace index alike and picks
    by statistics other tests left in the table.
    """
    workspace = await _workspace(db)
    context = await _context(db, workspace)
    db.add_all(
        [_memory(context) for _ in range(400)]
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

    async def test_the_count_module_statements(self, db_session: AsyncSession):
        from services.memory_counts import _live_turns_in_context_stmt, live_turn_count_stmt

        ws, ctx = await _seed_for_plans(db_session)
        assert _INDEX in await _plan(db_session, live_turn_count_stmt(ws))
        assert _INDEX in await _plan(db_session, _live_turns_in_context_stmt(ws, ctx))


async def _old_definition(db: AsyncSession, workspace_id: UUID) -> int:
    """The count before #3091, written out: live rows of the workspace."""
    return int(
        await db.scalar(
            select(func.count(Memory.id)).where(
                Memory.workspace_id == workspace_id, Memory.deleted_at.is_(None)
            )
        )
        or 0
    )


class TestCuratedCount:
    @pytest.mark.parametrize(
        ("curated", "turns", "deleted_curated", "deleted_turns"),
        [(0, 0, 0, 0), (3, 0, 0, 0), (0, 4, 0, 0), (3, 4, 0, 0), (3, 4, 2, 5)],
    )
    async def test_curated_is_total_minus_turns(
        self,
        db_session: AsyncSession,
        curated: int,
        turns: int,
        deleted_curated: int,
        deleted_turns: int,
    ):
        from services.memory_counts import count_live_memories, count_live_turns

        workspace = await _workspace(db_session)
        context = await _context(db_session, workspace)
        other = await _context(db_session, await _workspace(db_session))
        db_session.add_all(
            [_memory(context) for _ in range(curated)]
            + [_memory(context, turn=True) for _ in range(turns)]
            + [_memory(context, deleted=True) for _ in range(deleted_curated)]
            + [_memory(context, turn=True, deleted=True) for _ in range(deleted_turns)]
            # Another workspace's rows are in neither number.
            + [_memory(other), _memory(other, turn=True)]
        )
        await db_session.flush()

        assert await count_live_memories(db_session, workspace.id) == curated
        assert await count_live_turns(db_session, workspace.id) == turns

    async def test_without_turn_rows_the_count_is_the_old_definition(
        self, db_session: AsyncSession
    ):
        """(pin) No row carries the turn source: nothing changes."""
        from services.memory_counts import count_live_memories

        workspace = await _workspace(db_session)
        context = await _context(db_session, workspace)
        db_session.add_all(
            [_memory(context) for _ in range(4)]
            + [_memory(context, source="resource_ingest")]
            + [_memory(context, deleted=True)]
        )
        await db_session.flush()

        old = await _old_definition(db_session, workspace.id)
        assert old == 5
        assert await count_live_memories(db_session, workspace.id) == old

    async def test_the_statements_read_as_an_int(self, db_session: AsyncSession):
        """(pin for the curated count) Two callers run the statement with ``db.scalar``."""
        from services.memory_counts import live_memory_count_stmt, live_turn_count_stmt

        workspace = await _workspace(db_session)
        context = await _context(db_session, workspace)
        db_session.add_all([_memory(context), _memory(context), _memory(context, turn=True)])
        await db_session.flush()

        curated = await db_session.scalar(live_memory_count_stmt(workspace.id))
        turns = await db_session.scalar(live_turn_count_stmt(workspace.id))
        assert (curated, turns) == (2, 1)
        assert isinstance(curated, int) and isinstance(turns, int)


class TestCountsAmong:
    async def _seed(self, db: AsyncSession):
        workspace = await _workspace(db)
        context = await _context(db, workspace)
        other = await _context(db, await _workspace(db))
        rows = {
            "curated": _memory(context),
            "curated 2": _memory(context),
            "turn": _memory(context, turn=True),
            "turn 2": _memory(context, turn=True),
            "deleted curated": _memory(context, deleted=True),
            "deleted turn": _memory(context, turn=True, deleted=True),
            "foreign curated": _memory(other),
            "foreign turn": _memory(other, turn=True),
        }
        db.add_all(rows.values())
        await db.flush()
        return workspace.id, {name: row.id for name, row in rows.items()}

    async def test_curated_among(self, db_session: AsyncSession):
        from services.memory_counts import count_live_memories_among

        ws, ids = await self._seed(db_session)
        assert await count_live_memories_among(db_session, ws, list(ids.values())) == (2, 1 + 1)
        assert await count_live_memories_among(
            db_session, ws, [ids["turn"], ids["deleted curated"], ids["foreign curated"]]
        ) == (2, 0)
        assert await count_live_memories_among(db_session, ws, []) == (2, 0)

    async def test_turns_among(self, db_session: AsyncSession):
        from services.memory_counts import count_live_turns_among

        ws, ids = await self._seed(db_session)
        assert await count_live_turns_among(db_session, ws, list(ids.values())) == (2, 2)
        assert await count_live_turns_among(
            db_session, ws, [ids["curated"], ids["deleted turn"], ids["foreign turn"]]
        ) == (2, 0)
        assert await count_live_turns_among(db_session, ws, []) == (2, 0)


class TestCountsByWorkspace:
    async def test_turns_only_mixed_and_empty(self, db_session: AsyncSession):
        from services.memory_counts import live_memory_counts_by_workspace

        turns_only = await _context(db_session, await _workspace(db_session))
        mixed = await _context(db_session, await _workspace(db_session))
        db_session.add_all(
            [_memory(turns_only, turn=True), _memory(turns_only, turn=True)]
            + [_memory(mixed), _memory(mixed, turn=True), _memory(mixed, deleted=True)]
        )
        await db_session.flush()

        counts = await live_memory_counts_by_workspace(
            db_session, [turns_only.workspace_id, mixed.workspace_id]
        )
        assert counts == {turns_only.workspace_id: 0, mixed.workspace_id: 1}

    async def test_an_empty_list_issues_no_query(self):
        from unittest.mock import AsyncMock

        from services.memory_counts import live_memory_counts_by_workspace

        db = AsyncMock()
        assert await live_memory_counts_by_workspace(db, []) == {}
        db.execute.assert_not_called()


class TestTurnsInContext:
    async def test_counts_the_contexts_live_turns(self, db_session: AsyncSession):
        from services.memory_counts import count_live_turns_in_context

        workspace = await _workspace(db_session)
        first = await _context(db_session, workspace)
        second = await _context(db_session, workspace)
        db_session.add_all(
            [_memory(first, turn=True) for _ in range(3)]
            + [_memory(first), _memory(first, turn=True, deleted=True)]
            + [_memory(second, turn=True)]
        )
        await db_session.flush()

        assert await count_live_turns_in_context(db_session, workspace.id, first.id) == 3
        assert await count_live_turns_in_context(db_session, workspace.id, second.id) == 1
        assert await count_live_turns_in_context(db_session, uuid4(), first.id) == 0

    async def test_counts_the_contexts_live_and_unjudged_turns(self, db_session: AsyncSession):
        """#3098: ``(live, unjudged)``; deleted and curated rows are not counted."""
        from services.memory_counts import count_turns_in_context

        workspace = await _workspace(db_session)
        first = await _context(db_session, workspace)
        second = await _context(db_session, workspace)
        db_session.add_all(
            [_memory(first, turn=True) for _ in range(2)]
            + [
                _memory(first, turn=True, user_fact=False),
                _memory(first, turn=True, user_fact=True),
                _memory(first, turn=True, deleted=True),
                _memory(first),
                _memory(second, turn=True),
            ]
        )
        await db_session.flush()

        assert await count_turns_in_context(db_session, workspace.id, first.id) == (4, 2)
        assert await count_turns_in_context(db_session, workspace.id, second.id) == (1, 1)
        assert await count_turns_in_context(db_session, uuid4(), first.id) == (0, 0)
