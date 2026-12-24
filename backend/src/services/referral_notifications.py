"""Emails to the two users of a revoked referral grant (#3316).

Best effort, after the revoke committed: nothing here can fail or undo it. The
route queues the notices only for the call that revoked, so a repeated revoke
sends nothing. One ``referral_revoke_notices`` log line per revoke says how each
side ended, without addresses.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from fastapi import BackgroundTasks
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from db.base import _get_session_factory
from models.auth import User, Workspace
from models.referral import ReferralGrant
from services.capacity_lock import capacity_lock_state, cleanup_url
from services.email_service import (
    EMAIL_SEND_TIMEOUT_SECONDS,
    EmailService,
    LoggingEmailService,
    get_email_service,
)
from services.security_notification_service import resolve_deliverable_address
from utils.logger import get_logger

logger = get_logger(__name__)


class NoticeOutcome(StrEnum):
    """How the notice of one side ended."""

    SENT = "sent"
    #: No mail provider: the logging stub wrote its line, nobody was mailed.
    LOGGED_ONLY = "logged_only"
    #: The provider may have accepted it, but its answer never came.
    UNCERTAIN = "uncertain"
    FAILED = "failed"
    #: The grant gave this side nothing, so nothing was removed.
    NO_BONUS = "no_bonus"
    NO_ACCOUNT = "no_account"
    #: The address is missing, local or not verified.
    NO_ADDRESS = "no_address"


@dataclass(frozen=True)
class RevokedSide:
    """One user of a revoked grant and the workspace the bonus counted for."""

    user_id: str | None
    workspace_id: UUID | None
    bonus_memories: int


def schedule_revoke_notices(background_tasks: BackgroundTasks, grant: ReferralGrant) -> None:
    """Queue the notices for a revoke that has just committed.

    They run after the response. Never raises.

    Args:
        background_tasks: The request's ``BackgroundTasks``.
        grant: The grant this call revoked.
    """
    background_tasks.add_task(
        notify_grant_revoked,
        grant.id,
        referrer=RevokedSide(
            grant.referrer_user_id, grant.referrer_workspace_id, grant.referrer_bonus_memories
        ),
        referred=RevokedSide(
            grant.referred_user_id, grant.referred_workspace_id, grant.referred_bonus_memories
        ),
    )


async def notify_grant_revoked(
    grant_id: UUID,
    *,
    referrer: RevokedSide,
    referred: RevokedSide,
    session_factory: Callable[[], AsyncSession] | None = None,
) -> None:
    """Email both users of a revoked grant and log how each side ended.

    Never raises: one side that fails does not stop the other.

    Args:
        grant_id: The revoked grant, for the log line.
        referrer: The side of the user who shared the code.
        referred: The side of the user who redeemed it.
        session_factory: Override for tests; defaults to the app's factory.
    """
    referrer_outcome = await _notify_side_guarded(grant_id, referrer, session_factory)
    referred_outcome = await _notify_side_guarded(grant_id, referred, session_factory)
    logger.info(
        "referral_revoke_notices",
        grant_id=str(grant_id),
        referrer_notice=referrer_outcome.value,
        referred_notice=referred_outcome.value,
    )


async def _notify_side_guarded(
    grant_id: UUID, side: RevokedSide, session_factory: Callable[[], AsyncSession] | None
) -> NoticeOutcome:
    try:
        return await _notify_side(side, session_factory or _get_session_factory())
    except Exception as exc:  # noqa: BLE001 - the revoke is committed, nothing may surface
        # The type only: a database error's text echoes the bound parameters.
        logger.warning(
            "referral_revoke_notice_failed",
            grant_id=str(grant_id),
            user_id=side.user_id,
            error_type=type(exc).__name__,
        )
        return NoticeOutcome.FAILED


async def _notify_side(
    side: RevokedSide, session_factory: Callable[[], AsyncSession]
) -> NoticeOutcome:
    if side.user_id is None:  # the account was erased
        return NoticeOutcome.NO_ACCOUNT
    if side.bonus_memories <= 0:
        return NoticeOutcome.NO_BONUS

    # The session is closed before the send: no connection is held while the
    # provider answers.
    async with session_factory() as db:
        locale = await db.scalar(select(User.locale).where(User.user_id == side.user_id))
        if locale is None:
            return NoticeOutcome.NO_ACCOUNT
        address = await resolve_deliverable_address(db, side.user_id)
        if address is None:
            return NoticeOutcome.NO_ADDRESS
        workspace = await _credited_workspace(db, side)
        name = workspace.name if workspace else None
        memory_limit = workspace.effective_memory_limit if workspace else None
        locked = workspace is not None and await capacity_lock_state(db, workspace) is not None

    service: EmailService = get_email_service()
    try:
        delivered = await asyncio.wait_for(
            service.send_referral_bonus_removed(
                to_email=address,
                locale=locale,
                workspace_name=name,
                memory_limit=memory_limit,
                capacity_locked=locked,
                plan_url=cleanup_url(),
            ),
            timeout=EMAIL_SEND_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        return NoticeOutcome.UNCERTAIN
    if not delivered:
        return NoticeOutcome.FAILED
    if isinstance(service, LoggingEmailService):
        return NoticeOutcome.LOGGED_ONLY
    return NoticeOutcome.SENT


async def _credited_workspace(db: AsyncSession, side: RevokedSide) -> Workspace | None:
    """The workspace the bonus counted for, while it is live and still the user's.

    A grant can wait for a workspace, and the workspace can have been deleted or
    handed to another owner since: its name and limit are then not this user's
    to read.
    """
    if side.workspace_id is None:
        return None
    return await db.scalar(
        select(Workspace).where(
            Workspace.id == side.workspace_id,
            Workspace.owner_user_id == side.user_id,
            Workspace.deleted_at.is_(None),
        )
    )
