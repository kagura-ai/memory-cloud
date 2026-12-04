"""The one definition of a workspace's memory count (#1946).

Every comparison against a plan's ``memory_limit`` — the remember quota gate
(``QuotaService.check_memory_quota``), the plan page, the workspace stats card,
the downgrade eligibility check, the capacity lock (#1941) and the resource
indexer's room (#1939) — counts the same rows: memories whose ``workspace_id``
is this workspace, that are not soft-deleted and that are not stored
conversation turns (#3091, the curated count). Stored turns have their own
count (``live_turn_count_stmt`` and its siblings).

The curated count is computed as the live total minus the live turns, in one
statement: the total stays the statement it was (on ``idx_memories_ws_ctx``,
which does not hold ``source``), and the turns are counted on the partial
index ``idx_memories_turns_live``, which is empty for a workspace that stores
no turns. One statement is one snapshot, so the two numbers cannot straddle
a commit.

Before this module the gate and the plan page counted by member ``user_id``
instead, which double-counted a member's memories from their other workspaces
(refusing ``remember`` before the limit was reached) and silently dropped rows
whose author had left the workspace.

This module is a leaf: it depends only on the ``Memory`` model and SQLAlchemy,
so ``quota_service``, ``workspace_service`` and the routes can all import it
without a cycle.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from uuid import UUID

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.memory import Memory, not_turn_row_predicate, turn_row_predicate


def _live_total_stmt(workspace_id: UUID) -> Select[int]:
    """``SELECT count(*)`` of the workspace's live rows, turns included."""
    return select(func.count(Memory.id)).where(
        Memory.workspace_id == workspace_id,
        Memory.deleted_at.is_(None),
    )


def live_turn_count_stmt(workspace_id: UUID) -> Select[int]:
    """``SELECT count(*)`` of the workspace's live stored conversation turns (#3091).

    Written as the predicate of ``idx_memories_turns_live`` so the partial
    index serves it.

    Args:
        workspace_id: The workspace whose rows are counted.

    Returns:
        A one-column count statement, not yet executed.
    """
    return (
        select(func.count())
        .select_from(Memory)
        .where(
            Memory.workspace_id == workspace_id,
            Memory.deleted_at.is_(None),
            turn_row_predicate(),
        )
    )


def _live_turns_in_context_stmt(workspace_id: UUID, context_id: UUID) -> Select[int]:
    """``SELECT count(*)`` of a context's live stored turns, on the same index."""
    return live_turn_count_stmt(workspace_id).where(Memory.context_id == context_id)


def live_memory_count_stmt(workspace_id: UUID) -> Select[int]:
    """``SELECT`` of the workspace's curated count: live memories that are not
    stored conversation turns (#3091).

    Exposed for callers that run their own scalar reads in a batch; most
    callers want :func:`count_live_memories`.

    Args:
        workspace_id: The workspace whose rows are counted.

    Returns:
        A one-column statement (``memory_count``), not yet executed.
    """
    return select(
        (
            _live_total_stmt(workspace_id).scalar_subquery()
            - live_turn_count_stmt(workspace_id).scalar_subquery()
        ).label("memory_count")
    )


async def count_live_memories(db: AsyncSession, workspace_id: UUID) -> int:
    """Number of live curated memories the workspace holds.

    This is the figure every ``memory_limit`` check compares against.

    Args:
        db: The request-scoped async session.
        workspace_id: The workspace whose rows are counted.

    Returns:
        The count, ``0`` for an empty or unknown workspace.
    """
    result = await db.execute(live_memory_count_stmt(workspace_id))
    return int(result.scalar() or 0)


async def count_live_turns(db: AsyncSession, workspace_id: UUID) -> int:
    """Number of live stored conversation turns the workspace holds (#3091).

    Args:
        db: The request-scoped async session.
        workspace_id: The workspace whose rows are counted.

    Returns:
        The count, ``0`` for an empty or unknown workspace.
    """
    result = await db.execute(live_turn_count_stmt(workspace_id))
    return int(result.scalar() or 0)


async def count_live_turns_in_context(
    db: AsyncSession, workspace_id: UUID, context_id: UUID
) -> int:
    """Number of live stored conversation turns in one context (#3091).

    Args:
        db: The request-scoped async session.
        workspace_id: The context's workspace.
        context_id: The context whose rows are counted.

    Returns:
        The count, ``0`` for an empty or unknown context.
    """
    result = await db.execute(_live_turns_in_context_stmt(workspace_id, context_id))
    return int(result.scalar() or 0)


def turns_in_context_stmt(workspace_id: UUID, context_id: UUID) -> Select[int, int]:
    """``SELECT`` of a context's live stored turns and, of those, the ones the
    user-fact mark has not judged (``user_fact IS NULL``, #3098), in one
    statement on ``idx_memories_turns_live``."""
    return (
        select(
            func.count(),
            func.count().filter(Memory.user_fact.is_(None)),
        )
        .select_from(Memory)
        .where(
            Memory.workspace_id == workspace_id,
            Memory.context_id == context_id,
            Memory.deleted_at.is_(None),
            turn_row_predicate(),
        )
    )


async def count_turns_in_context(
    db: AsyncSession, workspace_id: UUID, context_id: UUID
) -> tuple[int, int]:
    """A context's live stored turns and, of those, the ones without a verdict (#3098).

    Args:
        db: The request-scoped async session.
        workspace_id: The context's workspace.
        context_id: The context whose rows are counted.

    Returns:
        ``(live, unjudged)``; ``(0, 0)`` for an empty or unknown context.
    """
    row = (await db.execute(turns_in_context_stmt(workspace_id, context_id))).one()
    return int(row[0] or 0), int(row[1] or 0)


async def _count_among(
    db: AsyncSession, workspace_id: UUID, memory_ids: Collection[UUID], *, turns: bool
) -> tuple[int, int]:
    """The pool's live count and how many of ``memory_ids`` are live rows of it."""
    total = _live_total_stmt(workspace_id).scalar_subquery()
    live_turns = live_turn_count_stmt(workspace_id).scalar_subquery()
    pool = live_turns if turns else total - live_turns
    ids = list(memory_ids)
    if not ids:
        result = await db.execute(select(pool))
        return int(result.scalar() or 0), 0
    among = (
        select(func.count())
        .select_from(Memory)
        .where(
            Memory.workspace_id == workspace_id,
            Memory.deleted_at.is_(None),
            turn_row_predicate() if turns else not_turn_row_predicate(),
            Memory.id.in_(ids),
        )
        .scalar_subquery()
    )
    live, found = (await db.execute(select(pool, among))).one()
    return int(live or 0), int(found or 0)


async def count_live_memories_among(
    db: AsyncSession, workspace_id: UUID, memory_ids: Collection[UUID]
) -> tuple[int, int]:
    """The curated count and how many of ``memory_ids`` are live curated rows.

    One statement, so both numbers come from the same snapshot: a row in
    ``memory_ids`` that is soft-deleted, a stored turn or in another
    workspace is in neither.

    Args:
        db: The request-scoped async session.
        workspace_id: The workspace whose rows are counted.
        memory_ids: The rows to look for among the live curated ones.

    Returns:
        ``(curated count, live curated rows of memory_ids)``.
    """
    return await _count_among(db, workspace_id, memory_ids, turns=False)


async def count_live_turns_among(
    db: AsyncSession, workspace_id: UUID, memory_ids: Collection[UUID]
) -> tuple[int, int]:
    """The turn count and how many of ``memory_ids`` are live stored turns (#3091).

    The twin of :func:`count_live_memories_among` for the turn pool.

    Args:
        db: The request-scoped async session.
        workspace_id: The workspace whose rows are counted.
        memory_ids: The rows to look for among the live turns.

    Returns:
        ``(turn count, live turn rows of memory_ids)``.
    """
    return await _count_among(db, workspace_id, memory_ids, turns=True)


async def live_memory_counts_by_workspace(
    db: AsyncSession, workspace_ids: Sequence[UUID]
) -> dict[UUID, int]:
    """The curated count for many workspaces in one grouped query.

    Args:
        db: The request-scoped async session.
        workspace_ids: The workspaces to count; an empty list issues no query.

    Returns:
        ``{workspace_id: count}``. Workspaces with no live memories are absent
        (callers use ``.get(ws_id, 0)``); one whose live rows are all stored
        turns is present with 0.
    """
    if not workspace_ids:
        return {}
    result = await db.execute(
        select(
            Memory.workspace_id,
            func.count(Memory.id).filter(not_turn_row_predicate()).label("memory_count"),
        )
        .where(
            Memory.workspace_id.in_(list(workspace_ids)),
            Memory.deleted_at.is_(None),
        )
        .group_by(Memory.workspace_id)
    )
    return {row.workspace_id: int(row.memory_count) for row in result.all()}
