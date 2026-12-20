"""Sleep's picks for the user facts lane: the guarded retype and its undo (#3245).

The experimental lane picker (``services.sleep.lane_select``) retypes a row
the user stated about themself to ``fact``, so the user facts lane delivers
it. Everything that writes such a retype, or puts the old type back, goes
through this module:

* :func:`pick`: the guarded retype to ``fact`` (version + 1, one revision with
  writer ``sleep``, ``updated_at`` left alone);
* :func:`put_back`: the reverse, for an eviction, a rollback, the revert
  route, a withdrawal and account erasure;

Every one of these writes, account erasure's aside, also puts the row back in
the embedding queue in the same statement (:func:`_requeue_values`:
``pending`` whatever its status was, the retry budget reset): the embedding
sweep then rewrites the vector payload from the row, so the payload follows
the committed type even when the patch after the commit
(:func:`sync_types_after_commit`, the fast path) never runs, because the
process stopped in between or the caller has none. Until either has run the payload says the old
type: the lane, which searches the payload and checks the type in Postgres
(``user_facts_lane.row_in_lane``), does not deliver a pick yet and drops an
evicted row. Re-embedding unchanged text keeps ``embedded_text_digest``
(and is a mechanical re-embed: no supersede judge call).

* :func:`withdraw`: every Sleep-managed pick of a context goes back, in the
  transaction that makes the context stop being private (shared, public, a
  resource, a connector write target), and for the revert route;
* :func:`hold_pick_writes` / :func:`exclude_pick_writes`: the per-context
  lock between a write that makes a row ``fact`` (a pick) and :func:`withdraw`, so no pick commits into a context that
  stopped being private while the Sleep run judged;
* :func:`sleep_managed`: the one SQL predicate for "Sleep put this row in the
  lane": state ``picked``, or a yes relayed over MCP or an API credential;
* :func:`binding_type_filters` / :func:`binding_conflict`: the binding rule
  (a pick never makes a row readable or unreadable for a bound agent).

The ledger (``sleep_lane_decisions``) holds no memory text; the author and the
context are read from the memory row.

Lock order, everywhere a lane write holds both rows of one memory: the
``memories`` rows first, in id order, then their ``sleep_lane_decisions``
rows. Taken the other way round by one writer, a second one holding the
memory row and waiting on the ledger row deadlocks with it.

The ledger's writers, and the locks each takes (nothing else writes it):

* the ``lane_select`` phase (``services.sleep.lane_select``): the memory
  rows of its write set (its evictions and the picks it planned,
  :func:`lock_memories`, ``FOR NO KEY UPDATE`` in id order) before any
  ledger row, then the context's pick lock shared before its first pick
  (:func:`hold_pick_writes`); it picks no other row in that pass. Its
  ledger-only writes (a person's retype recorded as ``declined`` or
  ``confirmed``, a judgement upserted) lock only the ledger row, for a
  memory row outside the write set, which is locked before them;
* :func:`withdraw`, for the privacy exits (contexts ``PUT``,
  ``update_context``, a share key, a connector write target), the revert
  route and the binding type writes (:func:`withdraw_binding_conflicts`,
  which also withdraws the open questions the new filter crosses): the
  pick lock exclusive, then the memory rows ``FOR NO KEY UPDATE`` in id
  order, then their ledger rows ``FOR UPDATE``;
* ``rollback_sleep_run``'s undo of ``lane_pick`` actions
  (``mcp_server.tools.sleep``): the memory rows of every pick of the run
  first (:func:`lock_memories`), then per action the ledger row. It does not
  undo a ``lane_evict``: the evicted row keeps its old type and the ledger
  stays as the later passes left it (a pass may pick the row again on its
  own judgement); and of ``lane_ask`` actions (#3245 job 2): per action the
  memory row (``FOR NO KEY UPDATE``, locked up front with the run's other
  lane rows), then the ledger row;
* the ``lane_select`` phase's questions (step E.5, ``lane_select``'s
  ``_ask``): ledger-only (a ``judged`` row becomes ``asked``) under the
  context's pick lock held shared; it locks no memory row, as the phase's
  other ledger-only writes;
* ``services.lane_questions.answer`` (the ``lane_questions`` tool and its
  REST twin): for each answer, in memory id order, the memory row then its
  ledger row, both ``NOWAIT``, then the context's pick lock tried
  (exclusive for a yes, shared for a no). The answers of one call so
  interleave memory and ledger rows (memory, ledger, memory, ledger); that
  is safe only because none of these waits: a held lock answers ``busy``.
  The rest of an answer's lock waits (a yes's retype, the related-index
  rows :func:`drop_related_indexes` deletes) run under
  :data:`LANE_LOCK_TIMEOUT` (:func:`bounded_lock_wait`), below
  ``deadlock_timeout``, and answer ``busy`` past it;
* ``services.lane_questions.claim_deliveries`` (``bootstrap``'s delivery
  stamp): ledger rows only, the ones no other transaction holds
  (``SKIP LOCKED``), under a per-person try-lock and ``lock_timeout`` 1 s /
  ``statement_timeout`` 2 s; no memory row, and it never waits on a row;
* :func:`erase_subject` (account erasure, user deletion): the caller has
  locked the subject's memories (erasure) or deleted them (user deletion,
  whose ledger rows cascade) before it.

Deleting a memory row or a context deletes its ledger rows, and deleting
a Sleep report clears the ``judged_report_id`` naming it (foreign key
actions). Read without a lock: a session rollback that restores ``fact``
(:func:`sleep_fact_prior`; it never writes or locks the ledger), a context
merge (:func:`managed_prior_types`), the Sleep run's listing ``EXISTS``,
``get_context_info`` and the questions' reads
(``services.lane_questions``: ``read_open``, ``read_for_bootstrap``,
``open_count``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import Any
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    and_,
    case,
    delete,
    exists,
    func,
    null,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from config.constants import ERASED_AUTHOR_EMBEDDING_ERROR
from models.memory import (
    EDGE_TYPE_SUPERSEDES,
    REVISION_WRITER_SLEEP,
    SOURCE_TYPE_CONNECTOR,
    Memory,
    NeuralMemoryEdge,
    not_pinned_predicate,
    not_resource_owned_predicate,
    not_tool_triggered_predicate,
    not_turn_row_predicate,
    supersedes_edge_hides,
)
from models.sleep import SleepLaneDecision, SleepRelatedIndex
from services.memory_versions import SLEEP_REVISION_ACTOR, record_sleep_retype
from utils.datetime import utcnow
from utils.logger import get_logger
from utils.user_facts_arm import USER_FACTS_TYPE

logger = get_logger(__name__)

# Ledger states (``models.sleep.LANE_DECISION_STATES``).
STATE_JUDGED = "judged"
STATE_PICKED = "picked"
STATE_ASKED = "asked"
STATE_CONFIRMED = "confirmed"
STATE_DECLINED = "declined"
STATE_EXPIRED = "expired"
STATE_WITHDRAWN = "withdrawn"

# The states a Sleep-managed row can be in (:func:`sleep_managed`).
MANAGED_STATES: tuple[str, ...] = (STATE_PICKED, STATE_CONFIRMED)

# A yes recorded over these channels is "relayed": a client or an API
# credential said the person agreed. It stays revocable and Sleep may evict
# it. A yes given in the web UI or by the person's own edit is "firm".
RELAYED_CHANNELS: tuple[str, ...] = ("mcp", "rest")

# Types a pick never starts from: rows typed ``fact`` already, stored
# conversation turns, resource rows and time rows (served by their window).
NEVER_PICKED_TYPES: tuple[str, ...] = (USER_FACTS_TYPE, "conversation", "resource_data", "time")

# Why a pick was withdrawn or evicted (``lane_evict`` action ``cause``).
CAUSE_OVER_CAP = "over_cap"
CAUSE_TEXT_CHANGED = "text_changed"
CAUSE_BINDING_FILTER = "binding_filter"
CAUSE_NOT_PRIVATE = "not_private"
CAUSE_ROLLBACK = "rollback"
CAUSE_REVERT = "revert"
CAUSE_ERASURE = "erasure"


# The per-context lock between a pick and a withdrawal (a transaction-level
# advisory lock on ``lane_picks:<context id>``). A write that makes a row
# ``fact`` holds it shared (a person's yes to a question exclusively, so two
# yeses never fill the same room), without waiting, and then checks that the context
# is still private with the lane on; :func:`withdraw` takes it exclusively
# before it reads the ledger. Either the withdrawal finds the lock free (no
# run holds uncommitted picks: it sees every committed one and takes it
# back), or it answers 409 and the run's re-read sees nothing new, or the
# run sees the new state and picks nothing. A dedicated key: the workspace
# row would also hold every memory create of the workspace for the rest of
# the run.
_PICK_LOCK_PREFIX = "lane_picks:"
_TRY_SHARED_SQL = text("SELECT pg_try_advisory_xact_lock_shared(hashtextextended(:key, 0))")
_TRY_EXCLUSIVE_SQL = text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))")
_EXCLUSIVE_SQL = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")
# A held exclusive lock is a withdrawal about to commit: try again for a
# moment (0.05 + 0.1 + 0.2 + 0.4 s of sleep at most) before giving up.
PICK_LOCK_TRIES = 5
PICK_LOCK_BACKOFF_SECONDS = 0.05
# How long the revert route's withdrawal (``wait=True``) waits on a Sleep
# run's locks (the pick lock, the rows the run wrote) before it answers 409
# with ``Retry-After``. Below Postgres's default ``deadlock_timeout`` (1 s):
# in a lock cycle with a run the withdrawal gives up before the deadlock
# detector could pick the run's statement. Every other withdrawal holds the
# workspace row (``turn_store.refuse_if_turns``), which every memory create
# of the workspace waits on, so it does not wait at all.
LANE_LOCK_TIMEOUT = "500ms"
LANE_LOCK_BUSY_MESSAGE = "Sleep is writing to this context; retry the operation"


def _pick_lock_key(context_id: UUID) -> str:
    return f"{_PICK_LOCK_PREFIX}{context_id}"


async def hold_pick_writes(db: AsyncSession, context_id: UUID, *, exclusive: bool = False) -> bool:
    """Hold the context's pick lock shared until the transaction ends.

    Never waits on the lock (the Sleep run holds row locks of its earlier
    phases): it asks :data:`PICK_LOCK_TRIES` times with a short sleep in
    between. ``False`` when a withdrawal still holds or awaits it; the caller
    then writes no pick. After ``True`` the caller re-reads whether the
    context is still private with the lane on (a withdrawal that committed
    before is visible to the next statement).

    ``exclusive``: held exclusively instead (a person's yes to a question,
    ``services.lane_questions``): no other yes and no pass's picks hold it
    meanwhile, so the lane's size the caller reads next stays its own until
    it commits; ``False`` also when a pass holds it.
    """
    key = _pick_lock_key(context_id)
    sql = _TRY_EXCLUSIVE_SQL if exclusive else _TRY_SHARED_SQL
    delay = PICK_LOCK_BACKOFF_SECONDS
    for attempt in range(PICK_LOCK_TRIES):
        if (await db.execute(sql, {"key": key})).scalar():
            return True
        if attempt + 1 < PICK_LOCK_TRIES:
            await asyncio.sleep(delay)
            delay *= 2
    return False


_LOCK_TIMEOUT_SQL = text("SELECT current_setting('lock_timeout')")
_SET_LOCK_TIMEOUT_SQL = text("SELECT set_config('lock_timeout', :value, true)")


@asynccontextmanager
async def bounded_lock_wait(db: AsyncSession) -> AsyncIterator[None]:
    """Run the body's lock waits under ``lock_timeout`` = :data:`LANE_LOCK_TIMEOUT`.

    ``SET LOCAL`` (``set_config(..., true)``) on entry; the previous value
    is put back when the body returns. A lock wait past the timeout, or a
    deadlock Postgres broke on this side, raises :class:`LockBusyError` (409
    with ``Retry-After``); the transaction is aborted then and ends with the
    request, which also ends the ``SET LOCAL``.

    Raises:
        LockBusyError: a lock was not granted in time.
    """
    from utils.db_helpers import is_deadlock, is_lock_not_available
    from utils.exceptions import LockBusyError

    previous = await db.scalar(_LOCK_TIMEOUT_SQL)
    await db.execute(_SET_LOCK_TIMEOUT_SQL, {"value": LANE_LOCK_TIMEOUT})
    try:
        yield
    except DBAPIError as exc:
        if is_lock_not_available(exc) or is_deadlock(exc):
            raise LockBusyError(LANE_LOCK_BUSY_MESSAGE) from exc
        raise
    await db.execute(_SET_LOCK_TIMEOUT_SQL, {"value": previous})


async def exclude_pick_writes(db: AsyncSession, context_id: UUID) -> None:
    """Take the context's pick lock exclusively, waiting for a Sleep run that
    holds it to commit. Call it inside :func:`bounded_lock_wait`: the run
    holds the lock until its commit, after its reindex's embedding calls.
    """
    await db.execute(_EXCLUSIVE_SQL, {"key": _pick_lock_key(context_id)})


async def _locked_rows(db: AsyncSession, memory_stmt: Any, ledger_stmt: Any) -> list[Any]:
    """:func:`withdraw`'s row locks in the module's lock order: the memory
    rows first (``memory_stmt``, in id order), then their ledger rows
    (``ledger_stmt``). No memory row: the ledger statement is not sent. A
    ledger row whose memory row was not locked by the first statement (it
    became Sleep-managed in between) is left for the next call."""
    locked = set((await db.execute(memory_stmt)).scalars().all())
    if not locked:
        return []
    return [row for row in (await db.execute(ledger_stmt)).all() if row.memory_id in locked]


async def _read_without_waiting(
    db: AsyncSession, context_id: UUID, memory_stmt: Any, ledger_stmt: Any
) -> list[Any]:
    """:func:`withdraw`'s locks without a wait: the pick lock tried once, the
    rows read ``NOWAIT`` (:func:`_locked_rows`). Nothing is set or restored.

    Raises:
        LockBusyError: the lock or a row was held.
    """
    from utils.db_helpers import is_lock_not_available
    from utils.exceptions import LockBusyError

    if not (await db.execute(_TRY_EXCLUSIVE_SQL, {"key": _pick_lock_key(context_id)})).scalar():
        raise LockBusyError(LANE_LOCK_BUSY_MESSAGE)
    try:
        return await _locked_rows(db, memory_stmt, ledger_stmt)
    except DBAPIError as exc:
        if is_lock_not_available(exc):
            raise LockBusyError(LANE_LOCK_BUSY_MESSAGE) from exc
        raise


def sleep_managed(decision: Any = SleepLaneDecision) -> ColumnElement[bool]:
    """Whether a ledger row is Sleep-managed: Sleep may take it back.

    State ``picked`` (Sleep retyped the row), or ``confirmed`` by a yes
    relayed over MCP or an API credential (:data:`RELAYED_CHANNELS`). A firm
    yes (web UI, the person's own edit) and a row a person typed are not.
    """
    return or_(
        decision.state == STATE_PICKED,
        and_(decision.state == STATE_CONFIRMED, decision.answered_via.in_(RELAYED_CHANNELS)),
    )


def hidden_by_supersedes(memory: Any = Memory) -> ColumnElement[bool]:
    """Whether a live ``supersedes`` edge hides ``memory`` from recall."""
    superseder = aliased(Memory)
    edge = aliased(NeuralMemoryEdge)
    return exists().where(
        edge.edge_type == EDGE_TYPE_SUPERSEDES,
        edge.dst_id == memory.id,
        supersedes_edge_hides(edge),
        superseder.id == edge.src_id,
        superseder.deleted_at.is_(None),
    )


def pickable(user_id: str, *, awaiting_embedding: bool = False) -> list[ColumnElement[bool]]:
    """The conditions on a ``memories`` row for Sleep to pick it.

    The author's own live row, not erasure-suppressed, embedded (a digest to
    judge against), not pinned, not a tool guardrail, not resource-owned,
    not a stored turn, not a connector's row, not of a type in
    :data:`NEVER_PICKED_TYPES`, not hidden by a ``supersedes`` edge and never
    moved away from ``fact`` by a write other than Sleep's
    (:func:`moved_off_fact_by_another`). The
    candidate fetch and the guarded UPDATE both use it, so a row that became
    one of these since the fetch is never written.

    ``awaiting_embedding``: the same conditions, but the row waiting for a
    re-embed (``embedding_status`` in :data:`AWAITING_EMBEDDING`) instead of
    embedded: a row pickable once its embedding is done
    (:func:`awaits_embedding`).
    """
    return [
        Memory.user_id == user_id,
        Memory.deleted_at.is_(None),
        Memory.embedding_suppressed_at.is_(None),
        (
            Memory.embedding_status.in_(AWAITING_EMBEDDING)
            if awaiting_embedding
            else Memory.embedding_status == "success"
        ),
        Memory.embedded_text_digest.is_not(None),
        not_pinned_predicate(),
        not_tool_triggered_predicate(),
        not_resource_owned_predicate(),
        not_turn_row_predicate(),
        Memory.source_type != SOURCE_TYPE_CONNECTOR,
        func.lower(func.trim(Memory.type)).not_in(NEVER_PICKED_TYPES),
        ~hidden_by_supersedes(Memory),
        ~moved_off_fact_by_another(Memory),
    ]


# The ``embedding_status`` values of a row waiting for its (re-)embed: the
# embedding sweep will move it to ``success`` (or ``failed``) by itself. A
# ``failed`` row waits for nothing (an admin retry is a new write).
AWAITING_EMBEDDING: tuple[str, ...] = ("pending", "processing")


async def awaits_embedding(
    db: AsyncSession,
    *,
    memory_id: UUID,
    user_id: str,
    version: int,
    old_type: str,
    digest: str,
) -> bool:
    """Whether the row :func:`pick` just refused would be picked but for a
    re-embed it is waiting for: the guarded UPDATE's conditions with
    ``awaiting_embedding`` (:func:`pickable`). One read, no lock."""
    found = await db.execute(
        select(Memory.id).where(
            Memory.id == memory_id,
            Memory.version == version,
            Memory.type == old_type,
            Memory.embedded_text_digest == digest,
            *pickable(user_id, awaiting_embedding=True),
        )
    )
    return found.scalar_one_or_none() is not None


def moved_off_fact_by_another(memory: Any = Memory) -> ColumnElement[bool]:
    """Whether a write other than Sleep's ever moved ``memory`` away from
    ``fact``: a revision with ``prior`` type ``fact`` whose writer is not
    ``sleep`` (a person's or a session's retype over MCP or REST, the revert
    route, a session rollback).

    Such a row was once someone's ``fact``, or Sleep's pick that a person
    declined; the picker leaves it alone for good. Sleep never moves a
    ``fact`` it did not write (:func:`put_back` takes back only its own
    picks), so the writer tells whose move it was. Without this a session
    that retyped the person's own ``fact`` away, followed by a pick, would
    leave the row Sleep-managed with the session's type as ``prior_type``:
    rolling the session back finds the row ``fact`` already, and a later
    eviction would write the very type the rollback undid. One ``EXISTS`` on
    ``idx_memory_revisions_memory`` (``memory_id`` leads).
    """
    from models.memory import MemoryRevision

    return exists().where(
        MemoryRevision.memory_id == memory.id,
        MemoryRevision.writer != REVISION_WRITER_SLEEP,
        func.lower(func.trim(MemoryRevision.prior["type"].astext)) == USER_FACTS_TYPE,
    )


async def binding_type_filters(db: AsyncSession, context_id: UUID) -> list[frozenset[str]]:
    """The type filters of every agent binding of the context (any mode)."""
    from models.agent import AgentContextBinding

    rows = await db.execute(
        select(AgentContextBinding.allowed_memory_types).where(
            AgentContextBinding.context_id == context_id,
            AgentContextBinding.allowed_memory_types.is_not(None),
        )
    )
    return [frozenset(types or ()) for types in rows.scalars().all()]


def binding_conflict(filters: Iterable[frozenset[str]], old_type: str | None) -> bool:
    """Whether a binding's type filter answers differently for ``old_type``
    and for ``fact``: a retype between them would change what that bound
    agent may read, so Sleep does not make it (and takes back one it made)."""
    return any((old_type in allowed) != (USER_FACTS_TYPE in allowed) for allowed in filters)


async def pick(
    db: AsyncSession,
    *,
    memory_id: UUID,
    user_id: str,
    version: int,
    old_type: str,
    digest: str,
    report_id: UUID | None,
    writer: str = REVISION_WRITER_SLEEP,
    actor_user_id: str = SLEEP_REVISION_ACTOR,
) -> int | None:
    """Retype one row to ``fact``, guarded, and log it. Returns the new version.

    The UPDATE repeats what the row was planned on (author, version, type,
    text digest) and :func:`pickable`; zero rows (``None``) means the row
    changed since the fetch. ``updated_at`` is not stamped: a pick is not an
    edit (``changes_since`` does not list it). The row goes back to the
    embedding queue in the same statement (:func:`_requeue_values`;
    :func:`pickable` asked for ``success``), so the embedding sweep rewrites
    its vector payload from the row; the caller's :class:`TypeSync` for
    :func:`sync_types_after_commit` after the commit is the fast path.

    ``writer`` / ``actor_user_id`` name who the revision is by: Sleep's
    pick, and a yes to a question relayed over MCP or an API credential
    (Sleep-managed), are ``sleep`` / :data:`SLEEP_REVISION_ACTOR`; a yes
    given in the web UI is the person's (``api``, their id, not a revert:
    ``services.lane_questions``).
    """
    row = (
        await db.execute(
            update(Memory)
            .where(
                Memory.id == memory_id,
                Memory.version == version,
                Memory.type == old_type,
                Memory.embedded_text_digest == digest,
                *pickable(user_id),
            )
            .values(
                type=USER_FACTS_TYPE,
                version=Memory.version + 1,
                **_requeue_values(),
            )
            .returning(Memory.context_id, Memory.version)
            .execution_options(synchronize_session=False)
        )
    ).one_or_none()
    if row is None or row.context_id is None:
        return None
    record_sleep_retype(
        db,
        memory_id=memory_id,
        context_id=row.context_id,
        version=row.version,
        prior_type=old_type,
        report_id=report_id,
        writer=writer,
        actor_user_id=actor_user_id,
        lane_revert=False,
    )
    await drop_related_indexes(db, memory_id)
    return int(row.version)


def _requeue_values() -> dict[str, Any]:
    """The ``UPDATE`` values that put a lane-written row back in the
    embedding queue, so the sweep rewrites its vector payload with the type
    the row has then: ``pending`` whatever the status was (a ``processing``
    run loses its claim, a ``failed`` row is retried), with the retry budget
    and the error reset as the admin retry does. Only a live row that is not
    erasure-suppressed and whose author was not erased (``config.constants.
    ERASED_AUTHOR_EMBEDDING_ERROR``) moves; any other row keeps its columns.
    """
    queue = and_(
        Memory.deleted_at.is_(None),
        Memory.embedding_suppressed_at.is_(None),
        Memory.embedding_error.is_distinct_from(ERASED_AUTHOR_EMBEDDING_ERROR),
    )
    return {
        "embedding_status": case((queue, "pending"), else_=Memory.embedding_status),
        "embedding_error": case((queue, null()), else_=Memory.embedding_error),
        "embedding_retry_count": case((queue, 0), else_=Memory.embedding_retry_count),
    }


async def drop_related_indexes(db: AsyncSession, memory_id: UUID) -> None:
    """Delete the Sleep related-index rows naming ``memory_id`` (#2728).

    A retype changes the row's type and version, both in the index's
    evidence fingerprint (``services.sleep.related_index.evidence``): every
    row naming it would fail ``current`` at read time for good, and the
    ``related_index`` phase only indexes an edge with no row. Deleted in the
    retype's transaction, the edge is indexed again by a later run's phase
    as a new one (the retype leaves ``updated_at`` alone, so the edge still
    certifies the text). Not the same run: that phase runs before
    ``lane_select``. One indexed ``DELETE``; no row, nothing written.
    """
    await db.execute(
        delete(SleepRelatedIndex)
        .where(
            or_(
                SleepRelatedIndex.source_id == memory_id,
                SleepRelatedIndex.target_id == memory_id,
            )
        )
        .execution_options(synchronize_session=False)
    )


@dataclass(frozen=True)
class PutBack:
    """A row whose old type :func:`put_back` restored."""

    memory_id: UUID
    context_id: UUID
    version: int
    prior_type: str


async def put_back(
    db: AsyncSession,
    *,
    memory_id: UUID,
    prior_type: str,
    user_id: str | None = None,
    version: int | None = None,
    requeue: bool = True,
    report_id: UUID | None = None,
    writer: str = REVISION_WRITER_SLEEP,
    actor_user_id: str = SLEEP_REVISION_ACTOR,
    include_deleted: bool = False,
) -> PutBack | None:
    """Give a Sleep-typed ``fact`` row its old type back, guarded, and log it.

    Only a live row still typed ``fact`` (of ``user_id`` and at ``version``
    when given) is written; ``None`` otherwise. ``include_deleted`` also
    writes a soft-deleted (forgotten) row, so a later restore does not bring
    Sleep's ``fact`` back outside any reconcile. Version + 1 and one revision
    (``writer``, ``actor_user_id``); ``updated_at`` is not stamped. With
    ``requeue`` (every lane write; only account erasure, which deletes the
    points, passes ``False``) a live row goes back to the embedding queue
    whatever its status was (:func:`_requeue_values`: ``pending``, a
    ``failed`` row's retry budget reset), whose upsert rewrites its vector
    payload from the row: transactional with the change, unlike a payload
    patch, which not every caller runs. A run in flight loses its claim that
    way and cannot stamp the type it loaded as done. Until then the payload
    still says ``fact`` and the lane's Postgres check
    (``user_facts_lane.row_in_lane``) drops the row. A forgotten row is not
    queued: a restore embeds it again from the row.
    """
    conditions = [
        Memory.id == memory_id,
        Memory.type == USER_FACTS_TYPE,
    ]
    if not include_deleted:
        conditions.append(Memory.deleted_at.is_(None))
    if user_id is not None:
        conditions.append(Memory.user_id == user_id)
    if version is not None:
        conditions.append(Memory.version == version)
    values: dict[str, Any] = {"type": prior_type, "version": Memory.version + 1}
    if requeue:
        values.update(_requeue_values())
    row = (
        await db.execute(
            update(Memory)
            .where(*conditions)
            .values(**values)
            .returning(Memory.context_id, Memory.version)
            .execution_options(synchronize_session=False)
        )
    ).one_or_none()
    if row is None or row.context_id is None:
        return None
    record_sleep_retype(
        db,
        memory_id=memory_id,
        context_id=row.context_id,
        version=row.version,
        prior_type=USER_FACTS_TYPE,
        report_id=report_id,
        writer=writer,
        actor_user_id=actor_user_id,
    )
    await drop_related_indexes(db, memory_id)
    return PutBack(memory_id, row.context_id, int(row.version), prior_type)


@dataclass(frozen=True)
class TypeSync:
    """A row whose ``type`` a lane write changed, for the vector payload
    patch after the commit (:func:`sync_types_after_commit`).

    Attributes:
        memory_id: The row.
        context_id: Its context (the collection and the chunk cascade).
        version: The row's version the write left (the patch reads the row
            again and uses its version then).
        new_type: The type the write left; the patch writes the row's type
            as read under its share lock, which an edit since may have
            changed.
    """

    memory_id: UUID
    context_id: UUID
    version: int
    new_type: str


async def sync_types_after_commit(
    db: AsyncSession,
    items: Sequence[TypeSync],
    *,
    event_prefix: str,
    reason: str,
    lock_timeout: str | None = None,
) -> None:
    """Patch the vector payload ``type`` of rows a lane write retyped.

    Call it after the write committed (never before: a write that rolls back
    would leave the payload saying a type Postgres does not hold), in the
    same session; ``services.payload_sync`` reads the rows ``FOR SHARE`` in
    groups and each payload gets the ``type`` its row holds then, whatever
    the version (an edit since patches only the fields it names, never the
    type a lane write changed). A row gone or forgotten is skipped. A failed
    patch puts the row back in the embedding queue, whose upsert rewrites
    the payload from the row (``RequeueEmbeddingOnFailure``). The fast path
    only: the lane write queued the row for embedding already
    (:func:`pick`, :func:`put_back`), so a patch that never runs (the
    process stopped after the commit) is repaired by the embedding sweep.
    Nothing to do without items: no statement. Never raises.

    ``lock_timeout``: the longest the ``FOR SHARE`` read of a group waits on
    a row another transaction holds (``services.payload_sync``); past it the
    group is not patched and its rows stay queued. ``None``: no bound.
    """
    if not items:
        return
    from db.qdrant import update_memory_payload_in_qdrant
    from services.content_chunk_writer import chunk_cascade_needed
    from services.context_routing import resolve_collection_name
    from services.payload_sync import (
        PlannedPatch,
        RequeueEmbeddingOnFailure,
        sync_payloads_after_commit,
    )

    by_id = {item.memory_id: item for item in items}
    targets: dict[UUID, tuple[str, bool]] = {}
    try:
        for context_id in sorted({item.context_id for item in items}, key=str):
            targets[context_id] = (
                await resolve_collection_name(db, context_id),
                await chunk_cascade_needed(db, context_id),
            )
    except Exception as exc:  # noqa: BLE001 — re-queued below; never raised
        logger.warning(
            f"{event_prefix}_target_failed",
            memory_ids=[str(i) for i in sorted(by_id, key=str)],
            error_class=type(exc).__name__,
        )
        await _requeue_all(db, sorted(by_id, key=str), event_prefix=event_prefix, reason=reason)
        return

    def plan(memory_id: UUID, rows: Any) -> PlannedPatch[TypeSync] | None:
        memory = rows.get(memory_id) if rows is not None else None
        if memory is None or memory.deleted_at is not None:
            return None  # gone: no point to patch
        # The row's type as Postgres holds it now, under the share lock, not
        # the one the lane write queued: an edit since patches only the
        # fields it names, so a payload left alone on a version change would
        # keep the old type for good. Whoever wrote last, this is right.
        current = replace(by_id[memory_id], version=int(memory.version), new_type=memory.type)
        return PlannedPatch(memory_id, current, embedded=memory.embedding_status == "success")

    async def apply(patch: PlannedPatch[TypeSync]) -> None:
        collection, cascade = targets[patch.data.context_id]
        await update_memory_payload_in_qdrant(
            memory_id=patch.memory_id,
            payload_updates={"type": patch.data.new_type},
            collection_name=collection,
            cascade_chunks=cascade,
        )

    await sync_payloads_after_commit(
        db,
        sorted(by_id, key=str),
        memory_id=lambda i: i,
        plan=plan,
        apply=apply,
        on_failure=RequeueEmbeddingOnFailure(event_prefix, reason=reason),
        lock_timeout=lock_timeout,
    )


async def _requeue_all(
    db: AsyncSession, memory_ids: Sequence[UUID], *, event_prefix: str, reason: str
) -> None:
    """Put the rows back in the embedding queue, whose upsert rewrites their
    payload from the row: the repair when the payload target could not be
    resolved. Never raises; a row that fails is logged by id."""
    from services.content_chunk_writer import requeue_embedding

    try:
        await db.rollback()
    except Exception:  # noqa: BLE001, S110 — the session ends with the caller
        pass
    failed: list[str] = []
    for memory_id in memory_ids:
        try:
            await requeue_embedding(db, memory_id, reason=reason)
        except Exception:  # noqa: BLE001 — logged below by id
            failed.append(str(memory_id))
    try:
        await db.commit()
    except Exception:  # noqa: BLE001 — every id goes to the log line
        failed = [str(i) for i in memory_ids]
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001, S110 — the session ends with the caller
            pass
    if failed:
        logger.warning(f"{event_prefix}_requeue_failed", memory_ids=failed)


@dataclass
class Withdrawal:
    """What :func:`withdraw` did.

    Attributes:
        reverted: Rows whose old type was put back.
        kept: Sleep-managed rows left as they are (relayed yes rows when
            ``include_relayed`` is false).
        declined: Picks the person had retyped away from ``fact`` since,
            recorded as their no (``declined``, via ``edit``).
        confirmed: Picks the person had retyped away from ``fact`` and then
            typed ``fact`` themself (:func:`typed_by_person`), recorded as
            their own (``confirmed``, via ``edit``); the type stays.
        questions_withdrawn: Open questions withdrawn.
        put_back: The rows reverted, for a payload patch after the commit.
    """

    reverted: int = 0
    kept: int = 0
    declined: int = 0
    confirmed: int = 0
    questions_withdrawn: int = 0
    put_back: list[PutBack] = field(default_factory=list)


async def withdraw(
    db: AsyncSession,
    context_id: UUID,
    *,
    cause: str,
    user_id: str | None = None,
    include_relayed: bool = True,
    writer: str = REVISION_WRITER_SLEEP,
    actor_user_id: str = SLEEP_REVISION_ACTOR,
    wait: bool = False,
    conflicting_with: frozenset[str] | None = None,
) -> Withdrawal:
    """Take back every Sleep-managed pick (and open question) of a context.

    Called right after ``turn_store.refuse_if_turns`` where a context stops
    being private to its creator, in that transaction (``cause``
    ``not_private``; share-key creation included: a live share key's holder
    reads the context, ``sleep_jobs_policy.lane_private``), and by the
    revert route (``user_id``: the caller's own memories only; ``wait``).
    Works without the deployment switch: picks made while it was on must
    still be withdrawn.

    While the deployment switch is off, one indexed read of the ledger comes
    first, and when the context holds no Sleep-managed row and no open
    question the call takes no lock and returns: with the switch off nothing
    writes such a row (no ``lane_select`` phase runs, and a rollback does not
    put an evicted pick back). This trusts the switch of the process that
    runs the call: API and worker must agree, and no run may still be going
    when it is turned off (``docs/deployment.md``). With the switch on a run
    may be writing its first picks, not visible yet, so the lock is always
    taken.

    Locks, in this order: the context's pick lock exclusively (a Sleep run
    that picked here holds it shared until its commit), then the memory rows
    (``FOR NO KEY UPDATE``, in id order), then their ledger rows ``FOR
    UPDATE`` (the module's lock order), so a row a run wrote is read as the
    run committed it and a row that is no longer Sleep-managed (evicted
    meanwhile) drops out. Without ``wait``
    neither lock is waited for (``pg_try_advisory_xact_lock``, ``NOWAIT``):
    the caller holds the workspace row, which every memory create of the
    workspace waits on. With ``wait`` (the revert route, which holds no such
    row) each wait is bounded (:func:`bounded_lock_wait`).

    Then each row still ``fact`` gets its ``prior_type`` back
    (:func:`put_back`, which re-queues it for embedding), a forgotten one included (a
    restore would otherwise bring Sleep's ``fact`` back), and its ledger row
    becomes ``withdrawn``. A row the person retyped away from ``fact`` since
    is their no: ``declined`` via ``edit``, never picked again, as the next
    pass would record it; one they retyped away and then typed ``fact``
    themself (:func:`typed_by_person`) is theirs: ``confirmed`` via
    ``edit``, the type stays. Open questions become ``withdrawn``. A relayed yes
    is left (and counted ``kept``) when ``include_relayed`` is false.
    ``writer`` / ``actor_user_id`` name who the revisions are by (the revert
    route: the person, writer ``api``). With ``conflicting_with`` (a
    binding's type filter, :func:`withdraw_binding_conflicts`) only the
    Sleep-managed rows that filter answers differently for, for their old
    type and for ``fact``, are taken, and the open questions it answers
    differently for, for their memory's type and for ``fact`` (a yes to
    them would be refused).

    Raises:
        LockBusyError: a Sleep run (or another withdrawal) held the lock or
            the rows (409 with ``Retry-After``): at once without ``wait``,
            after :data:`LANE_LOCK_TIMEOUT` with it.
    """
    from services.sleep_jobs_policy import jobs_enabled

    result = Withdrawal()
    wanted: ColumnElement[bool] = or_(sleep_managed(), SleepLaneDecision.state == STATE_ASKED)
    if conflicting_with is not None:
        wanted = or_(
            and_(sleep_managed(), _conflicts(conflicting_with)),
            _question_conflicts(conflicting_with),
        )
    if not jobs_enabled():
        held = await db.scalar(
            select(exists().where(SleepLaneDecision.context_id == context_id, wanted))
        )
        if not held:
            return result
    where = [SleepLaneDecision.context_id == context_id, wanted]
    if user_id is not None:
        where.append(Memory.user_id == user_id)
    memory_stmt = (
        select(Memory.id)
        .join(SleepLaneDecision, SleepLaneDecision.memory_id == Memory.id)
        .where(*where)
        .order_by(Memory.id)
        .with_for_update(of=Memory, key_share=True, nowait=not wait)
    )
    ledger_stmt = (
        select(
            SleepLaneDecision.id,
            SleepLaneDecision.memory_id,
            SleepLaneDecision.state,
            SleepLaneDecision.prior_type,
            SleepLaneDecision.answered_via,
            Memory.type.label("memory_type"),
        )
        .join(Memory, Memory.id == SleepLaneDecision.memory_id)
        .where(*where)
        .order_by(Memory.id)
        .with_for_update(of=SleepLaneDecision, nowait=not wait)
    )
    if wait:
        async with bounded_lock_wait(db):
            await exclude_pick_writes(db, context_id)
            rows = await _locked_rows(db, memory_stmt, ledger_stmt)
    else:
        rows = await _read_without_waiting(db, context_id, memory_stmt, ledger_stmt)
    if not rows:
        return result
    typed = await typed_by_person(
        db,
        [
            row.memory_id
            for row in rows
            if row.state in MANAGED_STATES and row.memory_type == USER_FACTS_TYPE
        ],
    )
    done: list[UUID] = []
    declined: list[UUID] = []
    confirmed: list[UUID] = []
    for row in rows:
        if row.state == STATE_ASKED:
            result.questions_withdrawn += 1
            done.append(row.id)
            continue
        if (
            not include_relayed
            and row.state == STATE_CONFIRMED
            and row.answered_via in RELAYED_CHANNELS
        ):
            result.kept += 1
            continue
        if row.memory_type != USER_FACTS_TYPE:
            declined.append(row.id)
            continue
        if row.memory_id in typed:
            confirmed.append(row.id)
            continue
        if row.prior_type:
            restored = await put_back(
                db,
                memory_id=row.memory_id,
                prior_type=row.prior_type,
                user_id=user_id,
                writer=writer,
                actor_user_id=actor_user_id,
                include_deleted=True,
            )
            if restored is not None:
                result.reverted += 1
                result.put_back.append(restored)
        done.append(row.id)
    await mark(db, done, STATE_WITHDRAWN, only_from=(*MANAGED_STATES, STATE_ASKED))
    await mark(db, declined, STATE_DECLINED, answered_via="edit", only_from=MANAGED_STATES)
    await mark(db, confirmed, STATE_CONFIRMED, answered_via="edit", only_from=MANAGED_STATES)
    result.declined = len(declined)
    result.confirmed = len(confirmed)
    logger.info(
        "lane_picks_withdrawn",
        context_id=str(context_id),
        cause=cause,
        reverted=result.reverted,
        kept=result.kept,
        declined=result.declined,
        confirmed=result.confirmed,
        questions=result.questions_withdrawn,
    )
    return result


# How many ledger ids one :func:`mark` statement names: far below the
# driver's bind parameter limit (32,767).
MARK_CHUNK = 1000


def _question_conflicts(allowed: frozenset[str]) -> ColumnElement[bool]:
    """An open question whose memory's type the filter answers differently
    for than ``fact`` (:func:`binding_conflict`): a yes to it would be
    refused, so it is withdrawn with the picks the filter crosses."""
    memory = aliased(Memory)
    if USER_FACTS_TYPE in allowed:
        crossed = memory.type.not_in(sorted(allowed))
    else:
        crossed = memory.type.in_(sorted(allowed))
    return and_(
        SleepLaneDecision.state == STATE_ASKED,
        exists().where(memory.id == SleepLaneDecision.memory_id, crossed),
    )


def _conflicts(allowed: frozenset[str]) -> ColumnElement[bool]:
    """:func:`binding_conflict` for one filter, on the ledger's ``prior_type``:
    the filter answers differently for the old type and for ``fact``."""
    if USER_FACTS_TYPE in allowed:
        return or_(
            SleepLaneDecision.prior_type.is_(None),
            SleepLaneDecision.prior_type.not_in(sorted(allowed)),
        )
    return SleepLaneDecision.prior_type.in_(sorted(allowed))


async def withdraw_binding_conflicts(
    db: AsyncSession, context_id: UUID, allowed_memory_types: Iterable[str] | None
) -> Withdrawal:
    """Take back the Sleep-managed picks of ``context_id`` that a binding's
    new type filter answers differently for (:func:`binding_conflict`): a
    pick never changes what a bound agent may read (#3245). The open
    questions it crosses are withdrawn too (a yes to them would be refused).

    Called in the transaction that writes a binding's ``allowed_memory_types``
    (``AgentBindingService.create_binding`` / ``update_binding``), after the
    row is written. No filter (``None``), or one that allows neither the old
    type of any pick nor ``fact`` (``[]``): nothing can conflict, no
    statement. Otherwise :func:`withdraw` with ``cause`` ``binding_filter``:
    with the deployment switch off one indexed read of the ledger and no lock
    when no pick or open question conflicts; with it on the pick lock and the rows are waited
    for at most :data:`LANE_LOCK_TIMEOUT` (the binding writers hold no
    workspace row), then 409 with ``Retry-After``. A Sleep run that already
    holds the pick lock re-reads the bindings before its first pick
    (``lane_select``'s pick gate), so a binding committed meanwhile is seen.

    Raises:
        LockBusyError: a Sleep run of the context held the lock or the rows.
    """
    if allowed_memory_types is None:
        return Withdrawal()
    allowed = frozenset(allowed_memory_types)
    if not allowed:
        return Withdrawal()
    return await withdraw(
        db, context_id, cause=CAUSE_BINDING_FILTER, wait=True, conflicting_with=allowed
    )


async def lock_memories(
    db: AsyncSession, memory_ids: Iterable[UUID], *, user_id: str | None = None
) -> None:
    """Lock the given memory rows ``FOR NO KEY UPDATE``, in id order, until
    the transaction ends: a lane writer's whole write set taken up front, in
    the order every other lane writer takes it, before any of its ledger
    rows (the module's lock order). The lane phase calls it at the start of
    its write block, ``rollback_sleep_run`` before it undoes the run's lane
    actions; without it the phase locks a re-judged candidate's ledger row
    (the upsert) before its memory row (the pick), and a rollback undoes in
    reverse action order while a pass writes in plan order. Waits like the
    writes it comes before would. One statement per :data:`MARK_CHUNK` ids
    (the chunks in id order too); none without ids. ``user_id`` limits it to
    that author's rows."""
    ids = sorted(set(memory_ids))
    for start in range(0, len(ids), MARK_CHUNK):
        stmt = select(Memory.id).where(Memory.id.in_(ids[start : start + MARK_CHUNK]))
        if user_id is not None:
            stmt = stmt.where(Memory.user_id == user_id)
        await db.execute(stmt.order_by(Memory.id).with_for_update(key_share=True))


async def mark(
    db: AsyncSession,
    decision_ids: Sequence[UUID],
    state: str,
    *,
    answered_via: str | None = None,
    only_from: Sequence[str],
    memory_is_fact: bool | None = None,
) -> int:
    """Set ``state`` on the given ledger rows (with ``answered_via`` and
    ``answered_at`` for a person's answer), only where the row is still in
    one of ``only_from``: a plan made on an older read never overwrites a
    state written since. With ``memory_is_fact`` also only where the memory
    row is typed ``fact`` (``True``) or not (``False``) when the statement
    runs: a person's retype recorded from an older read (``declined``, or a
    question ``confirmed`` by an edit) is not written once a write since
    (a session rollback) changed the type again. Returns the rows written.
    One UPDATE per :data:`MARK_CHUNK` ids: a withdrawal names every
    Sleep-managed row of a context (forgotten picks included), which has no
    upper bound."""
    if not decision_ids:
        return 0
    conditions: list[ColumnElement[bool]] = [SleepLaneDecision.state.in_(list(only_from))]
    if memory_is_fact is not None:
        typed_fact = Memory.type == USER_FACTS_TYPE
        conditions.append(
            exists().where(
                Memory.id == SleepLaneDecision.memory_id,
                typed_fact if memory_is_fact else ~typed_fact,
            )
        )
    now = utcnow()
    values: dict[str, Any] = {"state": state, "updated_at": now}
    if answered_via is not None:
        values.update(answered_via=answered_via, answered_at=now)
    ids = list(decision_ids)
    written = 0
    for start in range(0, len(ids), MARK_CHUNK):
        result = await db.execute(
            update(SleepLaneDecision)
            .where(SleepLaneDecision.id.in_(ids[start : start + MARK_CHUNK]), *conditions)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        written += _rowcount(result)
    return written


def _sleep_retype(revision: Any) -> bool:
    """Whether a type revision is Sleep's lane retype: writer ``sleep`` and
    ``type`` the only versioned field of its ``prior`` (``prior_values``: the
    run's report id and the markers account erasure adds, such as
    ``PRIOR_SCRUBBED_KEY``, are not compared; the SQL twin is
    ``memory_versions.lane_retype_revision``)."""
    from services.memory_versions import prior_values

    return revision.writer == REVISION_WRITER_SLEEP and set(prior_values(revision.prior)) <= {
        "type"
    }


def declining_retype(revisions: Sequence[Any], current_type: str | None) -> int | None:
    """The id of the retype that declined the row's latest pick, or ``None``.

    ``revisions`` are the row's revisions that changed its ``type`` (each
    with ``id``, ``writer`` and ``prior``), in version order; the type a
    revision left is the next one's ``prior`` type, the last one's is
    ``current_type``. The latest pick is the last revision that left
    ``fact`` and is Sleep's retype (writer ``sleep``, a ``prior`` of the type
    and at most the run's report id); the retype that declined it is the
    next revision that changed the type. Only Sleep writes Sleep's ``fact``:
    a session rollback never restores it (:func:`sleep_fact_prior`).
    """

    def left(index: int) -> str:
        after = revisions[index + 1].prior["type"] if index + 1 < len(revisions) else current_type
        return str(after or "").strip().lower()

    for index in range(len(revisions) - 1, -1, -1):
        if left(index) == USER_FACTS_TYPE and _sleep_retype(revisions[index]):
            following = index + 1
            return int(revisions[following].id) if following < len(revisions) else None
    return None


async def typed_by_person(db: AsyncSession, memory_ids: Iterable[UUID]) -> set[UUID]:
    """Of ``memory_ids`` (rows typed ``fact`` now whose ledger row is
    Sleep-managed), the ones whose ``fact`` a person typed: their latest
    Sleep pick was retyped away since (:func:`declining_retype` names that
    retype) and the row is ``fact`` again by another write. The ledger says
    ``picked`` until a pass sees the retype, and a pass that runs after the
    row is ``fact`` again cannot see it from the row alone; a put-back would
    then override a type the person typed. Such a row is the person's own:
    the callers record it ``confirmed`` via ``edit`` (firm) and leave the
    type. A row whose revisions hold no Sleep pick (pruned) counts as
    Sleep's. One read of the rows' type revisions per :data:`MARK_CHUNK`
    ids; none without ids."""
    from models.memory import MemoryRevision

    ids = sorted(set(memory_ids))
    out: set[UUID] = set()
    for start in range(0, len(ids), MARK_CHUNK):
        rows = (
            await db.execute(
                select(
                    MemoryRevision.memory_id,
                    MemoryRevision.id,
                    MemoryRevision.writer,
                    MemoryRevision.prior,
                )
                .where(
                    MemoryRevision.memory_id.in_(ids[start : start + MARK_CHUNK]),
                    MemoryRevision.prior.has_key("type"),
                )
                .order_by(MemoryRevision.memory_id, MemoryRevision.version, MemoryRevision.id)
            )
        ).all()
        by_memory: dict[UUID, list[Any]] = {}
        for row in rows:
            by_memory.setdefault(row.memory_id, []).append(row)
        out.update(
            memory_id
            for memory_id, revisions in by_memory.items()
            if declining_retype(revisions, USER_FACTS_TYPE) is not None
        )
    return out


async def sleep_fact_prior(db: AsyncSession, *, memory_id: UUID, retype_id: int) -> str | None:
    """The type a session rollback writes instead of ``fact``, or ``None``.

    A session rollback is about to put ``fact`` back on ``memory_id``: the
    ``prior`` of ``retype_id``, the session's first revision that changed the
    row's type. When the type revision right before it is Sleep's pick (the
    retype that wrote that ``fact``), the rollback writes the type the pick
    replaced (the ledger row's ``prior_type``) instead: a rollback never makes
    a row Sleep's pick again. The ledger is left as it is (a pass, or a
    withdrawal, records the declined pick; a declined row is never picked
    again). Any other ``fact`` (one the person typed, before the pick or
    after declining it) is theirs: ``None``, and the rollback writes what the
    session's prior says, as for any row without a ledger row that names a
    ``prior_type``. A pick written after the session's first retype cannot
    occur: that retype moved the row off ``fact`` (its prior), and
    :func:`pickable` leaves such a row alone for good.

    Read only, with no lock: one read of the ledger by ``memory_id`` (its
    unique index), and only for a row it names, one read of the row's type
    revisions. The same with the deployment switch on or off.
    """
    from models.memory import MemoryRevision

    prior_type = await db.scalar(
        select(SleepLaneDecision.prior_type).where(SleepLaneDecision.memory_id == memory_id)
    )
    if not prior_type:
        return None
    revisions = (
        await db.execute(
            select(MemoryRevision.id, MemoryRevision.writer, MemoryRevision.prior)
            .where(
                MemoryRevision.memory_id == memory_id,
                MemoryRevision.prior.has_key("type"),
            )
            .order_by(MemoryRevision.version, MemoryRevision.id)
        )
    ).all()
    index = next((i for i, row in enumerate(revisions) if row.id == retype_id), None)
    if not index or not _sleep_retype(revisions[index - 1]):
        return None
    return str(prior_type)


async def managed_prior_types(db: AsyncSession, context_id: UUID) -> dict[UUID, str]:
    """``memory_id -> prior_type`` for the Sleep-managed rows of ``context_id``.

    For ``ContextService.merge_contexts``: a copy of such a row takes its old
    type (a server judgement is not carried; a firm yes is the person's own).
    Only a row still typed ``fact`` that Sleep typed so: one the person
    retyped since (the ledger says ``picked`` until the next pass records
    ``declined``) keeps the person's type, and so does a ``fact`` the
    person typed themself after that (:func:`typed_by_person`, one more read
    when the context holds such rows). One read on the ``(context_id, state)`` index, whatever
    the context's size: never a list of the source's memory ids, which past
    32,767 rows the driver refuses as bind parameters.
    """
    rows = (
        await db.execute(
            select(SleepLaneDecision.memory_id, SleepLaneDecision.prior_type)
            .join(Memory, Memory.id == SleepLaneDecision.memory_id)
            .where(
                SleepLaneDecision.context_id == context_id,
                sleep_managed(),
                SleepLaneDecision.prior_type.is_not(None),
                Memory.type == USER_FACTS_TYPE,
            )
        )
    ).all()
    if not rows:
        return {}
    typed = await typed_by_person(db, [row.memory_id for row in rows])
    return {row.memory_id: row.prior_type for row in rows if row.memory_id not in typed}


async def erase_subject(
    db: AsyncSession, user_id: str, *, actor_user_id: str | None
) -> dict[str, int]:
    """What account erasure and user deletion remove of the lane picker (#3245).

    Runs while the subject's memories still carry the raw ``user_id`` (the
    ledger finds its rows through the memory row), with those memories
    locked by the caller:

    * with ``actor_user_id`` (account erasure, the pseudonym): the subject's
      surviving rows that are Sleep-managed and still ``fact`` (and not a
      ``fact`` the subject typed themself, :func:`typed_by_person`) go back
      to their old type, version + 1 and one revision with writer ``erasure``
      under that actor. A pick is the server's judgement about the author,
      the rule that already clears the ``user_fact`` mark. No payload step:
      the erasure deleted the subject's points and takes the rows out of the
      embedding queue;
    * the ledger rows of the subject's memories are deleted;
    * ``answered_by`` / ``answered_agent_id`` / ``answered_session_id`` are
      cleared where ``answered_by`` names the subject;
    * the ``sleep_actions`` of phase ``lane_select`` under the subject's
      reports are deleted: their details hold a probability and a reason
      code about the author's memories.

    Returns:
        ``lane_picks_reverted``, ``lane_decisions_deleted``,
        ``lane_answers_cleared`` and ``lane_select_actions_deleted``.
    """
    from sqlalchemy import delete

    from models.memory import REVISION_WRITER_ERASURE
    from models.sleep import SleepAction, SleepReport

    reverted = 0
    if actor_user_id is not None:
        rows = (
            await db.execute(
                select(SleepLaneDecision.memory_id, SleepLaneDecision.prior_type, Memory.type)
                .join(Memory, Memory.id == SleepLaneDecision.memory_id)
                .where(
                    Memory.user_id == user_id,
                    sleep_managed(),
                    SleepLaneDecision.prior_type.is_not(None),
                )
                .order_by(Memory.id)
            )
        ).all()
        typed = await typed_by_person(
            db, [row.memory_id for row in rows if row.type == USER_FACTS_TYPE]
        )
        for row in rows:
            if row.memory_id in typed:
                continue  # the person typed this ``fact`` themself
            if await put_back(
                db,
                memory_id=row.memory_id,
                prior_type=row.prior_type,
                user_id=user_id,
                requeue=False,
                writer=REVISION_WRITER_ERASURE,
                actor_user_id=actor_user_id,
            ):
                reverted += 1
    subject_memories = select(Memory.id).where(Memory.user_id == user_id)
    deleted = await db.execute(
        delete(SleepLaneDecision)
        .where(SleepLaneDecision.memory_id.in_(subject_memories))
        .execution_options(synchronize_session=False)
    )
    cleared = await db.execute(
        update(SleepLaneDecision)
        .where(SleepLaneDecision.answered_by == user_id)
        .values(answered_by=None, answered_agent_id=None, answered_session_id=None)
        .execution_options(synchronize_session=False)
    )
    actions = await db.execute(
        delete(SleepAction)
        .where(
            SleepAction.phase == "lane_select",
            SleepAction.report_id.in_(select(SleepReport.id).where(SleepReport.user_id == user_id)),
        )
        .execution_options(synchronize_session=False)
    )
    return {
        "lane_picks_reverted": reverted,
        "lane_decisions_deleted": _rowcount(deleted),
        "lane_answers_cleared": _rowcount(cleared),
        "lane_select_actions_deleted": _rowcount(actions),
    }


def _rowcount(result: Any) -> int:
    return int(getattr(result, "rowcount", 0) or 0)
