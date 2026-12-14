"""Read ``memory_access_events``, scoped by who reads (#3165).

Two readers share this module:

- a workspace owner or admin reads the rows of their workspace
  (``GET /workspaces/{id}/access-events``), under the operation-history rule for
  private contexts (:func:`visibility_conditions`);
- a system admin reads the rows of every workspace
  (``GET /admin/access-events``), with no visibility condition.

What a row answers is decided here, once, for both routes. The operator
export (#3166, ``services.audit_envelope``) does not use this module: it builds
its access-event lines itself, with no visibility rule and ``query_hash``
included. The two share the metadata allow-list (``MAE_METADATA_KEYS`` with the
export's kinds, ``audit_envelope.filtered``) and the columns the export leaves
out. A reader that is not operator-only applies the rules below:

- ``query_hash`` is never answered, on either route; ``has_query`` says whether
  the row holds one. A workspace admin could otherwise confirm a guessed query
  against a member's rows; the column is for operators only (SQL, the export).
- ``auth_session_ref``, ``session_id`` and ``run_id`` are never answered, as in
  the export (``ACCESS_EVENT_COLUMNS_LEFT_OUT``): the session ref joins one
  person's rows and erasure cannot reach a copy of it; the other two are
  client-supplied tokens. ``auth_session_ref`` stays a filter (an operator who
  holds ``AUDIT_HMAC_KEY`` can compute the ref of a known session).
- ``event_metadata`` passes ``MAE_METADATA_KEYS``, each value of its kind; the
  erasure marker (``{"redacted": "erased_subject"}``) is answered, so an erased
  subject's rows say so. ``requested_context_id`` and
  ``requested_memory_id`` (what a refused caller named) are answered on the
  system-admin route only, and ``requested_context_id`` never beside
  ``requested_memory_id``: rows written before #3165 stored the memory's own
  context there, read from the database (an existence oracle).
- On the workspace route the memory id lists are answered only on a row that
  has a context: a row without one (a refused request, a shadow row-filter
  aggregate) can name memories of a context the reader does not see.
- On a row with a context, each listed id is answered to a workspace reader
  only when its memory is in a context that reader may see now
  (:func:`listed_id_kept`). A cross-context recall records its first context
  but lists the content ids of every context it read, and a context can turn
  private, or a memory move, after the row was written; the rule is checked
  at read time, so rows already written follow it. One query per page looks
  up the listed ids' memory rows (soft-deleted rows included) and their
  contexts. An id with no memory row left has no context to check: it is
  left out of a recall row (``CROSS_CONTEXT_OPERATIONS``) and kept on the
  other writers' rows, which list memories of the row's own context only.
  The ``memory_id`` filter applies the same rule to the lists, so a row is
  not found through an id it would not answer.

``occurred_at`` is ``timestamp without time zone`` holding UTC. Every bound
and the cursor's time are converted to naive UTC before binding; the answer
carries UTC with ``Z`` (``TZAwareBaseModel`` in the routes).

Every page runs under a transaction-local ``statement_timeout`` of
``STATEMENT_TIMEOUT_MS``. A filter the indexes do not serve
(``credential_id``, ``client_id``, ``auth_session_ref``, a memory id in the
metadata) walks the time window, which is required and at most
``MAX_WINDOW``; a timeout answers 503 ``access_events_query_timeout``.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import ColumnElement, and_, exists, false, func, or_, select, tuple_
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import get_settings
from models.auth import AuditLog, Context
from models.memory import Memory
from models.memory_access_event import MAE_METADATA_KEYS
from models.memory_access_event import MemoryAccessEvent as Event
from services.audit_envelope import filtered
from services.audit_log_catalog import ACCESS_EVENTS_READ_ACTION
from services.identity_link_service import linked_user_ids
from services.search_diagnosis import is_query_cancel
from utils.datetime import to_utc_iso
from utils.exceptions import MemoryCloudException, ValidationError
from utils.hashing import hmac_sha256_hex
from utils.logger import get_logger

logger = get_logger(__name__)

ViewerKind = Literal["system_admin", "workspace_admin"]

DEFAULT_LIMIT = 50
MAX_LIMIT = 100
# The time window: ``since`` defaults to ``until`` minus DEFAULT_WINDOW,
# ``until`` to now; a wider span is refused.
DEFAULT_WINDOW = timedelta(days=7)
MAX_WINDOW = timedelta(days=31)
STATEMENT_TIMEOUT_MS = 5000
CURSOR_MAX_CHARS = 512
# ``user_id_filter_hash`` on the read's audit row: whose rows were looked at,
# without storing the id (operator SQL recomputes it for a candidate id).
USER_FILTER_HASH_PREFIX = "kagura-aer-user:v1:"
USER_FILTER_HASH_LEN = 32

# The metadata keys: the writers' keys as the export carries them
# (``MAE_METADATA_KEYS``), one list for the export and both routes.
SYSTEM_ADMIN_METADATA_KEYS: frozenset[str] = frozenset(MAE_METADATA_KEYS)
# What a refused caller named: the system-admin route only.
REQUESTED_KEYS: frozenset[str] = frozenset({"requested_context_id", "requested_memory_id"})
METADATA_KEYS: frozenset[str] = SYSTEM_ADMIN_METADATA_KEYS - REQUESTED_KEYS
# Lists of memory ids.
MEMORY_ID_LIST_KEYS: frozenset[str] = frozenset(
    key for key, kind in MAE_METADATA_KEYS.items() if kind == "id_list"
)
# The operations whose rows can list memories of more than the row's context:
# a cross-context recall records its first context and the content ids of all.
CROSS_CONTEXT_OPERATIONS: frozenset[str] = frozenset({"recall"})


class AccessEventsQueryTimeoutError(MemoryCloudException):
    """The page did not finish within the statement timeout (503)."""

    log_level = "warning"

    def __init__(self) -> None:
        super().__init__(
            "The access events query took too long. Ask for a narrower time window "
            "or more filters.",
            status_code=503,
            error_code="access_events_query_timeout",
        )


@dataclass(frozen=True)
class Viewer:
    """Who reads: a system admin, or an owner / admin of one workspace."""

    kind: ViewerKind
    user_id: str
    workspace_id: UUID | None = None

    def __post_init__(self) -> None:
        if self.kind == "workspace_admin" and self.workspace_id is None:
            raise ValueError("a workspace reader needs its workspace")


@dataclass(frozen=True)
class MemoryPlace:
    """Where a listed memory is now: its context, and whether the workspace
    reader may see that context (in the reader's workspace, and shared or
    created by the reader or a linked account)."""

    context_id: UUID | None
    visible: bool


@dataclass(frozen=True)
class AccessEventFilters:
    """The filters of one page. Times must carry a zone."""

    since: datetime | None = None
    until: datetime | None = None
    # System-admin route only; the workspace route reads its own workspace.
    workspace_id: UUID | None = None
    user_id: str | None = None
    context_id: UUID | None = None
    memory_id: UUID | None = None
    credential_id: str | None = None
    client_id: str | None = None
    auth_session_ref: str | None = None
    agent_id: UUID | None = None
    principal_type: str | None = None
    operation: str | None = None
    outcome: str | None = None
    surface: str | None = None


@dataclass(frozen=True)
class AccessEventPage:
    """One page, newest first, and the window it was read in (aware UTC)."""

    items: list[dict[str, Any]]
    next_cursor: str | None
    since: datetime
    until: datetime
    filters: AccessEventFilters = field(default_factory=AccessEventFilters)


def _naive_utc(value: datetime) -> datetime:
    """An aware time as the naive UTC that ``occurred_at`` stores."""
    return value.astimezone(UTC).replace(tzinfo=None)


def resolve_window(
    since: datetime | None, until: datetime | None, *, now: datetime | None = None
) -> tuple[datetime, datetime]:
    """The window ``[since, until)`` of a page, aware UTC.

    Raises:
        ValidationError: a time without a zone, ``since`` after ``until``, or
            a span over ``MAX_WINDOW``, or a window outside the calendar (422).
    """
    for name, value in (("since", since), ("until", until)):
        if value is not None and value.tzinfo is None:
            raise ValidationError("Time filters require a timezone", field=name)
    # A bound whose UTC is outside the calendar, or an ``until`` in the first
    # week of year 1 (the default ``since`` would fall before it): a 422, not
    # an OverflowError.
    try:
        end = (until or now or datetime.now(UTC)).astimezone(UTC)
        if since is None:
            start = end - DEFAULT_WINDOW
    except OverflowError:
        raise ValidationError("The time window is outside the calendar", field="until") from None
    if since is not None:
        try:
            start = since.astimezone(UTC)
        except OverflowError:
            raise ValidationError(
                "The time window is outside the calendar", field="since"
            ) from None
    if start > end:
        raise ValidationError("'since' must not be after 'until'", field="since")
    if end - start > MAX_WINDOW:
        raise ValidationError(f"The time window is at most {MAX_WINDOW.days} days", field="since")
    return start, end


def encode_cursor(occurred_at: datetime, event_id: int) -> str:
    """The keyset cursor after a row: base64 of ``[occurred_at (UTC, Z), id]``."""
    payload = json.dumps([to_utc_iso(occurred_at), event_id])
    return base64.urlsafe_b64encode(payload.encode()).decode()


def decode_cursor(value: str) -> tuple[datetime, int]:
    """The naive UTC time and id of a cursor.

    Raises:
        ValidationError: anything that is not a cursor this module wrote (422).
    """
    try:
        if len(value) > CURSOR_MAX_CHARS:
            raise ValueError("length")
        decoded = json.loads(base64.b64decode(value, altchars=b"-_", validate=True))
        if (
            not isinstance(decoded, list)
            or len(decoded) != 2
            or not isinstance(decoded[0], str)
            or not isinstance(decoded[1], int)
            or isinstance(decoded[1], bool)
            or not 0 < decoded[1] < 2**63
        ):
            raise ValueError("cursor shape")
        timestamp = datetime.fromisoformat(decoded[0])
        if timestamp.tzinfo is None:
            raise ValueError("timezone")
        return _naive_utc(timestamp), decoded[1]
    except (ValueError, TypeError, OverflowError, binascii.Error, UnicodeError) as exc:
        raise ValidationError("Invalid access events cursor", field="cursor") from exc


def visibility_conditions(
    workspace_id: UUID, owner_ids: frozenset[str]
) -> list[ColumnElement[bool]]:
    """The rows of ``workspace_id`` a workspace reader may see.

    ``owner_ids`` is the reader and every account linked to it. A row is
    visible when it has no context, or its context is in this workspace and is
    shared or created by the reader (and the row was not recorded private, or
    the reader created the context), or its context no longer exists and the
    row was recorded as shared. A moved context's rows are hidden from the old
    workspace; a purged private context's rows, and rows of a purged context
    written before ``context_private`` existed, are hidden from every
    workspace reader (its creator included: the creator is not recorded).
    """
    own = Context.created_by.in_(owner_ids)
    visible_context = exists(
        select(Context.id).where(
            Context.id == Event.context_id,
            Context.workspace_id == workspace_id,
            or_(Context.is_private.is_(False), own),
            or_(Event.context_private.isnot(True), own),
        )
    )
    context_gone = ~exists(select(Context.id).where(Context.id == Event.context_id))
    return [
        Event.workspace_id == workspace_id,
        or_(
            Event.context_id.is_(None),
            visible_context,
            and_(context_gone, Event.context_private.is_(False)),
        ),
    ]


def _canonical(value: str) -> str | None:
    """A listed id as ``str(UUID)``, or None when it is no UUID."""
    try:
        return str(UUID(value))
    except ValueError:
        return None


def listed_id_kept(
    memory_id: str,
    *,
    event_context_id: UUID | None,
    operation: str,
    places: Mapping[str, MemoryPlace],
) -> bool:
    """Whether a workspace reader gets one listed id of a row with a context.

    ``places`` holds the listed ids that still have a memory row, by
    ``str(UUID)``. Such an id is kept when its memory is in the row's own
    context (the row is visible, so is the context) or in another context the
    reader may see now. An id with no memory row is kept unless the row's
    operation can span contexts (``CROSS_CONTEXT_OPERATIONS``): there its
    context cannot be established.
    """
    key = _canonical(memory_id)
    place = places.get(key) if key is not None else None
    if place is None:
        return operation not in CROSS_CONTEXT_OPERATIONS
    return place.context_id is not None and (place.visible or place.context_id == event_context_id)


async def memory_places(
    db: AsyncSession, memory_ids: Iterable[str], *, workspace_id: UUID, owners: frozenset[str]
) -> dict[str, MemoryPlace]:
    """The listed ids that have a memory row (soft-deleted ones included),
    with their context now and whether ``owners`` may see it in
    ``workspace_id``. One query; ids that are no UUID are skipped."""
    ids = {UUID(key) for value in memory_ids if (key := _canonical(value)) is not None}
    if not ids:
        return {}
    rows = await db.execute(
        select(
            Memory.id,
            Memory.context_id,
            Context.workspace_id,
            Context.is_private,
            Context.created_by,
        )
        .outerjoin(Context, Context.id == Memory.context_id)
        .where(Memory.id.in_(ids))
    )
    return {
        str(memory_id): MemoryPlace(
            context_id=context_id if context_workspace is not None else None,
            visible=context_workspace == workspace_id
            and (is_private is False or created_by in owners),
        )
        for memory_id, context_id, context_workspace, is_private, created_by in rows.all()
    }


def _memory_filter(
    memory_id: UUID, *, viewer: Viewer, place: MemoryPlace | None = None
) -> ColumnElement[bool]:
    """Rows about one memory: the column, or an id list of the metadata.

    The workspace route matches the id lists only on rows with a context
    (the lists of a row without one are not answered there either), only
    where :func:`listed_id_kept` would answer the id (``place`` is the
    memory's, None when it has no row), and never ``requested_memory_id``.
    """
    value = str(memory_id)
    lists = or_(
        Event.event_metadata.contains({"content_memory_ids": [value]}),
        Event.event_metadata.contains({"memory_ids": [value]}),
    )
    if viewer.kind == "system_admin":
        return or_(
            Event.memory_id == memory_id,
            lists,
            Event.event_metadata.contains({"requested_memory_id": value}),
        )
    kept: ColumnElement[bool]
    if place is None:
        kept = Event.operation.notin_(CROSS_CONTEXT_OPERATIONS)
    elif place.context_id is None:
        kept = false()
    elif place.visible:
        kept = Event.context_id.isnot(None)
    else:
        kept = Event.context_id == place.context_id
    return or_(Event.memory_id == memory_id, and_(Event.context_id.isnot(None), lists, kept))


def metadata_of(
    stored: Any,
    *,
    viewer_kind: ViewerKind,
    has_context: bool,
    memory_id_kept: Callable[[str], bool] | None = None,
) -> dict | None:
    """The stored ``event_metadata`` through the reader's allow-list.

    The listed keys whose value matches its kind in ``MAE_METADATA_KEYS``, as
    the export filters them (``audit_envelope.filtered``). On the workspace
    route the memory id lists are answered only for a row with a context, and
    of them only the ids ``memory_id_kept`` keeps (no rule: no list); a list
    left empty is left out. Every other key, and a listed key holding another
    shape, is left out. ``requested_context_id`` is dropped whenever
    ``requested_memory_id`` is present.
    """
    if not isinstance(stored, dict):
        return None
    listed = SYSTEM_ADMIN_METADATA_KEYS if viewer_kind == "system_admin" else METADATA_KEYS
    if viewer_kind == "workspace_admin" and (not has_context or memory_id_kept is None):
        listed = listed - MEMORY_ID_LIST_KEYS
    answered = filtered(stored, {key: MAE_METADATA_KEYS[key] for key in listed})
    if viewer_kind == "workspace_admin" and memory_id_kept is not None:
        for key in MEMORY_ID_LIST_KEYS & answered.keys():
            kept = [memory_id for memory_id in answered[key] if memory_id_kept(memory_id)]
            if kept:
                answered[key] = kept
            else:
                del answered[key]
    if "requested_memory_id" in answered:
        answered.pop("requested_context_id", None)
    return answered or None


def item_of(
    event: Event, *, viewer_kind: ViewerKind, places: Mapping[str, MemoryPlace] | None = None
) -> dict[str, Any]:
    """One answered row. ``query_hash`` is never answered (``has_query``), nor
    ``auth_session_ref``, ``session_id`` or ``run_id`` (as in the export).

    ``places`` (:func:`memory_places`) lets the workspace route answer the
    listed ids :func:`listed_id_kept` keeps; without it no list is answered
    there."""
    memory_id_kept: Callable[[str], bool] | None = None
    if places is not None:
        known = places

        def kept(memory_id: str) -> bool:
            return listed_id_kept(
                memory_id,
                event_context_id=event.context_id,
                operation=event.operation,
                places=known,
            )

        memory_id_kept = kept

    return {
        "id": event.id,
        "occurred_at": event.occurred_at,
        "workspace_id": event.workspace_id,
        "context_id": event.context_id,
        "memory_id": event.memory_id,
        "user_id": event.user_id,
        "principal_type": event.principal_type,
        "credential_id": event.credential_id,
        "client_id": event.client_id,
        "api_key_prefix": event.api_key_prefix,
        "agent_id": event.agent_id,
        "trace_id": event.trace_id,
        "surface": event.surface,
        "operation": event.operation,
        "outcome": event.outcome,
        "policy_decision": event.policy_decision,
        "result_count": event.result_count,
        "latency_ms": event.latency_ms,
        "has_query": event.query_hash is not None,
        "metadata": metadata_of(
            event.event_metadata,
            viewer_kind=viewer_kind,
            has_context=event.context_id is not None,
            memory_id_kept=memory_id_kept,
        ),
    }


def _listed_ids(events: Iterable[Event]) -> set[str]:
    """The memory ids listed on rows with a context (what a workspace reader
    could be answered)."""
    ids: set[str] = set()
    for event in events:
        stored = event.event_metadata
        if event.context_id is None or not isinstance(stored, dict):
            continue
        for key in MEMORY_ID_LIST_KEYS:
            value = stored.get(key)
            if isinstance(value, list):
                ids.update(item for item in value if isinstance(item, str))
    return ids


async def read_access_events(
    db: AsyncSession,
    *,
    viewer: Viewer,
    filters: AccessEventFilters,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
    now: datetime | None = None,
) -> AccessEventPage:
    """One page of the rows the viewer may read, newest first.

    The page query runs under a transaction-local ``statement_timeout``; the
    previous value is restored after it, so the caller's audit row and commit
    are not bound by it.

    Raises:
        ValidationError: a bad window, cursor or limit (422).
        AccessEventsQueryTimeoutError: the page took longer than
            ``STATEMENT_TIMEOUT_MS`` (503).
    """
    if not 1 <= limit <= MAX_LIMIT:
        raise ValidationError(f"limit must be between 1 and {MAX_LIMIT}", field="limit")
    start, end = resolve_window(filters.since, filters.until, now=now)
    conditions: list[ColumnElement[bool]] = [
        Event.occurred_at >= _naive_utc(start),
        Event.occurred_at < _naive_utc(end),
    ]
    owners: frozenset[str] = frozenset()
    if viewer.kind == "workspace_admin":
        assert viewer.workspace_id is not None  # __post_init__
        owners = await linked_user_ids(db, viewer.user_id)
        conditions.extend(visibility_conditions(viewer.workspace_id, owners))
    elif filters.workspace_id is not None:
        conditions.append(Event.workspace_id == filters.workspace_id)
    for column, value in (
        (Event.user_id, filters.user_id),
        (Event.context_id, filters.context_id),
        (Event.credential_id, filters.credential_id),
        (Event.client_id, filters.client_id),
        (Event.auth_session_ref, filters.auth_session_ref),
        (Event.agent_id, filters.agent_id),
        (Event.principal_type, filters.principal_type),
        (Event.operation, filters.operation),
        (Event.outcome, filters.outcome),
        (Event.surface, filters.surface),
    ):
        if value is not None:
            conditions.append(column == value)
    if filters.memory_id is not None:
        place = None
        if viewer.kind == "workspace_admin":
            assert viewer.workspace_id is not None
            place = (
                await memory_places(
                    db, [str(filters.memory_id)], workspace_id=viewer.workspace_id, owners=owners
                )
            ).get(str(filters.memory_id))
        conditions.append(_memory_filter(filters.memory_id, viewer=viewer, place=place))
    if cursor:
        at, event_id = decode_cursor(cursor)
        conditions.append(tuple_(Event.occurred_at, Event.id) < tuple_(at, event_id))

    statement = (
        select(Event)
        .where(and_(*conditions))
        .order_by(Event.occurred_at.desc(), Event.id.desc())
        .limit(limit + 1)
    )
    try:
        previous = await db.scalar(select(func.current_setting("statement_timeout")))
        await db.execute(
            select(func.set_config("statement_timeout", str(STATEMENT_TIMEOUT_MS), True))
        )
        rows = list((await db.execute(statement)).scalars().all())
        places: dict[str, MemoryPlace] | None = None
        if viewer.kind == "workspace_admin":
            assert viewer.workspace_id is not None
            places = await memory_places(
                db,
                _listed_ids(rows[:limit]),
                workspace_id=viewer.workspace_id,
                owners=owners,
            )
        # The rest of the request's transaction runs under its previous timeout.
        await db.execute(select(func.set_config("statement_timeout", previous, True)))
    except DBAPIError as exc:
        # The transaction is aborted: nothing of it can be kept.
        await db.rollback()
        if is_query_cancel(exc):
            logger.warning(
                "access_events_query_timeout",
                viewer_kind=viewer.kind,
                window_days=(end - start).days,
            )
            raise AccessEventsQueryTimeoutError() from exc
        raise
    page = rows[:limit]
    items = [item_of(event, viewer_kind=viewer.kind, places=places) for event in page]
    next_cursor = encode_cursor(page[-1].occurred_at, page[-1].id) if len(rows) > limit else None
    return AccessEventPage(
        items=items, next_cursor=next_cursor, since=start, until=end, filters=filters
    )


def user_filter_hash(user_id: str) -> str:
    """The keyed hash of a ``user_id`` filter stored on the read's audit row."""
    key = get_settings().audit_hmac_key
    return hmac_sha256_hex(USER_FILTER_HASH_PREFIX + user_id, key)[:USER_FILTER_HASH_LEN]


def _id(value: UUID | None) -> str | None:
    return str(value) if value is not None else None


async def record_access_events_read(
    db: AsyncSession,
    *,
    actor_id: str,
    actor_email: str,
    resource: str,
    page: AccessEventPage,
    limit: int,
    cursor_set: bool,
) -> None:
    """Write and commit the read's ``access_events_read`` audit row.

    Non-personal filter values are stored as given; the ``user_id`` filter as
    a keyed hash (``user_id_filter_hash``, never answered by the audit-log
    read) beside a boolean; ``credential_id``, ``client_id`` and
    ``auth_session_ref`` only as whether they were given. The actor's user row
    is held to the commit (``hold_remember_author``): a running erasure of the
    actor is waited for, a committed one is a 404 with no row. A failure
    propagates, so the read answers an error and no rows.
    """
    from services.erasure_write_guard import hold_remember_author

    filters = page.filters
    await hold_remember_author(db, actor_id)
    db.add(
        AuditLog(
            user_id=actor_id,
            user_email=actor_email,
            action=ACCESS_EVENTS_READ_ACTION,
            resource=resource,
            user_metadata={
                "workspace_id": _id(filters.workspace_id),
                "context_id": _id(filters.context_id),
                "memory_id": _id(filters.memory_id),
                "agent_id": _id(filters.agent_id),
                "operation": filters.operation,
                "outcome": filters.outcome,
                "principal_type": filters.principal_type,
                "surface": filters.surface,
                "since": to_utc_iso(page.since),
                "until": to_utc_iso(page.until),
                "limit": limit,
                "cursor_set": cursor_set,
                "count": len(page.items),
                "user_id_filter": filters.user_id is not None,
                "user_id_filter_hash": (
                    user_filter_hash(filters.user_id) if filters.user_id is not None else None
                ),
                "credential_id_filter": filters.credential_id is not None,
                "client_id_filter": filters.client_id is not None,
                "auth_session_ref_filter": filters.auth_session_ref is not None,
            },
        )
    )
    await db.commit()
