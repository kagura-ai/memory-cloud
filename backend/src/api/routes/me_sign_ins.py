"""The caller's own recent sign-ins (#3164).

``GET /api/v1/me/sign-ins`` lists the ``audit_logs`` rows of the caller's
account from the last ``SIGN_IN_LIST_DAYS`` days, newest first: successful
sign-ins, failed attempts (one row per window with a count) and lockouts.
OAuth token issuance is not listed (a client refreshes every hour), nor are
rejected credentials (stored without an account); a system admin reads both
through ``GET /admin/audit-logs?category=sign_in``.

Session-only, like the other account-security pages: an API key or an OAuth
token cannot read where its owner signed in from. Only rows whose
``user_id`` is the caller's: a failed attempt with an identifier that named
no account is stored without one and is not listed (see
``services.sign_in_records``).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from auth.dependencies import SessionUser
from db.base import get_db
from models.api_base import TZAwareBaseModel
from models.auth import AuditLog
from services.audit_log_catalog import (
    SIGN_IN_FAILED_ACTION,
    SIGN_IN_LOCKED_ACTION,
    SIGN_IN_SUCCEEDED_ACTION,
)
from services.sign_in_records import ANONYMOUS_ACTOR, OWNER_ACTIONS, USER_AGENT_MAX_CHARS
from utils import get_user_id
from utils.datetime import utcnow

router = APIRouter(prefix="/me", tags=["me-sign-ins"])

SIGN_IN_LIST_DAYS = 30
_PAGE_DEFAULT = 50
_PAGE_MAX = 100
_OUTCOMES = {
    SIGN_IN_SUCCEEDED_ACTION: "succeeded",
    SIGN_IN_FAILED_ACTION: "failed",
    SIGN_IN_LOCKED_ACTION: "locked",
}


class SignInEntry(TZAwareBaseModel):
    """One sign-in row of the caller's account."""

    id: int = Field(..., description="The row's id; pass it as before_id for the next page")
    created_at: datetime = Field(..., description="When the row was written (UTC)")
    outcome: str = Field(..., description="succeeded, failed or locked")
    method: str | None = Field(
        None,
        description=(
            "password, password_totp, password_recovery_code, password_passkey, passkey, "
            "google, github, device_flow, email_signup or provider_link_confirm"
        ),
    )
    reason: str | None = Field(None, description="Why an attempt failed (failed rows)")
    count: int | None = Field(
        None,
        description=(
            "Failed rows: the attempts counted in the window "
            "(exact up to 16, then updated at each power of two)"
        ),
    )
    last_at: str | None = Field(None, description="The window's last counted attempt (UTC)")
    held: bool = Field(False, description="The session was held at the second-step set-up page")
    ip_address: str | None = Field(None, description="The client address of the (first) attempt")
    user_agent: str | None = Field(None, description="The client's user agent (first 512 chars)")


class SignInPage(TZAwareBaseModel):
    """A page of the caller's sign-ins, newest first."""

    entries: list[SignInEntry]
    next_before_id: int | None = Field(
        None, description="Pass as before_id for the next page; null on the last page"
    )


def _entry(row: Any) -> SignInEntry:
    metadata = row.user_metadata if isinstance(row.user_metadata, dict) else {}

    def text(key: str) -> str | None:
        value = metadata.get(key)
        return value if isinstance(value, str) else None

    count = metadata.get("count")
    return SignInEntry(
        id=row.id,
        created_at=row.created_at,
        outcome=_OUTCOMES[row.action],
        method=text("method"),
        reason=text("reason"),
        count=count if isinstance(count, int) and not isinstance(count, bool) else None,
        last_at=text("last_at"),
        held=metadata.get("held") is True,
        ip_address=row.ip_address,
        user_agent=row.user_agent[:USER_AGENT_MAX_CHARS] if row.user_agent else None,
    )


@router.get("/sign-ins", response_model=SignInPage)
async def list_my_sign_ins(
    user: SessionUser,
    limit: int = Query(_PAGE_DEFAULT, ge=1, le=_PAGE_MAX, description="Rows per page"),
    before_id: int | None = Query(None, ge=1, description="Only rows older than this id"),
    db: AsyncSession = Depends(get_db),
) -> SignInPage:
    """List the caller's sign-ins of the last 30 days, newest first."""
    if get_user_id(user) == ANONYMOUS_ACTOR:
        # Never an account id; the attempts stored under it are no one's to read.
        return SignInPage(entries=[], next_before_id=None)
    conditions = [
        AuditLog.user_id == get_user_id(user),
        AuditLog.action.in_(OWNER_ACTIONS),
        AuditLog.created_at >= utcnow().replace(tzinfo=None) - timedelta(days=SIGN_IN_LIST_DAYS),
    ]
    if before_id is not None:
        conditions.append(AuditLog.id < before_id)
    rows = (
        await db.execute(
            select(
                AuditLog.id,
                AuditLog.created_at,
                AuditLog.action,
                AuditLog.user_metadata,
                AuditLog.ip_address,
                AuditLog.user_agent,
            )
            .where(*conditions)
            .order_by(AuditLog.id.desc())
            .limit(limit + 1)
        )
    ).all()
    entries = [_entry(row) for row in rows[:limit]]
    return SignInPage(
        entries=entries,
        next_before_id=entries[-1].id if len(rows) > limit else None,
    )
