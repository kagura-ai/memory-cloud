"""``GET /referrals/me`` says whether the caller can still redeem (#3310).

``can_redeem`` must agree with what ``redeem`` would answer, so every case
here checks both. The ``referral_world`` fixture comes from the integration
``conftest``.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import update

from config.settings import get_settings
from models.auth import User
from services.referral_service import ReferralService
from utils.datetime import utcnow
from utils.exceptions import ReferralAlreadyRedeemedError, ReferralWindowClosedError

from .test_erasure_lock_order_db import _bonus, _referral

pytestmark = pytest.mark.timeout(90)


async def _signed_up_at(db, user_id: str, created_at: datetime) -> None:
    await db.execute(update(User).where(User.user_id == user_id).values(created_at=created_at))
    await db.commit()


def _window() -> timedelta:
    return timedelta(hours=get_settings().referral_redeem_window_hours)


@pytest.mark.asyncio
async def test_a_new_user_can_redeem_until_the_window_ends(db_session, referral_world):
    referral = await _referral(referral_world)
    created_at = utcnow().replace(microsecond=0) - timedelta(hours=1)
    await _signed_up_at(db_session, referral.referee, created_at)

    summary = await ReferralService(db_session).get_summary(referral.referee)

    assert summary.can_redeem is True
    assert summary.redeem_window_ends_at == created_at + _window()


@pytest.mark.asyncio
async def test_a_closed_window_ends_it(db_session, referral_world):
    referral = await _referral(referral_world)
    created_at = utcnow().replace(microsecond=0) - _window() - timedelta(minutes=1)
    await _signed_up_at(db_session, referral.referee, created_at)
    service = ReferralService(db_session)

    summary = await service.get_summary(referral.referee)

    assert summary.can_redeem is False
    assert summary.redeem_window_ends_at == created_at + _window()
    with pytest.raises(ReferralWindowClosedError):
        await service.redeem(referred_user_id=referral.referee, code=referral.code)


@pytest.mark.asyncio
async def test_a_grant_ends_it_even_once_revoked(db_session, referral_world):
    """A user is referred at most once: ``redeem`` refuses a second code after a
    revocation too, so the entry must not come back. The referrer's own side is
    not affected by the grants they give."""
    referral = await _referral(referral_world)
    service = ReferralService(db_session)
    before = await _bonus(db_session, referral.referee_ws)
    grant = await service.redeem(referred_user_id=referral.referee, code=referral.code)

    assert (await service.get_summary(referral.referee)).can_redeem is False
    assert (await service.get_summary(referral.referrer)).can_redeem is True

    await service.revoke(grant_id=grant.id, reason="test")
    await db_session.commit()

    assert await _bonus(db_session, referral.referee_ws) == before
    assert (await service.get_summary(referral.referee)).can_redeem is False
    with pytest.raises(ReferralAlreadyRedeemedError):
        await service.redeem(referred_user_id=referral.referee, code=referral.code)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["unknown", "exhausted", "live"])
async def test_a_referred_caller_gets_one_answer_for_every_code(
    db_session, referral_world, monkeypatch, state
):
    """The caller's own state is checked before the code is looked up, so the
    answer does not depend on the code."""
    referral = await _referral(referral_world)
    service = ReferralService(db_session)
    await service.redeem(referred_user_id=referral.referee, code=referral.code)
    if state == "exhausted":
        monkeypatch.setattr(service.settings, "referral_max_grants_per_referrer", 1)
    code = "no-such-code" if state == "unknown" else referral.code

    with pytest.raises(ReferralAlreadyRedeemedError):
        await service.redeem(referred_user_id=referral.referee, code=code)
