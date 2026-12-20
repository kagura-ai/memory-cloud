"""Daily creation limit resets for new workspaces (#3260).

A workspace may raise the current UTC day's ``memories_per_day`` allowance by
``DAILY_LIMIT_RESET_AMOUNT`` creations, at most ``DAILY_LIMIT_RESET_COUNT``
times, during the first ``DAILY_LIMIT_RESET_DAYS`` days after it was created,
while its plan is one of ``DAILY_LIMIT_RESET_PLANS``. A reset is used only by
a person (``POST /api/v1/workspaces/{workspace_id}/daily-limit-resets``, the
button on the usage screen), never automatically, and only while today's count
is at today's allowance: it has reached it and is less than one amount above
it (``usable_at``), so a reset is neither spent early nor spent on a day it
would add nothing to.

Storage (``Workspace`` columns, no ``addon_`` prefix, never touched by the
add-on machinery): ``daily_limit_resets_used``, ``daily_limit_reset_extra``
(the creations the resets used on one UTC day added to that day) and
``daily_limit_reset_last_used_at`` (that day). The extra allowance applies
while that day is today and never carries over. It lives in PostgreSQL next
to the count, so a Redis flush does not lose it; a flush only restarts the
day's count at 0, as it already does for every workspace.

Rules:

* With ``DAILY_LIMIT_RESET_COUNT`` = 0 (default) nothing here reads a column
  or runs a statement: every helper returns before touching the row.
* The plan's total ``memory_limit`` still applies, and a tier whose daily
  limit is 0 (it cannot create memories) gets no resets. A workspace at its
  total memory limit cannot use one (``memory_limit_reached``): its writes
  are refused by the total limit first, so the reset would add nothing.
* The stored-turn day counter (``turns_per_day``) is a separate limit checked
  by its own gate on its own key; a reset does not change it.
* Plan and window are checked when a reset is used and when the readouts
  show the remaining ones: a workspace that moves to a plan not listed loses
  the remaining resets until it moves back. The window follows the workspace
  (its ``created_at``), not its owner.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import Date, and_, case, cast, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import get_settings
from models.auth import Workspace
from services.memory_counts import count_live_memories
from utils.datetime import to_utc_iso, utcnow
from utils.exceptions import DailyLimitResetRefusedError
from utils.logger import get_logger

logger = get_logger(__name__)

# The operation history vocabulary entry of a use (its audit_logs action is
# ``workspace.daily_limit_reset_used``, written by the route).
OPERATION = "workspace.daily_limit_reset"
# The REST route a person uses a reset with (named in the refusal hint).
ROUTE_TEMPLATE = "/api/v1/workspaces/{workspace_id}/daily-limit-resets"


def _int(value: object) -> int:
    """A column value as a non-negative ``int``; an unflushed ``None`` is 0."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def resets_offered() -> bool:
    """Whether the deployment offers daily limit resets at all."""
    return get_settings().daily_limit_reset_count > 0


def extra_today(workspace: Workspace, today: date) -> int:
    """Creations the resets used on ``today`` added to its allowance.

    0 when the feature is off (no column is read then), when no reset was
    used, or when the last use was on another UTC day.
    """
    if not resets_offered():
        return 0
    last = workspace.daily_limit_reset_last_used_at
    if not isinstance(last, datetime) or last.date() != today:
        return 0
    return _int(workspace.daily_limit_reset_extra)


def memories_per_day_today(workspace: Workspace, today: date) -> int:
    """Today's ``memories_per_day`` allowance: the effective limit plus the
    resets used today. A limit of 0 stays 0 (zero-floor)."""
    base = workspace.effective_memories_per_day
    if base <= 0:
        return 0
    return base + extra_today(workspace, today)


@dataclass(frozen=True)
class ResetStatus:
    """The resets of one workspace at one moment."""

    total: int
    used: int
    left: int
    amount: int
    expires_at: datetime  # naive UTC: the end of the window
    window_open: bool
    daily_limit: int  # today's allowance, resets used today included
    extra_today: int

    @property
    def available(self) -> bool:
        """The feature applies to this workspace now (inside the window)."""
        return self.window_open


def reset_status(workspace: Workspace, now: datetime) -> ResetStatus | None:
    """The workspace's resets, or ``None`` when it has none at all.

    ``None``: the feature is off, the workspace's plan is not listed in
    ``DAILY_LIMIT_RESET_PLANS``, or its daily limit is 0. Past the window
    ``window_open`` is False and ``left`` is 0. A configured count below what
    was already used reads 0 left, never negative.
    """
    settings = get_settings()
    total = settings.daily_limit_reset_count
    if total <= 0:
        return None
    if workspace.plan_name not in settings.daily_limit_reset_plan_keys:
        return None
    base = workspace.effective_memories_per_day
    if base <= 0:
        return None
    # Both are set when the count is above 0 (the settings refuse otherwise).
    amount = settings.daily_limit_reset_amount or 0
    days = settings.daily_limit_reset_days or 0
    created_at = workspace.created_at if isinstance(workspace.created_at, datetime) else now
    expires_at = created_at + timedelta(days=days)
    window_open = now < expires_at
    used = _int(workspace.daily_limit_resets_used)
    extra = extra_today(workspace, now.date())
    return ResetStatus(
        total=total,
        used=used,
        left=max(0, total - used) if window_open else 0,
        amount=amount,
        expires_at=expires_at,
        window_open=window_open,
        daily_limit=base + extra,
        extra_today=extra,
    )


def at_limit(status: ResetStatus, used_today: int) -> bool:
    """Today's count is at today's allowance: it has reached it, and a reset
    would still make room (the count is less than one amount above it).

    A count further above the allowance (the allowance dropped during the
    day: a plan change, a removed add-on) would leave the reset unusable
    today, so it is not "at the limit"."""
    return status.daily_limit <= used_today < status.daily_limit + status.amount


def usable_at(status: ResetStatus, used_today: int) -> bool:
    """A reset can be used now: one is left and today's count is at the limit."""
    return status.left > 0 and at_limit(status, used_today)


def at_memory_limit(memory_count: int, memory_limit: int) -> bool:
    """The workspace is at its total memory limit: the write path refuses
    every new memory before the daily limit, so a reset would add nothing."""
    return memory_count >= memory_limit


def _utc_day_sql() -> Any:
    """The database clock's current UTC day, read when the statement runs
    (``clock_timestamp``, not the transaction start), whatever the session
    time zone."""
    return cast(func.timezone("UTC", func.clock_timestamp()), Date)


def refusal_details(workspace: Workspace, now: datetime, *, used_today: int) -> dict[str, Any]:
    """The keys the daily-limit refusal gains while the feature applies to the
    workspace: ``resets_left`` and ``reset_hint``. Empty otherwise, so the
    refusal is unchanged when the feature is off (no column is read then).

    ``used_today`` is the day's count before the refused request. The hint
    says to use a reset only when the use route would accept one now; a
    request refused below the allowance (a batch larger than what is left
    today) is told when a reset becomes usable instead."""
    if not resets_offered():
        return {}
    status = reset_status(workspace, now)
    if status is None or not status.available:
        return {}
    if status.left <= 0:
        hint = "This workspace has no daily limit resets left."
    elif used_today < status.daily_limit:
        hint = (
            f"{status.left} daily limit reset(s) left. One can be used once today's "
            f"creations reach the limit ({status.daily_limit}); "
            f"{status.daily_limit - used_today} creation(s) remain today, so send a "
            "smaller request first."
        )
    elif at_limit(status, used_today):
        hint = (
            f"{status.left} daily limit reset(s) left: a workspace owner or admin, "
            "signed in to the web app, can use one on the Usage tab of the dashboard "
            f"(POST {ROUTE_TEMPLATE.format(workspace_id=workspace.id)} in that session)."
        )
    else:
        hint = (
            f"{status.left} daily limit reset(s) left, but today's creations are more "
            "than one reset above the limit, so a reset would not help today."
        )
    return {"resets_left": status.left, "reset_hint": hint}


@dataclass(frozen=True)
class ResetUse:
    """What one successful use changed."""

    status: ResetStatus
    used_today: int


async def _load(db: AsyncSession, workspace_id: UUID) -> Workspace | None:
    # populate_existing: a row already in the identity map is re-read, so a
    # use that follows another one in the same session sees its values.
    return (
        await db.execute(
            select(Workspace)
            .where(Workspace.id == workspace_id, Workspace.deleted_at.is_(None))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


def _refuse_unless_usable(status: ResetStatus | None) -> ResetStatus:
    if status is None:
        raise DailyLimitResetRefusedError("not_offered")
    if not status.window_open:
        raise DailyLimitResetRefusedError("window_ended", expires_at=to_utc_iso(status.expires_at))
    if status.left <= 0:
        raise DailyLimitResetRefusedError("none_left", resets_left=0)
    return status


async def use_daily_limit_reset(
    db: AsyncSession, workspace_id: UUID, *, actor_user_id: str
) -> ResetUse:
    """Use one reset of ``workspace_id`` (the caller has authorized the person).

    One guarded ``UPDATE ... RETURNING``: it adds one reset to the used count
    only while fewer than the configured count are used AND today's extra
    allowance is still the one the at-limit check read, so concurrent uses
    can neither spend more resets than the workspace has nor add two amounts
    for one reached limit. The UPDATE also requires the database's current
    UTC day to be the day the checks read, so a use whose UPDATE lands after
    midnight (it may wait for the workspace row lock of an in-flight write)
    is refused instead of being credited to a day that has ended. Does not
    commit; the caller records the use and commits.

    No lock is held while Redis is read: the day's counter briefly includes
    the reservation of a write that is about to be refused and refunded
    (INCRBY, then DECRBY), so a use landing in those milliseconds can read
    the count as at the limit a little early (nothing is lost: the day's
    allowance still grows by exactly one amount), or as more than one amount
    above it (refused, nothing spent). Sharing a lock with the write gate
    would cost every write for this.

    Raises:
        DailyLimitResetRefusedError: ``not_offered`` / ``window_ended`` /
            ``none_left`` / ``not_at_limit`` / ``over_limit`` /
            ``memory_limit_reached``.
    """
    from services.quota_service import QuotaService

    now = utcnow()
    today = now.date()
    workspace = await _load(db, workspace_id)
    if workspace is None:
        raise DailyLimitResetRefusedError("not_offered")
    status = _refuse_unless_usable(reset_status(workspace, now))

    # Read-only GET; 0 when Redis is unavailable (writes fail open then, so a
    # reset would add nothing).
    used_today = await QuotaService(db).count_memories_created_today(workspace_id, today=today)
    if used_today < status.daily_limit:
        raise DailyLimitResetRefusedError(
            "not_at_limit", used_today=used_today, limit=status.daily_limit
        )
    if not at_limit(status, used_today):
        # Further above the allowance than one amount: the reset would add
        # nothing usable today.
        raise DailyLimitResetRefusedError(
            "over_limit", used_today=used_today, limit=status.daily_limit
        )
    # The total limit is checked first on the write path: a workspace at it
    # would spend the reset and still be refused every write.
    memory_count = await count_live_memories(db, workspace_id)
    memory_limit = workspace.effective_memory_limit
    if at_memory_limit(memory_count, memory_limit):
        raise DailyLimitResetRefusedError(
            "memory_limit_reached", memory_count=memory_count, memory_limit=memory_limit
        )

    last_day_is_today = and_(
        Workspace.daily_limit_reset_last_used_at.is_not(None),
        cast(Workspace.daily_limit_reset_last_used_at, Date) == today,
    )
    extra_today_sql = case((last_day_is_today, Workspace.daily_limit_reset_extra), else_=0)
    row = (
        await db.execute(
            update(Workspace)
            .where(
                Workspace.id == workspace_id,
                Workspace.deleted_at.is_(None),
                Workspace.daily_limit_resets_used < status.total,
                extra_today_sql == status.extra_today,
                _utc_day_sql() == today,
            )
            .values(
                daily_limit_resets_used=Workspace.daily_limit_resets_used + 1,
                daily_limit_reset_extra=extra_today_sql + status.amount,
                daily_limit_reset_last_used_at=now,
            )
            .returning(Workspace.daily_limit_resets_used, Workspace.daily_limit_reset_extra)
            # "fetch": a Workspace already in this session takes the new values.
            .execution_options(synchronize_session="fetch")
        )
    ).one_or_none()
    if row is None:
        # Another use landed between the read and the UPDATE: either it took
        # the last reset, or it already raised today's allowance. Or the UTC
        # day ended meanwhile: the new day has its own count and allowance.
        workspace = await _load(db, workspace_id)
        current = reset_status(workspace, now) if workspace is not None else None
        _refuse_unless_usable(current)
        db_today = (await db.execute(select(_utc_day_sql()))).scalar_one()
        if db_today != today and workspace is not None:
            raise DailyLimitResetRefusedError(
                "not_at_limit",
                used_today=await QuotaService(db).count_memories_created_today(
                    workspace_id, today=db_today
                ),
                limit=memories_per_day_today(workspace, db_today),
            )
        raise DailyLimitResetRefusedError(
            "not_at_limit",
            used_today=used_today,
            limit=current.daily_limit if current is not None else status.daily_limit,
        )

    resets_used, extra = int(row[0]), int(row[1])
    after = ResetStatus(
        total=status.total,
        used=resets_used,
        left=max(0, status.total - resets_used),
        amount=status.amount,
        expires_at=status.expires_at,
        window_open=True,
        daily_limit=status.daily_limit - status.extra_today + extra,
        extra_today=extra,
    )
    logger.info(
        "daily_limit_reset_used",
        workspace_id=str(workspace_id),
        actor_user_id=actor_user_id,
        amount=status.amount,
        resets_left=after.left,
    )
    return ResetUse(status=after, used_today=used_today)
