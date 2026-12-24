"""A redeem past ``REFERRAL_MAX_GRANTS_PER_REFERRER`` (#3315).

The API tests mock the service; here the real ``redeem`` runs into the cap. The
``referral_world`` fixture comes from the integration ``conftest``.
"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from models.referral import ReferralGrant
from services.referral_service import ReferralService
from utils.exceptions import ReferralCapReachedError, ReferralCodeInvalidError

from .test_erasure_lock_order_db import _bonus, _referral

pytestmark = pytest.mark.timeout(90)


async def _grants(db, *users: str) -> int:
    """Ledger rows that name one of ``users`` on either side, revoked or not."""
    return await db.scalar(
        select(func.count(ReferralGrant.id)).where(
            ReferralGrant.referrer_user_id.in_(users) | ReferralGrant.referred_user_id.in_(users)
        )
    )


@pytest.mark.asyncio
async def test_a_redeem_past_the_cap_is_refused_and_pays_nobody(
    db_session, referral_world, monkeypatch
):
    referral = await _referral(referral_world)
    service = ReferralService(db_session)
    monkeypatch.setattr(service.settings, "referral_max_grants_per_referrer", 2)
    for name in ("first", "second"):
        friend = await referral_world.user(name)
        await referral_world.workspace(friend)
        await service.redeem(referred_user_id=friend, code=referral.code)
    earned = await _bonus(db_session, referral.referrer_ws)
    assert earned == 2 * service.settings.referral_referrer_reward_memories > 0
    assert await _grants(db_session, referral.referrer) == 2

    with pytest.raises(ReferralCapReachedError) as refused:
        await service.redeem(referred_user_id=referral.referee, code=referral.code)
    # As the request does when the service raises.
    await db_session.rollback()

    assert await _grants(db_session, referral.referrer) == 2
    assert await _grants(db_session, referral.referee) == 0
    assert await _bonus(db_session, referral.referrer_ws) == earned
    assert await _bonus(db_session, referral.referee_ws) == 0
    # The same answer as for a code nobody has.
    with pytest.raises(ReferralCodeInvalidError) as unknown:
        await service.redeem(referred_user_id=referral.referee, code="no-such-code")
    assert (refused.value.status_code, refused.value.error_code, refused.value.message) == (
        unknown.value.status_code,
        unknown.value.error_code,
        unknown.value.message,
    )
    # The refusal used up nothing: the user can still redeem another code.
    assert (await service.get_summary(referral.referee)).can_redeem is True
