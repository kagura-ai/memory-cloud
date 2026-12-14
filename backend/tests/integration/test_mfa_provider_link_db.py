"""Linking a provider by address under ``REQUIRE_MFA_FOR_PASSWORD`` (#3162), real Postgres.

An OAuth sign-in never asks for a second step, so a provider linked by address
to an account the mode covers would reach it without its passkey (TOTP is
refused already, ``email_account_link_refusal``). The three callers refuse
it (``second_factor_enrolled``): the sign-in that offers or makes the link
(``RoleManager.ensure_user``), the offer, and the confirmation. The account
stamp of a pending link does not cover passkeys, so a passkey registered
after the offer makes the confirmation refuse. With the mode off nothing is
read.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select

from auth.sign_in_policy import provider_link_refusal
from models.auth import User, WebAuthnCredential
from services import provider_link_confirmation_service as svc
from tests.auth._mfa_policy import set_policy
from tests.integration.test_email_signup_db import (  # noqa: F401  (env, maker, someone: fixtures)
    _email_account,
    _gate,
    env,
    maker,
    someone,
)
from tests.integration.test_provider_link_confirm_db import (
    NONCE,
    _complete,
    _github,
    _github_links,
    _offer,
    _sub,
    redis,  # noqa: F401  (fixture)
)
from utils.exceptions import ConflictError, PasswordLinkInvalidError, ProviderLinkConfirmable
from utils.hashing import sha256_hex

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(loop_scope="session")
async def gate_off(env, db_session) -> None:  # noqa: F811
    await _gate(db_session, enabled=False)


async def _add_passkey(db_session, user_id: str) -> None:
    db_session.add(
        WebAuthnCredential(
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
    )
    await db_session.commit()


async def test_no_read_with_the_mode_off(monkeypatch) -> None:
    set_policy(monkeypatch, "off")
    db = MagicMock()
    db.execute = AsyncMock(side_effect=AssertionError("no statement expected"))
    assert await provider_link_refusal(db, MagicMock(user_id="u")) is None
    db.execute.assert_not_awaited()


async def test_the_sign_in_refuses_an_account_whose_passkey_the_mode_requires(
    gate_off,
    maker,  # noqa: F811
    db_session,
    monkeypatch,
) -> None:
    email, user_id = await _email_account(maker, domain="example.test")
    await _add_passkey(db_session, user_id)
    set_policy(monkeypatch, "all")

    with pytest.raises(ConflictError) as refused:
        await _github(maker, email, _sub())

    # The plain refusal, not the offer of a confirmation.
    assert not isinstance(refused.value, ProviderLinkConfirmable)
    assert await _github_links(db_session, user_id) == 0


async def test_out_of_scope_or_off_the_offer_still_comes(
    gate_off,
    maker,  # noqa: F811
    db_session,
    monkeypatch,
) -> None:
    email, user_id = await _email_account(maker, domain="example.test")
    await _add_passkey(db_session, user_id)
    for mode in ("off", "admins"):
        set_policy(monkeypatch, mode)
        with pytest.raises(ProviderLinkConfirmable):
            await _github(maker, email, _sub())


async def test_the_offer_refuses_a_passkey_registered_since_the_sign_in(
    gate_off,
    maker,  # noqa: F811
    db_session,
    redis,  # noqa: F811
    monkeypatch,
) -> None:
    email, user_id = await _email_account(maker, domain="example.test")
    sub = _sub()
    with pytest.raises(ProviderLinkConfirmable) as caught:
        await _github(maker, email, sub)
    await _add_passkey(db_session, user_id)
    set_policy(monkeypatch, "all")
    mail = MagicMock()
    mail.send_provider_link_confirmation = AsyncMock(return_value=True)

    await svc.process_link_offer(
        account_user_id=caught.value.account_user_id,
        account_stamp=caught.value.account_stamp,
        provider="github",
        user_info={"sub": sub, "email": email, "login": "octo-cat", "name": "Octo"},
        browser_hash=sha256_hex(NONCE),
        return_to="http://localhost:3000/",
        ip_address="203.0.113.5",
        user_agent="pytest",
        session_factory=maker,
        email_service=mail,
        redis=redis,
    )

    mail.send_provider_link_confirmation.assert_not_awaited()


async def test_a_passkey_registered_after_the_offer_makes_the_confirmation_refuse(
    gate_off,
    maker,  # noqa: F811
    db_session,
    redis,  # noqa: F811
    monkeypatch,
) -> None:
    email, user_id = await _email_account(maker, domain="example.test")
    token = await _offer(maker, redis, email, _sub())
    await _add_passkey(db_session, user_id)
    set_policy(monkeypatch, "all")

    with pytest.raises(PasswordLinkInvalidError):
        await _complete(maker, redis, token)

    assert await _github_links(db_session, user_id) == 0
    db_session.expire_all()
    account = await db_session.scalar(select(User).where(User.user_id == user_id))
    assert account is not None
