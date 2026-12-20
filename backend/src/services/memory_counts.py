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

#3245: :func:`lane_size` counts what a context's user facts lane can return,
for ``get_context_info``.

This module is a leaf: it depends only on the memory models, two constant
modules under ``utils`` and SQLAlchemy, so ``quota_service``,
``workspace_service`` and the routes can all import it without a cycle.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, Select, and_, exists, false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from models.memory import (
    EDGE_TYPE_SUPERSEDES,
    SOURCE_TYPE_CONNECTOR,
    Memory,
    NeuralMemoryEdge,
    not_resource_owned_predicate,
    not_tool_triggered_predicate,
    not_turn_row_predicate,
    supersedes_edge_hides,
    turn_row_predicate,
)
from utils.recall_projection import RECALL_CONTENT_CHARS
from utils.user_facts_arm import MARK_SKIPPED_TYPES, USER_FACTS_TYPE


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


@dataclass(frozen=True)
class LaneSize:
    """What a context's user facts lane can return, as counts (#3245).

    ``rows`` is ``fact_rows`` plus ``marked_rows``; ``chars`` the memory text
    of those rows, each counted as ``len(summary) + min(len(content), 1500)``
    (the most content a lane row ships). ``marked_rows`` is ``None`` when the
    marked arm was not counted.
    """

    rows: int
    chars: int
    fact_rows: int
    marked_rows: int | None


def marked_arm(mark_authors: Collection[str], type_expr: Any = None) -> ColumnElement[bool]:
    """The marked arm of :func:`lane_size` for a ``memories`` row (#3068).

    A row of ``mark_authors``, not typed ``fact``, whose mark is valid for
    the text it was last embedded with and that the mark judges at all
    (``user_fact_mark.mark_counts``): not a ``time`` row, a tool guardrail,
    a connector row or a resource-owned row. ``type_expr`` stands for the
    row's type (default ``Memory.type``): the lane picker asks whether a pick
    would stay in the lane through its mark once its old type is back (#3245).
    """
    row_type = Memory.type if type_expr is None else type_expr
    return and_(
        row_type != USER_FACTS_TYPE,
        Memory.user_fact.is_(True),
        Memory.user_fact_digest == Memory.embedded_text_digest,
        Memory.user_id.in_(sorted(mark_authors)),
        # ``user_fact_mark.mark_eligible``: the rows the lane's row check
        # drops even with a valid mark.
        func.lower(func.trim(row_type)).not_in(sorted(MARK_SKIPPED_TYPES)),
        not_tool_triggered_predicate(),
        Memory.source_type != SOURCE_TYPE_CONNECTOR,
        not_resource_owned_predicate(),
    )


async def lane_size(
    db: AsyncSession,
    context_id: UUID,
    *,
    fact_authors: Collection[str] | None = None,
    mark_authors: Collection[str] | None = None,
) -> LaneSize:
    """The rows and the characters the user facts lane can return (#3245).

    One statement over the context's live rows (not soft-deleted, not carrying
    the erased-author marker, not hidden by a live ``supersedes`` edge as
    recall hides them):

    * the fact arm: rows typed ``fact``, of ``fact_authors`` only when given
      (in a private context the reader sees the creator's and linked
      accounts' rows only);
    * the marked arm, only when ``mark_authors`` is given (the caller passes
      it where the lane reads marks, ``user_facts_lane.marked_arm_authors``):
      rows of those authors, not typed ``fact``, whose mark is valid for the
      text they were last embedded with (the SQL form of
      ``services.memory_listing``) and that the mark judges at all, as the
      lane's row check reads it (``user_fact_mark.mark_counts``): not a
      ``time`` row, a tool guardrail, a connector row or a resource-owned row.
      A metadata edit that keeps the text keeps the digest, so a marked row
      later made one of those is not counted, as the lane drops it.

    Resource ownership is read with ``models.memory.resource_owned_predicate``
    (plain SQL cannot check the uuid5 ``owns_resource_point`` does): a marked
    indexer row whose ``details`` key was edited after indexing is in the lane
    but not counted here. A row still being embedded is counted.

    Args:
        db: The session to read with.
        context_id: The context whose lane is measured.
        fact_authors: The authors the fact arm is limited to, or ``None``.
        mark_authors: The authors of the marked arm, or ``None`` (not read).

    Returns:
        The counts (:class:`LaneSize`).
    """
    superseder = aliased(Memory)
    edge = aliased(NeuralMemoryEdge)
    hidden = exists().where(
        edge.edge_type == EDGE_TYPE_SUPERSEDES,
        edge.dst_id == Memory.id,
        supersedes_edge_hides(edge),
        superseder.id == edge.src_id,
        superseder.deleted_at.is_(None),
    )
    fact = Memory.type == USER_FACTS_TYPE
    if fact_authors is not None:
        fact = and_(fact, Memory.user_id.in_(sorted(fact_authors)))
    marked = marked_arm(mark_authors) if mark_authors is not None else false()
    text_chars = func.length(func.coalesce(Memory.summary, "")) + func.least(
        func.length(func.coalesce(Memory.content, "")), RECALL_CONTENT_CHARS
    )
    stmt = select(
        func.count().filter(fact),
        func.count().filter(marked),
        func.coalesce(func.sum(text_chars), 0),
    ).where(
        Memory.context_id == context_id,
        Memory.deleted_at.is_(None),
        Memory.embedding_suppressed_at.is_(None),
        or_(fact, marked),
        ~hidden,
    )
    fact_rows, marked_rows, chars = (await db.execute(stmt)).one()
    fact_rows, marked_rows = int(fact_rows or 0), int(marked_rows or 0)
    return LaneSize(
        rows=fact_rows + marked_rows,
        chars=int(chars or 0),
        fact_rows=fact_rows,
        marked_rows=marked_rows if mark_authors is not None else None,
    )
