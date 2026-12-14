"""The sign-in methods of an account, read in one statement (#3162)."""

from __future__ import annotations

from uuid import uuid4

import pytest

from auth.sign_in_policy import AccountState, load_account_state, second_step_methods
from models.auth import User, WebAuthnCredential


def _state(**kw) -> AccountState:
    base = {"has_password": True, "has_totp": False, "role": "user", "has_passkey": False}
    base.update(kw)
    return AccountState(**base)


@pytest.mark.parametrize(
    ("totp", "passkey", "expected"),
    [
        (False, False, []),
        (True, False, ["totp"]),
        (False, True, ["passkey"]),
        (True, True, ["totp", "passkey"]),
    ],
)
def test_second_step_methods(totp, passkey, expected):
    assert second_step_methods(_state(has_totp=totp, has_passkey=passkey)) == expected


async def _account(db, **kw) -> User:
    user = User(user_id=uuid4().hex, email=f"{uuid4().hex}@example.org", **kw)
    db.add(user)
    await db.commit()
    return user


def _passkey(user_id: str) -> WebAuthnCredential:
    return WebAuthnCredential(
        user_id=user_id,
        credential_id=uuid4().bytes,
        public_key=b"k",
        sign_count=0,
        transports=[],
        aaguid="00000000-0000-0000-0000-000000000000",
        backup_eligible=False,
        backup_state=False,
        name="Passkey",
    )


@pytest.mark.asyncio
async def test_load_account_state_reads_each_method(db_session):
    plain = await _account(db_session, password_hash="h", auth_provider="password")
    assert await load_account_state(db_session, plain.user_id) == AccountState(
        has_password=True, has_totp=False, role="user", has_passkey=False
    )

    both = await _account(
        db_session,
        password_hash="h",
        totp_enabled=True,
        totp_secret="enc",
        role="admin",
        auth_provider="password",
    )
    db_session.add_all([_passkey(both.user_id), _passkey(both.user_id)])
    await db_session.commit()
    assert await load_account_state(db_session, both.user_id) == AccountState(
        has_password=True, has_totp=True, role="admin", has_passkey=True
    )


@pytest.mark.asyncio
async def test_totp_counts_only_when_enabled_with_a_secret(db_session):
    """The condition of the password step: ``totp_enabled and totp_secret``."""
    half_set_up = await _account(db_session, totp_enabled=False, totp_secret="enc")
    no_secret = await _account(db_session, totp_enabled=True, totp_secret=None)
    for user in (half_set_up, no_secret):
        state = await load_account_state(db_session, user.user_id)
        assert state is not None and state.has_totp is False
        assert state.has_password is False


@pytest.mark.asyncio
async def test_another_accounts_passkey_does_not_count(db_session):
    mine = await _account(db_session, password_hash="h")
    other = await _account(db_session)
    db_session.add(_passkey(other.user_id))
    await db_session.commit()
    state = await load_account_state(db_session, mine.user_id)
    assert state is not None and state.has_passkey is False


@pytest.mark.asyncio
async def test_a_missing_account(db_session):
    assert await load_account_state(db_session, uuid4().hex) is None
