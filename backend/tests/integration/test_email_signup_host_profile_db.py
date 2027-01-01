"""E-mail sign-up follows the host profile of its request, on PostgreSQL (#3391).

- the pending request records its profile, and the links of the mail are built
  on the entry's base URL;
- the "you already have an account" notice of an additional profile goes only
  to an account that may use it; the default profile asks nothing;
- a link is live only on its own profile, and a refusal leaves it usable;
- the account, its access row and the acceptance of the profile's terms
  version are one commit;
- with a profile listed (not enabled) every answer is today's, and the
  completion runs one read more (``LISTED_ADDITIONAL_STATEMENTS``).

The literal statement lists are those of
``test_email_signup_statement_pins_db.py``, captured before the change. The
profiles are injected, not enabled through the settings.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import Request
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import services.email_signup_service as svc_module
from auth.host_profile_access import add_account_host_profile
from config.settings import get_settings
from models.auth import User
from models.beta_invite import BetaInvite
from models.signup_gate import SignupGateConfig
from services.beta_invite_service import BetaInviteService
from services.email_signup_service import (
    AccountExistsNotice,
    EmailSignupService,
    process_signup_request,
)
from services.signup_gate_service import SignupGateService
from tests.api.test_email_signup_pins import Log
from tests.auth._host_profiles import (
    LISTED,
    SECOND,
    THIRD,
    http_scope,
    use_access,
    use_profiles,
)
from tests.integration._slot_world import StatementRecorder
from tests.integration.test_email_signup_statement_pins_db import (
    ACCOUNT_LOOKUP,
    COMPLETION_STATEMENTS,
    EXISTING_ACCOUNT_STATEMENTS,
    FRONTEND,
    PREVIEW_STATEMENTS,
    REQUEST_STATEMENTS,
    ROUTE_COMPLETION_COMMANDS,
    ROUTE_COMPLETION_STATEMENTS,
    TERMS,
    acceptances,
    access_rows,
    account_of,
    address,
    ask,
    finish,
    finish_through_route,
    forget_workspaces,
    owned_workspaces,
    plain_request,
    request_rows,
    route_store,
    session_id_of,
    stable,
    token_of,
)
from utils.datetime import utcnow
from utils.exceptions import (
    HostProfileAccessRefusedError,
    PasswordLinkInvalidError,
    SignupSessionUnavailableError,
    ValidationError,
)
from utils.hashing import sha256_hex

pytestmark = pytest.mark.asyncio(loop_scope="session")

SECOND_OPEN = replace(SECOND, self_signup=True)
THIRD_OPEN = replace(THIRD, self_signup=True)
SECOND_URL = "https://second.example.org"

ACCESS_SELECT = (
    "SELECT account_host_profiles.host_profile, account_host_profiles.state "
    "FROM account_host_profiles WHERE account_host_profiles.user_id = $1::VARCHAR"
)

# What a listed profile, not enabled, adds to a completion through the route:
# the read of the decision right before the session is written. It is the last
# statement, on a short session of its own.
LISTED_ADDITIONAL_STATEMENTS = [ACCESS_SELECT]
LISTED_ADDITIONAL_COMMANDS: list[tuple[str, str]] = []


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


async def test_the_mails_name_the_profile_they_were_asked_on(monkeypatch, maker, verified) -> None:
    """#3427: both mails of ``second`` get its name, those of the default host none."""
    await _give_access(maker, verified.user_id, "second")
    use_profiles(monkeypatch, replace(SECOND_OPEN, display_name="Second Notes"), THIRD_OPEN)
    for email in (address(), verified.email):
        assert (await ask(maker, email, host_profile="second")).service_name == "Second Notes"
        assert (await ask(maker, email)).service_name is None
    unnamed = await ask(maker, address(), host_profile="third")
    assert unnamed.service_name == "third.example.net"


# --- the link ---------------------------------------------------------------------------


@pytest.fixture
def hashed(monkeypatch) -> MagicMock:
    """Spies on the password hash."""
    spy = MagicMock(side_effect=svc_module.hash_password)
    monkeypatch.setattr(svc_module, "hash_password", spy)
    return spy


@pytest.mark.parametrize(
    ("asked_on", "opened_on"),
    [("default", "second"), ("second", "default"), ("second", "third")],
)
async def test_a_link_of_another_profile_is_invalid_and_not_consumed(
    maker, db_session, hashed, asked_on, opened_on
) -> None:
    email = address()
    token = token_of(await ask(maker, email, host_profile=asked_on))
    async with maker() as db:
        with pytest.raises(PasswordLinkInvalidError):
            await EmailSignupService(db).preview(token, host_profile=opened_on)
    with pytest.raises(PasswordLinkInvalidError):
        await finish(maker, token, host_profile=opened_on)
    hashed.assert_not_called()
    assert await request_rows(db_session, email) == [None if asked_on == "default" else asked_on]
    assert await account_of(db_session, email) is None

    async with maker() as db:
        previewed, _expires = await EmailSignupService(db).preview(token, host_profile=asked_on)
    assert previewed == email
    created = await finish(maker, token, host_profile=asked_on)
    assert created.email == email


# --- the completion -----------------------------------------------------------------------


def _tables(statements: list[str]) -> list[str]:
    """The table of every INSERT, in order."""
    return [s.split()[2] for s in statements if s.startswith("INSERT")]


async def test_completion_on_a_profile_writes_the_access_row_with_the_account(
    maker, async_engine, db_session
) -> None:
    """An empty ``terms_version``: no terms step, whatever the deployment asks."""
    email = address()
    token = token_of(await ask(maker, email, host_profile="second"))
    with StatementRecorder(async_engine) as recorded:
        created = await finish(maker, token, terms=None, host_profile="second")
    assert await access_rows(db_session, created.user_id) == [("second", "active", "signup")]
    assert await acceptances(db_session, created.user_id) == []
    # Up to the account the statements are the default profile's; then its
    # access row, no acceptance, and the audit row of the sign-up alone.
    account = next(
        i for i, s in enumerate(COMPLETION_STATEMENTS) if s.startswith("INSERT INTO users ")
    )
    assert recorded.statements[: account + 1] == COMPLETION_STATEMENTS[: account + 1]
    assert _tables(recorded.statements) == ["users", "account_host_profiles", "audit_logs"]
    assert len(recorded.statements) == account + 3, recorded.statements


async def test_completion_on_a_profile_records_its_terms_version(
    monkeypatch, maker, async_engine, db_session
) -> None:
    use_profiles(monkeypatch, replace(SECOND_OPEN, terms_version="2026-02"))
    email = address()
    token = token_of(await ask(maker, email, host_profile="second"))
    with pytest.raises(ValidationError) as info:
        await finish(maker, token, terms=TERMS, host_profile="second")
    assert info.value.details["field"] == "accepted_terms"
    assert await request_rows(db_session, email) == ["second"]
    with StatementRecorder(async_engine) as recorded:
        created = await finish(maker, token, terms="2026-02", host_profile="second")
    assert await acceptances(db_session, created.user_id) == [("2026-02", "second")]
    assert await access_rows(db_session, created.user_id) == [("second", "active", "signup")]
    # One statement more than on the default profile: the access row.
    (added,) = [s for s in recorded.statements if s not in COMPLETION_STATEMENTS]
    assert added.startswith("INSERT INTO account_host_profiles ")
    assert [s for s in recorded.statements if s != added] == COMPLETION_STATEMENTS


async def test_the_rows_of_a_sign_up_are_one_commit(monkeypatch, maker, db_session) -> None:
    use_profiles(monkeypatch, replace(SECOND_OPEN, terms_version="2026-02"))
    email = address()
    token = token_of(await ask(maker, email, host_profile="second"))
    seen: list[str] = []

    async def _fails(_db: Any, *, user_id: str, consents: Any) -> None:
        seen.append(user_id)
        raise RuntimeError("injected")

    with monkeypatch.context() as patched:
        patched.setattr(svc_module, "stage_signup_consents", _fails)
        with pytest.raises(RuntimeError, match="injected"):
            await finish(maker, token, terms="2026-02", host_profile="second")
    (user_id,) = seen
    assert await account_of(db_session, email) is None
    assert await access_rows(db_session, user_id) == []
    assert await acceptances(db_session, user_id) == []
    assert await request_rows(db_session, email) == ["second"]
    await finish(maker, token, terms="2026-02", host_profile="second")


async def test_a_profile_that_stopped_offering_sign_up_refuses_and_keeps_the_link(
    monkeypatch, maker, async_engine, db_session, hashed
) -> None:
    email = address()
    token = token_of(await ask(maker, email, host_profile="second"))
    use_profiles(monkeypatch, SECOND)
    with StatementRecorder(async_engine) as recorded:
        with pytest.raises(HostProfileAccessRefusedError):
            await finish(maker, token, terms=None, host_profile="second")
    assert recorded.statements == PREVIEW_STATEMENTS, recorded.statements
    hashed.assert_not_called()
    assert await request_rows(db_session, email) == ["second"]
    assert await account_of(db_session, email) is None


async def test_the_second_decision_rolls_back(monkeypatch, maker, db_session, verified) -> None:
    """Refused before the invite is redeemed: the link and the invite stay usable."""
    await SignupGateService(db_session).update_config(enabled=True, mode="manual")
    async with maker() as db:
        minted = await BetaInviteService(db).create(
            user_id=verified.user_id, user_email="x@example.test"
        )
    email = address("invitee")
    async with maker() as db:
        pending = await EmailSignupService(db).request(
            email=email,
            beta_invite_token_hash=sha256_hex(minted.url.rsplit("/", 1)[1]),
            locale=None,
            timezone=None,
            host_profile="second",
        )
    with monkeypatch.context() as patched:
        recorder = use_access(patched, {(None, "second"): ["allow", "refuse"]})
        with pytest.raises(HostProfileAccessRefusedError):
            await finish(maker, token_of(pending), terms=None, host_profile="second")
        assert recorder.calls == [(None, "second"), (None, "second")]
    assert await request_rows(db_session, email) == ["second"]
    assert await account_of(db_session, email) is None
    invite = await db_session.get(BetaInvite, minted.invite.id, populate_existing=True)
    assert invite is not None and invite.redeemed_at is None
    created = await finish(maker, token_of(pending), terms=None, host_profile="second")
    assert created.admission == "beta_invite"


async def test_the_default_profile_is_unchanged_while_a_profile_is_configured(
    maker, async_engine, db_session
) -> None:
    email = address()
    with StatementRecorder(async_engine) as recorded:
        pending = await ask(maker, email)
    assert recorded.statements == REQUEST_STATEMENTS, recorded.statements
    assert pending.verify_url.startswith(f"{FRONTEND}/signup/verify?token=")
    with StatementRecorder(async_engine) as recorded:
        created = await finish(maker, token_of(pending))
    assert recorded.statements == COMPLETION_STATEMENTS, recorded.statements
    assert await access_rows(db_session, created.user_id) == []
    assert await acceptances(db_session, created.user_id) == [(TERMS, None)]


# --- through the route, with the real decision -----------------------------------------------


def _read_from(monkeypatch, maker) -> None:
    """The decision's own short session, on the test database."""

    @asynccontextmanager
    async def _own() -> AsyncIterator[AsyncSession]:
        async with maker() as db:
            yield db

    monkeypatch.setattr("auth.host_profile_access._access_db", _own)


def _second_request() -> Request:
    scope = http_scope(b"second.example.org")
    scope["client"] = ("192.0.2.10", 5000)
    scope["method"] = "POST"
    return Request(scope)


async def test_a_sign_up_on_a_profile_end_to_end(
    monkeypatch, maker, async_engine, db_session, sign_in_sink
) -> None:
    manager, _recorder = route_store(monkeypatch)
    _read_from(monkeypatch, maker)
    monkeypatch.setattr("api.routes.auth._prepare_profile_workspace", AsyncMock())
    email = address()
    token = token_of(await ask(maker, email, host_profile="second"))
    with StatementRecorder(async_engine) as recorded:
        response = await finish_through_route(maker, token, _second_request(), terms=None)
    assert response.status_code == 200
    user = await account_of(db_session, email)
    assert user is not None
    sid = session_id_of(response)
    identity = manager.get_session(sid, expected_profile="second")
    assert identity is not None and identity["user_id"] == user.user_id
    assert manager.get_session(sid, expected_profile="default") is None
    # The late decision reads the committed row, last.
    assert recorded.statements[-1] == ACCESS_SELECT
    assert recorded.statements.count(ACCESS_SELECT) == 1
    assert await owned_workspaces(db_session, user.user_id) == 0
    assert [(r.action, r.user_id) for r in sign_in_sink.rows] == [
        ("sign_in_succeeded", user.user_id)
    ]


async def test_a_listed_profile_adds_one_read_to_the_completion(
    monkeypatch, maker, async_engine, db_session, sign_in_sink
) -> None:
    """The one state with an entry a deployment can be in: listed, not enabled."""
    use_profiles(monkeypatch, LISTED)
    _manager, recorder = route_store(monkeypatch)
    _read_from(monkeypatch, maker)
    email = address()
    with StatementRecorder(async_engine) as recorded:
        pending = await ask(maker, email)
    assert recorded.statements == REQUEST_STATEMENTS, recorded.statements
    assert await request_rows(db_session, email) == [None]
    token = token_of(pending)
    async with maker() as db:
        with StatementRecorder(async_engine) as recorded:
            await EmailSignupService(db).preview(token)
    assert recorded.statements == PREVIEW_STATEMENTS, recorded.statements

    with StatementRecorder(async_engine) as recorded:
        response = await finish_through_route(maker, token, plain_request())
    user = await account_of(db_session, email)
    assert user is not None
    user_id = user.user_id
    assert await acceptances(db_session, user_id) == [(TERMS, None)]
    assert await access_rows(db_session, user_id) == []
    assert await owned_workspaces(db_session, user_id) == 1
    await forget_workspaces(db_session, user_id)

    assert response.status_code == 200
    assert json.loads(response.body) == {"redirect_url": f"{FRONTEND}/workspace/dashboard"}
    assert [
        (text.split(" ", 1)[0], "account_host_profiles" in text)
        for text in LISTED_ADDITIONAL_STATEMENTS
    ] == [("SELECT", True)]
    assert recorded.statements == [
        *ROUTE_COMPLETION_STATEMENTS,
        *LISTED_ADDITIONAL_STATEMENTS,
    ], recorded.statements
    commands = stable(recorder.commands, session_id_of(response), user_id)
    assert commands == [*ROUTE_COMPLETION_COMMANDS, *LISTED_ADDITIONAL_COMMANDS], commands
    assert [(r.action, r.user_id) for r in sign_in_sink.rows] == [("sign_in_succeeded", user_id)]


async def test_a_listed_profile_whose_read_fails_answers_the_existing_503(
    monkeypatch, maker, db_session, sign_in_sink
) -> None:
    """The account and its workspace exist; there is no session and no record."""
    use_profiles(monkeypatch, LISTED)
    _manager, recorder = route_store(monkeypatch)
    monkeypatch.setattr(
        "auth.host_profile_access._access_db", MagicMock(side_effect=RuntimeError("down"))
    )
    email = address()
    token = token_of(await ask(maker, email))
    with pytest.raises(SignupSessionUnavailableError) as info:
        await finish_through_route(maker, token, plain_request())
    assert (info.value.status_code, info.value.error_code) == (503, "HTTP-503")
    user = await account_of(db_session, email)
    assert user is not None
    assert await owned_workspaces(db_session, user.user_id) == 1
    await forget_workspaces(db_session, user.user_id)
    assert recorder.commands == []
    assert sign_in_sink.rows == []
