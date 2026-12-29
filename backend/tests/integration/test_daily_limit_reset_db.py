"""Daily creation limit resets (#3260), against PostgreSQL.

Covers the use route (``POST /api/v1/workspaces/{id}/daily-limit-resets``):
who may use one, the at-limit rule, the owner's window and count (shared by
the owner's workspaces, kept across a delete and re-create, following an
ownership transfer), atomicity under concurrency and the UTC day boundary; the write gate refusing and then
allowing after a use; the refusal fields on REST; the usage readout; and the
off state. The Redis day counter is replaced by an in-memory one (the code
under test reads it through ``services.quota_service``), so no Redis is
needed. Placeholder configuration: 2 resets of 20 for 7 days on ``free`` and ``pro``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import datetime, time, timedelta
from typing import get_type_hints
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import pytest_asyncio
from fastapi import Response
from sqlalchemy import Date, cast, delete, func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.routes.daily_limit_resets import use_daily_limit_reset
from api.routes.operation_history import get_operation_history
from api.routes.workspace import get_workspace_usage_current
from auth.dependencies import require_session_auth
from config.plan_tiers import get_plan_tier
from config.settings import get_settings
from models.auth import AuditLog, User, Workspace, WorkspaceMember, WorkspaceRole
from models.operation_history import OperationHistory
from services import daily_limit_reset
from services.quota_service import QuotaService
from utils.datetime import utcnow
from utils.exceptions import (
    ActingAdminGoneError,
    AuthorizationError,
    DailyLimitResetRefusedError,
    QuotaExceededError,
)

from ._admin_helpers import make_user, make_workspace

# A workspace on ``pro`` (members need a tier with seats); its daily limit.
BASE = get_plan_tier("pro").memories_per_day
AMOUNT = 20


class FakeDayCounter:
    """The Redis day counter, in memory (``get_cache`` / ``incrby_counter``)."""

    def __init__(self) -> None:
        self.values: dict[str, int] = {}
        self.barrier: asyncio.Barrier | None = None
        # Runs once, at the next read: a change another transaction commits
        # after the use's checks began and before its first row lock.
        self.on_read: Callable[[], Awaitable[None]] | None = None

    async def get_cache(self, key: str):
        if self.barrier is not None:
            await self.barrier.wait()
        if self.on_read is not None:
            hook, self.on_read = self.on_read, None
            await hook()
        value = self.values.get(key)
        return None if value is None else str(value)

    async def incrby_counter(self, key: str, amount: int, ttl: int | None = None) -> int:
        self.values[key] = self.values.get(key, 0) + amount
        return self.values[key]

    def set_today(self, workspace_id: UUID, count: int) -> None:
        self.values[f"quota:workspace:{workspace_id}:memories:{utcnow().date().isoformat()}"] = (
            count
        )


@pytest.fixture
def counter(monkeypatch: pytest.MonkeyPatch) -> FakeDayCounter:
    fake = FakeDayCounter()
    monkeypatch.setattr("services.quota_service.get_cache", fake.get_cache)
    monkeypatch.setattr("services.quota_service.incrby_counter", fake.incrby_counter)
    return fake


@pytest.fixture
def resets_on(monkeypatch: pytest.MonkeyPatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "daily_limit_reset_count", 2)
    monkeypatch.setattr(settings, "daily_limit_reset_amount", AMOUNT)
    monkeypatch.setattr(settings, "daily_limit_reset_days", 7)
    monkeypatch.setattr(settings, "daily_limit_reset_plans", "free,pro")
    return settings


class World:
    def __init__(self, ws: UUID, owner: str, admin: str, member: str) -> None:
        self.ws, self.owner, self.admin, self.member = ws, owner, admin, member

    def user(self, user_id: str) -> dict:
        return {"user_id": user_id, "sub": user_id, "email": f"{user_id}@test.invalid"}


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> World:
    owner, admin, member = make_user(), make_user(), make_user()
    db_session.add_all([owner, admin, member])
    await db_session.flush()
    ws = make_workspace(owner_user_id=owner.user_id, plan_name="pro")
    db_session.add(ws)
    await db_session.flush()
    db_session.add_all(
        [
            WorkspaceMember(workspace_id=ws.id, user_id=owner.user_id, role=WorkspaceRole.OWNER),
            WorkspaceMember(workspace_id=ws.id, user_id=admin.user_id, role=WorkspaceRole.ADMIN),
            WorkspaceMember(workspace_id=ws.id, user_id=member.user_id, role=WorkspaceRole.MEMBER),
        ]
    )
    await db_session.commit()
    return World(ws.id, owner.user_id, admin.user_id, member.user_id)


async def _row(db: AsyncSession, workspace_id: UUID) -> Workspace:
    return (
        await db.execute(
            select(Workspace)
            .where(Workspace.id == workspace_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _user(db: AsyncSession, user_id: str) -> User:
    return (
        await db.execute(
            select(User).where(User.user_id == user_id).execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _used(db: AsyncSession, user_id: str) -> int:
    """The resets the account has used (``users.daily_limit_resets_used``)."""
    return (await _user(db, user_id)).daily_limit_resets_used


async def _use(db: AsyncSession, world: World, user_id: str, workspace_id: UUID | None = None):
    return await use_daily_limit_reset(workspace_id or world.ws, user=world.user(user_id), db=db)


async def _refused(
    db: AsyncSession, world: World, user_id: str, workspace_id: UUID | None = None
) -> DailyLimitResetRefusedError:
    with pytest.raises(DailyLimitResetRefusedError) as caught:
        await _use(db, world, user_id, workspace_id)
    await db.rollback()
    assert caught.value.status_code == 409 and caught.value.error_code == "RESET-001"
    return caught.value


# --- who may use one ------------------------------------------------------------------


def test_the_route_takes_a_browser_session_only() -> None:
    """API keys and OAuth tokens, agent-bound ones included, are refused by
    ``require_session_auth`` before the handler runs."""
    hint = get_type_hints(use_daily_limit_reset, include_extras=True)["user"]
    dependency = hint.__metadata__[0].dependency
    assert dependency is require_session_auth


async def test_owner_and_admin_may_use_one_a_member_may_not(
    db_session, world, counter, resets_on
) -> None:
    counter.set_today(world.ws, BASE)
    with pytest.raises(AuthorizationError):
        await _use(db_session, world, world.member)
    await db_session.rollback()
    assert await _used(db_session, world.owner) == 0

    # A use by the admin counts on the owner's account, not the admin's.
    result = await _use(db_session, world, world.admin)
    assert (await _used(db_session, world.owner), await _used(db_session, world.admin)) == (1, 0)
    assert (result.resets_left, result.amount, result.memories_per_day) == (1, AMOUNT, BASE + 20)

    counter.set_today(world.ws, BASE + AMOUNT)
    result = await _use(db_session, world, world.owner)
    assert (result.resets_left, result.memories_per_day) == (0, BASE + 2 * AMOUNT)


# --- the at-limit rule, the count and the window -------------------------------------


async def test_a_reset_needs_the_limit_reached(db_session, world, counter, resets_on) -> None:
    counter.set_today(world.ws, BASE - 1)
    refused = await _refused(db_session, world, world.owner)
    assert refused.details["reason"] == "not_at_limit"
    assert (refused.details["used_today"], refused.details["limit"]) == (BASE - 1, BASE)
    row = await _row(db_session, world.ws)
    assert (await _used(db_session, world.owner), row.daily_limit_reset_extra) == (0, 0)


async def test_a_reset_that_would_not_help_today_is_refused(
    db_session, world, counter, resets_on
) -> None:
    """Today's count is already one amount or more above the allowance (it
    dropped during the day): the reset would leave every write refused."""
    counter.set_today(world.ws, BASE + AMOUNT)
    refused = await _refused(db_session, world, world.owner)
    assert refused.details["reason"] == "over_limit"
    assert (refused.details["used_today"], refused.details["limit"]) == (BASE + AMOUNT, BASE)
    row = await _row(db_session, world.ws)
    assert (await _used(db_session, world.owner), row.daily_limit_reset_extra) == (0, 0)
    assert (await _usage(db_session, world, world.owner))["daily_limit_resets"]["can_use"] is False

    # One below that, the reset still makes room for one creation.
    counter.set_today(world.ws, BASE + AMOUNT - 1)
    assert (await _use(db_session, world, world.owner)).memories_per_day == BASE + AMOUNT


async def test_the_count_goes_down_then_none_are_left(
    db_session, world, counter, resets_on
) -> None:
    counter.set_today(world.ws, BASE)
    first = await _use(db_session, world, world.owner)
    assert first.resets_left == 1
    # The allowance grew, so a second use waits for the new limit.
    assert (await _refused(db_session, world, world.owner)).details["reason"] == "not_at_limit"

    counter.set_today(world.ws, BASE + AMOUNT)
    assert (await _use(db_session, world, world.owner)).resets_left == 0

    counter.set_today(world.ws, BASE + 2 * AMOUNT)
    refused = await _refused(db_session, world, world.owner)
    assert refused.details["reason"] == "none_left"

    row = await _row(db_session, world.ws)
    assert (await _used(db_session, world.owner), row.daily_limit_reset_extra) == (2, 2 * AMOUNT)
    assert row.daily_limit_reset_last_used_at is not None


@pytest.mark.parametrize(
    ("before_today", "usable"),
    [(timedelta(days=7), True), (timedelta(days=7, microseconds=1), False)],
    ids=["the-last-day-is-today", "the-last-day-was-yesterday"],
)
async def test_the_window_ends_with_the_utc_day_the_configured_days_end_on(
    db_session, world, counter, resets_on, monkeypatch, before_today, usable
) -> None:
    """The owner's ``users.created_at`` decides, to the end of the UTC day on
    which the 7 days after it end; the workspace was created just now in both
    cases."""
    now = utcnow()
    monkeypatch.setattr(daily_limit_reset, "utcnow", lambda: now)
    owner = await _user(db_session, world.owner)
    owner.created_at = datetime.combine(now.date(), time()) - before_today
    row = await _row(db_session, world.ws)
    row.created_at = now
    await db_session.commit()
    counter.set_today(world.ws, BASE)
    if usable:
        assert (await _use(db_session, world, world.owner)).resets_left == 1
    else:
        refused = await _refused(db_session, world, world.owner)
        assert refused.details["reason"] == "window_ended"
        # UTC with a Z, as every other time the API answers: the last
        # second of yesterday.
        assert refused.details["expires_at"] == (
            f"{(now.date() - timedelta(days=1)).isoformat()}T23:59:59Z"
        )


async def test_an_old_workspace_of_a_new_owner_is_inside_the_window(
    db_session, world, counter, resets_on
) -> None:
    """The workspace's own age does not matter, only its owner's registration."""
    row = await _row(db_session, world.ws)
    row.created_at = utcnow() - timedelta(days=30)
    await db_session.commit()
    counter.set_today(world.ws, BASE)
    assert (await _use(db_session, world, world.owner)).resets_left == 1


async def test_a_workspace_at_its_total_memory_limit_cannot_use_one(
    db_session, world, counter, resets_on, monkeypatch
) -> None:
    """The total limit refuses every write before the daily limit, so a reset
    would be spent for nothing: the route refuses it and the readout does
    not offer it."""
    row = await _row(db_session, world.ws)
    memory_limit = row.effective_memory_limit

    async def at_the_cap(_db, _workspace_id):
        return memory_limit

    monkeypatch.setattr("services.daily_limit_reset.count_live_memories", at_the_cap)
    monkeypatch.setattr("api.routes.workspace.count_live_memories", at_the_cap)
    counter.set_today(world.ws, BASE)

    refused = await _refused(db_session, world, world.owner)
    assert refused.details["reason"] == "memory_limit_reached"
    assert (refused.details["memory_count"], refused.details["memory_limit"]) == (
        memory_limit,
        memory_limit,
    )
    row = await _row(db_session, world.ws)
    assert (await _used(db_session, world.owner), row.daily_limit_reset_extra) == (0, 0)
    resets = (await _usage(db_session, world, world.owner))["daily_limit_resets"]
    assert resets["resets_left"] == 2 and resets["can_use"] is False

    # One below the cap, both allow it.
    async def below_the_cap(_db, _workspace_id):
        return memory_limit - 1

    monkeypatch.setattr("services.daily_limit_reset.count_live_memories", below_the_cap)
    monkeypatch.setattr("api.routes.workspace.count_live_memories", below_the_cap)
    assert (await _usage(db_session, world, world.owner))["daily_limit_resets"]["can_use"]
    assert (await _use(db_session, world, world.owner)).resets_left == 1


async def test_a_plan_not_listed_is_not_offered(db_session, world, counter, resets_on) -> None:
    row = await _row(db_session, world.ws)
    row.plan_name = "basic"
    await db_session.commit()
    counter.set_today(world.ws, 10_000)
    assert (await _refused(db_session, world, world.owner)).details["reason"] == "not_offered"


async def test_a_workspace_of_a_host_profile_is_not_offered(
    db_session, world, counter, resets_on
) -> None:
    """#3383: none shown, and a use is refused without spending the owner's
    count. The column is written directly: no code path makes such a workspace."""
    row = await _row(db_session, world.ws)
    row.host_profile_id = "second"
    await db_session.commit()
    counter.set_today(world.ws, BASE)
    assert (await _refused(db_session, world, world.owner)).details["reason"] == "not_offered"
    assert await _used(db_session, world.owner) == 0
    assert "daily_limit_resets" not in await _usage(db_session, world, world.owner)


async def test_off_refuses_every_use(db_session, world, counter) -> None:
    assert get_settings().daily_limit_reset_count == 0
    counter.set_today(world.ws, BASE)
    assert (await _refused(db_session, world, world.owner)).details["reason"] == "not_offered"


# --- one count per owner -------------------------------------------------------------


async def _second_workspace(db: AsyncSession, owner_user_id: str) -> UUID:
    """Another live workspace of ``owner_user_id`` on ``pro``, created now."""
    ws = make_workspace(owner_user_id=owner_user_id, plan_name="pro")
    db.add(ws)
    await db.flush()
    db.add(WorkspaceMember(workspace_id=ws.id, user_id=owner_user_id, role=WorkspaceRole.OWNER))
    await db.commit()
    return ws.id


async def test_the_count_is_shared_by_the_owners_workspaces(
    db_session, world, counter, resets_on
) -> None:
    other = await _second_workspace(db_session, world.owner)
    counter.set_today(world.ws, BASE)
    counter.set_today(other, BASE)

    assert (await _use(db_session, world, world.owner)).resets_left == 1
    # The other workspace sees the owner's count, not a fresh one.
    resets = (
        await get_workspace_usage_current(
            user={"user_id": world.owner, "current_workspace_id": other}, db=db_session
        )
    ).model_dump(mode="json")["daily_limit_resets"]
    assert (resets["resets_left"], resets["extra_today"], resets["can_use"]) == (1, 0, True)

    result = await _use(db_session, world, world.owner, other)
    assert (result.resets_left, result.memories_per_day) == (0, BASE + AMOUNT)

    # Each workspace keeps its own day's extra; the count is the owner's.
    counter.set_today(world.ws, BASE + AMOUNT)
    refused = await _refused(db_session, world, world.owner)
    assert refused.details["reason"] == "none_left"
    assert await _used(db_session, world.owner) == 2
    assert (await _row(db_session, world.ws)).daily_limit_reset_extra == AMOUNT
    assert (await _row(db_session, other)).daily_limit_reset_extra == AMOUNT


async def test_deleting_and_re_creating_a_workspace_gives_no_fresh_resets(
    db_session, world, counter, resets_on
) -> None:
    counter.set_today(world.ws, BASE)
    await _use(db_session, world, world.owner)
    counter.set_today(world.ws, BASE + AMOUNT)
    await _use(db_session, world, world.owner)

    row = await _row(db_session, world.ws)
    row.deleted_at = utcnow()
    await db_session.commit()
    again = await _second_workspace(db_session, world.owner)
    counter.set_today(again, BASE)

    refused = await _refused(db_session, world, world.owner, again)
    assert refused.details["reason"] == "none_left"
    assert await _used(db_session, world.owner) == 2
    assert (await _row(db_session, again)).daily_limit_reset_extra == 0


async def test_a_re_created_workspace_of_an_owner_past_the_window_gets_none(
    db_session, world, counter, resets_on
) -> None:
    """A workspace created today by an account registered 8 days ago: the
    window is the owner's, so it is over."""
    (await _user(db_session, world.owner)).created_at = utcnow() - timedelta(days=8)
    await db_session.commit()
    again = await _second_workspace(db_session, world.owner)
    counter.set_today(again, BASE)
    assert (await _refused(db_session, world, world.owner, again)).details[
        "reason"
    ] == "window_ended"


async def test_after_an_ownership_transfer_the_workspace_follows_the_new_owner(
    db_session, world, counter, resets_on
) -> None:
    """The old owner used one reset here; after the transfer to the admin the
    workspace uses the admin's window and count: no fresh resets from the old
    owner's, none handed back to the old owner. Today's extra from the use
    before the transfer stays for the rest of the day."""
    from services.workspace_ownership_service import WorkspaceOwnershipService

    counter.set_today(world.ws, BASE)
    await _use(db_session, world, world.owner)
    assert await _used(db_session, world.owner) == 1

    # The new owner registered long ago and has used one reset elsewhere.
    registered = utcnow().replace(microsecond=0) - timedelta(days=3)
    new_owner = await _user(db_session, world.admin)
    new_owner.created_at = registered
    new_owner.daily_limit_resets_used = 1
    await db_session.commit()
    await WorkspaceOwnershipService(db_session).transfer_ownership(
        workspace_id=world.ws,
        current_owner_id=world.owner,
        target_user_id=world.admin,
        performed_by_email=f"{world.owner}@test.invalid",
        performed_by_user_id=world.owner,
    )
    assert (await _row(db_session, world.ws)).owner_user_id == world.admin

    # The day's extra stays; the readout shows the new owner's count and window.
    resets = (await _usage(db_session, world, world.member))["daily_limit_resets"]
    assert (resets["resets_left"], resets["extra_today"]) == (1, AMOUNT)
    # The last second of the UTC day on which the new owner's 7 days end.
    assert (
        resets["expires_at"] == f"{(registered + timedelta(days=7)).date().isoformat()}T23:59:59Z"
    )

    # The previous owner (now an admin) presses the button: the new owner's
    # last reset is spent, not the previous owner's.
    counter.set_today(world.ws, BASE + AMOUNT)
    result = await _use(db_session, world, world.owner)
    assert (result.resets_left, result.memories_per_day) == (0, BASE + 2 * AMOUNT)
    assert (await _used(db_session, world.owner), await _used(db_session, world.admin)) == (1, 2)

    # A new owner whose own window is over leaves the workspace with none.
    new_owner = await _user(db_session, world.admin)
    new_owner.created_at = utcnow() - timedelta(days=8)
    new_owner.daily_limit_resets_used = 0
    await db_session.commit()
    assert "daily_limit_resets" not in await _usage(db_session, world, world.member)
    assert (await _refused(db_session, world, world.owner)).details["reason"] == "window_ended"


# --- the day boundary ----------------------------------------------------------------


async def test_yesterdays_extra_allowance_does_not_carry_over(
    db_session, world, counter, resets_on
) -> None:
    (await _user(db_session, world.owner)).daily_limit_resets_used = 1
    row = await _row(db_session, world.ws)
    row.daily_limit_reset_extra = AMOUNT
    row.daily_limit_reset_last_used_at = utcnow() - timedelta(days=1)
    await db_session.commit()

    # Today's allowance is the plan's again, so the gate refuses at BASE ...
    counter.set_today(world.ws, BASE)
    with pytest.raises(QuotaExceededError) as caught:
        await QuotaService(db_session).check_memories_per_day(world.ws, raise_on_exceeded=True)
    assert caught.value.details["limit"] == BASE
    assert caught.value.details["resets_left"] == 1
    await db_session.rollback()

    # ... and a use today adds one amount to today, not to yesterday's.
    result = await _use(db_session, world, world.owner)
    assert (result.resets_left, result.memories_per_day) == (0, BASE + AMOUNT)
    row = await _row(db_session, world.ws)
    assert row.daily_limit_reset_extra == AMOUNT
    assert row.daily_limit_reset_last_used_at.date() == utcnow().date()


async def test_a_use_whose_day_ended_before_its_update_is_refused(
    db_session, world, counter, resets_on, monkeypatch
) -> None:
    """The checks read one UTC day; the guarded UPDATE runs on the next one
    (the request crossed midnight). The use is refused with the new day's
    numbers and nothing is spent, so no reset is credited to a day that has
    ended. Simulated by reading the clock one day earlier than the database's."""
    yesterday_late = (utcnow() - timedelta(days=1)).replace(
        hour=23, minute=59, second=59, microsecond=0
    )
    monkeypatch.setattr(daily_limit_reset, "utcnow", lambda: yesterday_late)
    counter.values[f"quota:workspace:{world.ws}:memories:{yesterday_late.date().isoformat()}"] = (
        BASE
    )

    refused = await _refused(db_session, world, world.owner)
    assert refused.details["reason"] == "not_at_limit"
    # The new day's count (nothing created yet) and allowance.
    assert (refused.details["used_today"], refused.details["limit"]) == (0, BASE)
    row = await _row(db_session, world.ws)
    assert (await _used(db_session, world.owner), row.daily_limit_reset_extra) == (0, 0)
    assert row.daily_limit_reset_last_used_at is None


# --- the acting account and an account erasure ------------------------------------------


async def _records(db: AsyncSession, world: World) -> tuple[int, int]:
    """The use's audit rows and operation history events in the world's workspace."""
    audits = (
        await db.execute(
            select(func.count())
            .select_from(AuditLog)
            .where(
                AuditLog.action == "workspace.daily_limit_reset_used",
                AuditLog.resource == f"workspace:{world.ws}",
            )
        )
    ).scalar_one()
    events = (
        await db.execute(
            select(func.count())
            .select_from(OperationHistory)
            .where(OperationHistory.workspace_id == world.ws)
        )
    ).scalar_one()
    return audits, events


async def _remove_account(db: AsyncSession, user_id: str) -> None:
    """The account's rows gone, as an erasure or a deletion leaves them."""
    await db.execute(delete(WorkspaceMember).where(WorkspaceMember.user_id == user_id))
    await db.execute(delete(User).where(User.user_id == user_id))


async def test_a_use_by_an_account_gone_since_it_was_authorized_is_refused(
    db_session, world, counter, resets_on, monkeypatch
) -> None:
    """The admin passed the permission check before their account was erased:
    nothing is spent and no row records their id (401, as every write that
    records an acting account refuses one that is gone)."""
    from services.permission_service import PermissionService

    counter.set_today(world.ws, BASE)
    monkeypatch.setattr(PermissionService, "check_workspace_admin", AsyncMock())
    await _remove_account(db_session, world.admin)
    await db_session.commit()

    with pytest.raises(ActingAdminGoneError) as caught:
        await _use(db_session, world, world.admin)
    await db_session.rollback()

    assert caught.value.status_code == 401
    row = await _row(db_session, world.ws)
    assert (await _used(db_session, world.owner), row.daily_limit_reset_extra) == (0, 0)
    assert await _records(db_session, world) == (0, 0)


async def test_a_use_waits_for_an_erasure_of_the_acting_account_and_is_refused(
    db_session, world, counter, resets_on, async_engine
) -> None:
    """An erasure holds its subject's ``users`` row from its first step. The
    use, holding the workspace row, waits on the acting admin's row (the
    erasure takes workspace rows ``NOWAIT``, so it never waits back) and
    finds the account gone once the erasure commits."""
    counter.set_today(world.ws, BASE)
    maker = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    pids: dict[str, int] = {}

    async with maker() as erasure:
        await erasure.execute(select(User.id).where(User.user_id == world.admin).with_for_update())

        async def use():
            async with maker() as session:
                pids["use"] = await session.scalar(text("SELECT pg_backend_pid()"))
                try:
                    return await _use(session, world, world.admin)
                except ActingAdminGoneError as e:
                    await session.rollback()
                    return e

        task = asyncio.create_task(use())

        async def blocked() -> None:
            while True:
                if "use" in pids:
                    async with maker() as observer:
                        if await observer.scalar(
                            text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"),
                            {"pid": pids["use"]},
                        ):
                            return
                await asyncio.sleep(0.02)

        await asyncio.wait_for(blocked(), 15)
        # The use holds the workspace row while it waits: the erasure's
        # NOWAIT lock of it fails (it reschedules), so neither waits on the other.
        with pytest.raises(DBAPIError):
            async with erasure.begin_nested():
                await erasure.execute(
                    select(Workspace.id)
                    .where(Workspace.id == world.ws)
                    .with_for_update(nowait=True)
                )
        await _remove_account(erasure, world.admin)
        await erasure.commit()

    result = await asyncio.wait_for(task, 15)
    assert isinstance(result, ActingAdminGoneError)
    row = await _row(db_session, world.ws)
    assert (await _used(db_session, world.owner), row.daily_limit_reset_extra) == (0, 0)
    assert await _records(db_session, world) == (0, 0)


# --- what can change while a use waits for its locks ---------------------------------------


async def _commit_elsewhere(async_engine, *statements) -> None:
    """Run ``statements`` in another transaction and commit it."""
    maker = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as other:
        for statement in statements:
            await other.execute(statement)
        await other.commit()


def _set_role(world: World, user_id: str, role: WorkspaceRole):
    return (
        update(WorkspaceMember)
        .where(WorkspaceMember.workspace_id == world.ws, WorkspaceMember.user_id == user_id)
        .values(role=role)
    )


async def _nothing_spent(db: AsyncSession, world: World) -> None:
    row = await _row(db, world.ws)
    assert (await _used(db, world.owner), row.daily_limit_reset_extra) == (0, 0)
    assert await _records(db, world) == (0, 0)


@pytest.mark.parametrize("change", ["demoted", "removed"])
async def test_an_admin_demoted_or_removed_after_the_permission_check_is_refused(
    db_session, world, counter, resets_on, monkeypatch, async_engine, change
) -> None:
    """The route checks the role before any lock; the use reads it again once
    it holds the workspace row and the acting account's row (a role change
    takes the workspace row, a removal the removed account's row), so a
    change committed in between refuses the use (403) and nothing is spent."""
    from services.permission_service import PermissionService

    counter.set_today(world.ws, BASE)
    monkeypatch.setattr(PermissionService, "check_workspace_admin", AsyncMock())
    if change == "demoted":
        await _commit_elsewhere(async_engine, _set_role(world, world.admin, WorkspaceRole.MEMBER))
    else:
        await _commit_elsewhere(
            async_engine,
            delete(WorkspaceMember).where(
                WorkspaceMember.workspace_id == world.ws, WorkspaceMember.user_id == world.admin
            ),
        )

    with pytest.raises(AuthorizationError) as caught:
        await _use(db_session, world, world.admin)
    await db_session.rollback()

    assert caught.value.status_code == 403
    await _nothing_spent(db_session, world)


async def test_a_use_waits_for_a_role_change_of_the_acting_admin_and_is_refused(
    db_session, world, counter, resets_on, async_engine
) -> None:
    """A role change holds the workspace row (``update_member_role``) while
    the use, past its permission check, waits for it; the use then reads the
    new role and is refused."""
    counter.set_today(world.ws, BASE)
    maker = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    pids: dict[str, int] = {}

    async with maker() as change:
        await change.execute(select(Workspace.id).where(Workspace.id == world.ws).with_for_update())

        async def use():
            async with maker() as session:
                pids["use"] = await session.scalar(text("SELECT pg_backend_pid()"))
                try:
                    return await _use(session, world, world.admin)
                except AuthorizationError as e:
                    await session.rollback()
                    return e

        task = asyncio.create_task(use())

        async def blocked() -> None:
            while True:
                if "use" in pids:
                    async with maker() as observer:
                        if await observer.scalar(
                            text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"),
                            {"pid": pids["use"]},
                        ):
                            return
                await asyncio.sleep(0.02)

        await asyncio.wait_for(blocked(), 15)
        await change.execute(_set_role(world, world.admin, WorkspaceRole.MEMBER))
        await change.commit()

    result = await asyncio.wait_for(task, 15)
    assert isinstance(result, AuthorizationError) and result.status_code == 403
    await _nothing_spent(db_session, world)


@pytest.mark.parametrize(
    ("change", "used_today", "outcome"),
    [
        # The plan is no longer listed.
        ({"plan_name": "basic"}, BASE, "not_offered"),
        # An add-on raised the day's allowance above today's count.
        ({"addon_memories_per_day_bonus": 5}, BASE, "not_at_limit"),
        # An add-on raised it, and today's count is still at it: the use goes
        # ahead on the new allowance.
        ({"addon_memories_per_day_bonus": 2}, BASE + 3, "used"),
    ],
)
async def test_a_plan_change_committed_after_the_checks_is_read_under_the_lock(
    db_session, world, counter, resets_on, async_engine, change, used_today, outcome
) -> None:
    """The plan and the day's allowance are checked again once the use holds
    the workspace row; a change committed after the first checks decides."""
    counter.set_today(world.ws, used_today)

    async def plan_change() -> None:
        await _commit_elsewhere(
            async_engine, update(Workspace).where(Workspace.id == world.ws).values(**change)
        )

    counter.on_read = plan_change

    if outcome == "used":
        result = await _use(db_session, world, world.owner)
        assert result.memories_per_day == BASE + 2 + AMOUNT
        assert await _used(db_session, world.owner) == 1
        return
    refused = await _refused(db_session, world, world.owner)
    assert refused.details["reason"] == outcome
    if outcome == "not_at_limit":
        assert (refused.details["used_today"], refused.details["limit"]) == (BASE, BASE + 5)
    await _nothing_spent(db_session, world)


async def test_the_memory_count_is_read_under_the_workspace_row_lock(
    db_session, world, counter, resets_on, monkeypatch, async_engine
) -> None:
    """A memory write holds the workspace row from its total-limit check to
    its commit, so a count taken while the use holds that row includes every
    write that went first, and no later one can pass the limit meanwhile."""
    maker = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    row = await _row(db_session, world.ws)
    memory_limit = row.effective_memory_limit
    held: list[bool] = []

    async def count_at_the_cap(_db, _workspace_id):
        async with maker() as observer:
            try:
                await observer.execute(
                    select(Workspace.id)
                    .where(Workspace.id == world.ws)
                    .with_for_update(nowait=True)
                )
                held.append(False)
            except DBAPIError:
                held.append(True)
            await observer.rollback()
        return memory_limit

    monkeypatch.setattr("services.daily_limit_reset.count_live_memories", count_at_the_cap)
    counter.set_today(world.ws, BASE)

    refused = await _refused(db_session, world, world.owner)
    assert refused.details["reason"] == "memory_limit_reached"
    assert held == [True]
    await _nothing_spent(db_session, world)


async def test_a_use_whose_day_ends_while_it_waits_for_the_owners_row_is_refused(
    db_session, world, counter, resets_on, monkeypatch
) -> None:
    """The workspace UPDATE ran on the day the checks read; the owner's row
    is updated on the next one (the use waited for it across midnight). The
    extra allowance would belong to a day that has ended, so the use is
    refused with the new day's numbers and nothing is spent. Simulated by a
    database day that is one day later from the second statement that reads
    it on."""
    real = daily_limit_reset._utc_day_sql
    calls: list[int] = []

    def day_sql():
        calls.append(1)
        if len(calls) == 1:
            return real()
        return cast(func.timezone("UTC", func.clock_timestamp()) + text("interval '1 day'"), Date)

    monkeypatch.setattr(daily_limit_reset, "_utc_day_sql", day_sql)
    counter.set_today(world.ws, BASE)

    refused = await _refused(db_session, world, world.owner)
    assert refused.details["reason"] == "not_at_limit"
    # The new day: nothing created yet, the plain allowance.
    assert (refused.details["used_today"], refused.details["limit"]) == (0, BASE)
    await _nothing_spent(db_session, world)
    assert (await _row(db_session, world.ws)).daily_limit_reset_last_used_at is None


# --- atomicity -----------------------------------------------------------------------


async def _concurrent_uses(
    async_engine,
    world: World,
    counter: FakeDayCounter,
    n: int,
    workspaces: list[UUID] | None = None,
):
    """``n`` uses at once, by the owner, in ``workspaces`` (round robin;
    default the world's workspace)."""
    maker = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    targets = workspaces or [world.ws]
    # Every attempt reads the day's count before any of them updates a row.
    counter.barrier = asyncio.Barrier(n)

    async def attempt(workspace_id: UUID):
        async with maker() as session:
            try:
                return await _use(session, world, world.owner, workspace_id)
            except DailyLimitResetRefusedError as e:
                await session.rollback()
                return e

    try:
        return await asyncio.gather(*(attempt(targets[i % len(targets)]) for i in range(n)))
    finally:
        counter.barrier = None


async def test_concurrent_uses_cannot_spend_more_than_are_left(
    db_session, world, counter, resets_on, monkeypatch, async_engine
) -> None:
    monkeypatch.setattr(get_settings(), "daily_limit_reset_count", 1)
    counter.set_today(world.ws, BASE)

    results = await _concurrent_uses(async_engine, world, counter, 4)

    used = [r for r in results if not isinstance(r, DailyLimitResetRefusedError)]
    refused = [r for r in results if isinstance(r, DailyLimitResetRefusedError)]
    assert len(used) == 1 and len(refused) == 3
    assert {r.details["reason"] for r in refused} <= {"none_left", "not_at_limit"}
    row = await _row(db_session, world.ws)
    assert (await _used(db_session, world.owner), row.daily_limit_reset_extra) == (1, AMOUNT)


async def test_concurrent_uses_add_one_amount_for_one_reached_limit(
    db_session, world, counter, resets_on, async_engine
) -> None:
    counter.set_today(world.ws, BASE)

    results = await _concurrent_uses(async_engine, world, counter, 2)

    used = [r for r in results if not isinstance(r, DailyLimitResetRefusedError)]
    refused = [r for r in results if isinstance(r, DailyLimitResetRefusedError)]
    assert len(used) == 1 and len(refused) == 1
    assert refused[0].details["reason"] == "not_at_limit"
    row = await _row(db_session, world.ws)
    assert (await _used(db_session, world.owner), row.daily_limit_reset_extra) == (1, AMOUNT)


async def test_concurrent_uses_in_two_workspaces_of_one_owner_cannot_exceed_the_count(
    db_session, world, counter, resets_on, monkeypatch, async_engine
) -> None:
    """Each use locks its own workspace row, then the owner's users row: the
    second waits on the first's users row lock and its guarded UPDATE then
    finds the count used up, so its workspace UPDATE is rolled back too."""
    monkeypatch.setattr(get_settings(), "daily_limit_reset_count", 1)
    other = await _second_workspace(db_session, world.owner)
    counter.set_today(world.ws, BASE)
    counter.set_today(other, BASE)

    results = await _concurrent_uses(async_engine, world, counter, 4, [world.ws, other])

    used = [r for r in results if not isinstance(r, DailyLimitResetRefusedError)]
    refused = [r for r in results if isinstance(r, DailyLimitResetRefusedError)]
    assert len(used) == 1 and len(refused) == 3
    assert {r.details["reason"] for r in refused} <= {"none_left", "not_at_limit"}
    assert await _used(db_session, world.owner) == 1
    extras = sorted(
        [
            (await _row(db_session, world.ws)).daily_limit_reset_extra,
            (await _row(db_session, other)).daily_limit_reset_extra,
        ]
    )
    # Only the workspace of the use that counted got its extra allowance.
    assert extras == [0, AMOUNT]


# --- the write gate, the refusal and the records ---------------------------------------


async def test_the_gate_refuses_then_allows_after_a_use(
    db_session, world, counter, resets_on
) -> None:
    counter.set_today(world.ws, BASE)
    quota = QuotaService(db_session)
    with pytest.raises(QuotaExceededError) as caught:
        await quota.check_memories_per_day(world.ws, raise_on_exceeded=True)
    details = caught.value.details
    assert (details["quota_type"], details["limit"], details["used_today"]) == (
        "memories_per_day",
        BASE,
        BASE,
    )
    assert details["resets_left"] == 2
    assert f"/api/v1/workspaces/{world.ws}/daily-limit-resets" in details["reset_hint"]

    # REST: the exception handler answers the details whole.
    from api.main import memory_cloud_exception_handler

    response = await memory_cloud_exception_handler(_request(), caught.value)
    body = json.loads(response.body)
    assert response.status_code == 429 and body["error"] == "QUOTA-001"
    assert body["details"]["resets_left"] == 2 and "reset_hint" in body["details"]
    await db_session.rollback()

    await _use(db_session, world, world.owner)

    assert await quota.check_memories_per_day(world.ws, count=AMOUNT) == (True, None)
    with pytest.raises(QuotaExceededError) as caught:
        await quota.check_memories_per_day(world.ws, raise_on_exceeded=True)
    assert caught.value.details["limit"] == BASE + AMOUNT
    assert caught.value.details["resets_left"] == 1
    await db_session.rollback()

    # Recorded: the operation history (who, when, amount) and the audit trail.
    events = (
        (
            await db_session.execute(
                select(OperationHistory).where(OperationHistory.workspace_id == world.ws)
            )
        )
        .scalars()
        .all()
    )
    assert [(e.operation, e.target_type, e.actor_user_id, e.count) for e in events] == [
        ("workspace.daily_limit_reset", "workspace", world.owner, AMOUNT)
    ]
    audit = (
        (
            await db_session.execute(
                select(AuditLog).where(
                    AuditLog.action == "workspace.daily_limit_reset_used",
                    AuditLog.user_id == world.owner,
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(audit) == 1
    assert audit[0].resource == f"workspace:{world.ws}"
    assert audit[0].user_metadata["amount"] == AMOUNT
    assert audit[0].user_metadata["resets_left"] == 1


async def test_a_batch_refused_below_the_limit_is_not_told_to_use_a_reset(
    db_session, world, counter, resets_on
) -> None:
    """A batch crossing the allowance is refused below it, where the use route
    answers not_at_limit: the hint says when a reset becomes usable instead."""
    counter.set_today(world.ws, BASE - 10)
    with pytest.raises(QuotaExceededError) as caught:
        await QuotaService(db_session).check_memories_per_day(
            world.ws, count=AMOUNT, raise_on_exceeded=True
        )
    await db_session.rollback()
    from api.main import memory_cloud_exception_handler

    body = json.loads((await memory_cloud_exception_handler(_request(), caught.value)).body)
    details = body["details"]
    assert (details["used_today"], details["requested"], details["resets_left"]) == (
        BASE - 10,
        AMOUNT,
        2,
    )
    assert "/daily-limit-resets" not in details["reset_hint"]
    assert f"reach the limit ({BASE})" in details["reset_hint"]
    # And the use route does refuse it, as the hint says.
    assert (await _refused(db_session, world, world.owner)).details["reason"] == "not_at_limit"


def _request():
    from starlette.requests import Request

    return Request({"type": "http", "method": "POST", "path": "/", "headers": []})


async def test_the_refusal_is_unchanged_when_off(db_session, world, counter) -> None:
    counter.set_today(world.ws, BASE)
    with pytest.raises(QuotaExceededError) as caught:
        await QuotaService(db_session).check_memories_per_day(world.ws, raise_on_exceeded=True)
    assert "resets_left" not in caught.value.details
    assert "reset_hint" not in caught.value.details
    await db_session.rollback()


# --- the usage readout ---------------------------------------------------------------


async def _usage(db: AsyncSession, world: World, user_id: str) -> dict:
    user = {"user_id": user_id, "current_workspace_id": world.ws}
    response = await get_workspace_usage_current(user=user, db=db)
    return response.model_dump(mode="json")


async def test_usage_shows_the_resets_and_todays_allowance(
    db_session, world, counter, resets_on
) -> None:
    counter.set_today(world.ws, BASE - 5)
    body = await _usage(db_session, world, world.member)
    # The workspace the numbers are for (the caller's current one), so a
    # client keeping answers per workspace can tell another one's apart.
    assert body["workspace_id"] == str(world.ws)
    resets = body["daily_limit_resets"]
    assert (resets["resets_left"], resets["resets_total"], resets["amount"]) == (2, 2, AMOUNT)
    assert resets["can_use"] is False and resets["extra_today"] == 0
    assert resets["expires_at"].endswith("Z")

    counter.set_today(world.ws, BASE)
    assert (await _usage(db_session, world, world.member))["daily_limit_resets"]["can_use"]

    await _use(db_session, world, world.owner)
    body = await _usage(db_session, world, world.member)
    assert body["plan"]["memories_per_day"] == BASE + AMOUNT
    assert body["memories_today_usage"]["limit"] == BASE + AMOUNT
    assert body["daily_limit_resets"]["resets_left"] == 1
    assert body["daily_limit_resets"]["extra_today"] == AMOUNT
    assert body["daily_limit_resets"]["can_use"] is False
    daily = next(m for m in body["quota_usage"] if m["id"] == "memories_daily")
    # The reset is not an add-on: the meter's bonus leaves it out.
    assert (daily["limit"], daily["bonus"]) == (BASE + AMOUNT, 0)


async def test_usage_cannot_use_one_while_capacity_locked(
    db_session, world, counter, resets_on, monkeypatch
) -> None:
    """The use route refuses a capacity-locked workspace (CAPACITY-001), so
    the readout does not offer the button."""
    from services.capacity_lock import CapacityLock

    lock = CapacityLock(
        memory_count=10,
        memory_limit=5,
        over_memories=5,
        used_bytes=0,
        storage_limit_bytes=1,
        over_bytes=0,
        cleanup_url="/cleanup",
    )

    async def locked(_db, _workspace):
        return lock

    monkeypatch.setattr("services.capacity_lock.capacity_lock_state", locked)
    counter.set_today(world.ws, BASE)
    resets = (await _usage(db_session, world, world.owner))["daily_limit_resets"]
    assert resets["resets_left"] == 2 and resets["can_use"] is False


async def _history(db: AsyncSession, world: World) -> dict:
    page = await get_operation_history(
        world.ws,
        {"user_id": world.owner, "current_workspace_id": world.ws},
        Response(),
        db,
        query="",
        limit=30,
        cursor=None,
        context_id=None,
        actor=None,
        agent_id=None,
        operation=None,
        target_type=None,
        outcome=None,
        since=None,
        until=None,
    )
    return page.model_dump(mode="json")


async def test_history_says_whether_resets_are_offered(db_session, world, monkeypatch) -> None:
    """The web UI lists the reset operation and the workspace type in its
    filters only where the key is present; it is absent while off."""
    assert "offers_daily_limit_resets" not in await _history(db_session, world)
    monkeypatch.setattr(get_settings(), "daily_limit_reset_count", 2)
    monkeypatch.setattr(get_settings(), "daily_limit_reset_amount", AMOUNT)
    monkeypatch.setattr(get_settings(), "daily_limit_reset_days", 7)
    assert (await _history(db_session, world))["offers_daily_limit_resets"] is True


async def test_usage_has_no_new_key_when_off(db_session, world, counter) -> None:
    counter.set_today(world.ws, BASE)
    body = await _usage(db_session, world, world.owner)
    assert "daily_limit_resets" not in body
    assert body["plan"]["memories_per_day"] == BASE


async def test_usage_has_no_key_once_the_window_ended(
    db_session, world, counter, resets_on
) -> None:
    (await _user(db_session, world.owner)).created_at = utcnow() - timedelta(days=8)
    await db_session.commit()
    assert "daily_limit_resets" not in await _usage(db_session, world, world.owner)
