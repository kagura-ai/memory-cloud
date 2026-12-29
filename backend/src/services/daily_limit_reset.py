"""Daily creation limit resets (#3260).

A workspace may raise the current UTC day's ``memories_per_day`` allowance by
``DAILY_LIMIT_RESET_AMOUNT`` creations. The resets belong to the workspace's
OWNER (``Workspace.owner_user_id``): an account may use at most
``DAILY_LIMIT_RESET_COUNT`` of them in total, across every workspace it owns
or has owned, during the first ``DAILY_LIMIT_RESET_DAYS`` days after the
account was created (``users.created_at``), to the end of the UTC day on
which those days end (``window_end``), each in a workspace whose plan is
one of ``DAILY_LIMIT_RESET_PLANS``. Deleting and re-creating a workspace, or
creating another one, therefore starts no fresh window and no fresh count. A
reset is used only by a person
(``POST /api/v1/workspaces/{workspace_id}/daily-limit-resets``, the button on
the usage screen: a workspace owner or admin), never automatically, and only
while today's count is at today's allowance: it has reached it and is less
than one amount above it (``usable_at``), so a reset is neither spent early
nor spent on a day it would add nothing to. A use by an admin is counted on
the owner's account.

Storage (no ``addon_`` prefix, never touched by the add-on machinery):

* ``users.daily_limit_resets_used``: the resets the account has used;
* ``workspaces.daily_limit_reset_extra``: the creations the resets used on
  one UTC day in this workspace added to that day, and
  ``workspaces.daily_limit_reset_last_used_at``: that day.

The extra allowance applies while that day is today and never carries over.
It lives in PostgreSQL next to the count, so a Redis flush does not lose it;
a flush only restarts the day's count at 0, as it already does for every
workspace.

Ownership transfer: the resets are always read through the CURRENT
``owner_user_id``. After a transfer the workspace follows the new owner's
window and count; the old owner's count is unchanged (nothing is handed back
or handed over). An extra allowance a use under the previous owner added to
today stays for the rest of that UTC day.

Rules:

* With ``DAILY_LIMIT_RESET_COUNT`` = 0 (default) nothing here reads a column
  or runs a statement: every helper returns before touching a row.
* The write gate reads only the workspace row it already loads (today's
  extra). The owner's row is read only by the readouts, the use and a
  daily-limit refusal of a workspace the feature applies to (one ``SELECT``).
* The plan's total ``memory_limit`` still applies, and a tier whose daily
  limit is 0 (it cannot create memories) gets no resets. A workspace at its
  total memory limit cannot use one (``memory_limit_reached``): its writes
  are refused by the total limit first, so the reset would add nothing.
* A workspace of a host profile (``services.workspace_kind``) has no resets
  (#3383): the readouts show none and a use is refused with ``not_offered``.
* The stored-turn day counter (``turns_per_day``) is a separate limit checked
  by its own gate on its own key; a reset does not change it.
* Plan and window are checked when a reset is used (the plan again under
  the workspace row lock) and when the readouts show the remaining ones: a workspace that moves to a plan not listed loses
  the remaining resets until it moves back.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from typing import Any, NoReturn
from uuid import UUID

from sqlalchemy import Date, and_, case, cast, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from auth.workspace_roles import WORKSPACE_ROLE_WEIGHTS
from config.settings import get_settings
from models.auth import User, Workspace, WorkspaceMember, WorkspaceRole
from services.erasure_write_guard import account_ids, refuse_gone_actor
from services.memory_counts import count_live_memories
from utils.datetime import to_utc_iso, utcnow
from utils.exceptions import AuthorizationError, DailyLimitResetRefusedError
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


def window_end(registered_at: datetime, days: int) -> datetime:
    """The start of the UTC day after the one on which ``days`` days after
    ``registered_at`` end: the resets are usable before it.

    Members of the workspace read the end (``expires_at``), so it carries the
    day of the owner's registration but not its time of day."""
    last_day = (registered_at + timedelta(days=days)).date()
    return datetime.combine(last_day + timedelta(days=1), time())


@dataclass(frozen=True)
class ResetStatus:
    """The resets of one workspace at one moment."""

    total: int
    used: int
    left: int
    amount: int
    # Naive UTC: the last second of the window (``window_end`` minus one
    # second), the end the readouts and the refusal name.
    expires_at: datetime
    window_open: bool
    daily_limit: int  # today's allowance, resets used today included
    extra_today: int

    @property
    def available(self) -> bool:
        """The feature applies to this workspace now (inside the window)."""
        return self.window_open


@dataclass(frozen=True)
class OwnerResets:
    """The workspace owner's side of the resets (their ``users`` row)."""

    user_id: str
    registered_at: datetime  # naive UTC: ``users.created_at``
    used: int


def applies_to(workspace: Workspace) -> bool:
    """The feature is on, the workspace is of the standard kind, and its plan
    and daily limit qualify.

    Reads no column of the workspace while the feature is off."""
    settings = get_settings()
    if settings.daily_limit_reset_count <= 0:
        return False
    # #3383: the resets belong to the standard workspaces of the owner's
    # account; a workspace of a host profile (services.workspace_kind) has none.
    if workspace.host_profile_id is not None:
        return False
    if workspace.plan_name not in settings.daily_limit_reset_plan_keys:
        return False
    return workspace.effective_memories_per_day > 0


async def load_owner(db: AsyncSession, owner_user_id: str) -> OwnerResets | None:
    """The owner's registration time and resets used (one ``SELECT``), or
    ``None`` when no account holds that id."""
    row = (
        await db.execute(
            select(User.created_at, User.daily_limit_resets_used).where(
                User.user_id == owner_user_id
            )
        )
    ).one_or_none()
    if row is None:
        return None
    registered_at, used = row
    return OwnerResets(
        user_id=owner_user_id,
        registered_at=registered_at if isinstance(registered_at, datetime) else utcnow(),
        used=_int(used),
    )


def reset_status(
    workspace: Workspace, owner: OwnerResets | None, now: datetime
) -> ResetStatus | None:
    """The resets usable in the workspace, or ``None`` when it has none at all.

    ``None``: the feature is off, the workspace's plan is not listed in
    ``DAILY_LIMIT_RESET_PLANS``, its daily limit is 0, or its owner's account
    is not found. The window and the count are the owner's
    (``owner.registered_at``, ``owner.used``). Past the window
    ``window_open`` is False and ``left`` is 0. A configured count below what
    was already used reads 0 left, never negative. The window is open before
    ``window_end``, so through the whole second ``expires_at`` names.
    """
    if owner is None or not applies_to(workspace):
        return None
    settings = get_settings()
    total = settings.daily_limit_reset_count
    base = workspace.effective_memories_per_day
    # Both are set when the count is above 0 (the settings refuse otherwise).
    amount = settings.daily_limit_reset_amount or 0
    days = settings.daily_limit_reset_days or 0
    end = window_end(owner.registered_at, days)
    window_open = now < end
    extra = extra_today(workspace, now.date())
    return ResetStatus(
        total=total,
        used=owner.used,
        left=max(0, total - owner.used) if window_open else 0,
        amount=amount,
        expires_at=end - timedelta(seconds=1),
        window_open=window_open,
        daily_limit=base + extra,
        extra_today=extra,
    )


async def status_for(db: AsyncSession, workspace: Workspace, now: datetime) -> ResetStatus | None:
    """``reset_status`` with the owner read from the database. No statement
    runs (and no column is read) unless the feature applies to the workspace."""
    if not applies_to(workspace):
        return None
    return reset_status(workspace, await load_owner(db, workspace.owner_user_id), now)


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


async def refusal_details(
    db: AsyncSession, workspace: Workspace, now: datetime, *, used_today: int
) -> dict[str, Any]:
    """The keys the daily-limit refusal gains while the feature applies to the
    workspace: ``resets_left`` and ``reset_hint``. Empty otherwise, so the
    refusal is unchanged when the feature is off (no column is read and no
    statement runs then). While it applies, the owner's row is read here,
    once: only a refused request pays for it, never an allowed write.

    ``used_today`` is the day's count before the refused request. The hint
    says to use a reset only when the use route would accept one now; a
    request refused below the allowance (a batch larger than what is left
    today) is told when a reset becomes usable instead."""
    if not resets_offered():
        return {}
    status = await status_for(db, workspace, now)
    if status is None or not status.available:
        return {}
    if status.left <= 0:
        hint = "The workspace owner has no daily limit resets left."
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


def _refuse_unless_at_limit(status: ResetStatus, used_today: int) -> None:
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


def _recheck_locked(status: ResetStatus, locked: Workspace, used_today: int) -> ResetStatus:
    """The plan and today's allowance as the locked workspace row has them.

    ``locked`` carries the row's plan and add-on columns as the guarded
    UPDATE returned them. A plan change or an add-on change committed after
    the first checks is read here: the use is refused when the plan is no
    longer listed or today's count is no longer at the new allowance, and
    otherwise goes ahead on the new allowance. The extra allowance of today
    is the one the first checks read (the UPDATE's guard)."""
    if not applies_to(locked):
        raise DailyLimitResetRefusedError("not_offered")
    daily_limit = locked.effective_memories_per_day + status.extra_today
    if daily_limit == status.daily_limit:
        return status
    status = replace(status, daily_limit=daily_limit)
    _refuse_unless_at_limit(status, used_today)
    return status


async def _refuse_unless_still_admin(
    db: AsyncSession, workspace_id: UUID, actor_user_id: str
) -> None:
    """The acting member's role, read under the locks: an owner or admin.

    The route's permission check runs before any lock. A role change holds
    the workspace row and a removal the removed account's ``users`` row, and
    this runs while the use holds both, so a change committed since the check
    is seen here and a later one waits for the use's commit. The column is
    selected (not the ``WorkspaceMember`` entity), so the value is the
    database's and not the one the permission check left in the session.

    Raises:
        AuthorizationError: 403, as the permission check refuses.
    """
    role = (
        await db.execute(
            select(WorkspaceMember.role).where(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.user_id == actor_user_id,
            )
        )
    ).scalar_one_or_none()
    if role is None:
        raise AuthorizationError("Insufficient permissions", reason="not_a_member")
    if WORKSPACE_ROLE_WEIGHTS.get(role, 0) < WORKSPACE_ROLE_WEIGHTS[WorkspaceRole.ADMIN]:
        raise AuthorizationError("Insufficient permissions", reason="role_too_low")


class _Lost(Exception):
    """A guarded UPDATE matched no row (rolls the savepoint back)."""

    def __init__(self, row: str) -> None:
        super().__init__(row)
        self.row = row


async def use_daily_limit_reset(
    db: AsyncSession, workspace_id: UUID, *, actor_user_id: str
) -> ResetUse:
    """Use one reset in ``workspace_id`` (the caller has authorized the person;
    the role is read again under the locks), counted on the workspace owner's
    account.

    Two guarded ``UPDATE ... RETURNING`` statements in one savepoint, in the
    lock order workspace row, then the owner's ``users`` row:

    1. the workspace: today's extra allowance grows by one amount only while
       it is still the one the at-limit check read, the owner is still the
       one whose window and count were checked, and the database's current
       UTC day is the day the checks read (a use whose UPDATE lands after
       midnight, after waiting for the workspace row lock of an in-flight
       write, is refused instead of being credited to a day that has ended);
       its RETURNING carries the row's plan and add-on columns, and the plan,
       today's allowance and the live memory count are checked again while
       the row is held (a plan change and a memory write hold it too, so one
       committed after the first checks decides, and none passes before this
       commits);
    2. the owner: the used count grows by one only while it is below the
       configured count and the database's UTC day is still the day the
       checks read (the use may wait for the ``users`` rows across midnight).
       Before it, the acting member's role is read under both locks (a role
       change holds the workspace row, a removal the removed account's
       ``users`` row): a member demoted or removed since the route's check is
       refused (403).

    So concurrent uses, in one workspace or in several workspaces of one
    owner, can neither spend more resets than the owner has nor add two
    amounts for one reached limit. When the second UPDATE matches nothing
    (another workspace of the owner took the last reset), the savepoint is
    rolled back, so the first does not stick.

    Lock order: the workspace row (the first UPDATE takes it ``FOR NO KEY
    UPDATE``), then the owner's and the acting account's ``users`` rows in
    one statement in ``user_id`` order (``FOR NO KEY UPDATE``), each held to
    the caller's commit. The acting account's row is the erasure fence of
    ``services.erasure_write_guard`` for the audit row and the operation
    history event the caller writes: taken after the live workspace row the
    use waits on, as ``hold_acting_admin`` places it, and a gone actor is
    refused (``ActingAdminGoneError``, nothing is spent). It is the order
    ``delete_workspace`` and the invitation accept take; every path that
    holds a ``users`` row takes workspace rows ``NOWAIT`` (the global lock
    order of ``tests/integration/test_erasure_lock_order_db.py``), so it
    never waits on the workspace row this holds. A memory write holds its creator's users
    row only ``FOR KEY SHARE``, which does not conflict with ``FOR NO KEY
    UPDATE``. An ownership transfer locks the workspace row ``FOR UPDATE``
    first, so it waits for a use in flight (and the use's owner guard refuses
    a use that read the owner before a transfer committed). Does not commit;
    the caller records the use and commits.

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
        ActingAdminGoneError: the acting account is gone (401).
        AuthorizationError: the acting member is no longer an owner or admin
            of the workspace (403).
    """
    from services.quota_service import QuotaService

    now = utcnow()
    today = now.date()
    workspace = await _load(db, workspace_id)
    if workspace is None:
        raise DailyLimitResetRefusedError("not_offered")
    owner_user_id = workspace.owner_user_id
    status = _refuse_unless_usable(await status_for(db, workspace, now))

    # Read-only GET; 0 when Redis is unavailable (writes fail open then, so a
    # reset would add nothing).
    used_today = await QuotaService(db).count_memories_created_today(workspace_id, today=today)
    _refuse_unless_at_limit(status, used_today)

    last_day_is_today = and_(
        Workspace.daily_limit_reset_last_used_at.is_not(None),
        cast(Workspace.daily_limit_reset_last_used_at, Date) == today,
    )
    extra_today_sql = case((last_day_is_today, Workspace.daily_limit_reset_extra), else_=0)
    try:
        async with db.begin_nested():
            locked_row = (
                await db.execute(
                    update(Workspace)
                    .where(
                        Workspace.id == workspace_id,
                        Workspace.deleted_at.is_(None),
                        Workspace.owner_user_id == owner_user_id,
                        extra_today_sql == status.extra_today,
                        _utc_day_sql() == today,
                    )
                    .values(
                        daily_limit_reset_extra=extra_today_sql + status.amount,
                        daily_limit_reset_last_used_at=now,
                    )
                    .returning(
                        Workspace.daily_limit_reset_extra,
                        Workspace.plan_name,
                        Workspace.addon_memories_per_day_bonus,
                        Workspace.addon_memory_bonus,
                        Workspace.referral_memory_bonus,
                    )
                    # "fetch": a Workspace already in this session takes the new values.
                    .execution_options(synchronize_session="fetch")
                )
            ).one_or_none()
            if locked_row is None:
                raise _Lost("workspace")
            extra = locked_row.daily_limit_reset_extra
            # The plan and limits as the locked row has them, in a transient
            # Workspace that is never added to the session: the instance in
            # the session keeps the plan tier it cached when it was loaded.
            locked = Workspace(
                plan_name=locked_row.plan_name,
                addon_memories_per_day_bonus=locked_row.addon_memories_per_day_bonus,
                addon_memory_bonus=locked_row.addon_memory_bonus,
                referral_memory_bonus=locked_row.referral_memory_bonus,
            )
            status = _recheck_locked(status, locked, used_today)
            # The total limit is checked first on the write path: a workspace
            # at it would spend the reset and still be refused every write.
            # Counted while this holds the workspace row, which a memory write
            # holds from its own total-limit check to its commit: every write
            # that went first is counted, and none can pass the limit before
            # this commits.
            memory_count = await count_live_memories(db, workspace_id)
            memory_limit = locked.effective_memory_limit
            if at_memory_limit(memory_count, memory_limit):
                raise DailyLimitResetRefusedError(
                    "memory_limit_reached", memory_count=memory_count, memory_limit=memory_limit
                )
            # The acting account is recorded (audit row, operation history):
            # its users row and the owner's, in one statement in user_id
            # order (FOR NO KEY UPDATE, the owner's row is updated next), so
            # an erasure of either either committed first (a gone actor is
            # refused) or waits for this commit and rewrites what it wrote.
            locked_users = set(
                (
                    await db.execute(
                        select(User.user_id)
                        .where(User.user_id.in_({owner_user_id} | account_ids(actor_user_id)))
                        .order_by(User.user_id)
                        .with_for_update(key_share=True)
                    )
                ).scalars()
            )
            refuse_gone_actor(actor_user_id, locked_users)
            await _refuse_unless_still_admin(db, workspace_id, actor_user_id)
            resets_used = (
                await db.execute(
                    update(User)
                    .where(
                        User.user_id == owner_user_id,
                        User.daily_limit_resets_used < status.total,
                        # The day again: the use may have waited for these
                        # rows across midnight, after the workspace UPDATE
                        # credited the extra allowance to the day that ended.
                        _utc_day_sql() == today,
                    )
                    .values(daily_limit_resets_used=User.daily_limit_resets_used + 1)
                    .returning(User.daily_limit_resets_used)
                    .execution_options(synchronize_session="fetch")
                )
            ).scalar_one_or_none()
            if resets_used is None:
                raise _Lost("owner")
    except _Lost as lost:
        await _refuse_lost_race(db, workspace_id, now, today, used_today, status, lost.row)

    after = ResetStatus(
        total=status.total,
        used=int(resets_used),
        left=max(0, status.total - int(resets_used)),
        amount=status.amount,
        expires_at=status.expires_at,
        window_open=True,
        daily_limit=status.daily_limit - status.extra_today + int(extra),
        extra_today=int(extra),
    )
    logger.info(
        "daily_limit_reset_used",
        workspace_id=str(workspace_id),
        actor_user_id=actor_user_id,
        amount=status.amount,
        resets_left=after.left,
    )
    return ResetUse(status=after, used_today=used_today)


async def _refuse_lost_race(
    db: AsyncSession,
    workspace_id: UUID,
    now: datetime,
    today: date,
    used_today: int,
    status: ResetStatus,
    row: str,
) -> NoReturn:
    """Refuse a use whose guarded UPDATE matched nothing, with the reason as
    it is now. Always raises ``DailyLimitResetRefusedError``.

    The UTC day ended meanwhile (either UPDATE): ``not_at_limit`` with the
    new day's count and allowance. Otherwise ``owner``: another use (in
    another workspace of the owner) took the last reset; ``workspace``:
    another use already raised today's allowance or the workspace changed
    owner."""
    from services.quota_service import QuotaService

    workspace = await _load(db, workspace_id)
    current = await status_for(db, workspace, now) if workspace is not None else None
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
    if row == "owner":
        raise DailyLimitResetRefusedError("none_left", resets_left=0)
    raise DailyLimitResetRefusedError(
        "not_at_limit",
        used_today=used_today,
        limit=current.daily_limit if current is not None else status.daily_limit,
    )
