"""Activity per user and per day, for the system admin (#3301).

What is counted:

- a memory belongs to its current owner (``Memory.user_id``); its class comes from
  ``Memory.source``, which only the server writes:

  - *ingested*: written by the resource indexer or with a connector's write key;
  - *turn*: a stored conversation turn;
  - *restored*: rebuilt by an administrator's recovery. Its ``created_at`` is the time
    of the recovery, so it is counted in the totals only;
  - *own*: every other memory;

- a day's ``added`` numbers are the memories created that day that are live now. A
  day's ``total`` numbers are the memories created up to the end of that day and not
  deleted by then, as far as the deleted rows are still stored;
- a memory of a deleted workspace counts as deleted with the workspace;
- a day is *active* when the account made an MCP call, or has a live own memory or a
  live turn created that day. Web requests never make a day active;
- usage is read from ``usage_stats``. Public search and resource events are not the
  account's own use and are not counted.

Days are calendar days of the requested time zone. Their boundaries are computed here
as naive UTC instants (the stored form) and handed to ``width_bucket``, so the database's
own time zone data is not used and a day around a clock change has its real length.

The statements of one read share ``QUERY_BUDGET_MS``: each runs under a
transaction-local ``statement_timeout`` of what is left of it, and a read that uses it
up is a 503 ``user_activity_query_timeout``.
"""

from __future__ import annotations

import math
import time as clock
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Final, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import (
    ARRAY,
    ColumnElement,
    DateTime,
    Executable,
    Integer,
    Result,
    Subquery,
    and_,
    case,
    exists,
    func,
    literal,
    or_,
    select,
    true,
    union,
)
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from models.auth import UsageStats, User, Workspace
from models.memory import CONNECTOR_WRITE_SOURCE, TURN_SOURCE, Memory
from services.memory_origin import ADMIN_RECOVERY_SOURCE
from services.resource_indexer import INDEXER_SOURCE
from services.search_diagnosis import is_query_cancel
from utils.exceptions import MemoryCloudException

ActivitySort = Literal[
    "last_memory_at", "memories_added", "memories_total", "active_days", "created_at"
]
SortOrder = Literal["asc", "desc"]

INGESTED_SOURCES: Final = (INDEXER_SOURCE, CONNECTOR_WRITE_SOURCE)
NOT_OWN_SOURCES: Final = (*INGESTED_SOURCES, TURN_SOURCE, ADMIN_RECOVERY_SOURCE)

RECENT_DAYS: Final = 7

# All statements of one read together.
QUERY_BUDGET_MS = 9000

# Deleting a workspace leaves its memories' own ``deleted_at`` empty.
_IS_LIVE = and_(
    Memory.deleted_at.is_(None),
    Memory.workspace_id.not_in(select(Workspace.id).where(Workspace.deleted_at.is_not(None))),
)
_IS_INGESTED = Memory.source.in_(INGESTED_SOURCES)
_IS_TURN = Memory.source == TURN_SOURCE
_IS_OWN = Memory.source.not_in(NOT_OWN_SOURCES)
# An own memory or a turn: what makes a day active beside an MCP call.
_IS_USE = or_(_IS_OWN, _IS_TURN)

_IS_MCP = UsageStats.endpoint.like("mcp:%")
_IS_WEB = and_(
    UsageStats.endpoint.like("/api/v1/%"),
    UsageStats.endpoint.not_like("/api/v1/public/%"),
    UsageStats.endpoint.not_like("/api/v1/resources/%/events%"),
)


@dataclass(frozen=True)
class ActivityWindow:
    """``days`` calendar days of ``timezone``, the last one up to ``as_of``."""

    timezone: str
    as_of: datetime
    dates: tuple[date, ...]
    # The first instant of each day, naive UTC.
    starts: tuple[datetime, ...]

    @classmethod
    def ending_at(cls, as_of: datetime, *, days: int, timezone: str) -> ActivityWindow:
        zone = ZoneInfo(timezone)
        today = as_of.replace(tzinfo=UTC).astimezone(zone).date()
        dates = tuple(today - timedelta(days=back) for back in range(days - 1, -1, -1))
        # fold=0: a midnight the clocks skip is the instant of the change, a repeated
        # one its first occurrence. Both are where the day begins.
        starts = tuple(
            datetime.combine(day, time.min, zone).astimezone(UTC).replace(tzinfo=None)
            for day in dates
        )
        return cls(timezone=timezone, as_of=as_of, dates=dates, starts=starts)

    @property
    def start(self) -> datetime:
        return self.starts[0]

    def bucket(self, column: Any) -> ColumnElement[int]:
        """1-based position of the day ``column`` falls in; 0 is before the window."""
        return func.width_bucket(
            column, literal(list(self.starts), ARRAY(DateTime())), type_=Integer
        )

    def created_in(self) -> ColumnElement[bool]:
        return and_(Memory.created_at >= self.start, Memory.created_at <= self.as_of)

    def used_in(self) -> ColumnElement[bool]:
        """Usage rows of the window. ``date`` (the UTC day) only serves the indexes."""
        return and_(
            UsageStats.date >= self.start.date(),
            UsageStats.date <= self.as_of.date(),
            UsageStats.created_at >= self.start,
            UsageStats.created_at <= self.as_of,
        )


class UserActivityQueryTimeoutError(MemoryCloudException):
    """The read did not finish within ``QUERY_BUDGET_MS`` (503)."""

    log_level = "warning"

    def __init__(self) -> None:
        super().__init__(
            "The user activity query took too long. Ask for fewer days or a smaller page.",
            status_code=503,
            error_code="user_activity_query_timeout",
        )


class _Reader:
    """Runs the statements of one read within its budget."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db
        self._deadline = clock.monotonic() + QUERY_BUDGET_MS / 1000

    async def execute(self, statement: Executable) -> Result[Any]:
        """Run ``statement`` under what is left of the budget.

        Raises:
            UserActivityQueryTimeoutError: the budget is used up (503).
        """
        # Rounded up: 0 would switch the timeout off.
        left = math.ceil((self._deadline - clock.monotonic()) * 1000)
        if left <= 0:
            raise UserActivityQueryTimeoutError()
        try:
            await self._db.execute(select(func.set_config("statement_timeout", str(left), True)))
            return await self._db.execute(statement)
        except DBAPIError as exc:
            # The transaction is aborted.
            await self._db.rollback()
            if is_query_cancel(exc):
                raise UserActivityQueryTimeoutError() from exc
            raise


@dataclass
class DayActivity:
    date: date
    memories_added: int = 0
    memories_ingested: int = 0
    turns_added: int = 0
    memories_total: int = 0
    memories_ingested_total: int = 0
    turns_total: int = 0
    mcp_calls: int = 0
    web_requests: int = 0

    @property
    def active(self) -> bool:
        return self.mcp_calls > 0 or self.memories_added > 0 or self.turns_added > 0


@dataclass
class UserActivity:
    user_id: str
    email: str
    name: str | None
    created_at: datetime
    daily: list[DayActivity] = field(default_factory=list)
    memories_total: int = 0
    memories_ingested_total: int = 0
    last_memory_at: datetime | None = None
    last_active_at: datetime | None = None

    @property
    def memories_added(self) -> int:
        return sum(day.memories_added for day in self.daily)

    @property
    def memories_added_7d(self) -> int:
        return sum(day.memories_added for day in self.daily[-RECENT_DAYS:])

    @property
    def memories_ingested(self) -> int:
        return sum(day.memories_ingested for day in self.daily)

    @property
    def turns_added(self) -> int:
        return sum(day.turns_added for day in self.daily)

    @property
    def mcp_calls(self) -> int:
        return sum(day.mcp_calls for day in self.daily)

    @property
    def active_days(self) -> int:
        return sum(day.active for day in self.daily)


def _count_if(condition: ColumnElement[bool]) -> ColumnElement[int]:
    return func.count().filter(condition)


def _sort_values(sort: ActivitySort, window: ActivityWindow) -> Subquery | None:
    """``(user_id, value)`` of every user that has a value, or None for a user column."""
    memories = select(Memory.user_id.label("user_id"))
    if sort == "memories_total":
        stmt = (
            memories.add_columns(func.count().label("value"))
            .where(_IS_LIVE, Memory.created_at <= window.as_of)
            .group_by(Memory.user_id)
        )
    elif sort == "memories_added":
        stmt = (
            memories.add_columns(func.count().label("value"))
            .where(_IS_LIVE, _IS_OWN, window.created_in())
            .group_by(Memory.user_id)
        )
    elif sort == "last_memory_at":
        stmt = (
            memories.add_columns(func.max(Memory.created_at).label("value"))
            .where(_IS_LIVE, _IS_OWN, Memory.created_at <= window.as_of)
            .group_by(Memory.user_id)
        )
    elif sort == "active_days":
        days = union(
            memories.add_columns(window.bucket(Memory.created_at).label("day")).where(
                _IS_LIVE, _IS_USE, window.created_in()
            ),
            select(
                UsageStats.user_id.label("user_id"),
                window.bucket(UsageStats.created_at).label("day"),
            ).where(_IS_MCP, window.used_in()),
        ).subquery("active_days")
        stmt = select(days.c.user_id, func.count().label("value")).group_by(days.c.user_id)
    else:
        return None
    return stmt.subquery("sort_values")


async def _page_of_users(
    reader: _Reader,
    window: ActivityWindow,
    *,
    sort: ActivitySort,
    order: SortOrder,
    limit: int,
    offset: int,
) -> list[UserActivity]:
    stmt = select(User.user_id, User.email, User.name, User.created_at)
    key: Any = User.created_at
    values = _sort_values(sort, window)
    if values is not None:
        stmt = stmt.outerjoin(values, values.c.user_id == User.user_id)
        # A user without a memory has no time, but does have a count.
        key = values.c.value if sort == "last_memory_at" else func.coalesce(values.c.value, 0)
    ordered = key.asc() if order == "asc" else key.desc()
    rows = await reader.execute(
        stmt.order_by(ordered.nulls_last(), User.user_id).limit(limit).offset(offset)
    )
    return [
        UserActivity(user_id=row.user_id, email=row.email, name=row.name, created_at=row.created_at)
        for row in rows
    ]


async def _add_memory_days(
    reader: _Reader, window: ActivityWindow, days: dict[str, list[DayActivity]]
) -> None:
    """The ``added`` numbers of each day."""
    bucket = window.bucket(Memory.created_at).label("day")
    rows = await reader.execute(
        select(
            Memory.user_id,
            bucket,
            _count_if(_IS_OWN).label("own"),
            _count_if(_IS_INGESTED).label("ingested"),
            _count_if(_IS_TURN).label("turns"),
        )
        .where(Memory.user_id.in_(list(days)), _IS_LIVE, window.created_in())
        .group_by(Memory.user_id, bucket)
    )
    for row in rows:
        day = days[row.user_id][row.day - 1]
        day.memories_added = row.own
        day.memories_ingested = row.ingested
        day.turns_added = row.turns


async def _add_usage_days(
    reader: _Reader, window: ActivityWindow, days: dict[str, list[DayActivity]]
) -> None:
    bucket = window.bucket(UsageStats.created_at).label("day")
    rows = await reader.execute(
        select(
            UsageStats.user_id,
            bucket,
            _count_if(_IS_MCP).label("mcp"),
            _count_if(_IS_WEB).label("web"),
        )
        .where(UsageStats.user_id.in_(list(days)), window.used_in())
        .group_by(UsageStats.user_id, bucket)
    )
    for row in rows:
        day = days[row.user_id][row.day - 1]
        day.mcp_calls = row.mcp
        day.web_requests = row.web


async def _add_totals(
    reader: _Reader, window: ActivityWindow, users: Sequence[UserActivity]
) -> None:
    """The numbers of a user that do not depend on the window."""
    user_ids = [user.user_id for user in users]
    memory_rows = await reader.execute(
        select(
            Memory.user_id,
            func.count().label("total"),
            _count_if(_IS_INGESTED).label("ingested"),
            func.max(Memory.created_at).filter(_IS_OWN).label("last_own"),
            func.max(Memory.created_at).filter(_IS_USE).label("last_use"),
        )
        .where(Memory.user_id.in_(user_ids), _IS_LIVE, Memory.created_at <= window.as_of)
        .group_by(Memory.user_id)
    )
    memories = {row.user_id: row for row in memory_rows}

    # The newest MCP call of each user, one index probe per user: usage_stats is
    # read backwards from the last day instead of being aggregated whole.
    last_call = (
        select(UsageStats.created_at)
        .where(UsageStats.user_id == User.user_id, _IS_MCP, UsageStats.created_at <= window.as_of)
        .order_by(UsageStats.date.desc(), UsageStats.created_at.desc())
        .limit(1)
        .lateral("last_call")
    )
    call_rows = await reader.execute(
        select(User.user_id, last_call.c.created_at)
        .join(last_call, true())
        .where(User.user_id.in_(user_ids))
    )
    calls = {row.user_id: row.created_at for row in call_rows}

    for user in users:
        row = memories.get(user.user_id)
        last_use = None
        if row is not None:
            user.memories_total = row.total
            user.memories_ingested_total = row.ingested
            user.last_memory_at = row.last_own
            last_use = row.last_use
        user.last_active_at = max(
            (at for at in (last_use, calls.get(user.user_id)) if at is not None), default=None
        )


async def list_user_activity(
    db: AsyncSession,
    window: ActivityWindow,
    *,
    sort: ActivitySort,
    order: SortOrder,
    limit: int,
    offset: int,
) -> tuple[list[UserActivity], int]:
    """One page of users with their activity, and the number of users.

    The number of statements is the same for every page size.
    """
    reader = _Reader(db)
    total = (await reader.execute(select(func.count()).select_from(User))).scalar_one()
    users = await _page_of_users(reader, window, sort=sort, order=order, limit=limit, offset=offset)
    if not users:
        return [], total
    for user in users:
        user.daily = [DayActivity(date=day) for day in window.dates]
    days = {user.user_id: user.daily for user in users}
    await _add_memory_days(reader, window, days)
    await _add_usage_days(reader, window, days)
    await _add_totals(reader, window, users)
    return users, total


def _held_memories(window: ActivityWindow, user_id: str) -> Subquery:
    """Every stored memory of the user, with the time it was deleted, if it was.

    A context merge copies a memory with its ``created_at``; the time of the merge is
    not stored. A copy therefore counts from the creation time, and a deleted original
    whose copy was live longer is left out, so that one memory is not counted twice.
    The copy is the row of the same owner and instant in another context with the same
    summary or content: rows of one ingestion batch share the instant, and either text
    can be edited after the merge.
    """
    copy = aliased(Memory)
    copied = exists().where(
        copy.user_id == Memory.user_id,
        copy.created_at == Memory.created_at,
        copy.context_id != Memory.context_id,
        or_(copy.summary == Memory.summary, copy.content == Memory.content),
        or_(copy.deleted_at.is_(None), copy.deleted_at > Memory.deleted_at),
    )
    # LEAST and GREATEST ignore a NULL: the first of the two deletions, or none. A
    # memory written after its workspace was deleted ends when it begins.
    first = func.least(Memory.deleted_at, Workspace.deleted_at)
    deleted_at = case((first.is_not(None), func.greatest(first, Memory.created_at)))
    return (
        select(
            Memory.created_at,
            deleted_at.label("deleted_at"),
            _IS_INGESTED.label("ingested"),
            _IS_TURN.label("turn"),
        )
        .outerjoin(Workspace, Workspace.id == Memory.workspace_id)
        .where(
            Memory.user_id == user_id,
            Memory.created_at <= window.as_of,
            or_(Memory.deleted_at.is_(None), ~copied),
        )
        .subquery("held")
    )


async def _add_running_totals(
    reader: _Reader, window: ActivityWindow, user_id: str, daily: list[DayActivity]
) -> None:
    """What the user held at the end of each day: created by then, less deleted by then."""
    held = _held_memories(window, user_id)
    change: dict[int, list[int]] = defaultdict(lambda: [0, 0, 0])
    for column, sign in ((held.c.created_at, 1), (held.c.deleted_at, -1)):
        bucket = window.bucket(column).label("day")
        rows = await reader.execute(
            select(
                bucket,
                func.count().label("total"),
                _count_if(held.c.ingested).label("ingested"),
                _count_if(held.c.turn).label("turns"),
            )
            .where(column <= window.as_of)
            .group_by(bucket)
        )
        for row in rows:
            counts = change[row.day]
            counts[0] += sign * row.total
            counts[1] += sign * row.ingested
            counts[2] += sign * row.turns
    total, ingested, turns = change[0]
    for position, day in enumerate(daily, start=1):
        added = change[position]
        total += added[0]
        ingested += added[1]
        turns += added[2]
        day.memories_total = total
        day.memories_ingested_total = ingested
        day.turns_total = turns


async def get_user_activity(
    db: AsyncSession, window: ActivityWindow, user_id: str
) -> UserActivity | None:
    """One user's days, or None when no account has this ``user_id``."""
    reader = _Reader(db)
    row = (
        await reader.execute(
            select(User.user_id, User.email, User.name, User.created_at).where(
                User.user_id == user_id
            )
        )
    ).one_or_none()
    if row is None:
        return None
    user = UserActivity(
        user_id=row.user_id, email=row.email, name=row.name, created_at=row.created_at
    )
    user.daily = [DayActivity(date=day) for day in window.dates]
    days = {user.user_id: user.daily}
    await _add_memory_days(reader, window, days)
    await _add_usage_days(reader, window, days)
    await _add_running_totals(reader, window, user.user_id, user.daily)
    return user
