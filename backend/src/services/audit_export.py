"""Export of the audit trails as ``kagura-audit-event/1`` lines (#3166).

One service for the export CLI (``cli.audit_export``) and the export API that
follows it. A window is a trail, a start (inclusive) and an end (exclusive);
rows come in ascending ``(time, id)`` order and a cursor names the last row
handed out, so a consumer resumes from any line it stored.

**The end is settled.** Every trail takes its time before the row commits:
``audit_logs.created_at`` and ``memory_access_events.occurred_at`` are the
transaction's start (``now()``), an operation history row's ``occurred_at`` is
set in Python during the transaction, by a clock that may differ from the
database's (writers stamp the time they write, never an earlier time carried
over from a committed transaction). A row of a long transaction commits
behind a reader that already passed its time. ``settled_end`` clamps the asked
end to ``SETTLE_SECONDS`` before the database clock and to the larger of
``SETTLE_SECONDS`` and ``XACT_MARGIN`` before the oldest open transaction of
the application's database role, so no row below the end can still commit. The end actually used is reported
(``window_end``); a consumer that read a window to the end starts the next
one there. A session left idle in a transaction holds the end back; the
export logs ``audit_export_window_held`` when that hold is over 15 minutes.
Transactions of another database role are invisible to the query; only
``SETTLE_SECONDS`` covers them.

**No long transaction.** Each batch opens its own short session, runs one
indexed ``SELECT ... LIMIT`` and closes it.

**Recorded as a read.** An export that discloses rows stores one
``audit_export_read`` row (``record_export_read``), committed before the
first line; an export of an empty window stores none, so a poller does not
grow ``audit_logs`` with empty polls.

Retention is not applied: the export reads what the tables hold.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import AsyncIterator, Collection
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, Select, literal, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from db.base import get_db
from models.auth import AuditLog
from models.memory_access_event import MemoryAccessEvent
from models.operation_history import OperationHistory
from services.audit_envelope import TRAILS, Trail, envelope, iso_utc
from services.audit_log_catalog import (
    AUDIT_ACTIONS,
    AUDIT_CATEGORIES,
    AUDIT_EXPORT_READ_ACTION,
    actions_of,
)
from utils.exceptions import ValidationError
from utils.logger import get_logger

logger = get_logger(__name__)

# Margin below the database clock: clock differences between application
# hosts (operation history times are set in Python) and the database, and
# transactions of roles the activity query cannot see.
SETTLE_SECONDS = 300
# Least margin below the oldest open transaction of the application's role;
# ``SETTLE_SECONDS`` applies there too when larger (an application clock
# behind the database's stamps operation history before the transaction).
XACT_MARGIN = timedelta(seconds=5)
# A hold of the window end longer than this is logged.
HELD_WARNING = timedelta(minutes=15)

DEFAULT_MAX_ROWS = 10_000
MAX_ROWS_LIMIT = 100_000
BATCH_SIZE = 1_000
CURSOR_VERSION = 1
MAX_CURSOR_CHARS = 512

_MODELS: dict[str, Any] = {
    "audit_logs": AuditLog,
    "operation_history": OperationHistory,
    "access_events": MemoryAccessEvent,
}


def _time_column(trail: Trail) -> Any:
    return AuditLog.created_at if trail == "audit_logs" else _MODELS[trail].occurred_at


def _naive_column(trail: Trail) -> bool:
    """Whether the trail's time column is naive UTC (``TIMESTAMP WITHOUT TIME ZONE``)."""
    return trail in ("audit_logs", "access_events")


def _bind_time(trail: Trail, value: datetime) -> datetime:
    """An aware UTC time as the trail's column compares it."""
    aware = value.astimezone(UTC)
    return aware.replace(tzinfo=None) if _naive_column(trail) else aware


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


@dataclass(frozen=True)
class ExportWindow:
    """What one export reads."""

    trail: Trail
    # aware UTC, inclusive
    start: datetime
    # aware UTC, exclusive; the settled end actually used
    end: datetime
    # operation history and access events only
    workspace_id: UUID | None = None
    # audit_logs only: the catalog categories asked for
    categories: frozenset[str] | None = None


@dataclass(frozen=True)
class Cursor:
    """The last row handed out: its time (aware UTC) and its id."""

    trail: Trail
    at: datetime
    id: int | UUID


def validate_request(
    trail: str,
    start: datetime,
    end: datetime,
    *,
    workspace_id: UUID | None = None,
    categories: Collection[str] | None = None,
) -> None:
    """Refuse a request the export cannot answer (``ValidationError``, 422).

    Args:
        trail: One of ``TRAILS``.
        start: Inclusive start, with a zone.
        end: Exclusive end as asked, with a zone; later than ``start``.
        workspace_id: Only for ``operation_history`` and ``access_events``.
        categories: Only for ``audit_logs``; catalog categories.
    """
    if trail not in TRAILS:
        raise ValidationError(f"trail must be one of {', '.join(TRAILS)}", field="trail")
    if start.tzinfo is None or end.tzinfo is None:
        raise ValidationError("'from' and 'to' need a zone", field="from")
    if start >= end:
        raise ValidationError("'from' must be earlier than 'to'", field="from")
    if workspace_id is not None and trail == "audit_logs":
        raise ValidationError("workspace_id is not accepted for audit_logs", field="workspace_id")
    if categories is not None:
        if trail != "audit_logs":
            raise ValidationError("category is accepted for audit_logs only", field="category")
        unknown = sorted(set(categories) - set(AUDIT_CATEGORIES))
        if unknown:
            raise ValidationError(f"unknown category: {', '.join(unknown)}", field="category")


def validate_max_rows(max_rows: int) -> None:
    """``1..MAX_ROWS_LIMIT`` rows per answer."""
    if not 1 <= max_rows <= MAX_ROWS_LIMIT:
        raise ValidationError(f"max_rows must be 1..{MAX_ROWS_LIMIT}", field="max_rows")


async def _first(stmt: Any) -> Any:
    """One row of ``stmt`` in a short session of its own."""
    async with aclosing(get_db()) as gen:
        async for db in gen:
            return (await db.execute(stmt)).first()
    return None  # pragma: no cover - get_db always yields


async def _all(stmt: Select[Any]) -> list[Any]:
    """The ORM rows of ``stmt`` in a short session of its own."""
    async with aclosing(get_db()) as gen:
        async for db in gen:
            return list((await db.execute(stmt)).scalars().all())
    return []  # pragma: no cover - get_db always yields


_SETTLE_SQL = text(
    "SELECT clock_timestamp() AS now, "
    "(SELECT min(xact_start) FROM pg_stat_activity"
    " WHERE datname = current_database() AND usename = current_user"
    " AND xact_start IS NOT NULL AND pid <> pg_backend_pid()) AS oldest"
)


async def settled_end(requested_end: datetime, *, start: datetime | None = None) -> datetime:
    """The end a window can use now: no row below it can still commit.

    ``min(requested_end, db now - SETTLE_SECONDS, oldest open transaction of
    this role - max(SETTLE_SECONDS, XACT_MARGIN))``, never earlier than
    ``start``.
    """
    row = await _first(_SETTLE_SQL)
    now = _aware(row.now)
    settle = timedelta(seconds=SETTLE_SECONDS)
    end = min(_aware(requested_end), now - settle)
    if row.oldest is not None:
        oldest = _aware(row.oldest)
        end = min(end, oldest - max(settle, XACT_MARGIN))
        held = now - oldest
        if held > HELD_WARNING:
            logger.warning("audit_export_window_held", held_seconds=int(held.total_seconds()))
    if start is not None:
        end = max(end, _aware(start))
    return end


async def open_window(
    trail: Trail,
    start: datetime,
    requested_end: datetime,
    *,
    workspace_id: UUID | None = None,
    categories: Collection[str] | None = None,
) -> ExportWindow:
    """Validate a request and settle its end."""
    validate_request(trail, start, requested_end, workspace_id=workspace_id, categories=categories)
    end = await settled_end(requested_end, start=start)
    return ExportWindow(
        trail=trail,
        start=_aware(start),
        end=end,
        workspace_id=workspace_id,
        categories=frozenset(categories) if categories is not None else None,
    )


# --- cursors -----------------------------------------------------------------------------


def encode_cursor(trail: Trail, at: datetime, id: int | UUID) -> str:
    """The cursor after a row: urlsafe base64 of ``[1, trail, time, id]``."""
    raw = json.dumps([CURSOR_VERSION, trail, iso_utc(at), str(id)], separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


# The range of the id column the cursor id is bound to: ``audit_logs.id`` is
# INTEGER, ``memory_access_events.id`` BIGINT (``operation_history`` ids are UUIDs).
_ID_RANGES: dict[str, tuple[int, int]] = {
    "audit_logs": (-(2**31), 2**31 - 1),
    "access_events": (-(2**63), 2**63 - 1),
}


def _cursor_error() -> ValidationError:
    return ValidationError("cursor is not a cursor of this export", field="cursor")


def decode_cursor(value: str, trail: Trail, *, start: datetime | None = None) -> Cursor:
    """Read a cursor of ``trail``; another trail's, a malformed one or one before ``start`` is a 422."""
    if not value or len(value) > MAX_CURSOR_CHARS:
        raise _cursor_error()
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        parsed = json.loads(raw)
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise _cursor_error() from None
    if (
        not isinstance(parsed, list)
        or len(parsed) != 4
        or parsed[0] != CURSOR_VERSION
        or parsed[1] != trail
        or not isinstance(parsed[2], str)
        or not isinstance(parsed[3], str)
    ):
        raise _cursor_error()
    try:
        at = datetime.fromisoformat(parsed[2])
        if at.tzinfo is None:
            raise _cursor_error()
        at = at.astimezone(UTC)
        row_id: int | UUID = UUID(parsed[3]) if trail == "operation_history" else int(parsed[3])
    except (ValueError, OverflowError):
        raise _cursor_error() from None
    if isinstance(row_id, int):
        low, high = _ID_RANGES[trail]
        if not low <= row_id <= high:
            raise _cursor_error()
    if start is not None and at < _aware(start):
        raise _cursor_error()
    return Cursor(trail=trail, at=at, id=row_id)


# --- queries -------------------------------------------------------------------------------


def _conditions(window: ExportWindow, after: Cursor | None) -> list[ColumnElement[bool]]:
    trail = window.trail
    model = _MODELS[trail]
    time_col = _time_column(trail)
    conditions: list[ColumnElement[bool]] = [
        time_col >= _bind_time(trail, window.start),
        time_col < _bind_time(trail, window.end),
    ]
    if trail == "audit_logs":
        actions = frozenset(AUDIT_ACTIONS)
        if window.categories is not None:
            actions = actions & actions_of(list(window.categories))
        conditions.append(AuditLog.action.in_(sorted(actions)))
    elif window.workspace_id is not None:
        conditions.append(model.workspace_id == window.workspace_id)
    if after is not None:
        conditions.append(
            tuple_(time_col, model.id)
            > tuple_(
                literal(_bind_time(trail, after.at), time_col.type),
                literal(after.id, model.id.type),
            )
        )
    return conditions


async def has_rows(window: ExportWindow, *, after: Cursor | None = None) -> bool:
    """Whether the window holds a row after ``after`` (the probe before a read row)."""
    if after is not None and after.at >= window.end:
        return False
    stmt = select(literal(1)).where(*_conditions(window, after)).limit(1)
    return await _first(stmt) is not None


def _row_time(trail: Trail, row: Any) -> datetime:
    return row.created_at if trail == "audit_logs" else row.occurred_at


async def export_batches(
    window: ExportWindow,
    *,
    after: Cursor | None = None,
    max_rows: int = DEFAULT_MAX_ROWS,
    batch_size: int = BATCH_SIZE,
    include_query_hash: bool = True,
) -> AsyncIterator[list[dict[str, Any]]]:
    """The window's event lines after ``after``, at most ``max_rows``, in batches.

    Each line is ``{"type": "event", "cursor": <cursor after this row>,
    ...envelope}``. ``include_query_hash`` is for the operator export (true);
    a workspace-facing reader passes false.
    """
    validate_max_rows(max_rows)
    trail = window.trail
    model = _MODELS[trail]
    time_col = _time_column(trail)
    if after is not None and after.at >= window.end:
        return
    sent = 0
    while sent < max_rows:
        limit = min(batch_size, max_rows - sent)
        stmt = (
            select(model)
            .where(*_conditions(window, after))
            .order_by(time_col.asc(), model.id.asc())
            .limit(limit)
        )
        rows = await _all(stmt)
        if not rows:
            return
        batch: list[dict[str, Any]] = []
        for row in rows:
            at = _aware(_row_time(trail, row))
            batch.append(
                {
                    "type": "event",
                    "cursor": encode_cursor(trail, at, row.id),
                    **envelope(trail, row, include_query_hash=include_query_hash),
                }
            )
            after = Cursor(trail=trail, at=at, id=row.id)
        sent += len(rows)
        yield batch
        if len(rows) < limit:
            return


async def end_line(
    window: ExportWindow, *, rows: int, last_cursor: str | None, max_rows: int
) -> dict[str, Any]:
    """The closing line of an export.

    ``complete`` is false when ``max_rows`` rows were handed out and the window
    holds more; ``next_cursor`` is then where the next call starts (with the
    same ``from`` / ``to``). When complete, the next window starts at
    ``window_end``.
    """
    complete = True
    if rows >= max_rows and last_cursor is not None:
        complete = not await has_rows(window, after=decode_cursor(last_cursor, window.trail))
    return {
        "type": "end",
        "window_end": iso_utc(window.end),
        "next_cursor": None if complete else last_cursor,
        "complete": complete,
        "rows": rows,
    }


async def record_export_read(
    db: AsyncSession,
    window: ExportWindow,
    *,
    actor_id: str,
    actor_email: str,
    via: str,
    cursor_given: bool,
    max_rows: int,
) -> None:
    """Store and commit the export's ``audit_export_read`` row (fail closed).

    Called only for an export that discloses rows, before the first line.
    A signed-in account's user row is held to the commit (as the admin read
    does): a running erasure of the reader is waited for, a committed one is a
    404 with no row.
    """
    if via == "session":
        from services.erasure_write_guard import hold_remember_author

        await hold_remember_author(db, actor_id)
    db.add(
        AuditLog(
            user_id=actor_id,
            user_email=actor_email,
            action=AUDIT_EXPORT_READ_ACTION,
            resource=f"audit_export:{window.trail}",
            user_metadata={
                "trail": window.trail,
                "workspace_id": str(window.workspace_id) if window.workspace_id else None,
                "categories": sorted(window.categories) if window.categories is not None else None,
                "from": iso_utc(window.start),
                "to": iso_utc(window.end),
                "cursor_given": cursor_given,
                "max_rows": max_rows,
                "via": via,
            },
        )
    )
    await db.commit()


async def store_export_read(
    window: ExportWindow,
    *,
    actor_id: str,
    actor_email: str,
    via: str,
    cursor_given: bool,
    max_rows: int,
) -> None:
    """``record_export_read`` in a short session of its own (the export API).

    The read row is committed before the response starts; the stream's batches
    open their own sessions, so no session outlives this call.
    """
    async with aclosing(get_db()) as gen:
        async for db in gen:
            await record_export_read(
                db,
                window,
                actor_id=actor_id,
                actor_email=actor_email,
                via=via,
                cursor_given=cursor_given,
                max_rows=max_rows,
            )
            return
