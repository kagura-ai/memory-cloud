"""What a password sign-in must still prove, and with what (#3162).

The password step of ``POST /auth/login`` asks this module which second
factors the account can finish with. An account with TOTP switched on stops
at a pending second step, as it always has; with a passkey too, that step
also accepts the passkey (``POST /auth/passkeys/mfa/verify``).

Everything here reads the account's rows at call time and keeps nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from sqlalchemy import and_, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.auth import User, WebAuthnCredential

SecondStepMethod = Literal["totp", "passkey"]


@dataclass(frozen=True)
class AccountState:
    """The sign-in methods of one account, read in one statement."""

    has_password: bool
    # ``totp_enabled and totp_secret``, the condition the password step uses.
    has_totp: bool
    role: str
    has_passkey: bool


async def load_account_state(db: AsyncSession, user_id: str) -> AccountState | None:
    """Read the account's sign-in methods in one statement.

    Args:
        db: The async session.
        user_id: The account.

    Returns:
        The state, or None when the account row is gone.
    """
    has_passkey = exists().where(WebAuthnCredential.user_id == User.user_id)
    row = (
        await db.execute(
            select(
                User.password_hash.is_not(None),
                and_(User.totp_enabled.is_(True), User.totp_secret.is_not(None)),
                User.role,
                has_passkey,
            ).where(User.user_id == user_id)
        )
    ).one_or_none()
    if row is None:
        return None
    return AccountState(
        has_password=bool(row[0]),
        has_totp=bool(row[1]),
        role=row[2],
        has_passkey=bool(row[3]),
    )


def second_step_methods(state: AccountState) -> list[SecondStepMethod]:
    """The factors the account can finish a password sign-in with, TOTP first."""
    methods: list[SecondStepMethod] = []
    if state.has_totp:
        methods.append("totp")
    if state.has_passkey:
        methods.append("passkey")
    return methods
