"""E-mail sign-up follows the host profile of its request, on PostgreSQL (#3391).

- the pending request records its profile, and the links of the mail are built
  on the entry's base URL;
- the "you already have an account" notice of an additional profile goes only
  to an account that may use it; the default profile asks nothing.

The literal statement lists are those of
``test_email_signup_statement_pins_db.py``, captured before the change. The
profiles are injected: a deployment of this release cannot enable one.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import services.email_signup_service as svc_module
from auth.host_profile_access import add_account_host_profile
from config.settings import get_settings
from models.auth import User
from models.signup_gate import SignupGateConfig
from services.email_signup_service import (
    AccountExistsNotice,
    EmailSignupService,
    process_signup_request,
)
from services.signup_gate_service import SignupGateService
from tests.api.test_email_signup_pins import Log
from tests.auth._host_profiles import LISTED, SECOND, THIRD, use_access, use_profiles
from tests.integration._slot_world import StatementRecorder
from tests.integration.test_email_signup_statement_pins_db import (
    ACCOUNT_LOOKUP,
    EXISTING_ACCOUNT_STATEMENTS,
    FRONTEND,
    REQUEST_STATEMENTS,
    TERMS,
    address,
    ask,
    request_rows,
)
from utils.datetime import utcnow

pytestmark = pytest.mark.asyncio(loop_scope="session")

SECOND_OPEN = replace(SECOND, self_signup=True)
THIRD_OPEN = replace(THIRD, self_signup=True)
SECOND_URL = "https://second.example.org"

ACCESS_SELECT = (
    "SELECT account_host_profiles.host_profile, account_host_profiles.state "
    "FROM account_host_profiles WHERE account_host_profiles.user_id = $1::VARCHAR"
)


@pytest_asyncio.fixture(loop_scope="session")
async def maker(async_engine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)


@pytest_asyncio.fixture(loop_scope="session")
async def verified(db_session: AsyncSession) -> AsyncIterator[User]:
    """One account with a verified address; no test is the first account."""
    user = User(
        email=address("verified"),
        user_id=f"seed-{uuid4().hex[:10]}",
        role="user",
        auth_method="oauth",
        auth_provider="google",
        email_verified_at=utcnow(),
    )
    db_session.add(user)
    await db_session.commit()
    yield user


@pytest_asyncio.fixture(loop_scope="session", autouse=True)
async def env(monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession, verified: User):
    """Two profiles that offer sign-up; open registration, gate off, one
    deployment terms version, announcements off."""
    use_profiles(monkeypatch, SECOND_OPEN, THIRD_OPEN)
    settings = get_settings()
    monkeypatch.setattr(settings, "enable_email_signup", True)
    monkeypatch.setattr(settings, "enable_beta_invites", True)
    monkeypatch.setattr(settings, "allow_registration", True)
    monkeypatch.setattr(settings, "terms_version", TERMS)
    monkeypatch.setattr(settings, "announcement_emails_enabled", False)
    monkeypatch.setattr(settings, "frontend_url", FRONTEND)
    monkeypatch.setenv("FRONTEND_URL", FRONTEND)
    slot = AsyncMock(return_value=True)
    monkeypatch.setattr(svc_module, "_claim_notice_slot", slot)
    monkeypatch.setattr(svc_module, "_over_daily_invite_limit", AsyncMock(return_value=False))
    log = Log()
    monkeypatch.setattr(svc_module, "logger", log)
    gate = SignupGateService(db_session)
    config = await gate.get_config()
    previous = (config.enabled, config.mode)
    await gate.update_config(enabled=False, mode="manual")
    yield SimpleNamespace(settings=settings, slot=slot, log=log)
    await db_session.rollback()
    await db_session.execute(
        update(SignupGateConfig)
        .where(SignupGateConfig.id == 1)
        .values(enabled=previous[0], mode=previous[1])
    )
    await db_session.commit()


async def _give_access(maker, user_id: str, profile: str) -> None:
    async with maker() as db:
        assert await add_account_host_profile(db, user_id, profile, via="signup")
        await db.commit()


# --- the request ----------------------------------------------------------------------


async def test_a_request_on_a_profile_stores_it_and_builds_the_link_on_its_base_url(
    maker, async_engine, db_session
) -> None:
    email = address()
    with StatementRecorder(async_engine) as recorded:
        pending = await ask(maker, email, host_profile="second")
    assert await request_rows(db_session, email) == ["second"]
    assert pending.verify_url.startswith(f"{SECOND_URL}/signup/verify?token=")
    # The lookup reads one more column; every other text is the default's.
    expected = [
        s.replace("users.locale FROM", "users.locale, users.user_id FROM")
        if s == ACCOUNT_LOOKUP
        else s
        for s in REQUEST_STATEMENTS
    ]
    assert recorded.statements == expected, recorded.statements


@pytest.mark.parametrize(
    ("first", "then", "stored"),
    [("default", "second", "second"), ("second", "default", None), ("second", "third", "third")],
)
async def test_a_newer_request_replaces_one_of_another_profile(
    maker, db_session, first, then, stored
) -> None:
    email = address()
    await ask(maker, email, host_profile=first)
    await ask(maker, email, host_profile=then)
    assert await request_rows(db_session, email) == [stored]


# --- the notice for an address that has an account --------------------------------------


async def test_an_account_of_the_profile_gets_the_notice_of_the_profile(
    env, maker, async_engine, db_session, verified
) -> None:
    await _give_access(maker, verified.user_id, "second")
    with StatementRecorder(async_engine) as recorded:
        notice = await ask(maker, verified.email, host_profile="second")
    assert isinstance(notice, AccountExistsNotice)
    assert (notice.to_email, notice.base_url) == (verified.email, SECOND_URL)
    env.slot.assert_awaited_once_with(verified.email)
    assert await request_rows(db_session, verified.email) == []
    lookup = ACCOUNT_LOOKUP.replace("users.locale FROM", "users.locale, users.user_id FROM")
    assert recorded.statements == [
        *EXISTING_ACCOUNT_STATEMENTS[:-1],
        lookup,
        "SAVEPOINT sa_savepoint_1",
        ACCESS_SELECT,
        "RELEASE SAVEPOINT sa_savepoint_1",
    ], recorded.statements


@pytest.mark.parametrize("rows", [(), ("third",)])
async def test_an_account_without_access_gets_no_notice(
    env, maker, db_session, verified, sign_in_sink, rows
) -> None:
    for profile in rows:
        await _give_access(maker, verified.user_id, profile)
    assert await ask(maker, verified.email, host_profile="second") is None
    env.slot.assert_not_awaited()
    assert await request_rows(db_session, verified.email) == []
    assert sign_in_sink.rows == []
    ((level, event, fields),) = env.log.calls
    assert (level, event, set(fields)) == (
        "info",
        "email_signup_notice_not_for_profile",
        {"email_hmac"},
    )


@pytest.mark.parametrize("outcome", ["start", "refuse", "unavailable"])
async def test_the_notice_is_sent_only_for_allow(
    env, monkeypatch, maker, verified, outcome
) -> None:
    recorder = use_access(monkeypatch, {(verified.user_id, "second"): outcome})
    async with maker() as db:
        pending = await EmailSignupService(db).request(
            email=verified.email,
            beta_invite_token_hash=None,
            locale=None,
            timezone=None,
            host_profile="second",
        )
        assert recorder.sessions == [db]
    assert pending is None
    env.slot.assert_not_awaited()
    assert recorder.calls == [(verified.user_id, "second")]


@pytest.mark.parametrize("listed_only", [False, True])
async def test_the_notice_on_the_default_profile_asks_nothing(
    env, monkeypatch, maker, async_engine, verified, listed_only
) -> None:
    if listed_only:
        use_profiles(monkeypatch, LISTED)
    else:
        # An account of another profile only: it gets the notice as before.
        await _give_access(maker, verified.user_id, "second")
    recorder = use_access(monkeypatch)
    with StatementRecorder(async_engine) as recorded:
        notice = await ask(maker, verified.email)
    assert isinstance(notice, AccountExistsNotice)
    assert notice.base_url is None
    assert recorder.calls == []
    env.slot.assert_awaited_once_with(verified.email)
    assert recorded.statements == EXISTING_ACCOUNT_STATEMENTS, recorded.statements


async def test_the_task_sends_no_mail_for_an_account_without_access(maker, verified) -> None:
    mails = MagicMock(
        send_signup_account_exists=AsyncMock(return_value=True),
        send_signup_verification=AsyncMock(return_value=True),
    )

    async def _ask_on_second() -> None:
        await process_signup_request(
            email=verified.email,
            beta_invite_token_hash=None,
            locale=None,
            timezone=None,
            host_profile="second",
            session_factory=maker,
            email_service=mails,
        )

    await _ask_on_second()
    assert mails.mock_calls == []
    await _give_access(maker, verified.user_id, "second")
    await _ask_on_second()
    mails.send_signup_account_exists.assert_awaited_once()
    sent = mails.send_signup_account_exists.await_args.kwargs
    assert sent["sign_in_url"] == f"{SECOND_URL}/login"
    assert sent["reset_url"] == f"{SECOND_URL}/password/forgot"
    mails.send_signup_verification.assert_not_awaited()
