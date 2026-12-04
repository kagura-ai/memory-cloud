"""Retention of stored conversation turns (#3091).

A daily job (``tasks.turn_retention_tasks``) removes stored turns
(``models.memory.turn_row_predicate``) older than their context's retention
period: ``contexts.turn_retention_days``, else ``TURN_RETENTION_DAYS``. Age is
``created_at``.

Scope: every live context whose ``store_turns`` setting was ever changed
(``store_turns_changed_at IS NOT NULL``), whether it is on or off now and
whatever the deployment switch says. Turn rows exist only in such contexts.

Kept (:func:`removable_predicate`): a row the user-fact mark marked
(``user_fact IS TRUE``), a pinned row, a guardrail, a Time Memory, and a row
with an edge, in either direction, that is declared or of type
``supersedes``. A row the mark has not judged yet is removed like an unmarked
one and counted apart (``expired_unjudged``).

Removal is a soft delete with ``deleted_by = DELETED_BY_TURN_RETENTION``: a
lane of its own, erased by the daily tombstone cleanup after
``TURN_TOMBSTONE_GRACE_DAYS`` or the shorter general window
(``tasks.neural_tasks``), in neither Sleep purge window. In the same transaction the rows' edges are deleted and their points
queued for deletion; after the commit the points are deleted the way
``forget`` deletes them. One operation history event per committed chunk.

Bounds: chunks of :data:`CHUNK` rows, one transaction each, oldest first; a
wall-clock budget of :data:`RUN_BUDGET_SECONDS` for the whole run. What is left
goes the next day.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, and_, exists, not_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.auth import Context
from models.memory import (
    DELETED_BY_TURN_RETENTION,
    EDGE_ORIGIN_DECLARED,
    EDGE_TYPE_SUPERSEDES,
    MEMORY_TYPE_TIME,
    Memory,
    NeuralMemoryEdge,
    not_pinned_predicate,
    not_tool_triggered_predicate,
    turn_row_predicate,
)
from utils.datetime import to_utc_iso, utcnow
from utils.logger import get_logger

logger = get_logger(__name__)

#: Rows removed per transaction.
CHUNK = 500
#: Wall-clock budget of one run (seconds); the rest goes the next day.
RUN_BUDGET_SECONDS = 900


@dataclass
class TurnRetentionResult:
    """What one run did (integer counts, the job-run recorder's rule).

    Attributes:
        contexts: Contexts in scope that the run visited.
        expired: Stored turns removed.
        expired_unjudged: Of those, rows the user-fact mark had not judged.
        truncated: 1 when the run stopped at its budget with work left.
    """

    contexts: int = 0
    expired: int = 0
    expired_unjudged: int = 0
    truncated: int = 0


def _keeping_edge(endpoint: Any) -> ColumnElement[bool]:
    """An edge at the row (``endpoint`` = ``src_id`` or ``dst_id``) that keeps it.

    Matches ``(workspace_id, context_id, <endpoint>)`` so it uses
    ``idx_edges_ws_ctx_src`` / ``idx_edges_ws_ctx_dst``.
    """
    return exists().where(
        NeuralMemoryEdge.workspace_id == Memory.workspace_id,
        NeuralMemoryEdge.context_id == Memory.context_id,
        endpoint == Memory.id,
        or_(
            NeuralMemoryEdge.origin == EDGE_ORIGIN_DECLARED,
            NeuralMemoryEdge.edge_type == EDGE_TYPE_SUPERSEDES,
        ),
    )


def removable_predicate() -> ColumnElement[bool]:
    """A live stored turn that nothing keeps (age is the caller's condition).

    Kept: the mark (``user_fact IS TRUE``; a mark gone stale after an edit
    still keeps the row until it is judged again), pinned, a guardrail, type
    ``time``, a declared or ``supersedes`` edge in either direction. Hebbian
    and other semantic edges do not keep a row.
    """
    return and_(
        turn_row_predicate(),
        Memory.deleted_at.is_(None),
        Memory.user_fact.is_not(True),
        not_pinned_predicate(),
        not_tool_triggered_predicate(),
        Memory.type != MEMORY_TYPE_TIME,
        not_(_keeping_edge(NeuralMemoryEdge.src_id)),
        not_(_keeping_edge(NeuralMemoryEdge.dst_id)),
    )


def expire_chunk_stmt(
    *, workspace_id: UUID, context_id: UUID, cutoff: datetime, deleted_at: datetime
) -> Any:
    """The UPDATE that removes one chunk, oldest first.

    The candidates are a materialized CTE that locks its rows ``FOR UPDATE
    SKIP LOCKED`` (a row another transaction holds, such as the mark writing
    its verdict, is left for the next run). Materialized, so it runs once: as
    an ``IN`` subquery the planner may rescan it, and each rescan of a
    ``SKIP LOCKED ... LIMIT`` returns other rows. The UPDATE's WHERE evaluates
    :func:`removable_predicate` again on the locked row, so a row marked or
    pinned in between survives. ``updated_at`` is not touched.

    ``deleted_at`` is the chunk's own time, not the run's start: a run commits
    chunks for minutes, and a removal stamped earlier than its commit could
    fall before an ``until`` that ``changes_since`` already handed out.
    """
    candidates = (
        select(Memory.id)
        .where(
            Memory.workspace_id == workspace_id,
            Memory.context_id == context_id,
            Memory.created_at < cutoff,
            removable_predicate(),
        )
        .order_by(Memory.created_at)
        .limit(CHUNK)
        .with_for_update(skip_locked=True)
        .cte("expiring")
        .prefix_with("MATERIALIZED")
    )
    return (
        update(Memory)
        .where(Memory.id == candidates.c.id, removable_predicate())
        .values(deleted_at=deleted_at, deleted_by=DELETED_BY_TURN_RETENTION)
        .returning(Memory.id, Memory.summary_embedding_id, Memory.user_fact)
        .execution_options(synchronize_session=False)
    )


async def run_turn_retention(
    db: AsyncSession,
    *,
    now: datetime,
    deadline: float | None = None,
) -> TurnRetentionResult:
    """Remove the expired stored turns of every context in scope.

    Args:
        db: The session the run commits in (one transaction per chunk).
        now: The run's start (naive UTC); the cutoffs and the event keys.
            Each chunk stamps ``deleted_at`` and its event with its own time.
        deadline: ``time.monotonic()`` value after which no chunk starts
            (default: :data:`RUN_BUDGET_SECONDS` from now). Tests pin it.

    Returns:
        The run's counts.
    """
    from services import turn_store

    if deadline is None:
        deadline = time.monotonic() + RUN_BUDGET_SECONDS
    result = TurnRetentionResult()
    default_days = turn_store.retention_default_days()
    rows = (
        await db.execute(
            select(Context.id, Context.workspace_id, Context.turn_retention_days)
            .where(Context.store_turns_changed_at.is_not(None), Context.deleted_at.is_(None))
            .order_by(Context.id)
        )
    ).all()
    await db.commit()
    for row in rows:
        # The first context always gets one chunk, so a run makes progress.
        if result.contexts and time.monotonic() >= deadline:
            result.truncated = 1
            break
        result.contexts += 1
        days = int(row.turn_retention_days) if row.turn_retention_days is not None else default_days
        try:
            more = await _expire_context(
                db,
                context_id=row.id,
                workspace_id=row.workspace_id,
                retention_days=days,
                now=now,
                deadline=deadline,
                result=result,
            )
        except Exception as exc:
            await db.rollback()
            logger.warning(
                "turn_retention_context_failed",
                context_id=str(row.id),
                workspace_id=str(row.workspace_id),
                error_class=type(exc).__name__,
            )
            continue
        if more:
            result.truncated = 1
            break
    logger.info(
        "turn_retention_run_done",
        contexts=result.contexts,
        expired=result.expired,
        expired_unjudged=result.expired_unjudged,
        truncated=result.truncated,
    )
    return result


async def _expire_context(
    db: AsyncSession,
    *,
    context_id: UUID,
    workspace_id: UUID,
    retention_days: int,
    now: datetime,
    deadline: float,
    result: TurnRetentionResult,
) -> bool:
    """Remove one context's expired turns, chunk by chunk.

    Returns True when the deadline stopped it after a full chunk (work may
    be left). A chunk shorter than :data:`CHUNK` ends the context for this
    run, whatever made it short (``SKIP LOCKED`` does not say whether rows
    were skipped; a skipped row is taken by the next run).
    """
    from repositories.neural_edge import NeuralEdgeRepository
    from services.memory_service import MemoryService
    from services.operation_history_writer import record_operation

    started = time.monotonic()
    cutoff = now - timedelta(days=retention_days)
    run_key = to_utc_iso(now)
    expired = unjudged = 0
    chunk_number = 0
    stopped_by_deadline = False
    service = MemoryService(db)
    while True:
        chunk_number += 1
        stamp = utcnow()
        removed = (
            await db.execute(
                expire_chunk_stmt(
                    workspace_id=workspace_id,
                    context_id=context_id,
                    cutoff=cutoff,
                    deleted_at=stamp,
                )
            )
        ).all()
        entries: list[tuple[UUID, UUID, str]] = []
        if removed:
            ids = [r.id for r in removed]
            await NeuralEdgeRepository(db).delete_nodes_edges_any_user(
                node_ids=ids, workspace_id=str(workspace_id), context_id=str(context_id)
            )
            entries = await service._queue_forgotten_points(
                [(r.id, r.summary_embedding_id or r.id, context_id) for r in removed]
            )
            record_operation(
                db,
                operation="memory.deleted",
                actor_user_id=None,
                surface="system",
                workspace_id=workspace_id,
                context_id=context_id,
                count=len(removed),
                at=stamp,
                event_key=f"turn-retention:{context_id}:{run_key}:{chunk_number}",
            )
        await db.commit()
        if entries:
            await service.delete_forgotten_points(entries)
        count = len(removed)
        chunk_unjudged = sum(1 for r in removed if r.user_fact is None)
        expired += count
        unjudged += chunk_unjudged
        result.expired += count
        result.expired_unjudged += chunk_unjudged
        if count < CHUNK:
            break
        if time.monotonic() >= deadline:
            stopped_by_deadline = True
            break
    if expired:
        logger.info(
            "turn_retention_context_done",
            context_id=str(context_id),
            workspace_id=str(workspace_id),
            expired=expired,
            expired_unjudged=unjudged,
            retention_days=retention_days,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
    return stopped_by_deadline
