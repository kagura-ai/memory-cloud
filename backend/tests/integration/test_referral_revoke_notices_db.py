"""What follows when an administrator revokes a referral grant (#3316).

Both users of the grant are mailed after the commit, once; and a workspace that
used the bonus takes no new memories, locked only where the capacity lock
applies. The route and the notices run for real, with a recording mail service.
The ``referral_world`` fixture comes from the integration ``conftest``.
"""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
import structlog
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.background import BackgroundTasks

from api.routes.admin_referrals import RevokeRequest, revoke_referral_grant
from config.plan_tiers import PLAN_TIERS, PlanName
from models.auth import (
    ENTITLEMENT_SOURCE_ADMIN_GRANT,
    ENTITLEMENT_SOURCE_EXTERNAL_BILLING,
    AuditLog,
    Context,
    User,
    Workspace,
)
from models.memory import Memory
from models.referral import ReferralGrant
from services import referral_notifications as notices
from services.capacity_lock import capacity_lock_state, ensure_context_not_capacity_locked
from services.email_service import LoggingEmailService
from services.quota_service import QuotaService
from services.referral_service import ReferralService
from utils.datetime import utcnow
from utils.exceptions import CapacityLockedError, QuotaExceededError

from .test_3022_plan_limit_refusal_db import _mcp_remember
from .test_erasure_lock_order_db import _bonus, _referral

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(120)]

REASON = "a reason only the administrators read"


class _Mail:
    """Records every notice; ``fail`` maps an address to what its send does."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.fail: dict[str, Exception | bool] = {}

    async def send_referral_bonus_removed(self, **kwargs: Any) -> bool:
        outcome = self.fail.get(kwargs["to_email"])
        if isinstance(outcome, Exception):
            raise outcome
        self.sent.append(kwargs)
        return outcome is not False

    def to(self, user_id: str) -> dict[str, Any]:
        (mail,) = [m for m in self.sent if m["to_email"] == _address(user_id)]
        return mail


def _address(user_id: str) -> str:
    return f"{user_id}@example.com"


@pytest.fixture
def mail(monkeypatch) -> _Mail:
    service = _Mail()
    monkeypatch.setattr(notices, "get_email_service", lambda: service)
    return service


@pytest.fixture
async def granted(db_session, referral_world):
    """A redeemed referral between two verified accounts; the referee reads Japanese."""
    referral = await _referral(referral_world)
    await db_session.execute(
        update(User)
        .where(User.user_id.in_([referral.referrer, referral.referee]))
        .values(email_verified_at=utcnow())
    )
    await db_session.execute(
        update(User).where(User.user_id == referral.referee).values(locale="ja")
    )
    await db_session.commit()
    grant = await ReferralService(db_session).redeem(
        referred_user_id=referral.referee, code=referral.code
    )
    return referral, grant.id


async def _revoke(db: AsyncSession, world, grant_id: UUID) -> list[dict[str, Any]]:
    """The route, then what it queued; returns the outcome log lines."""
    admin = await world.user("admin")
    await db.commit()
    queued = BackgroundTasks()
    answer = await revoke_referral_grant(
        grant_id,
        RevokeRequest(reason=REASON),
        {"user_id": admin, "email": _address(admin), "role": "admin"},
        queued,
        db,
    )
    assert answer.revoked_at is not None
    with structlog.testing.capture_logs() as logs:
        await queued()
    assert "@example" not in repr(logs), logs
    return [line for line in logs if line["event"] == "referral_revoke_notices"]


def _outcomes(lines: list[dict[str, Any]]) -> tuple[str, str]:
    (line,) = lines
    return line["referrer_notice"], line["referred_notice"]


# ------------------------------------------------------------------ the notices


async def test_both_users_are_told_their_limit_now(db_session, referral_world, granted, mail):
    referral, grant_id = granted
    base = PLAN_TIERS[PlanName.PROMAX].memory_limit

    assert _outcomes(await _revoke(db_session, referral_world, grant_id)) == ("sent", "sent")

    assert len(mail.sent) == 2
    for user, workspace_id, locale in (
        (referral.referrer, referral.referrer_ws, "en"),
        (referral.referee, referral.referee_ws, "ja"),
    ):
        told = mail.to(user)
        assert told["locale"] == locale
        assert told["memory_limit"] == base
        assert told["capacity_locked"] is False
        assert told["workspace_name"] == await db_session.scalar(
            select(Workspace.name).where(Workspace.id == workspace_id)
        )
        assert told["plan_url"].endswith("/workspace/settings/plan")
    assert REASON not in repr(mail.sent)


async def test_a_second_revoke_tells_nobody(db_session, referral_world, granted, mail):
    _, grant_id = granted
    await _revoke(db_session, referral_world, grant_id)
    mail.sent.clear()

    assert await _revoke(db_session, referral_world, grant_id) == []
    assert mail.sent == []


async def test_two_revokes_at_once_count_as_one(db_session, async_engine, granted):
    """The second waits for the first and then finds the grant revoked."""
    _, grant_id = granted
    maker = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as first, maker() as second:
        # The grant is in the second session's identity map, not revoked.
        assert (await second.get(ReferralGrant, grant_id)).revoked_at is None
        _, changed = await ReferralService(first).revoke(grant_id=grant_id, reason="first")
        assert changed is True
        waiting = asyncio.create_task(
            ReferralService(second).revoke(grant_id=grant_id, reason="second")
        )
        await asyncio.sleep(0.5)
        assert not waiting.done()
        await first.commit()
        grant, changed = await waiting
        assert changed is False
        assert grant.revoked_reason == "first"
        await second.rollback()


async def test_a_failing_mail_changes_nothing_else(db_session, referral_world, granted, mail):
    referral, grant_id = granted
    mail.fail[_address(referral.referrer)] = RuntimeError(_address(referral.referrer))

    outcomes = _outcomes(await _revoke(db_session, referral_world, grant_id))

    assert outcomes == ("failed", "sent")
    assert mail.to(referral.referee)
    assert await _bonus(db_session, referral.referrer_ws) == 0
    assert await db_session.scalar(
        select(func.count(AuditLog.id)).where(AuditLog.resource == f"referral_grant:{grant_id}")
    )


@pytest.mark.parametrize(("answer", "outcome"), [(TimeoutError(), "uncertain"), (False, "failed")])
async def test_what_the_provider_answers_is_recorded(
    db_session, referral_world, granted, mail, answer, outcome
):
    referral, grant_id = granted
    mail.fail[_address(referral.referee)] = answer
    assert _outcomes(await _revoke(db_session, referral_world, grant_id)) == ("sent", outcome)


async def test_an_erased_user_is_skipped(db_session, referral_world, granted, mail):
    referral, grant_id = granted
    # The foreign key sets the grant's column to NULL.
    await db_session.execute(delete(Workspace).where(Workspace.id == referral.referrer_ws))
    await db_session.execute(delete(User).where(User.user_id == referral.referrer))
    await db_session.commit()
    db_session.expire_all()

    assert _outcomes(await _revoke(db_session, referral_world, grant_id)) == ("no_account", "sent")
    assert [m["to_email"] for m in mail.sent] == [_address(referral.referee)]


async def test_a_user_erased_before_the_send_is_skipped(granted, mail):
    _, grant_id = granted
    gone = notices.RevokedSide(f"gone_{uuid4().hex[:8]}", None, 500)
    with structlog.testing.capture_logs() as logs:
        await notices.notify_grant_revoked(grant_id, referrer=gone, referred=gone)
    assert _outcomes([x for x in logs if x["event"] == "referral_revoke_notices"]) == (
        "no_account",
        "no_account",
    )
    assert mail.sent == []


async def test_an_unverified_address_gets_no_mail(db_session, referral_world, granted, mail):
    referral, grant_id = granted
    await db_session.execute(
        update(User).where(User.user_id == referral.referee).values(email_verified_at=None)
    )
    await db_session.commit()

    assert _outcomes(await _revoke(db_session, referral_world, grant_id)) == ("sent", "no_address")
    assert [m["to_email"] for m in mail.sent] == [_address(referral.referrer)]


async def test_a_side_that_got_nothing_is_not_told_of_a_removal(
    db_session, referral_world, granted, mail
):
    referral, grant_id = granted
    await db_session.execute(
        update(ReferralGrant).where(ReferralGrant.id == grant_id).values(referrer_bonus_memories=0)
    )
    await db_session.commit()

    assert _outcomes(await _revoke(db_session, referral_world, grant_id)) == ("no_bonus", "sent")
    assert [m["to_email"] for m in mail.sent] == [_address(referral.referee)]


@pytest.mark.parametrize("state", ["handed_on", "deleted", "none"])
async def test_no_workspace_is_named_when_the_user_owns_none_with_the_bonus(
    db_session, referral_world, granted, mail, state
):
    """In particular not one that belongs to somebody else by now."""
    referral, grant_id = granted
    if state == "none":
        await db_session.execute(
            update(ReferralGrant)
            .where(ReferralGrant.id == grant_id)
            .values(referred_workspace_id=None)
        )
    else:
        values = (
            {"owner_user_id": referral.referrer}
            if state == "handed_on"
            else {"deleted_at": utcnow()}
        )
        await db_session.execute(
            update(Workspace).where(Workspace.id == referral.referee_ws).values(**values)
        )
    await db_session.commit()

    assert _outcomes(await _revoke(db_session, referral_world, grant_id)) == ("sent", "sent")
    told = mail.to(referral.referee)
    assert (told["workspace_name"], told["memory_limit"]) == (None, None)


async def test_without_a_mail_provider_the_line_says_nobody_was_mailed(
    db_session, referral_world, granted, monkeypatch
):
    _, grant_id = granted
    monkeypatch.setattr(notices, "get_email_service", LoggingEmailService)
    assert _outcomes(await _revoke(db_session, referral_world, grant_id)) == (
        "logged_only",
        "logged_only",
    )


# ------------------------------------------------- a workspace that used the bonus


@pytest.mark.parametrize(
    ("plan", "source", "locked"),
    [
        (PlanName.FREE, ENTITLEMENT_SOURCE_EXTERNAL_BILLING, True),
        (PlanName.FREE, ENTITLEMENT_SOURCE_ADMIN_GRANT, False),
        (PlanName.BASIC, ENTITLEMENT_SOURCE_EXTERNAL_BILLING, False),
    ],
)
async def test_a_workspace_over_its_limit_after_a_revoke(
    db_session, referral_world, monkeypatch, mail, plan, source, locked
):
    """Base limit 2, bonus 2, three memories: writable before, over after."""
    tier = dataclasses.replace(PLAN_TIERS[plan], memory_limit=2)
    referral = await _referral(referral_world)
    workspace_id = referral.referee_ws
    await db_session.execute(
        update(User).where(User.user_id == referral.referee).values(email_verified_at=utcnow())
    )
    await db_session.execute(
        update(Workspace)
        .where(Workspace.id == workspace_id)
        .values(plan_name=str(plan), entitlement_source=source)
    )
    context = Context(
        id=uuid4(),
        workspace_id=workspace_id,
        name=f"ctx-{uuid4().hex[:8]}",
        created_by=referral.referee,
    )
    db_session.add(context)
    await db_session.flush()
    context_id = context.id
    db_session.add_all(
        Memory(
            id=uuid4(),
            user_id=referral.referee,
            workspace_id=workspace_id,
            context_id=context_id,
            summary=f"memory {n}",
            content="content",
            type="note",
            client="pytest",
            scope="working",
        )
        for n in range(3)
    )
    await db_session.commit()

    async def the_workspace() -> Workspace:
        return await db_session.get(Workspace, workspace_id, populate_existing=True)

    try:
        with patch.dict(PLAN_TIERS, {plan: tier}):
            service = ReferralService(db_session)
            monkeypatch.setattr(service.settings, "referral_referee_reward_memories", 2)
            grant = await service.redeem(referred_user_id=referral.referee, code=referral.code)
            await QuotaService(db_session).check_memory_quota(workspace_id, raise_on_exceeded=True)
            assert await capacity_lock_state(db_session, await the_workspace()) is None
            await db_session.commit()

            await _revoke(db_session, referral_world, grant.id)
            told = mail.to(referral.referee)
            assert (told["memory_limit"], told["capacity_locked"]) == (2, locked)

            # New writes are refused, on every plan.
            with pytest.raises(QuotaExceededError):
                await QuotaService(db_session).check_memory_quota(
                    workspace_id, raise_on_exceeded=True
                )
            await db_session.rollback()
            if locked:
                # Refused before the quota is read: ``remember`` checks the lock first.
                with pytest.raises(CapacityLockedError):
                    await _mcp_remember(db_session, referral.referee, workspace_id, context_id)
            else:
                refused = await _mcp_remember(
                    db_session, referral.referee, workspace_id, context_id
                )
                assert (refused["error"], refused["quota_type"]) == ("quota_exceeded", "memories")
            await db_session.rollback()

            # The lock, which also stops the reads, only where it applies.
            lock = await capacity_lock_state(db_session, await the_workspace())
            if locked:
                assert lock is not None
                assert (lock.memory_limit, lock.over_memories) == (2, 1)
                with pytest.raises(CapacityLockedError):
                    await ensure_context_not_capacity_locked(db_session, context_id)
            else:
                assert lock is None
                await ensure_context_not_capacity_locked(db_session, context_id)

            # Nothing stored is lost.
            assert (
                await db_session.scalar(
                    select(func.count(Memory.id)).where(
                        Memory.workspace_id == workspace_id, Memory.deleted_at.is_(None)
                    )
                )
                == 3
            )
    finally:
        await db_session.rollback()
        await db_session.execute(delete(Memory).where(Memory.workspace_id == workspace_id))
        await db_session.commit()
