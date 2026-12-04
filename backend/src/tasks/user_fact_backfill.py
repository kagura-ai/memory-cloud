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

Turns mode (#3098, ``turns=TurnWalk(...)``): only the context's live stored
conversation turns (``models.memory.turn_row_predicate``) that have no verdict
at all (``user_fact IS NULL``) and were created before ``created_before``,
oldest first; the cursor then names the newest row finished and a resumed run
continues with the next newer one. The scheduled catch-up
(:func:`run_turn_mark_catch_up`, daily, ``tasks.turn_mark_catch_up_tasks``)
runs it in steps of :data:`CATCH_UP_STEP` rows over every context that holds
such turns, round-robin, on the bulk cap. The command has no turns mode.
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import Select, func, literal, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from models.memory import SOURCE_TYPE_CONNECTOR, Memory, turn_row_predicate
from services import user_fact_mark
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
BLOCKED_WORKSPACE_DELETED = "workspace_deleted"
BLOCKED_LANE_OFF = "lane_off"
BLOCKED_CONTEXT_OFF = "context_off"
BLOCKED_PLAN = "plan"

BLOCKED_TEXT: dict[str, str] = {
    BLOCKED_MARK_OFF: (
        "the user-fact mark is off on this deployment (USER_FACT_MARK_MODE is not 'llm', "
        "or the vector store is not Qdrant)"
    ),
    BLOCKED_WORKSPACE_DELETED: "this context's workspace was deleted",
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


@dataclass(frozen=True)
class TurnWalk:
    """The turns mode of a run (#3098): the context's workspace (every query on
    the turn rows names it, for ``idx_memories_turns_live``) and the age floor:
    only rows created before ``created_before`` (naive UTC)."""

    workspace_id: UUID
    created_before: datetime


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


def _base_filter(context_id: UUID, turns: TurnWalk | None = None) -> list[Any]:
    """Rows the write-time mark could judge, as far as SQL tells.

    It drops only rows the Python rules drop too: the tool-guardrail and
    resource-row rules and every digest comparison stay in Python. With
    ``turns``, only stored turns with no verdict, older than its floor.
    """
    clauses = [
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
    if turns is not None:
        clauses += [
            Memory.workspace_id == turns.workspace_id,
            turn_row_predicate(),
            Memory.user_fact.is_(None),
            Memory.created_at < turns.created_before,
        ]
    return clauses


def backfill_page_query(
    context_id: UUID,
    *,
    resume: tuple[datetime, UUID] | None,
    page: int = PAGE_ROWS,
    turns: TurnWalk | None = None,
) -> Select[*tuple[Any, ...]]:
    """One page of the walk, newest first (turns mode: oldest first), without text.

    Args:
        context_id: The context to walk.
        resume: Only rows after this ``(created_at, id)`` (naive UTC) in the
            walk's order: older ones, or newer ones in turns mode.
        page: At most this many rows.
        turns: The turns mode (#3098), or ``None``.
    """
    clauses = _base_filter(context_id, turns)
    key = tuple_(Memory.created_at, Memory.id)
    if resume is not None:
        bound = tuple_(
            literal(resume[0], Memory.created_at.type),
            literal(resume[1], Memory.id.type),
        )
        clauses.append(key > bound if turns is not None else key < bound)
    order = (
        (Memory.created_at.asc(), Memory.id.asc())
        if turns is not None
        else (Memory.created_at.desc(), Memory.id.desc())
    )
    return select(*_PAGE_COLUMNS).where(*clauses).order_by(*order).limit(page)


def backfill_text_query(
    context_id: UUID, ids: list[UUID], turns: TurnWalk | None = None
) -> Select[*tuple[Any, ...]]:
    """The text and the mark of ``ids``, still matching the walk's filter."""
    return select(*_TEXT_COLUMNS).where(Memory.id.in_(ids), *_base_filter(context_id, turns))


async def _walk(
    db: AsyncSession,
    context_id: UUID,
    *,
    resume: tuple[datetime, UUID] | None,
    turns: TurnWalk | None = None,
) -> AsyncIterator[tuple[Any, MarkStanding]]:
    """The rows in walk order with their standing.

    A row the mark never judges, or one missing from the text read (it changed
    since the page read), comes as ``ineligible`` without its text. The session
    is committed after each read, before any row of it is yielded.
    """
    # The turns arguments are passed only in turns mode.
    page_kw: dict[str, Any] = {"turns": turns} if turns is not None else {}
    text_args: tuple[Any, ...] = (turns,) if turns is not None else ()
    cursor = resume
    while True:
        page = (
            await db.execute(
                backfill_page_query(context_id, resume=cursor, page=PAGE_ROWS, **page_kw)
            )
        ).all()
        for start in range(0, len(page), TEXT_ROWS):
            chunk = page[start : start + TEXT_ROWS]
            ids = [row.id for row in chunk if user_fact_mark.mark_eligible(row)]
            texts: dict[UUID, Any] = {}
            if ids:
                texts = {
                    row.id: row
                    for row in (
                        await db.execute(backfill_text_query(context_id, ids, *text_args))
                    ).all()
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
    """Why the mark judges nothing in this context, or ``None``. A failed
    read raises.

    ``user_fact_mark.mark_blocker_for_context``: its values are the
    ``BLOCKED_*`` strings."""
    return await user_fact_mark.mark_blocker_for_context(db, context_id)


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
    turns: TurnWalk | None = None,
) -> None:
    work = _work_standing(result.reassert)
    consecutive_failures = 0
    payload_failures = 0
    async with contextlib.aclosing(_walk(db, context_id, resume=resume, turns=turns)) as rows:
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
    turns: TurnWalk | None = None,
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
        turns: The turns mode (#3098, apply only): the context's stored turns
            with no verdict, older than its floor, oldest first; ``resume``
            then continues with the next newer row.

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
        if turns is not None:
            raise ValueError("the turns mode has no plan")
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
                turns=turns,
            )
        else:
            await db.commit()
    except BaseException:
        error = True
        raise
    finally:
        _log_completed(context_id, result, error=error)
    return result


# ------------------------------------------------- the catch-up of turns (#3098)

#: Rows handed over per visit of a context (one ``run_user_fact_backfill`` step).
CATCH_UP_STEP = 50
#: Wall-clock budget of one catch-up run (seconds), checked between steps.
CATCH_UP_RUN_BUDGET_SECONDS = 2400
#: Only turns at least this old are picked: a fresh turn's own judgement after
#: its embed may still be running, and must not be billed twice.
CATCH_UP_MIN_AGE_SECONDS = 3600


@dataclass
class TurnMarkCatchUp:
    """What one catch-up run did (integer counts, the job-run recorder's rule).

    Attributes:
        contexts: Contexts that held waiting turns when the run started (each
            is checked then, before any step).
        blocked: Of those, contexts where the mark does not judge (the lane,
            the context's ``user_fact_mark``, the plan, a deleted workspace),
            when the run started or at a later step: nothing was sent there.
        waiting: Stored turns without a verdict, older than the age floor, in
            the contexts not blocked when the run started: the whole backlog,
            also of contexts the run did not reach (a capped workspace, the
            budget, a stop of the run).
        judged: Turns that got a verdict (marked + unmarked + unusable).
        marked: Of those, turns the judge said state something about the user.
        failed: Turns whose call got no answer; the next run takes them again.
        capped_workspaces: Workspaces whose bulk cap ended their turn for
            this run.
        judge_failing_contexts, vector_store_contexts: Contexts whose step
            ended on that reason (:data:`CATCH_UP_CONTEXT_STOPS`): they are
            done for this run, the others go on.
        truncated: 1 when the wall-clock budget ended the run with work left.
        stopped_no_provider, stopped_mark_off: 1 when that deployment-wide
            reason ended the whole run (:data:`CATCH_UP_RUN_STOPS`); the next
            day's run starts again.
    """

    contexts: int = 0
    blocked: int = 0
    waiting: int = 0
    judged: int = 0
    marked: int = 0
    failed: int = 0
    capped_workspaces: int = 0
    judge_failing_contexts: int = 0
    vector_store_contexts: int = 0
    truncated: int = 0
    stopped_no_provider: int = 0
    stopped_mark_off: int = 0


#: Stops of a step that every other context would meet too: they end the whole
#: catch-up run (the result field each sets). Both are read from the
#: deployment (the judge provider setting, ``USER_FACT_MARK_MODE`` and the
#: store), not from the context.
CATCH_UP_RUN_STOPS: dict[str, str] = {
    STOPPED_NO_PROVIDER: "stopped_no_provider",
    STOPPED_MARK_OFF: "stopped_mark_off",
}

#: Stops that end only their context, counted in the result field each names
#: and logged as ``turn_mark_catch_up_context_stopped``. The judge call
#: resolves the context's or the workspace's stored credential first and the
#: payload goes to the context's collection, so a revoked key or a broken
#: collection says nothing about other contexts. A context left without
#: verdicts keeps the oldest waiting turns and comes first in every run: were
#: these run stops, it would keep every other context from being judged. A
#: deployment-wide outage costs each context one failed step, within the
#: run's wall-clock budget. The other stops (the lane, the context's setting,
#: the plan) end their context too, uncounted; the bulk cap ends its workspace.
CATCH_UP_CONTEXT_STOPS: dict[str, str] = {
    STOPPED_JUDGE_FAILING: "judge_failing_contexts",
    STOPPED_VECTOR_STORE: "vector_store_contexts",
}


def waiting_turn_contexts_stmt(created_before: datetime) -> Select[*tuple[Any, ...]]:
    """The live contexts of live workspaces that hold stored turns waiting for
    a verdict, by their oldest waiting turn: ``workspace_id, context_id,
    waiting, oldest``.

    The SQL half of the turns walk's filter (:func:`_base_filter`), on
    ``idx_memories_turns_live``. A soft-deleted workspace keeps its contexts
    and rows, so it is excluded here by its own ``deleted_at``.
    """
    from models.auth import Context, Workspace

    oldest = func.min(Memory.created_at).label("oldest")
    return (
        select(
            Memory.workspace_id,
            Memory.context_id,
            func.count().label("waiting"),
            oldest,
        )
        .join(
            Context,
            (Context.id == Memory.context_id) & (Context.workspace_id == Memory.workspace_id),
        )
        .join(Workspace, Workspace.id == Memory.workspace_id)
        .where(
            turn_row_predicate(),
            Memory.deleted_at.is_(None),
            Memory.user_fact.is_(None),
            Memory.embedding_status == "success",
            Memory.embedding_suppressed_at.is_(None),
            Memory.type.not_in(sorted(user_fact_mark.SKIPPED_TYPES)),
            Memory.source_type != SOURCE_TYPE_CONNECTOR,
            Memory.created_at < created_before,
            Context.deleted_at.is_(None),
            Workspace.deleted_at.is_(None),
        )
        .group_by(Memory.workspace_id, Memory.context_id)
        .order_by(oldest, Memory.context_id)
    )


@dataclass
class _CatchUpContext:
    """A context in a catch-up run: where its walk resumes, whether it had a step."""

    workspace_id: UUID
    context_id: UUID
    waiting: int
    resume: tuple[datetime, UUID] | None = None
    stepped: bool = False


async def run_turn_mark_catch_up(
    db: AsyncSession,
    *,
    now: datetime,
    deadline: float | None = None,
    session_factory: Callable[[], Any] | None = None,
) -> TurnMarkCatchUp:
    """Judge the stored turns the mark left without a verdict, on the bulk cap.

    Scope: every live context that holds live stored turns with no verdict
    (``user_fact IS NULL``), embedded, older than
    :data:`CATCH_UP_MIN_AGE_SECONDS`, whatever its ``store_turns`` setting
    and ``STORE_TURNS_ENABLED`` say now. Contexts are visited round-robin, in
    the order of their oldest waiting turn: one step of :data:`CATCH_UP_STEP`
    rows, oldest first, per context per pass, and passes repeat until nothing
    is left, the budget ends the run, or every context left is done. A step is
    :func:`run_user_fact_backfill` in turns mode, which hands each row to
    ``mark_memory`` on the bulk lane (every rule of the mark applies again).

    Every context is checked when the run starts
    (``user_fact_mark.mark_blocker_for_context``): a blocked one gets no step
    and no call, and its turns are not counted as ``waiting``; the others'
    turns are, whether a step reaches them or not. A step stopped on the bulk
    cap ends its workspace for the run; a deployment-wide stop
    (:data:`CATCH_UP_RUN_STOPS`, or a context found ``mark_off``) ends the
    run, logged as ``turn_mark_catch_up_stopped``; any other stop ends its
    context (:data:`CATCH_UP_CONTEXT_STOPS` are counted and logged as
    ``turn_mark_catch_up_context_stopped``). A context that raises is rolled
    back and the run goes on. A row
    whose call failed is passed by the cursor and taken again by the next run.

    Args:
        db: The run's session; it only reads, and is committed after each read.
        now: The run's start (naive UTC); the age floor.
        deadline: ``time.monotonic()`` value after which no step starts
            (default: :data:`CATCH_UP_RUN_BUDGET_SECONDS` from now). The first
            step always runs.
        session_factory: Passed to ``mark_memory`` (tests).

    Returns:
        The run's counts.
    """
    if deadline is None:
        deadline = time.monotonic() + CATCH_UP_RUN_BUDGET_SECONDS
    created_before = now - timedelta(seconds=CATCH_UP_MIN_AGE_SECONDS)
    result = TurnMarkCatchUp()
    rows = (await db.execute(waiting_turn_contexts_stmt(created_before))).all()
    await db.commit()
    active, stop = await _catch_up_scope(db, rows, result)
    capped: set[UUID] = set()
    steps = 0
    while active and stop is None:
        left: list[_CatchUpContext] = []
        for ctx in active:
            if ctx.workspace_id in capped:
                continue
            if steps and time.monotonic() >= deadline:
                result.truncated = 1
                break
            steps += 1
            more, stop = await _catch_up_step(
                db, ctx, result, capped, created_before, session_factory
            )
            if stop is not None:
                break
            if more:
                left.append(ctx)
        if result.truncated:
            break
        active = left
    if stop is not None:
        setattr(result, CATCH_UP_RUN_STOPS[stop], 1)
        logger.warning("turn_mark_catch_up_stopped", reason=stop)
    logger.info("turn_mark_catch_up_done", **asdict(result))
    return result


async def _catch_up_scope(
    db: AsyncSession, rows: list[Any], result: TurnMarkCatchUp
) -> tuple[list[_CatchUpContext], str | None]:
    """The run's contexts, each checked once before any step: the unblocked
    ones (their turns counted as ``waiting``), and the run's stop when a
    context is found ``mark_off`` (the deployment stopped running the mark).

    A context whose check raises is rolled back, logged and left out."""
    active: list[_CatchUpContext] = []
    for row in rows:
        result.contexts += 1
        try:
            blocker = await _blocked(db, row.context_id)
        except Exception as exc:
            await db.rollback()
            _log_context_failed(row.context_id, row.workspace_id, exc)
            continue
        if blocker == BLOCKED_MARK_OFF:
            await db.commit()
            return [], STOPPED_MARK_OFF
        if blocker is not None:
            result.blocked += 1
            continue
        result.waiting += int(row.waiting)
        active.append(_CatchUpContext(row.workspace_id, row.context_id, int(row.waiting)))
    await db.commit()
    return active, None


def _log_context_failed(context_id: UUID, workspace_id: UUID, exc: BaseException) -> None:
    logger.warning(
        "turn_mark_catch_up_context_failed",
        context_id=str(context_id),
        workspace_id=str(workspace_id),
        error_class=type(exc).__name__,
    )


async def _catch_up_step(
    db: AsyncSession,
    ctx: _CatchUpContext,
    result: TurnMarkCatchUp,
    capped: set[UUID],
    created_before: datetime,
    session_factory: Callable[[], Any] | None,
) -> tuple[bool, str | None]:
    """One step in one context: whether the context has work left for the next
    pass, and the stop of the whole run (:data:`CATCH_UP_RUN_STOPS`) or ``None``."""
    first = not ctx.stepped
    ctx.stepped = True
    try:
        step = await run_user_fact_backfill(
            db,
            ctx.context_id,
            dry_run=False,
            limit=CATCH_UP_STEP,
            resume=ctx.resume,
            turns=TurnWalk(workspace_id=ctx.workspace_id, created_before=created_before),
            session_factory=session_factory,
        )
    except Exception as exc:
        await db.rollback()
        _log_context_failed(ctx.context_id, ctx.workspace_id, exc)
        return False, None
    if step.blocked is not None:
        # Blocked since the run started (it was counted as waiting then).
        if step.blocked == BLOCKED_MARK_OFF:
            return False, STOPPED_MARK_OFF
        if first:
            result.blocked += 1
        return False, None
    result.judged += step.marked + step.unmarked + step.unusable
    result.marked += step.marked
    result.failed += step.failed
    if step.last_created_at is not None and step.last_id is not None:
        ctx.resume = (step.last_created_at, step.last_id)
    if step.stopped == STOPPED_CAP:
        capped.add(ctx.workspace_id)
        result.capped_workspaces += 1
        return False, None
    if step.stopped in CATCH_UP_RUN_STOPS:
        return False, step.stopped
    if step.stopped in CATCH_UP_CONTEXT_STOPS:
        field = CATCH_UP_CONTEXT_STOPS[step.stopped]
        setattr(result, field, getattr(result, field) + 1)
        logger.warning(
            "turn_mark_catch_up_context_stopped",
            context_id=str(ctx.context_id),
            workspace_id=str(ctx.workspace_id),
            reason=step.stopped,
        )
    return step.stopped is None and not step.complete, None
