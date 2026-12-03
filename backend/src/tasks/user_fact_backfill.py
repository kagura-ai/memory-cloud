"""One-shot user-fact mark for memories written before it ran (#3068).

The mark (``services.user_fact_mark``) judges a memory after its embedding
run succeeded. A memory embedded before ``USER_FACT_MARK_MODE=llm`` was set,
past the daily cap, or whose call got no answer has no verdict for its text
until its next embed. This pass hands such memories of one context to
``user_fact_mark.mark_memory(..., lane="bulk")``, one at a time, newest first.

The pass only reads. Every write (the row, the vector payload, the ledger
row, the cap count) and every rule (the switches: the context's
``user_facts_lane`` on and its ``user_fact_mark`` not ``off``, #3095; the
plan gate, the row rules, the digest fence, the retries) is ``mark_memory``'s.
The bulk lane counts on the workspace's bulk daily cap
(``USER_FACT_MARK_MAX_BULK_CALLS_PER_DAY``), apart from the write-time cap.

Which memories: the context's live, embedded memories without the
erased-author marker, not typed ``fact`` or ``time``, not written by a
connector (in SQL), and for which :func:`user_fact_mark.mark_standing` says
``due`` (no verdict for the current text, decided in Python: no hash in
SQL). With ``reassert`` instead the ones that hold a valid mark (``marked``):
their vector payload is written again and nothing is judged.

Reads are bounded: a page of :data:`PAGE_ROWS` rows without text, then the
text of at most :data:`TEXT_ROWS` of them at a time, only for rows the mark
judges at all. The walk's session is committed after each read, so it holds
no transaction while ``mark_memory`` runs.

Bounded runs: ``limit`` memories handed over, the bulk cap (the run stops at
``capped``), :data:`MAX_CONSECUTIVE_FAILURES` calls in a row without an
answer and :data:`MAX_PAYLOAD_FAILURES` payload writes that failed. A run
reports the ``(created_at, id)`` of the last memory it finished with (the
``resume`` it was given when it finished none); passing it as ``resume``
continues with the next older one.

Run by hand (``python -m src.cli.user_fact_backfill``).
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Select, literal, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from models.memory import SOURCE_TYPE_CONNECTOR, Memory
from services import user_fact_mark, user_fact_mark_policy
from services.user_fact_mark import LANE_BULK, MarkStanding
from utils.datetime import to_utc_iso
from utils.logger import get_logger

logger = get_logger(__name__)

# Rows of one page read (no text is read with them).
PAGE_ROWS = 500
# Rows whose text is read at once (the bound on the texts held in memory).
TEXT_ROWS = 50
# Calls in a row that got no answer before the run stops.
MAX_CONSECUTIVE_FAILURES = 5
# Payload writes that failed in one run before it stops.
MAX_PAYLOAD_FAILURES = 3

BLOCKED_MARK_OFF = "mark_off"
BLOCKED_LANE_OFF = "lane_off"
BLOCKED_CONTEXT_OFF = "context_off"
BLOCKED_PLAN = "plan"

BLOCKED_TEXT: dict[str, str] = {
    BLOCKED_MARK_OFF: (
        "the user-fact mark is off on this deployment (USER_FACT_MARK_MODE is not 'llm', "
        "or the vector store is not Qdrant)"
    ),
    BLOCKED_LANE_OFF: "user_facts_lane is off for this context",
    # #3095: "setting": the plan line below names the plan FEATURE user_fact_mark.
    BLOCKED_CONTEXT_OFF: "this context's user_fact_mark setting is off",
    BLOCKED_PLAN: (
        "the plan of this context's workspace does not include the user_fact_mark feature "
        "(USER_FACT_MARK_REQUIRE_PLAN is on)"
    ),
}

STOPPED_CAP = "cap"
STOPPED_NO_PROVIDER = "no_provider"
STOPPED_MARK_OFF = "mark_off"
STOPPED_LANE_OFF = "lane_off"
STOPPED_CONTEXT_OFF = "context_off"
STOPPED_PLAN = "plan"
STOPPED_JUDGE_FAILING = "judge_failing"
STOPPED_VECTOR_STORE = "vector_store"
# Only in the completed event: an exception left the walk.
STOPPED_ERROR = "error"

# What a stopped run tells the operator (every reason but ``cap``, which is
# the expected end of a day's budget).
STOPPED_TEXT: dict[str, str] = {
    STOPPED_NO_PROVIDER: "no judge provider is configured for this deployment",
    STOPPED_MARK_OFF: BLOCKED_TEXT[BLOCKED_MARK_OFF],
    STOPPED_LANE_OFF: "user_facts_lane was turned off for this context",
    STOPPED_CONTEXT_OFF: "this context's user_fact_mark setting was turned off",
    STOPPED_PLAN: BLOCKED_TEXT[BLOCKED_PLAN],
    STOPPED_JUDGE_FAILING: (
        f"{MAX_CONSECUTIVE_FAILURES} judge calls in a row got no answer "
        "(see the user_fact_mark_failed lines)"
    ),
    STOPPED_VECTOR_STORE: (
        f"{MAX_PAYLOAD_FAILURES} vector payload writes failed "
        "(see the user_fact_mark_payload_failed lines)"
    ),
}

# Outcomes of ``mark_memory`` that finish a row: the tally they count on.
ROW_OUTCOMES: dict[str, str] = {
    "marked": "marked",
    "unmarked": "unmarked",
    "unusable": "unusable",
    "reasserted": "reasserted",
    "failed": "failed",
    "payload_failed": "payload_failed",
    # The row changed after it was read, or another judgement got there first.
    "gone": "skipped",
    "ineligible": "skipped",
    "judged_before": "skipped",
    "text_changed": "skipped",
}

# Outcomes every later row would end with too: the run stops on them.
RUN_STOPS: dict[str, str] = {
    "capped": STOPPED_CAP,
    "no_provider": STOPPED_NO_PROVIDER,
    "lane_off": STOPPED_LANE_OFF,
    "context_off": STOPPED_CONTEXT_OFF,
    "plan": STOPPED_PLAN,
    "off": STOPPED_MARK_OFF,
}


@dataclass
class UserFactBackfill:
    """What a run would hand over (plan) or did (apply)."""

    dry_run: bool
    reassert: bool = False
    blocked: str | None = None  # BLOCKED_* or None
    complete: bool = False  # the walk reached the end of the rows
    examined: int = 0  # rows of the page reads the walk went through
    due: int = 0  # plan: no verdict for the current text, in what was read
    marked_before: int = 0  # plan: valid marks in what was read
    planned: int = 0  # plan: work rows within ``limit``
    # apply: rows handed to ``mark_memory`` that came back with a row-level
    # outcome (the sum of the tallies below; a row the run stopped on is not
    # counted and is taken again by the next run)
    processed: int = 0
    marked: int = 0
    unmarked: int = 0
    unusable: int = 0
    reasserted: int = 0
    failed: int = 0
    payload_failed: int = 0
    skipped: int = 0
    stopped: str | None = None  # STOPPED_* or None
    # apply: ``(created_at, id)`` of the last row the run finished with (the
    # ``resume`` it was given when it finished none); pass them as ``resume``
    # to continue with the next older row.
    last_created_at: datetime | None = None
    last_id: UUID | None = None


# ------------------------------------------------------------------ reads

# The columns ``user_fact_mark.mark_eligible`` reads (through
# ``owns_resource_point`` too), and the keyset. No text.
_PAGE_COLUMNS = (
    Memory.id,
    Memory.created_at,
    Memory.type,
    Memory.details,
    Memory.source_type,
    Memory.deleted_at,
    Memory.embedding_suppressed_at,
    Memory.summary_embedding_id,
    Memory.resource_id,
    Memory.resource_doc_id,
    Memory.resource_version,
)

_TEXT_COLUMNS = (
    *_PAGE_COLUMNS,
    Memory.summary,
    Memory.content,
    Memory.user_fact,
    Memory.user_fact_digest,
)


def _base_filter(context_id: UUID) -> list[Any]:
    """Rows the write-time mark could judge, as far as SQL tells.

    It drops only rows the Python rules drop too: the tool-guardrail and
    resource-row rules and every digest comparison stay in Python.
    """
    return [
        Memory.context_id == context_id,
        Memory.deleted_at.is_(None),
        # The mark runs after a successful embed; a row not embedded yet is
        # judged by the task its embed starts.
        Memory.embedding_status == "success",
        # The erased-author marker.
        Memory.embedding_suppressed_at.is_(None),
        Memory.type.not_in(sorted(user_fact_mark.SKIPPED_TYPES)),
        Memory.source_type != SOURCE_TYPE_CONNECTOR,
    ]


def backfill_page_query(
    context_id: UUID,
    *,
    resume: tuple[datetime, UUID] | None,
    page: int = PAGE_ROWS,
) -> Select[*tuple[Any, ...]]:
    """One page of the walk, newest first, without text.

    Args:
        context_id: The context to walk.
        resume: Only rows older than this ``(created_at, id)`` (naive UTC),
            in the walk's order.
        page: At most this many rows.
    """
    clauses = _base_filter(context_id)
    if resume is not None:
        clauses.append(
            tuple_(Memory.created_at, Memory.id)
            < tuple_(
                literal(resume[0], Memory.created_at.type),
                literal(resume[1], Memory.id.type),
            )
        )
    return (
        select(*_PAGE_COLUMNS)
        .where(*clauses)
        .order_by(Memory.created_at.desc(), Memory.id.desc())
        .limit(page)
    )


def backfill_text_query(context_id: UUID, ids: list[UUID]) -> Select[*tuple[Any, ...]]:
    """The text and the mark of ``ids``, still matching the walk's filter."""
    return select(*_TEXT_COLUMNS).where(Memory.id.in_(ids), *_base_filter(context_id))


async def _walk(
    db: AsyncSession,
    context_id: UUID,
    *,
    resume: tuple[datetime, UUID] | None,
) -> AsyncIterator[tuple[Any, MarkStanding]]:
    """The rows in walk order with their standing.

    A row the mark never judges, or one missing from the text read (it changed
    since the page read), comes as ``ineligible`` without its text. The session
    is committed after each read, before any row of it is yielded.
    """
    cursor = resume
    while True:
        page = (
            await db.execute(backfill_page_query(context_id, resume=cursor, page=PAGE_ROWS))
        ).all()
        for start in range(0, len(page), TEXT_ROWS):
            chunk = page[start : start + TEXT_ROWS]
            ids = [row.id for row in chunk if user_fact_mark.mark_eligible(row)]
            texts: dict[UUID, Any] = {}
            if ids:
                texts = {
                    row.id: row
                    for row in (await db.execute(backfill_text_query(context_id, ids))).all()
                }
            # No transaction is held while a row is worked on.
            await db.commit()
            for row in chunk:
                full = texts.get(row.id)
                if full is None:
                    yield row, "ineligible"
                else:
                    yield full, user_fact_mark.mark_standing(full)
        if len(page) < PAGE_ROWS:
            return
        cursor = (page[-1].created_at, page[-1].id)


# ------------------------------------------------------------- pre-checks


async def _context_exists(db: AsyncSession, context_id: UUID) -> bool:
    from models.auth import Context

    found = await db.scalar(
        select(Context.id).where(Context.id == context_id, Context.deleted_at.is_(None))
    )
    return found is not None


async def _blocked(db: AsyncSession, context_id: UUID) -> str | None:
    """Why the mark judges nothing in this context, in the order the
    judgement checks it, or ``None``. A failed plan read raises."""
    if not user_fact_mark.mark_enabled():
        return BLOCKED_MARK_OFF
    block = await user_fact_mark.context_block(db, context_id)
    if block is not None:
        return block  # "lane_off" | "context_off": the BLOCKED_* values
    if not await user_fact_mark_policy.mark_runs_for_context(db, context_id):
        return BLOCKED_PLAN
    return None


# ------------------------------------------------------------------- run


def _work_standing(reassert: bool) -> MarkStanding:
    return "marked" if reassert else "due"


async def _plan(
    db: AsyncSession,
    context_id: UUID,
    result: UserFactBackfill,
    *,
    limit: int,
    resume: tuple[datetime, UUID] | None,
    whole_range: bool,
) -> None:
    work = _work_standing(result.reassert)
    async with contextlib.aclosing(_walk(db, context_id, resume=resume)) as rows:
        async for _row, standing in rows:
            result.examined += 1
            if standing == "due":
                result.due += 1
            elif standing == "marked":
                result.marked_before += 1
            if standing == work and result.planned < limit:
                result.planned += 1
                if not whole_range and result.planned == limit:
                    return
        result.complete = True


async def _apply(
    db: AsyncSession,
    context_id: UUID,
    result: UserFactBackfill,
    *,
    limit: int,
    resume: tuple[datetime, UUID] | None,
    session_factory: Callable[[], Any] | None,
) -> None:
    work = _work_standing(result.reassert)
    consecutive_failures = 0
    payload_failures = 0
    async with contextlib.aclosing(_walk(db, context_id, resume=resume)) as rows:
        async for row, standing in rows:
            result.examined += 1
            if standing != work:
                result.last_created_at, result.last_id = row.created_at, row.id
                continue
            if result.processed == limit:
                return
            outcome = await user_fact_mark.mark_memory(
                row.id, lane=LANE_BULK, session_factory=session_factory
            )
            if outcome in RUN_STOPS:
                # Not past this row: the next run takes it again.
                result.stopped = RUN_STOPS[outcome]
                return
            tally = ROW_OUTCOMES[outcome]
            setattr(result, tally, getattr(result, tally) + 1)
            result.processed += 1
            result.last_created_at, result.last_id = row.created_at, row.id
            consecutive_failures = consecutive_failures + 1 if outcome == "failed" else 0
            if outcome == "payload_failed":
                payload_failures += 1
            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                result.stopped = STOPPED_JUDGE_FAILING
                return
            if payload_failures >= MAX_PAYLOAD_FAILURES:
                result.stopped = STOPPED_VECTOR_STORE
                return
        result.complete = True


def _log_completed(context_id: UUID, result: UserFactBackfill, *, error: bool) -> None:
    logger.info(
        "user_fact_backfill_completed",
        context_id=str(context_id),
        reassert=result.reassert,
        blocked=result.blocked,
        examined=result.examined,
        processed=result.processed,
        marked=result.marked,
        unmarked=result.unmarked,
        unusable=result.unusable,
        reasserted=result.reasserted,
        failed=result.failed,
        payload_failed=result.payload_failed,
        skipped=result.skipped,
        complete=result.complete,
        stopped=STOPPED_ERROR if error else result.stopped,
        last_created_at=to_utc_iso(result.last_created_at),
        last_id=str(result.last_id) if result.last_id else None,
    )


async def run_user_fact_backfill(
    db: AsyncSession,
    context_id: UUID,
    *,
    dry_run: bool,
    limit: int = 200,
    resume: tuple[datetime, UUID] | None = None,
    reassert: bool = False,
    whole_range: bool = True,
    session_factory: Callable[[], Any] | None = None,
) -> UserFactBackfill:
    """Hand one context's memories without a verdict to the user-fact mark.

    Args:
        db: The walk's session; it only reads, and is committed after each
            read so it holds no transaction while a memory is judged.
        context_id: The context to walk (required: no cross-context mode).
        dry_run: Classify and count; hand nothing over, read no Redis, write
            nothing.
        limit: At most this many memories handed over (apply), or counted as
            this run's work (plan).
        resume: Continue after this ``(created_at, id)`` (naive UTC), the
            ``last_created_at`` / ``last_id`` of an earlier run.
        reassert: Hand over the memories that hold a valid mark (their payload
            is written again, no model call) instead of those without a verdict.
        whole_range: Plan only. ``True`` reads to the end of the rows;
            ``False`` stops once ``limit`` work rows are found and reads
            nothing when the context is blocked.
        session_factory: Passed to ``mark_memory`` (tests).

    Returns:
        The tally.

    Raises:
        ValueError: the context does not exist.
    """
    if not await _context_exists(db, context_id):
        raise ValueError(f"context {context_id} not found")
    result = UserFactBackfill(dry_run=dry_run, reassert=reassert)
    result.blocked = await _blocked(db, context_id)

    if dry_run:
        if result.blocked is not None and not whole_range:
            await db.commit()
            return result
        await _plan(db, context_id, result, limit=limit, resume=resume, whole_range=whole_range)
        return result

    # The cursor starts where the run starts: the row ``resume`` names was
    # finished by an earlier run, so a run that finishes no row (blocked, or
    # stopped on its first hand-over) reports the cursor it was given and
    # never one before it.
    if resume is not None:
        result.last_created_at, result.last_id = resume
    error = False
    try:
        if result.blocked is None:
            await _apply(
                db,
                context_id,
                result,
                limit=limit,
                resume=resume,
                session_factory=session_factory,
            )
        else:
            await db.commit()
    except BaseException:
        error = True
        raise
    finally:
        _log_completed(context_id, result, error=error)
    return result
