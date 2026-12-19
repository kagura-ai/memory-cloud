"""``rollback_session``: undo what one session wrote in one context (#2044).

A session's writes are its ``memory_revisions`` events (``writer='api'``)
under one session id, written by one principal — the caller sub and the
verified agent of the credential (``SessionPrincipal``). The window mode
(#2121) addresses the caller's own API writes in ``[since, until)`` instead,
for clients that have no session id (the stateless MCP transport): the same
principal, never a context owner's override, and at most
``MAX_ROLLBACK_WINDOW`` wide. The rollback groups those events per memory and
lets the memory's own history decide:

=================  ===========================================================
session did        rollback
=================  ===========================================================
created it         forget it (``_soft_delete_chunk``, chunks of
                   ``FORGET_CHUNK``)
updated it         put back the values from before the session's first edit
                   (an edit of its own: version + 1, ``writer='rollback'``)
forgot it          un-forget the tombstone the session's forget left
                   (``restored``, embedded after the commit) when the plan's
                   memory limit has room; edits made before the forget are
                   put back too
=================  ===========================================================

A memory is skipped, never half-reverted, when its state is not the one the
session left (``SKIP_CAUSES``): someone else wrote it since the session's
first event (``modified_since``), Sleep merged or archived it
(``merged_by_sleep``), someone else forgot it (``deleted_by_other``), the
resource indexer owns it (``resource_row``), the caller may not write it —
under its live type or the type the rollback would put back
(``not_permitted``) — a stored conversation turn's context no longer passes
the stored-turn private-target rule (``turn_not_private``) or the turn pool
is full (``turn_pool_full``, #3091), an earlier value was erased
(``prior_erased``), or there
is nothing left to undo (``already_forgotten`` / ``already_restored``).

An un-forget of a curated memory asks ``restore_memory``'s gate
(``QuotaService.check_memory_quota``, #3223) after the batch's forgets ran,
so the room they freed counts. One the limit refuses is ``blocked``: neither
a skip nor a failure — its events stay unhandled and the rollback is not
completed until a call after space was freed restores it. Stored turns are
judged against their own pool (``turn_pool_full``, a skip).

Execution holds a per-(context, session id) advisory lock — per (context,
principal) in the window mode — and the workspace row lock, locks the
batch's memory rows in id order, takes the point-writer lock shared when an
item un-forgets (held until the commit, outside the item SAVEPOINTs, so the
route resolved once per call stays the served one, #2157), and runs each
item (each forget chunk) in a SAVEPOINT of its own: a failed item leaves
nothing behind and the rest still runs. Every event a call handles —
reversed or skipped — gets the rollback row's id in ``undone_by``, so a call
that stops at ``MAX_ROLLBACK_EVENTS_PER_CALL`` (or at
``MAX_UNFORGETS_PER_CALL`` un-forgets) is continued by the next call, and
nothing is ever reversed twice. A failed item's events stay unhandled: the
next call retries it (``partial``).
A rollback whose events are all handled is ``completed``; the next call is
refused (``AlreadyRolledBackError``) unless the session wrote again since.
A window's record is keyed by the window itself: the same ``(since, until)``
continues one record, a different window is a record of its own that only
handles events no rollback has handled yet — overlapping windows, or a
session and a window of the same principal, never reverse an event twice
(the batch's rows are locked and ``undone_by`` is re-read under the lock).
Vector deletes, the embedding of restored rows and texts and the access
audit run after the commit (``finish``).

No MCP types here; ``mcp_server/tools/session_rollback.py`` is the tool.
"""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import exists, func, not_, or_, select, text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from auth.workspace_roles import ContextRole
from config.constants import ERASED_AUTHOR_EMBEDDING_ERROR
from models.memory import (
    REVISION_KIND_CREATED,
    REVISION_KIND_FORGOTTEN,
    REVISION_KIND_RESTORED,
    REVISION_KIND_UPDATED,
    REVISION_WRITER_API,
    REVISION_WRITER_ROLLBACK,
    SESSION_ROLLBACK_COMPLETED,
    SESSION_ROLLBACK_IN_PROGRESS,
    SESSION_ROLLBACK_PARTIAL,
    SLEEP_TOMBSTONE_DELETED_BY,
    TURN_SOURCE,
    VERSIONED_FIELDS,
    Memory,
    MemoryRevision,
    MemorySessionRollback,
)
from services.deferred_point_deletes import PointDelete
from services.memory_versions import (
    PRIOR_RESTORED_FROM_KEY,
    _comparable,  # one "is this the same value" rule with the version bump
    lane_retype_revision,
    prior_erased,
    prior_values,
    record_edit,
    record_revision,
    versioned_snapshot,
)
from services.payload_sync import (
    PlannedPatch,
    SwallowFailures,
    sync_payloads_after_commit,
)
from services.write_provenance import (
    SessionPrincipal,
    WriteProvenance,
    actor_predicate,
    caller_principal_linked,
    current_provenance,
    principal_predicate,
)
from utils.datetime import to_utc_iso, utcnow
from utils.exceptions import QuotaExceededError
from utils.logger import get_logger
from utils.user_facts_arm import USER_FACTS_TYPE

logger = get_logger(__name__)

#: Events one call handles at most; a session with more is continued by the
#: next call. A memory's events are never split across calls (its earliest
#: edit decides what is put back), so one large memory may exceed it alone.
MAX_ROLLBACK_EVENTS_PER_CALL = 500
#: Un-forgets one call performs at most; the rest wait for the next call.
#: Each is embedded after the commit (#3223), one after another in one task
#: (``finish``), and each asks the memory limit's count: the cap keeps both
#: bounded per call.
MAX_UNFORGETS_PER_CALL = 100
#: Memories one forget statement (and one SAVEPOINT) covers.
FORGET_CHUNK = 100
#: Plan items a response lists; the counts always cover every item.
MAX_LISTED_ITEMS = 100
#: The widest window the window mode (#2121) rolls back in one record; a
#: longer stretch is split into several windows by the caller.
MAX_ROLLBACK_WINDOW = timedelta(days=7)

ACTION_FORGET = "forget"
ACTION_RESTORE = "restore"
ACTION_UNFORGET = "unforget"
ACTION_SKIP = "skip"
# #3223: an un-forget the plan's memory limit has no room for. Not a skip:
# its events stay unhandled, so the call after space was freed restores it.
ACTION_BLOCKED = "blocked"

CAUSE_MODIFIED_SINCE = "modified_since"
CAUSE_MERGED_BY_SLEEP = "merged_by_sleep"
CAUSE_DELETED_BY_OTHER = "deleted_by_other"
CAUSE_ALREADY_FORGOTTEN = "already_forgotten"
CAUSE_ALREADY_RESTORED = "already_restored"
CAUSE_RESOURCE_ROW = "resource_row"
CAUSE_PURGED = "purged"
CAUSE_PRIOR_ERASED = "prior_erased"
CAUSE_NOT_PERMITTED = "not_permitted"
# #3091: a stored conversation turn the session forgot stays deleted when its
# context no longer passes the stored-turn private-target rule (shared,
# public, a resource or connector context, or a live share key), or when the
# workspace's turn pool has no room for it.
CAUSE_TURN_NOT_PRIVATE = "turn_not_private"
CAUSE_TURN_POOL_FULL = "turn_pool_full"
#: The cause of every ``blocked`` item (not a ``SKIP_CAUSES`` member).
CAUSE_MEMORY_LIMIT = "memory_limit"
SKIP_CAUSES: tuple[str, ...] = (
    CAUSE_MODIFIED_SINCE,
    CAUSE_MERGED_BY_SLEEP,
    CAUSE_DELETED_BY_OTHER,
    CAUSE_ALREADY_FORGOTTEN,
    CAUSE_ALREADY_RESTORED,
    CAUSE_RESOURCE_ROW,
    CAUSE_PURGED,
    CAUSE_PRIOR_ERASED,
    CAUSE_NOT_PERMITTED,
    CAUSE_TURN_NOT_PRIVATE,
    CAUSE_TURN_POOL_FULL,
)

_TEXT_FIELDS = frozenset({"summary", "context_summary", "content"})
# ``partial`` is not final: its failed items are retried by the next call.
_FINAL_STATUSES = frozenset({SESSION_ROLLBACK_COMPLETED})
_COUNT_KEYS = (
    "forgotten",
    "restored",
    "updated_restored",
    "skipped",
    "failed",
    "chunks_requeued",
    "points_requeued",
)


class SessionNotFoundError(Exception):
    """No event of this session is addressable by the caller in the context.

    Raised identically for a session id never used and for another
    principal's session: there is no existence oracle.
    """


class NoWritesInWindowError(Exception):
    """The caller's principal has no API write in the window in the context (#2121).

    Says nothing about other principals: the window predicate cannot reach
    their rows.
    """


class AlreadyRolledBackError(Exception):
    """The session's rollback is ``completed`` and it wrote nothing since."""

    def __init__(self, rollback_id: int | None, status: str) -> None:
        super().__init__(status)
        self.rollback_id = rollback_id
        self.status = status


# ---------------------------------------------------------------------------
# Addressing: which session, whose events
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SessionScope:
    """The events a rollback addresses: one session, or one window (#2121).

    Session mode (``session_id``): ``principal`` is the session's principal;
    None is a context owner's rollback, which covers every principal's
    events under ``session_id`` in the context.

    Window mode (``since`` / ``until``, naive UTC, ``[since, until)``): the
    principal's own events in the window, any session or none. The
    principal is required — there is no owner override in this mode.
    """

    context_id: UUID
    session_id: str | None
    principal: SessionPrincipal | None
    since: datetime | None = None
    until: datetime | None = None

    def __post_init__(self) -> None:
        if (self.session_id is None) == (self.since is None):
            raise ValueError("SessionScope takes exactly one of session_id or since")
        if self.since is None:
            if self.until is not None:
                raise ValueError("until needs since")
            return
        if self.until is None:
            raise ValueError("a window needs until")
        if self.until <= self.since:
            raise ValueError("until must be later than since")
        if self.until - self.since > MAX_ROLLBACK_WINDOW:
            raise ValueError("a window is at most MAX_ROLLBACK_WINDOW wide")
        if self.principal is None:
            raise ValueError("a window is always the caller's own principal")

    @property
    def window(self) -> bool:
        """True for the window mode (#2121)."""
        return self.since is not None


async def context_role(db: AsyncSession, user_id: str, context_id: UUID) -> ContextRole | None:
    """The caller's effective role on the context, or None when they have none."""
    from services.capacity_lock import CapacityPolicy
    from services.permission_service import PermissionService
    from utils.exceptions import AuthorizationError, NotFoundException

    try:
        _context, role = await PermissionService(db).check_context_access(
            user_id, context_id, ContextRole.VIEWER, capacity=CapacityPolicy.ALLOWED
        )
    except (AuthorizationError, NotFoundException):
        return None
    return role


async def addressable_principal(
    db: AsyncSession, user_id: str, role: ContextRole | None
) -> SessionPrincipal | None:
    """The principal whose sessions this caller may address; None = every one.

    A context OWNER (workspace owner/admin included) may name any session in
    the context. Everyone else — and every agent credential, owner or not, so
    an agent can only ever reach its own agent's sessions — addresses only
    the sessions written with its own sub, or an account linked to it
    (#2114), and its own credential's agent (``caller_principal_linked``).
    """
    from auth.agent_scope import get_agent_scope

    if role == ContextRole.OWNER and get_agent_scope() is None:
        return None
    return await caller_principal_linked(db, user_id)


def _scope_predicates(scope: SessionScope) -> list[ColumnElement[bool]]:
    """Every event of the scope in the context, any writer.

    Window mode: the principal's events with ``since <= at < until``
    (``idx_memory_revisions_actor_at``).
    """
    preds: list[ColumnElement[bool]] = [MemoryRevision.context_id == scope.context_id]
    if scope.window:
        assert scope.principal is not None  # SessionScope.__post_init__
        preds += [
            principal_predicate(
                MemoryRevision.actor_user_id, MemoryRevision.agent_id, scope.principal
            ),
            MemoryRevision.at >= scope.since,
            MemoryRevision.at < scope.until,
        ]
        return preds
    preds.append(MemoryRevision.session_id == scope.session_id)
    if scope.principal is not None:
        preds.append(
            principal_predicate(
                MemoryRevision.actor_user_id, MemoryRevision.agent_id, scope.principal
            )
        )
    return preds


def _api_event_predicates(scope: SessionScope) -> list[ColumnElement[bool]]:
    """The session's own API writes — what a rollback reverses.

    The rollback's own events (``writer='rollback'``) are never reversed by a
    rollback; they count as another writer's events instead. Nor is the
    person's revert of Sleep's lane picks (#3245, ``lane_retype_revision``):
    undoing it would put back a ``fact`` the ledger no longer manages.
    """
    return [
        *_scope_predicates(scope),
        MemoryRevision.writer == REVISION_WRITER_API,
        not_(lane_retype_revision()),
    ]


def _foreign_predicate(scope: SessionScope) -> ColumnElement[bool]:
    """An event that is NOT one of the scope's API writes (NULL-safe).

    Window mode: the negation of the window predicate — another actor or
    agent, another writer, or outside the window. The principal's own write
    after ``until`` on a memory therefore skips it (``modified_since``); one
    before ``since`` is older than the window's first event there and blocks
    nothing. ``actor_user_id`` and ``at`` are NOT NULL.
    """
    if scope.window:
        assert scope.principal is not None
        return or_(
            not_(actor_predicate(MemoryRevision.actor_user_id, scope.principal)),
            MemoryRevision.agent_id.is_distinct_from(scope.principal.agent_id),
            MemoryRevision.writer != REVISION_WRITER_API,
            MemoryRevision.at < scope.since,
            MemoryRevision.at >= scope.until,
        )
    parts: list[ColumnElement[bool]] = [
        MemoryRevision.session_id.is_distinct_from(scope.session_id),
        MemoryRevision.writer != REVISION_WRITER_API,
    ]
    if scope.principal is not None:
        parts.append(not_(actor_predicate(MemoryRevision.actor_user_id, scope.principal)))
        parts.append(MemoryRevision.agent_id.is_distinct_from(scope.principal.agent_id))
    return or_(*parts)


def _record_principal_predicates(
    context_id: UUID, principal: SessionPrincipal | None
) -> list[ColumnElement[bool]]:
    """The rollback records of the principal: any sub of its link set (#2114).

    A linked identity sees and continues the other's unfinished rollback.
    """
    return [
        MemorySessionRollback.context_id == context_id,
        MemorySessionRollback.principal_user_id.is_(None)
        if principal is None
        else actor_predicate(MemorySessionRollback.principal_user_id, principal),
        MemorySessionRollback.agent_id.is_(None)
        if principal is None or principal.agent_id is None
        else MemorySessionRollback.agent_id == principal.agent_id,
    ]


def _target_predicates(scope: SessionScope) -> list[ColumnElement[bool]]:
    """The ``memory_session_rollbacks`` rows of this scope.

    One row per sub of the principal's link set at most (the unique key is
    per sub): ``_target_record`` picks one.
    """
    preds = _record_principal_predicates(scope.context_id, scope.principal)
    if scope.window:
        return [
            *preds,
            MemorySessionRollback.session_id.is_(None),
            MemorySessionRollback.window_since == scope.since,
            MemorySessionRollback.window_until == scope.until,
        ]
    return [*preds, MemorySessionRollback.session_id == scope.session_id]


async def unfinished_window_until(
    db: AsyncSession, context_id: UUID, principal: SessionPrincipal, since: datetime
) -> datetime | None:
    """The ``until`` of the principal's unfinished rollback of a window from ``since``.

    A follow-up call that omits ``until`` continues that record instead of
    opening a new window ending now (#2121); None when there is none (the
    caller then ends the window now). The newest such record wins.
    """
    return await db.scalar(
        select(MemorySessionRollback.window_until)
        .where(
            *_record_principal_predicates(context_id, principal),
            MemorySessionRollback.session_id.is_(None),
            MemorySessionRollback.window_since == since,
            MemorySessionRollback.status.in_(
                (SESSION_ROLLBACK_IN_PROGRESS, SESSION_ROLLBACK_PARTIAL)
            ),
        )
        .order_by(MemorySessionRollback.id.desc())
        .limit(1)
    )


# ---------------------------------------------------------------------------
# The planner (pure)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SessionEvent:
    """One of the session's API writes on a memory."""

    id: int
    memory_id: UUID
    kind: str
    version: int
    prior: dict[str, Any]
    actor_user_id: str


@dataclass(frozen=True)
class MemoryState:
    """The memory as it is now (read under the row lock when executing)."""

    exists: bool
    deleted: bool = False
    deleted_by: str | None = None
    version: int = 1
    resource_row: bool = False
    # Another writer's event after the session's first event on this memory.
    foreign_after: bool = False
    # #3245: lane retypes (``lane_retype_revision``) after the session's last
    # event: each moved ``version`` by one and is not another writer's edit.
    lane_after: int = 0
    # #3245: the type written instead of ``fact`` when the ``fact`` the
    # session's retype replaced was Sleep's lane pick (``_sleep_fact_prior``);
    # None: what the session's prior says.
    sleep_fact_prior: str | None = None
    permitted: bool = True
    # #3091: a stored conversation turn (``source = TURN_SOURCE``), and whether
    # its context may hold live stored turns now (``turn_restore_allowed``).
    turn_row: bool = False
    turn_private: bool = True
    # The versioned fields as stored (``versioned_snapshot``).
    current: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PlanItem:
    """What the rollback does to one memory."""

    memory_id: UUID
    kind: str  # what the session did: created / updated / forgotten
    action: str
    cause: str | None = None
    values: dict[str, Any] = field(default_factory=dict)
    unforget: bool = False
    unforget_deleted_by: str | None = None
    event_ids: tuple[int, ...] = ()
    # #2266: on a restore of values, the lowest version among the session's
    # ``updated`` events it reverts; the restore row stamps it as
    # ``restored_from`` so an erasure's walk knows the block exactly.
    from_version: int | None = None

    def as_dict(self) -> dict[str, Any]:
        item: dict[str, Any] = {
            "memory_id": str(self.memory_id),
            "kind": self.kind,
            "action": self.action,
        }
        if self.cause:
            item["cause"] = self.cause
        if self.action == ACTION_RESTORE:
            item["fields"] = sorted(self.values)
            if self.unforget:
                item["unforget"] = True
        return item


async def unforget_row(
    db: AsyncSession,
    memory: Any,
    *,
    context_id: UUID,
    deleted_by: str,
    actor_user_id: str,
    writer: str,
    provenance: WriteProvenance,
    at: datetime,
) -> None:
    """Make the forget tombstone ``memory`` is live again and log its ``restored`` event.

    The one un-forget step of ``rollback_session`` (``writer='rollback'``) and
    of ``restore_memory`` (#3216, ``writer='api'``). The caller holds the row
    lock and has judged the tombstone; ``deleted_by`` is the forgetting actor
    it judged, so a tombstone that changed since is refused by the UPDATE
    (``restore_forget_tombstone_stmt``) and raises here. The caller owns the
    point: it holds the point-writer lock to its commit and embeds the row,
    left ``pending`` here, after it (#3223). An erased author's row keeps its
    terminal embedding state: its points are gone by design (#2363).

    Raises:
        RuntimeError: the UPDATE matched no row.
    """
    from services.sleep.merge_retention import restore_forget_tombstone_stmt

    result = await db.execute(
        restore_forget_tombstone_stmt(
            memory.id,
            context_id=context_id,
            deleted_by=deleted_by,
            agent_id=provenance.agent_id,
            session_id=provenance.session_id,
        )
    )
    if cast(CursorResult[Any], result).rowcount != 1:
        # The row was read under its lock, so this is not expected.
        raise RuntimeError("tombstone changed under the row lock")
    await db.refresh(memory)
    if (
        memory.embedding_suppressed_at is None
        and memory.embedding_error != ERASED_AUTHOR_EMBEDDING_ERROR
    ):
        memory.embedding_status = "pending"
        memory.embedding_retry_count = 0
        memory.embedding_error = None
    record_revision(
        db,
        memory,
        kind=REVISION_KIND_RESTORED,
        actor_user_id=actor_user_id,
        at=at,
        writer=writer,
        provenance=provenance,
    )


def combined_prior(updates: list[SessionEvent]) -> tuple[dict[str, Any], bool]:
    """The values from before the earliest of ``updates`` changed each field.

    ``updates`` oldest first. A field's value is the ``prior`` of the first
    update that changed it. Returns ``(values, erased)``: ``erased`` is True
    when such a first ``prior`` lost the field to erasure (the old value is
    gone, so the memory cannot be put back whole). Marker keys are never
    values.
    """
    values: dict[str, Any] = {}
    seen: set[str] = set()
    erased = False
    for event in updates:
        # #2043's erasure markers, read only through the memory_versions
        # helpers so the marker keys are never values. ``erased`` names a
        # field the event changed whose overwritten value is gone. The
        # ``scrubbed`` marker is not read: it says the LIVE value is gone (the
        # memory's author was erased) and sits on every ``updated`` event of
        # such a memory whatever the event changed, while erasure strips a
        # changed ``details`` and marks it ``erased`` — so a session that
        # edited only the tags of an erased author's memory still gets its
        # tags back (v0.113.0 review F3).
        lost = set(prior_erased(event.prior))
        kept = prior_values(event.prior)
        for name in VERSIONED_FIELDS:
            if name in seen:
                continue
            if name in lost:
                erased = True
                seen.add(name)
            elif name in kept:
                values[name] = kept[name]
                seen.add(name)
    return values, erased


def plan_memory(events: list[SessionEvent], state: MemoryState) -> PlanItem:
    """Decide what the rollback does to one memory (see the module table).

    Args:
        events: The session's unhandled API events on the memory, oldest first.
        state: The memory now.
    """
    first, last = events[0], events[-1]
    kind = REVISION_KIND_CREATED if first.kind == REVISION_KIND_CREATED else last.kind
    ids = tuple(e.id for e in events)

    def skip(cause: str) -> PlanItem:
        return PlanItem(first.memory_id, kind, ACTION_SKIP, cause=cause, event_ids=ids)

    if not state.exists:
        return skip(CAUSE_PURGED)
    if state.resource_row:
        return skip(CAUSE_RESOURCE_ROW)
    if not state.permitted:
        return skip(CAUSE_NOT_PERMITTED)
    # #3245: a lane retype since (Sleep's pick, eviction or withdrawal, or
    # the person's revert of a pick) moved the version and is not another
    # writer's edit: the rollback goes on around it. A ``type`` the session
    # changed is still put back below; otherwise the row keeps the type the
    # lane retype left, and the ledger stays as it is (the next pass reads
    # the row as it is then: a pick whose text the rollback put back is
    # judged again, one whose type it changed away from ``fact`` is recorded
    # as the person's retype).
    if state.foreign_after or state.version != last.version + state.lane_after:
        return skip(CAUSE_MODIFIED_SINCE)
    forgotten_by_session = (
        state.deleted
        and last.kind == REVISION_KIND_FORGOTTEN
        and state.deleted_by == last.actor_user_id
    )
    if state.deleted and not forgotten_by_session:
        return skip(
            CAUSE_MERGED_BY_SLEEP
            if state.deleted_by in SLEEP_TOMBSTONE_DELETED_BY
            else CAUSE_DELETED_BY_OTHER
        )
    if first.kind == REVISION_KIND_CREATED:
        if state.deleted:
            return skip(CAUSE_ALREADY_FORGOTTEN)
        return PlanItem(first.memory_id, kind, ACTION_FORGET, event_ids=ids)
    if state.deleted and first.kind == REVISION_KIND_RESTORED:
        # Deleted before the session restored it, and deleted again now:
        # un-forgetting would leave a live memory the session did not start with.
        return skip(CAUSE_ALREADY_FORGOTTEN)
    if state.deleted and state.turn_row and not state.turn_private:
        return skip(CAUSE_TURN_NOT_PRIVATE)
    updates = [e for e in events if e.kind == REVISION_KIND_UPDATED]
    values, erased = combined_prior(updates)
    if erased:
        return skip(CAUSE_PRIOR_ERASED)
    if state.sleep_fact_prior is not None and _is_fact(values.get("type")):
        # #3245: the ``fact`` before the session was Sleep's pick, which the
        # session's retype declined: the row gets the type the pick replaced.
        values["type"] = state.sleep_fact_prior
    # A field the session changed and changed back needs no write.
    values = {
        name: value
        for name, value in values.items()
        if _comparable(name, value) != _comparable(name, state.current.get(name))
    }
    if values:
        return PlanItem(
            first.memory_id,
            kind,
            ACTION_RESTORE,
            values=values,
            unforget=state.deleted,
            unforget_deleted_by=last.actor_user_id if state.deleted else None,
            event_ids=ids,
            from_version=min(e.version for e in updates),
        )
    if state.deleted:
        return PlanItem(
            first.memory_id,
            kind,
            ACTION_UNFORGET,
            unforget=True,
            unforget_deleted_by=last.actor_user_id,
            event_ids=ids,
        )
    return skip(CAUSE_ALREADY_RESTORED)


def _is_fact(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() == USER_FACTS_TYPE


def _restores_fact(item: PlanItem) -> bool:
    """Whether a planned restore writes ``fact`` as the row's type."""
    return item.action == ACTION_RESTORE and _is_fact(item.values.get("type"))


async def _sleep_fact_prior(
    db: AsyncSession, memory: Any, session_events: list[SessionEvent]
) -> str | None:
    """The type to restore instead of ``fact`` (#3245), or ``None``.

    Read only, no lock, and only for a restore that writes ``fact``
    (``_restores_fact``): ``lane_picks.sleep_fact_prior`` on the session's
    first ``updated`` event that changed the type, the one whose ``prior``
    the restored ``fact`` is (``combined_prior``). A rollback never makes a
    row Sleep's pick and never writes or locks the lane ledger.
    """
    from services.lane_picks import sleep_fact_prior

    retype_id = next(
        (
            event.id
            for event in session_events
            if event.kind == REVISION_KIND_UPDATED and "type" in prior_values(event.prior)
        ),
        None,
    )
    if retype_id is None:
        return None
    return await sleep_fact_prior(db, memory_id=memory.id, retype_id=retype_id)


def plan_counts(items: list[PlanItem]) -> dict[str, int]:
    counts = {
        ACTION_FORGET: 0,
        ACTION_RESTORE: 0,
        ACTION_UNFORGET: 0,
        ACTION_SKIP: 0,
        ACTION_BLOCKED: 0,
    }
    for item in items:
        counts[item.action] += 1
    return counts


# ---------------------------------------------------------------------------
# Reading the batch
# ---------------------------------------------------------------------------


@dataclass
class _Batch:
    items: list[PlanItem]
    memories: dict[UUID, Any]
    events: int
    remaining: int
    # A dry run's forecast of the memory limit (``_forecast_memory_room``).
    memory_cap: dict[str, Any] | None = None


async def _scope_exists(db: AsyncSession, scope: SessionScope) -> bool:
    """Whether the scope has an event to address.

    A session exists with any of its events; a window only with an API write
    of the principal — rollback-written events alone are nothing to undo.
    """
    preds = _api_event_predicates(scope) if scope.window else _scope_predicates(scope)
    return bool(await db.scalar(select(exists().where(*preds))))


async def _unhandled_count(db: AsyncSession, scope: SessionScope) -> int:
    return int(
        await db.scalar(
            select(func.count())
            .select_from(MemoryRevision)
            .where(*_api_event_predicates(scope), MemoryRevision.undone_by.is_(None))
        )
        or 0
    )


async def _handled_exists(db: AsyncSession, scope: SessionScope) -> bool:
    return bool(
        await db.scalar(
            select(
                exists().where(*_api_event_predicates(scope), MemoryRevision.undone_by.is_not(None))
            )
        )
    )


async def _read_batch(
    db: AsyncSession, scope: SessionScope, user_id: str, workspace_id: UUID, *, lock: bool
) -> _Batch:
    """The next batch's plan: live memories, then tombstones (stored turns
    before curated ones), each newest first, ≤ the event cap.

    Live rows first (#3223): their forgets free room on the plan's memory
    limit, so the tombstones a full batch would block cannot keep the
    forgets that make room for them out of every call. Stored turns before
    curated tombstones for the same reason: the memory limit never blocks a
    turn (its own pool does), so a full batch of blocked curated un-forgets
    cannot hide one behind the cap.

    Executing (``lock``), the batch's memory rows are locked before their
    events are read: a write that held a row lock when the groups were read
    (the session's own ``update_memory`` racing its rollback) has committed
    its event by the time the lock is granted, so the plan sees it as one of
    the session's events instead of skipping the memory as ``modified_since``
    and marking its earlier events handled for good (v0.113.0 review F7).
    """
    unhandled = [*_api_event_predicates(scope), MemoryRevision.undone_by.is_(None)]
    groups = (
        await db.execute(
            select(
                MemoryRevision.memory_id,
                func.max(MemoryRevision.id).label("last_id"),
                func.count().label("n"),
            )
            .select_from(MemoryRevision)
            .outerjoin(Memory, Memory.id == MemoryRevision.memory_id)
            .where(*unhandled)
            .group_by(MemoryRevision.memory_id)
            .order_by(
                func.bool_or(Memory.deleted_at.is_not(None)),
                # among tombstones, stored turns first: their own pool has
                # room when the memory limit blocks every curated one
                func.bool_or(Memory.source.is_distinct_from(TURN_SOURCE)),
                func.max(MemoryRevision.id).desc(),
            )
            .limit(MAX_ROLLBACK_EVENTS_PER_CALL)
        )
    ).all()
    chosen: list[UUID] = []
    taken = 0
    for group in groups:
        if chosen and taken + group.n > MAX_ROLLBACK_EVENTS_PER_CALL:
            break
        chosen.append(group.memory_id)
        taken += int(group.n)
    if not chosen:
        return _Batch(items=[], memories={}, events=0, remaining=await _unhandled_count(db, scope))

    stmt = select(Memory).where(Memory.id.in_(chosen)).order_by(Memory.id)
    if lock:
        # Id order, like every multi-row lock here (backend rules, #1985).
        # FOR NO KEY UPDATE: the rollback never changes a key, and the
        # stronger FOR UPDATE would also wait on every KEY SHARE a foreign
        # key check holds, such as a Sleep run's uncommitted ledger row on a
        # memory it judged (#3245), while this call holds the workspace row.
        stmt = stmt.with_for_update(key_share=True).execution_options(populate_existing=True)
    memories = {m.id: m for m in (await db.execute(stmt)).scalars()}
    # Counted after the lock, with the events below, so ``remaining`` includes
    # an event committed while the lock was awaited.
    total = await _unhandled_count(db, scope)
    rows = (
        await db.execute(
            select(MemoryRevision)
            .where(*unhandled, MemoryRevision.memory_id.in_(chosen))
            .order_by(MemoryRevision.id)
        )
    ).scalars()
    events: dict[UUID, list[SessionEvent]] = defaultdict(list)
    for r in rows:
        events[r.memory_id].append(
            SessionEvent(
                id=r.id,
                memory_id=r.memory_id,
                kind=r.kind,
                version=r.version,
                prior=dict(r.prior or {}),
                actor_user_id=r.actor_user_id,
            )
        )
    # The newest event by anyone else on each memory, compared with the
    # session's first one there; and (#3245) the versions lane retypes left,
    # which are neither the session's events nor another writer's.
    lane = lane_retype_revision()
    foreign_last: dict[UUID, int] = {}
    lane_versions: dict[UUID, list[int]] = {}
    for memory_id, newest, versions in (
        await db.execute(
            select(
                MemoryRevision.memory_id,
                func.max(MemoryRevision.id).filter(not_(lane)),
                func.array_agg(MemoryRevision.version).filter(lane),
            )
            .where(MemoryRevision.memory_id.in_(chosen), or_(_foreign_predicate(scope), lane))
            .group_by(MemoryRevision.memory_id)
        )
    ).all():
        if newest is not None:
            foreign_last[memory_id] = newest
        if versions:
            lane_versions[memory_id] = list(versions)
    check = _WriteCheck(db, user_id, workspace_id, scope.context_id)
    permitted = {
        memory_id: await check(memory, memory.type) for memory_id, memory in memories.items()
    }

    turn_private = True
    turn_room: int | None = None
    if any(_is_forgotten_turn(m) for m in memories.values()):
        from services.turn_store import turn_restore_allowed

        turn_private = await turn_restore_allowed(db, scope.context_id)
        turn_room = await _turn_room(db, workspace_id)

    items: list[PlanItem] = []
    for memory_id in chosen:
        session_events = events.get(memory_id)
        if not session_events:
            continue  # handled by a concurrent call between the two reads
        memory = memories.get(memory_id)
        if memory is None:
            state = MemoryState(exists=False)
        else:
            foreign = foreign_last.get(memory_id)
            state = MemoryState(
                exists=True,
                deleted=memory.deleted_at is not None,
                deleted_by=memory.deleted_by,
                version=memory.version,
                resource_row=memory.resource_id is not None,
                foreign_after=foreign is not None and foreign > session_events[0].id,
                lane_after=sum(
                    1
                    for version in lane_versions.get(memory_id, ())
                    if version > session_events[-1].version
                ),
                permitted=permitted.get(memory_id, False),
                turn_row=memory.source == TURN_SOURCE,
                turn_private=turn_private,
                current=versioned_snapshot(memory),
            )
        item = plan_memory(session_events, state)
        if memory is not None and _restores_fact(item):
            prior = await _sleep_fact_prior(db, memory, session_events)
            if prior is not None:
                item = plan_memory(session_events, replace(state, sleep_fact_prior=prior))
        item = await _judge_restored_type(item, memory, check)
        if item.unforget and memory is not None and memory.source == TURN_SOURCE:
            if turn_room is not None:
                if turn_room <= 0:
                    item = _skipped(item, CAUSE_TURN_POOL_FULL)
                else:
                    turn_room -= 1
        items.append(item)
    items = _defer_extra_unforgets(items, memories)
    memory_cap: dict[str, Any] | None = None
    if not lock:
        items, memory_cap = await _forecast_memory_room(db, workspace_id, items, memories)
    # A blocked item's events stay unhandled: part of what remains.
    events_taken = sum(len(item.event_ids) for item in items if item.action != ACTION_BLOCKED)
    return _Batch(
        items=items,
        memories=memories,
        events=events_taken,
        remaining=max(total - events_taken, 0),
        memory_cap=memory_cap,
    )


def _is_forgotten_turn(memory: Any) -> bool:
    return memory.source == TURN_SOURCE and memory.deleted_at is not None


def _counts_on_memory_limit(memory: Any) -> bool:
    """Whether ``memory`` is on the plan's memory count (a stored turn is not)."""
    return memory is not None and memory.source != TURN_SOURCE


async def _forecast_memory_room(
    db: AsyncSession, workspace_id: UUID, items: list[PlanItem], memories: Mapping[UUID, Any]
) -> tuple[list[PlanItem], dict[str, Any] | None]:
    """A dry run's ``items`` with the un-forgets the memory limit has no room for
    ``blocked`` (#3223), and the forecast's numbers when any is.

    Unlocked, from the two numbers ``check_memory_quota`` compares (like
    ``_turn_room``): the room left plus the session's own creations this
    batch forgets. The un-forgets take it in execution order (``run``: after
    the forgets, value edits first, then un-forgets in plan order; stored
    turns run before them but take none of it). An execution decides with
    the gate itself, never with this.
    """
    if not any(
        item.unforget and _counts_on_memory_limit(memories.get(item.memory_id)) for item in items
    ):
        return items, None
    from models.auth import Workspace
    from services.effective_quota_service import EffectiveQuotaService
    from services.memory_counts import count_live_memories
    from services.plan_headroom import memory_cap_remedies

    limit = int(
        (await EffectiveQuotaService(db).get_effective_quotas(workspace_id))["memory_limit"]
    )
    current = await count_live_memories(db, workspace_id)
    room = (
        limit
        - current
        + sum(
            1
            for item in items
            if item.action == ACTION_FORGET
            and _counts_on_memory_limit(memories.get(item.memory_id))
        )
    )
    planned: list[PlanItem] = []
    blocked = 0
    for item in items:
        if item.unforget and _counts_on_memory_limit(memories.get(item.memory_id)):
            if room <= 0:
                item = _blocked(item)
                blocked += 1
            else:
                room -= 1
        planned.append(item)
    if not blocked:
        return planned, None
    plan = await db.scalar(select(Workspace.plan_name).where(Workspace.id == workspace_id))
    return planned, {"current": current, "limit": limit, "remedies": memory_cap_remedies(plan)}


def _blocked(item: PlanItem) -> PlanItem:
    return PlanItem(
        item.memory_id,
        item.kind,
        ACTION_BLOCKED,
        cause=CAUSE_MEMORY_LIMIT,
        event_ids=item.event_ids,
    )


async def _turn_room(db: AsyncSession, workspace_id: UUID) -> int:
    """How many more live stored turns the workspace's pool takes now
    (``QuotaService.check_turn_quota``'s count and limit)."""
    from services.effective_quota_service import EffectiveQuotaService
    from services.memory_counts import count_live_turns

    quotas = await EffectiveQuotaService(db).get_effective_quotas(workspace_id)
    return int(quotas["turn_memory_limit"]) - await count_live_turns(db, workspace_id)


def _skipped(item: PlanItem, cause: str) -> PlanItem:
    return PlanItem(item.memory_id, item.kind, ACTION_SKIP, cause=cause, event_ids=item.event_ids)


def _defer_extra_unforgets(items: list[PlanItem], memories: Mapping[UUID, Any]) -> list[PlanItem]:
    """Keep ``MAX_UNFORGETS_PER_CALL`` un-forgets, stored turns first; the rest wait.

    Stored turns are chosen before curated memories (#3223): the memory
    limit may refuse a curated un-forget, and a full cap of refused ones
    would otherwise hold an older turn back on every call although its own
    pool has room. A deferred item's events stay unhandled, so the next call
    plans it again.
    """
    unforgets = [i for i, item in enumerate(items) if item.unforget]
    if len(unforgets) <= MAX_UNFORGETS_PER_CALL:
        return items
    # Stable sort: turns first, plan order within each group.
    unforgets.sort(key=lambda i: _counts_on_memory_limit(memories.get(items[i].memory_id)))
    deferred = set(unforgets[MAX_UNFORGETS_PER_CALL:])
    return [item for i, item in enumerate(items) if i not in deferred]


class _WriteCheck:
    """forget's per-memory write check, once per (author, type, source) group."""

    def __init__(self, db: AsyncSession, user_id: str, workspace_id: UUID, context_id: UUID):
        from services.permission_service import PermissionService

        self._perm = PermissionService(db)
        self._user_id = user_id
        self._workspace_id = workspace_id
        self._context_id = context_id
        self._decided: dict[tuple[str, str, str | None], bool] = {}
        self._deny_recorded = False

    async def __call__(self, memory: Any, memory_type: str | None) -> bool:
        """Whether the caller may write ``memory`` as a memory of ``memory_type``
        (an unknown type, None, is refused).

        #3165 (D6): the first refusal writes the request's one deny row,
        naming the rolled-back context.
        """
        ok = await self._decide(memory, memory_type)
        # A slot-suspended workspace's refusal is no access cause: no row.
        if (
            not ok
            and not self._deny_recorded
            and getattr(self._perm, "last_refusal_was_slot", False) is not True
        ):
            self._deny_recorded = True
            from services.memory_access_event_writer import emit_request_deny

            await emit_request_deny(
                "update", self._user_id, access="write", context_id=self._context_id
            )
        return ok

    async def _decide(self, memory: Any, memory_type: str | None) -> bool:
        from services.permission_service import CallerId, MemoryAuthorId

        if memory_type is None:
            return False
        group = (memory.user_id, memory_type, memory.source_type)
        if group not in self._decided:
            self._decided[group] = await self._perm.can_access_memory(
                user_id=CallerId(self._user_id),
                memory_user_id=MemoryAuthorId(memory.user_id),
                workspace_id=self._workspace_id,
                context_id=self._context_id,
                access="write",
                # Deny-capture identity: the rollback rewrites or removes the
                # memory, the audit vocabulary's ``update``.
                operation="update",
                memory_id=memory.id,
                memory_type=memory_type,
                memory_source_type=memory.source_type,
            )
        return self._decided[group]


async def _judge_restored_type(item: PlanItem, memory: Any, check: _WriteCheck) -> PlanItem:
    """``item``, or a ``not_permitted`` skip when it would put back a type the
    caller may not write.

    The write check judged the live type; a restore that writes another type
    back is judged under that type too, as ``reference(version=N)`` judges an
    earlier version's type, so the binding's per-memory type filter applies
    to what the rollback writes. Only a planned restore is judged: a memory
    skipped for another cause keeps that cause, and no check (nor its deny
    audit) runs for a type that is not written.
    """
    if item.action != ACTION_RESTORE or "type" not in item.values:
        return item
    if await check(memory, item.values["type"]):
        return item
    return PlanItem(
        item.memory_id,
        item.kind,
        ACTION_SKIP,
        cause=CAUSE_NOT_PERMITTED,
        event_ids=item.event_ids,
    )


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PayloadSync:
    """One restored memory's vector payload patch, applied after the commit.

    ``fields`` are the restored versioned fields; ``updates`` /
    ``delete_keys`` the patch built from the row at the restore, used only
    when ``finish`` has no session to re-read the row with (a re-read that
    fails skips the patch, #2346).
    """

    memory_id: UUID
    collection: str
    fields: tuple[str, ...]
    updates: dict[str, Any]
    delete_keys: tuple[str, ...]
    cascade_chunks: bool
    # The point patched: the memory's own id, or a resource-indexer row's
    # point (#2100, ``metadata_patch_target``).
    point_id: UUID | None = None

    @property
    def target(self) -> UUID:
        return self.point_id if self.point_id is not None else self.memory_id


@dataclass
class RollbackResult:
    """What one ``rollback_session`` call did (or, on a dry run, would do)."""

    dry_run: bool
    items: list[PlanItem]
    events: int
    remaining: int
    rollback_id: int | None = None
    status: str | None = None  # the rollback row's status after this call
    summary: dict[str, Any] = field(default_factory=dict)  # this call
    totals: dict[str, Any] = field(default_factory=dict)  # every call so far
    errors: list[str] = field(default_factory=list)
    correlation_id: str | None = None
    # Work for after the commit (``finish``).
    reembed_ids: list[UUID] = field(default_factory=list)
    restored_ids: list[UUID] = field(default_factory=list)
    forgotten_ids: list[UUID] = field(default_factory=list)
    # (memory id, point id, collection), queued in this call's transaction (#2480).
    forgotten_points: list[PointDelete] = field(default_factory=list)
    collection: str | None = None
    payload_syncs: list[PayloadSync] = field(default_factory=list)
    # (workspace_id, requested_by, context_id) for the access-event audit.
    audit: tuple[UUID, str, UUID] | None = None
    # #3223: un-forgets the plan's memory limit kept back (``blocked``), and
    # ``{current, limit, remedies}``: the gate's refusal, or a dry run's
    # forecast. None when nothing was blocked.
    blocked: int = 0
    blocked_events: int = 0
    memory_cap: dict[str, Any] | None = None

    @property
    def waits_for_room(self) -> bool:
        """Whether only freeing space lets a further call progress (#3223).

        True when something was blocked and either nothing else remains, or
        this call handled no event: its next call reads the same batch and
        handles nothing either. While other events remain (skips or a stored
        turn behind the event cap) a call still progresses, so repeated calls
        reach this state instead of stopping early or looping.
        """
        return bool(self.blocked) and (self.events == 0 or self.remaining == self.blocked_events)

    def listed_items(self) -> list[dict[str, Any]]:
        return [item.as_dict() for item in self.items[:MAX_LISTED_ITEMS]]


def _empty_summary() -> dict[str, Any]:
    # ``blocked`` is not a ``_COUNT_KEYS`` member: a blocked item is counted
    # again by every call until it fits, so it would inflate ``totals``.
    return {
        **dict.fromkeys(_COUNT_KEYS, 0),
        "skipped_items": [],
        "blocked": 0,
        "blocked_items": [],
        "errors": [],
    }


def _refusal_numbers(exc: QuotaExceededError | None) -> dict[str, Any] | None:
    """``{current, limit, remedies}`` of a memory-cap refusal."""
    if not isinstance(exc, QuotaExceededError):
        return None
    details = exc.details
    return {
        "current": details.get("current"),
        "limit": details.get("limit"),
        "remedies": list(details.get("remedies") or []),
    }


def _window_lock_key(context_id: UUID, principal: SessionPrincipal) -> str:
    """The window lock of a principal: one per link set and agent (#2114).

    Keyed by the set's canonical (smallest) sub, so two linked callers rolling
    back the same window serialize on one lock instead of both planning the
    same events.
    """
    agent = principal.agent_id or "-"
    return f"session_rollback:{context_id}:principal:{principal.canonical_user_id}:{agent}"


def _lock_key(scope: SessionScope) -> str:
    if scope.window:
        assert scope.principal is not None
        return _window_lock_key(scope.context_id, scope.principal)
    return f"session_rollback:{scope.context_id}:{scope.session_id}"


async def lock_window_principal(
    db: AsyncSession, context_id: UUID, principal: SessionPrincipal
) -> None:
    """Take the window-mode lock of one principal before resolving an omitted ``until``.

    The same transaction lock ``rollback_session`` takes for a window (it
    stacks), so two concurrent first calls resolve their window one after the
    other: the second sees the first's record and continues it instead of
    opening a second record at its own now.
    """
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": _window_lock_key(context_id, principal)},
    )


async def _lock_scope(db: AsyncSession, scope: SessionScope, workspace_id: UUID) -> None:
    """Serialize the rollbacks of one scope in one context, then lock the workspace row.

    Session mode: every rollback of one session id (whatever principal).
    Window mode: every window of one principal, so overlapping windows run
    one after the other. A session-mode and a window-mode rollback of the
    same principal take different locks; they meet on the memory row locks
    and the ``undone_by IS NULL`` re-read, which keeps an event from being
    reversed twice.

    The workspace row lock (``lock_workspace_for_update``) is held to the
    commit. It is the one ``check_memory_quota`` (``remember``,
    ``restore_memory``, #3223), the turn pool gate and the sharing guards
    take (#3091), so the plan count an un-forget is judged by, the turn pool
    and the private-target reads stay true until the commit, and a guard
    counts what this call makes live. The order is every such writer's:
    scope lock, workspace row, rollback record, memory rows (id order),
    point-writer lock (shared).
    """
    from services.workspace_locks import lock_workspace_for_update

    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": _lock_key(scope)},
    )
    await lock_workspace_for_update(db, workspace_id)


async def _mark_handled(db: AsyncSession, event_ids: list[int], rollback_id: int) -> None:
    if not event_ids:
        return
    await db.execute(
        update(MemoryRevision)
        .where(MemoryRevision.id.in_(event_ids), MemoryRevision.undone_by.is_(None))
        .values(undone_by=rollback_id)
        .execution_options(synchronize_session=False)
    )


class _Executor:
    """Runs one batch's items, each in a SAVEPOINT (#2065's rule)."""

    def __init__(
        self,
        db: AsyncSession,
        *,
        scope: SessionScope,
        workspace_id: UUID,
        requested_by: str,
        rollback_id: int,
        memories: dict[UUID, Any],
        classify: Callable[[BaseException], str],
        new_correlation_id: Callable[[], str],
        deadline: float | None = None,
    ) -> None:
        from services.memory_service import MemoryService

        self.db = db
        self.scope = scope
        self.workspace_id = workspace_id
        self.ws = str(workspace_id)
        self.ctx = str(scope.context_id)
        self.requested_by = requested_by
        self.rollback_id = rollback_id
        self.memories = memories
        self.classify = classify
        self.new_correlation_id = new_correlation_id
        self.provenance: WriteProvenance = current_provenance()
        self.service = MemoryService(db)
        self.summary = _empty_summary()
        self.correlation_id: str | None = None
        self.reembed_ids: list[UUID] = []
        self.restored_ids: list[UUID] = []
        self.forgotten_ids: list[UUID] = []
        self.forgotten_points: list[PointDelete] = []
        # The forget chunk in flight: its ids and points count only once its
        # SAVEPOINT is released (#2480).
        self._item_forgotten: tuple[list[UUID], list[PointDelete]] = ([], [])
        self.failed_events = 0
        self.collection: str | None = None
        # time.monotonic() after which no further item is started.
        self.deadline = deadline
        self.deferred: list[PlanItem] = []
        # #3223: un-forgets the plan's memory limit refused, and the first
        # refusal (its details are the reply's numbers).
        self.blocked: list[PlanItem] = []
        self.cap_refusal: QuotaExceededError | None = None
        self.payload_syncs: list[PayloadSync] = []
        self._item_syncs: list[PayloadSync] = []
        self._payload_target: tuple[str, bool] | None = None

    async def run(self, items: list[PlanItem]) -> None:
        skipped = [item for item in items if item.action == ACTION_SKIP]
        forgets = [item for item in items if item.action == ACTION_FORGET]
        # Value edits, then stored-turn un-forgets, then curated un-forgets
        # (a stable sort): nothing that does not need room on the memory
        # limit waits behind its refusal, nor is time-boxed after it, so a
        # call that handled nothing really is blocked (#3223).
        restores = sorted(
            (item for item in items if item.action in (ACTION_RESTORE, ACTION_UNFORGET)),
            key=lambda item: (item.unforget, self._needs_memory_room([item])),
        )
        for item in skipped:
            self.summary["skipped"] += 1
            self.summary["skipped_items"].append(
                {"memory_id": str(item.memory_id), "kind": item.kind, "cause": item.cause}
            )
        await _mark_handled(
            self.db, [i for item in skipped for i in item.event_ids], self.rollback_id
        )
        if any(item.unforget for item in restores):
            # Held to the commit, as restore_memory holds it: a queued point
            # delete of the session's forget drains only once the row is live
            # again, and then keeps the point (#1798). #2157: taken here, in
            # the outer transaction, not inside an item's SAVEPOINT — a failed
            # item's ROLLBACK TO SAVEPOINT releases the locks taken inside it,
            # and the forget collection below is resolved once, valid while
            # the lock keeps a concurrent embedding-model switch from
            # committing a new route.
            from db.point_writer_lock import hold_point_writer_lock

            await hold_point_writer_lock(self.db)
        if forgets:
            self.collection = await self._collection()
        units: list[tuple[list[PlanItem], Callable[[list[PlanItem]], Any]]] = [
            (forgets[start : start + FORGET_CHUNK], self._forget_chunk)
            for start in range(0, len(forgets), FORGET_CHUNK)
        ]
        units += [([item], self._restore) for item in restores]
        for index, (unit, work) in enumerate(units):
            if self.cap_refusal is not None and self._needs_memory_room(unit):
                # Nothing after the forgets frees room: no second count.
                self.blocked.extend(unit)
                continue
            if index and self._out_of_time():
                # Time-boxed (v0.113.0 review F2): the rest waits for the next
                # call, its events unhandled, so a slow embedding provider
                # cannot push the whole batch past the tool timeout — which
                # would roll everything back and replay the same batch on
                # every call. The first unit always runs: each call progresses.
                for _rest, _ in units[index:]:
                    self.deferred.extend(_rest)
                break
            await self._guarded(unit, work)

    def _out_of_time(self) -> bool:
        return self.deadline is not None and time.monotonic() >= self.deadline

    def _needs_memory_room(self, items: list[PlanItem]) -> bool:
        """Whether ``items`` is an un-forget the plan's memory limit counts."""
        return (
            len(items) == 1
            and items[0].unforget
            and _counts_on_memory_limit(self.memories.get(items[0].memory_id))
        )

    async def _guarded(self, items: list[PlanItem], work: Callable[[list[PlanItem]], Any]) -> None:
        event_ids = [i for item in items for i in item.event_ids]
        self._item_syncs = []
        self._item_forgotten = ([], [])
        try:
            async with self.db.begin_nested():
                await work(items)
                await _mark_handled(self.db, event_ids, self.rollback_id)
            self.restored_ids.extend(
                item.memory_id for item in items if item.action != ACTION_FORGET
            )
            # Only an item whose SAVEPOINT was released syncs its payload.
            self.payload_syncs.extend(self._item_syncs)
            # #2480: likewise only a released forget chunk's rows are
            # tombstones whose points finish() may delete; a rolled-back
            # chunk's rows are live again.
            forgotten_ids, forgotten_points = self._item_forgotten
            self.forgotten_ids.extend(forgotten_ids)
            self.forgotten_points.extend(forgotten_points)
            self.summary["forgotten"] += len(forgotten_ids)
        except QuotaExceededError as exc:
            from services.memory_cap_refusal import is_memory_cap

            if not is_memory_cap(exc):
                self._failed(items, event_ids, exc)
                return
            # #3223: neither a skip nor a failure. Its events stay unhandled,
            # so the call after space was freed restores it.
            self.cap_refusal = self.cap_refusal or exc
            self.blocked.extend(items)
        except Exception as exc:
            self._failed(items, event_ids, exc)

    def _failed(self, items: list[PlanItem], event_ids: list[int], exc: BaseException) -> None:
        # The SAVEPOINT rolled the item back whole, and its events stay
        # unhandled: the next call plans the item again from the row as it
        # is then (a transient vector-store or provider failure is retried,
        # never half-applied). The summary names it.
        self.failed_events += len(event_ids)
        self.correlation_id = self.correlation_id or self.new_correlation_id()
        cause = self.classify(exc)
        for item in items:
            logger.warning(
                "session_rollback_item_failed",
                memory_id=str(item.memory_id),
                action=item.action,
                cause=cause,
                correlation_id=self.correlation_id,
                exc_type=type(exc).__name__,
                exc=str(exc),
                exc_info=exc,
            )
            self.summary["failed"] += 1
            self.summary["errors"].append(
                f"Memory {item.memory_id} ({item.action}) failed: {cause} "
                f"(correlation_id {self.correlation_id})"
            )

    async def _collection(self) -> str:
        from services.context_routing import resolve_collection_name

        return await resolve_collection_name(self.db, self.scope.context_id)

    async def _forget_chunk(self, items: list[PlanItem]) -> None:
        """Forget what the session created: forget's own chunk statement.

        The rows' points are deleted after the commit (``finish``), not here:
        this call commits once, at its end, and a point deleted before a
        rollback of that transaction would leave a live row no vector search
        finds. The other way round is safe — a tombstone's point is never a
        hit (hits are hydrated from live rows). #2480: each point is queued
        here, inside the chunk's SAVEPOINT (#2476), so a chunk rolled back
        takes its queue rows with it and the drain retries a delete
        ``finish`` could not run.
        """
        from services.deferred_point_deletes import queue_point_deletes

        deleted, points = await self.service._soft_delete_chunk(
            self.requested_by,
            [item.memory_id for item in items],
            self.ws,
            self.ctx,
            writer=REVISION_WRITER_ROLLBACK,
        )
        # run() resolved the collection before the first forget chunk.
        collection = cast(str, self.collection)
        entries = [(mid, point, collection) for mid, point in points]
        await queue_point_deletes(self.db, entries)
        self._item_forgotten = (deleted, entries)

    async def _restore(self, items: list[PlanItem]) -> None:
        """Un-forget and/or put back the pre-session values of one memory."""
        (item,) = items
        memory = self.memories[item.memory_id]
        # #2135: one server-clock stamp per item, so a restored+edited memory
        # carries two events with one ``at`` (ascending ids) and the row's
        # ``updated_at`` equals the edit's ``at``.
        now = utcnow()
        if item.unforget and _counts_on_memory_limit(memory):
            # #3223: restore_memory's gate, under the workspace row lock
            # _lock_scope holds to the commit; the forgets ran before, so the
            # room they freed counts. A refusal blocks the item (_guarded).
            from services.quota_service import QuotaService

            await QuotaService(self.db).check_memory_quota(
                self.workspace_id, raise_on_exceeded=True
            )
        if item.unforget:
            await unforget_row(
                self.db,
                memory,
                context_id=self.scope.context_id,
                deleted_by=cast(str, item.unforget_deleted_by),
                actor_user_id=self.requested_by,
                writer=REVISION_WRITER_ROLLBACK,
                provenance=self.provenance,
                at=now,
            )
        text_changed = False
        changed: set[str] = set()
        if item.values:
            before = versioned_snapshot(memory)
            for name, value in item.values.items():
                setattr(memory, name, value)
            memory.updated_at = now  # a restore of values is an edit
            changed = {name for name in item.values if before[name] != getattr(memory, name)}
            text_changed = bool(changed & _TEXT_FIELDS)
            record_edit(
                self.db,
                memory,
                before,
                actor_user_id=self.requested_by,
                writer=REVISION_WRITER_ROLLBACK,
                provenance=self.provenance,
                # #2266: the block it reverted, like an erasure row's
                extra={PRIOR_RESTORED_FROM_KEY: item.from_version},
            )
        if item.unforget:
            # Embedded after the commit (finish), as restore_memory's row is:
            # an embedding call here would hold the workspace row lock, and
            # with it every remember of the workspace, for its duration.
            if memory.embedding_status == "pending":
                self.reembed_ids.append(memory.id)
            self.summary["restored"] += 1
            if item.values:
                self.summary["updated_restored"] += 1
            return
        if text_changed:
            # update_memory's pattern: re-embed after the commit.
            memory.embedding_status = "pending"
            self.reembed_ids.append(memory.id)
        elif changed:
            await self._queue_payload_sync(memory, changed)
        self.summary["updated_restored"] += 1

    async def _queue_payload_sync(self, memory: Any, changed: set[str]) -> None:
        """Queue the restored fields' payload patch for ``finish`` (after the commit).

        Not patched here: this call commits once, at its end, and a payload
        patched before a rollback of that transaction (a tool timeout, a
        failed commit) would leave the live row with the session's tags /
        importance / type in Postgres and the pre-session ones in the vector
        payload that ``filters`` read — with nothing to repair it (v0.113.0
        review F1). The collection and the chunk cascade are read now, while
        the session is in its transaction.
        """
        from services.memory_service import (
            metadata_patch_target,
            metadata_payload_patch,
            restore_payload_request,
        )

        updates, delete_keys = metadata_payload_patch(
            restore_payload_request(memory, changed), None, memory.details
        )
        if not (updates or delete_keys):
            return
        # #2100: the row's own point, as update / PATCH patch it — a
        # resource-indexer row's is the indexer's, a shared one is left alone.
        target = await metadata_patch_target(
            self.db,
            memory.id,
            memory.point_id,
            # Issue #78: date-range filters read the payload's updated_at.
            {**updates, "updated_at": to_utc_iso(memory.updated_at)},
            delete_keys,
        )
        if target is None:
            return
        if self._payload_target is None:
            from services.content_chunk_writer import chunk_cascade_needed

            self._payload_target = (
                await self._collection(),
                await chunk_cascade_needed(self.db, self.scope.context_id),
            )
        collection, cascade = self._payload_target
        self._item_syncs.append(
            PayloadSync(
                memory_id=memory.id,
                collection=collection,
                fields=tuple(sorted(changed)),
                updates=target.updates,
                delete_keys=tuple(target.delete_keys),
                cascade_chunks=cascade and target.own_point,
                point_id=target.point_id,
            )
        )


def _sync_patch(sync: PayloadSync, row: Any | None) -> tuple[dict[str, Any], list[str]]:
    """``sync``'s patch, rebuilt from ``row`` (the row now) when there is one."""
    if row is None:
        return sync.updates, list(sync.delete_keys)
    from services.memory_service import (
        metadata_payload_patch,
        resource_point_patch,
        restore_payload_request,
    )

    updates, delete_keys = metadata_payload_patch(
        restore_payload_request(row, set(sync.fields)), None, row.details
    )
    updates = {**updates, "updated_at": to_utc_iso(row.updated_at)}
    if sync.target != sync.memory_id:
        # #2100: an indexer point is not given every key.
        return resource_point_patch(updates, delete_keys)
    return updates, delete_keys


def _add_totals(totals: dict[str, Any], summary: dict[str, Any]) -> dict[str, Any]:
    merged = {key: int(totals.get(key, 0)) + int(summary.get(key, 0)) for key in _COUNT_KEYS}
    merged["calls"] = int(totals.get("calls", 0)) + 1
    return merged


async def _target_record(
    db: AsyncSession, scope: SessionScope, *, lock: bool
) -> MemorySessionRollback | None:
    """The scope's rollback record, or None.

    Linked subs (#2114) may each hold a record of the same scope from before
    they were linked. An unfinished one comes first — the record
    ``unfinished_window_until`` continued, which this call then closes —
    then the caller's own sub's, then the oldest. The others' handled events
    stay handled (``undone_by``).
    """
    stmt = select(MemorySessionRollback).where(*_target_predicates(scope))
    if scope.principal is not None and len(scope.principal.actor_user_ids) > 1:
        stmt = stmt.order_by(
            MemorySessionRollback.status.in_(sorted(_FINAL_STATUSES)),
            MemorySessionRollback.principal_user_id != scope.principal.actor_user_id,
            MemorySessionRollback.id,
        )
    stmt = stmt.limit(1)
    if lock:
        stmt = stmt.with_for_update()
    return (await db.execute(stmt)).scalar_one_or_none()


async def rollback_session(
    db: AsyncSession,
    *,
    scope: SessionScope,
    workspace_id: UUID,
    requested_by: str,
    dry_run: bool,
    classify: Callable[[BaseException], str],
    new_correlation_id: Callable[[], str],
    time_budget: float | None = None,
) -> RollbackResult:
    """Plan (``dry_run``) or execute the next batch of one session's rollback.

    The caller has authorized the context (editor) and built ``scope`` with
    ``addressable_principal`` (session mode) or ``caller_principal_linked``
    (window mode). Nothing is committed here: the caller commits,
    then runs ``finish(result)``. With ``time_budget`` (seconds, from the
    start of this call) no further item is started once it is spent; the rest
    is left for the next call (``remaining``).

    Raises:
        SessionNotFoundError: no event of the session exists in the context.
        NoWritesInWindowError: the principal has no API write in the window.
        AlreadyRolledBackError: the scope's rollback is ``completed`` and the
            session wrote nothing since, or every one of its events was
            handled by another rollback (a context owner's, a session-mode
            one of a window's events, another window's).
    """
    deadline = time.monotonic() + time_budget if time_budget is not None else None
    if not dry_run:
        await _lock_scope(db, scope, workspace_id)
    exists = await _scope_exists(db, scope)
    record = await _target_record(db, scope, lock=not dry_run)
    if not exists and not (scope.window and record is not None):
        raise NoWritesInWindowError if scope.window else SessionNotFoundError
    # A window record whose events are all gone (purged memories cascade
    # their revisions away) is closed by the empty batch below instead of
    # answering no_writes_in_window forever: an omitted until would keep
    # continuing it and never reach the caller's newer writes.

    if not dry_run:
        from services.sync_managed_guard import assert_context_mutable

        await assert_context_mutable(db, scope.context_id)
    batch = await _read_batch(db, scope, requested_by, workspace_id, lock=not dry_run)
    if not batch.items:
        if record is not None and record.status in _FINAL_STATUSES:
            raise AlreadyRolledBackError(record.id, record.status)
        if record is None:
            if await _handled_exists(db, scope):
                # Every event was handled by another rollback of the same
                # events (a context owner's, the principal's own session-mode
                # one, or another window's).
                raise AlreadyRolledBackError(None, SESSION_ROLLBACK_COMPLETED)
            # Only rollback-written events under this session: nothing to
            # undo, and no record, so a later write in the session stays
            # undoable.
            return RollbackResult(dry_run=dry_run, items=[], events=0, remaining=0)
        # An unfinished record whose remaining events another rollback (a
        # context owner's) handled: the call below closes it.
    if dry_run:
        return RollbackResult(
            dry_run=True,
            items=batch.items,
            events=batch.events,
            remaining=batch.remaining,
            rollback_id=record.id if record is not None else None,
            status=record.status if record is not None else None,
            blocked=sum(1 for item in batch.items if item.action == ACTION_BLOCKED),
            memory_cap=batch.memory_cap,
        )

    if record is None:
        principal = scope.principal
        record = MemorySessionRollback(
            workspace_id=workspace_id,
            context_id=scope.context_id,
            session_id=scope.session_id,
            principal_user_id=principal.actor_user_id if principal is not None else None,
            agent_id=principal.agent_id if principal is not None else None,
            window_since=scope.since,
            window_until=scope.until,
            requested_by=requested_by,
            status=SESSION_ROLLBACK_IN_PROGRESS,
            summary={},
        )
        db.add(record)
        await db.flush()
    elif record.status in _FINAL_STATUSES:
        # The session wrote again after its rollback finished (the MCP
        # session id lasts a whole connection), or a write that was in flight
        # when a window's rollback finished landed inside the window: those
        # events are new, never handled, and are rolled back under the same
        # record.
        record.status = SESSION_ROLLBACK_IN_PROGRESS
        record.completed_at = None

    executor = _Executor(
        db,
        scope=scope,
        workspace_id=workspace_id,
        requested_by=requested_by,
        rollback_id=record.id,
        memories=batch.memories,
        classify=classify,
        new_correlation_id=new_correlation_id,
        deadline=deadline,
    )
    await executor.run(batch.items)
    blocked = list(executor.blocked)
    executor.summary["blocked"] = len(blocked)
    executor.summary["blocked_items"] = [
        {"memory_id": str(item.memory_id), "kind": item.kind, "cause": CAUSE_MEMORY_LIMIT}
        for item in blocked
    ]

    totals = _add_totals(record.summary or {}, executor.summary)
    record.summary = totals
    # A failed item's events stay unhandled, and so do a deferred and a
    # blocked item's: all are part of what remains, so a call that blocked
    # anything never completes the rollback.
    deferred_events = sum(len(item.event_ids) for item in executor.deferred)
    blocked_events = sum(len(item.event_ids) for item in blocked)
    remaining = batch.remaining + executor.failed_events + deferred_events + blocked_events
    if remaining == 0:
        record.status = SESSION_ROLLBACK_COMPLETED
        record.completed_at = utcnow()
    else:
        record.status = (
            SESSION_ROLLBACK_PARTIAL if executor.failed_events else SESSION_ROLLBACK_IN_PROGRESS
        )
    await db.flush()
    logger.info(
        "session_rolled_back",
        rollback_id=record.id,
        context_id=str(scope.context_id),
        owner_scope=scope.principal is None,
        window=scope.window,
        status=record.status,
        events=batch.events,
        remaining=remaining,
        deferred=len(executor.deferred),
        blocked=len(blocked),
        **{key: executor.summary[key] for key in _COUNT_KEYS},
    )
    left_ids = {item.memory_id for item in (*executor.deferred, *blocked)}
    return RollbackResult(
        dry_run=False,
        items=[item for item in batch.items if item.memory_id not in left_ids],
        events=batch.events - executor.failed_events - deferred_events - blocked_events,
        remaining=remaining,
        rollback_id=record.id,
        status=record.status,
        summary=executor.summary,
        totals=totals,
        errors=list(executor.summary["errors"]),
        correlation_id=executor.correlation_id,
        reembed_ids=executor.reembed_ids,
        restored_ids=executor.restored_ids,
        forgotten_ids=executor.forgotten_ids,
        forgotten_points=executor.forgotten_points,
        collection=executor.collection,
        payload_syncs=executor.payload_syncs,
        audit=(workspace_id, requested_by, scope.context_id),
        blocked=len(blocked),
        blocked_events=blocked_events,
        memory_cap=_refusal_numbers(executor.cap_refusal) if blocked else None,
    )


async def finish(result: RollbackResult, db: AsyncSession | None = None) -> None:
    """After the commit: vector deletes, payload patches, re-embeds and the audit.

    The vector store follows Postgres, never the other way round: the
    forgotten rows' points and content chunks are deleted only now that the
    tombstones are committed, restored tags / importance / type reach the
    payload now that they are, and restored texts and un-forgotten rows
    (#3223) are embedded now that the restore is. Every step fails soft, as
    on the write paths it mirrors — a tombstone's leftover point is no hit and
    its queue row gets it deleted by the drain (#2476); a re-embed that fails leaves the row ``pending`` for
    the embedding sweep; a payload patch that fails is logged (the payload
    keeps the session's values until the memory's next edit or re-embed).

    #2480: the point delete is ``forget``'s post-commit step
    (``MemoryService.delete_forgotten_points``): under the point-writer lock,
    only for points no live row names, within
    ``FORGET_POINT_DELETE_TIMEOUT_SECONDS``, and it removes the queue rows of
    what it handled. It runs on a session of its own; ``db`` only names the
    engine (without it, the app's session factory's).

    With ``db`` (the call's session, committed) the payload patches are
    built from the rows as they are now, read ``FOR SHARE``: an edit that
    committed after the rollback is not overwritten by the restored values,
    and one still in flight (it holds the row lock while it patches the
    payload) finishes first. A row whose re-read fails is not patched
    (#2346): the queued values may be older than such an edit. A group
    whose re-read fails has its rows re-read one at a time, so only the rows
    that cannot be read are left unpatched (#2433). Without ``db`` the
    patches queued at the restore are applied as they are.
    """
    if result.forgotten_points:
        from services.memory_service import MemoryService

        # Points and their content chunks (#2015), one request each per
        # collection. Never raises.
        await MemoryService(cast(AsyncSession, db)).delete_forgotten_points(result.forgotten_points)
    await _apply_payload_syncs(result.payload_syncs, db)
    if result.reembed_ids:
        # One task working through the ids, not one task each: a rollback can
        # restore hundreds of texts, and each embedding run holds a database
        # connection while it calls the provider.
        task = asyncio.create_task(_reembed_in_turn(list(result.reembed_ids)))
        task.add_done_callback(_log_reembed_task)
    await _emit_access_events(result)


#: The columns ``finish`` re-reads ``FOR SHARE`` to rebuild a queued patch.
_PAYLOAD_COLUMNS = (
    Memory.id,
    Memory.tags,
    Memory.importance,
    Memory.type,
    Memory.details,
    Memory.updated_at,
    Memory.summary_embedding_id,
)


def _plan_payload_sync(
    sync: PayloadSync, rows: Mapping[UUID, Any] | None
) -> PlannedPatch[tuple[PayloadSync, dict[str, Any], list[str]]] | None:
    """``sync``'s patch from the row now (``rows``: the group's live rows, or
    None when ``finish`` has no session — then the patch queued at the
    restore), or None when there is nothing to patch."""
    if rows is not None and sync.memory_id not in rows:
        return None  # forgotten or purged since: its payload is not read
    row = rows.get(sync.memory_id) if rows is not None else None
    if row is not None and (row.summary_embedding_id or row.id) != sync.target:
        # #2100: the row names another point since the restore (the
        # indexer moved it to a newer version): that point is not the
        # one the restore resolved, and its payload is the indexer's.
        logger.info("session_rollback_payload_point_moved", memory_id=str(sync.memory_id))
        return None
    updates, delete_keys = _sync_patch(sync, row)
    if not (updates or delete_keys):
        return None
    return PlannedPatch(
        sync.memory_id,
        (sync, updates, delete_keys),
        log_fields={"collection": sync.collection},
    )


async def _apply_payload_sync(
    patch: PlannedPatch[tuple[PayloadSync, dict[str, Any], list[str]]],
) -> None:
    from db.qdrant import update_memory_payload_in_qdrant

    sync, updates, delete_keys = patch.data
    await update_memory_payload_in_qdrant(
        memory_id=sync.target,
        payload_updates=updates,
        collection_name=sync.collection,
        delete_keys=delete_keys or None,
        cascade_chunks=sync.cascade_chunks,
    )


async def _apply_payload_syncs(syncs: list[PayloadSync], db: AsyncSession | None) -> None:
    """The shared post-commit payload step (``payload_sync``, #2283) with
    ``SwallowFailures``: a failed patch is logged and the next one goes on; a
    row whose re-read fails is not patched (#2346), and a group's failed
    re-read is retried row by row (#2433). The summary line counts the
    failed patches, the rows left unread and the rows the retry read: a
    warning when a patch failed or a row was left unread, else an info line
    when the retry read every row of a failed group."""
    if not syncs:
        return
    policy = SwallowFailures("session_rollback_payload")
    await sync_payloads_after_commit(
        db,
        syncs,
        memory_id=lambda sync: sync.memory_id,
        plan=_plan_payload_sync,
        apply=_apply_payload_sync,
        on_failure=policy,
        columns=_PAYLOAD_COLUMNS,
        live_only=True,
    )
    if policy.failed or policy.unread:
        logger.warning(
            "session_rollback_payload_syncs_failed",
            failed=policy.failed,
            unread=policy.unread,
            recovered=policy.recovered,
            of=len(syncs),
        )
    elif policy.recovered:
        logger.info(
            "session_rollback_payload_syncs_recovered",
            recovered=policy.recovered,
            of=len(syncs),
        )


async def _emit_access_events(result: RollbackResult) -> None:
    """The agent access audit of the rollback's writes (#1286; no-op for users).

    One ``forget`` row for the memories it forgot and one ``update`` row for
    those it restored, each listing the ids like ``forget_bulk``'s chunk rows.
    """
    if result.audit is None:
        return
    from services.memory_access_event_writer import (
        MAX_METADATA_MEMORY_IDS,
        emit_memory_access_event,
    )

    workspace_id, user_id, context_id = result.audit
    for operation, ids in (("forget", result.forgotten_ids), ("update", result.restored_ids)):
        if not ids:
            continue
        await emit_memory_access_event(
            operation=operation,
            outcome="success",
            workspace_id=workspace_id,
            user_id=user_id,
            context_id=context_id,
            memory_id=ids[0] if len(ids) == 1 else None,
            result_count=len(ids),
            extra_metadata=(
                {
                    "memory_ids": [str(mid) for mid in ids[:MAX_METADATA_MEMORY_IDS]],
                    "rollback_id": result.rollback_id,
                }
                if len(ids) > 1
                else {"rollback_id": result.rollback_id}
            ),
        )


async def _reembed_in_turn(memory_ids: list[UUID]) -> None:
    """Embed the restored texts one after another; a failure skips to the next.

    A row whose run fails stays ``pending`` for the embedding sweep.
    """
    from services.memory_service import process_pending_embedding

    for memory_id in memory_ids:
        try:
            await process_pending_embedding(memory_id)
        except Exception as exc:
            logger.warning(
                "session_rollback_reembed_failed",
                memory_id=str(memory_id),
                error_class=type(exc).__name__,
            )


def _log_reembed_task(task: asyncio.Task[None]) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.warning(
            "session_rollback_reembed_task_failed",
            error_class=type(task.exception()).__name__,
        )


__all__ = [
    "MAX_ROLLBACK_EVENTS_PER_CALL",
    "MAX_ROLLBACK_WINDOW",
    "MAX_UNFORGETS_PER_CALL",
    "SKIP_CAUSES",
    "AlreadyRolledBackError",
    "MemoryState",
    "NoWritesInWindowError",
    "PayloadSync",
    "PlanItem",
    "RollbackResult",
    "SessionEvent",
    "SessionNotFoundError",
    "SessionScope",
    "addressable_principal",
    "combined_prior",
    "context_role",
    "finish",
    "lock_window_principal",
    "plan_counts",
    "plan_memory",
    "rollback_session",
    "unfinished_window_until",
]
