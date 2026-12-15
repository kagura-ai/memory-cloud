"""Setting up a second step at the gate, and what it does to the session (#3162).

Both enrolment handlers (``POST /auth/mfa/enable``, ``POST
/auth/passkeys/register/verify``) hold the account's ``users`` row lock and,
under it:

- know whether this is the account's **first factor**;
- refuse a session opened with the password alone (401 ``AUTH-313``) when
  the mode covers the account and it already has a factor (someone gave it
  one since the middleware's read), before any attempt is counted;
- answer 503 ``AUTH-304`` when that read fails, with nothing counted or
  written.

After the commit, a first factor upgrades the session it was set up in to
``pwd+mfa`` (the lift), in every mode; a lift that fails does not fail the
request. TOTP confirmation counts on a window of its own, not on the sign-in
budget wrong passwords spend.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pyotp
import pytest
from fastapi import BackgroundTasks, Response
from sqlalchemy import select

from api.routes import auth
from api.routes import mfa_settings as routes
from api.routes import passkeys as pk
from api.routes import password as password_routes
from auth import sign_in_policy
from auth.password import hash_password
from auth.session import SESSION_COOKIE_NAME, SessionManager
from auth.sign_in_policy import AccountState, session_verdict
from models.auth import User, UserOAuthProvider, WebAuthnCredential
from tests.api.test_passkeys import (  # noqa: F401  (fixtures)
    Authenticator,
    ceremony,
    enrolled,
    pending_registration,
    request,
)
from tests.auth._mfa_policy import IN_SCOPE_TOTP, patch_state, set_policy
from tests.auth.test_session_container import FakeRedis
from utils.exceptions import (
    AuthenticationError,
    MemoryCloudException,
    RateLimitError,
    SignInAgainRequiredError,
)

ENROLLER = {"sub": "u-enrol", "user_id": "u-enrol", "email": "e@example.test", "role": "user"}
OTHER = {"sub": "u-other", "user_id": "u-other", "email": "o@example.test", "role": "user"}
NO_FACTOR = AccountState(has_password=True, has_totp=False, role="user", has_passkey=False)
PASSKEY_ONLY = AccountState(has_password=True, has_totp=False, role="user", has_passkey=True)


@pytest.fixture
def sessions(monkeypatch) -> SessionManager:
    fake = FakeRedis()
    monkeypatch.setattr(
        SessionManager, "_get_or_create_redis_client", staticmethod(lambda _url: fake)
    )
    manager = SessionManager(redis_url="redis://fake:6379")
    monkeypatch.setattr(auth, "_session_manager", manager)
    return manager


@pytest.fixture
def totp(monkeypatch, sessions, fernet_api_key_secret) -> SimpleNamespace:
    """The TOTP handlers over a stub database: the account row and its state."""
    user = User(user_id="u-enrol", email="e@example.test", password_hash=hash_password("pass"))
    db = MagicMock()
    db.scalar = AsyncMock(return_value=user)
    db.commit = AsyncMock()
    monkeypatch.setattr(routes, "_over_limit", AsyncMock(return_value=False))
    monkeypatch.setattr(routes, "schedule_security_notification", MagicMock())
    monkeypatch.setattr(routes, "_session_revoker", lambda _keep: lambda _user_id: None)
    env = SimpleNamespace(user=user, db=db, state=NO_FACTOR, counts={}, reads=0)

    async def _state(_db, _user_id, _mode):
        env.reads += 1
        return env.state

    async def _incr(key, ttl=None):
        env.counts[key] = env.counts.get(key, 0) + 1
        return env.counts[key]

    async def _delete(key):
        env.counts.pop(key, None)

    monkeypatch.setattr(routes, "locked_account_state", _state)
    monkeypatch.setattr(routes, "increment_counter", _incr)
    monkeypatch.setattr(routes, "delete_cache", _delete)
    return env


def _req(sid: str) -> MagicMock:
    return MagicMock(cookies={SESSION_COOKIE_NAME: sid}, headers={})


async def _enrol(env, sid: str, session_user: dict[str, Any], code: str | None = None):
    req = _req(sid)
    enrollment = await routes.setup_mfa(
        routes.SetupBody(current_password="pass"), req, Response(), session_user, env.db
    )
    return await routes.enable_mfa(
        routes.CodeBody(code=code or pyotp.TOTP(enrollment.secret).now()),
        req,
        Response(),
        session_user,
        BackgroundTasks(),
        env.db,
    )


def _amr(sessions: SessionManager, sid: str, account: str = "u-enrol") -> str | None:
    identity = sessions.account_identity(sid, account)
    assert identity is not None
    return identity.get("amr")


# --- the lift ------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "admins", "all"])
async def test_a_first_factor_lifts_the_session_in_every_mode(monkeypatch, sessions, totp, mode):
    set_policy(monkeypatch, mode)
    sid = sessions.create_session(ENROLLER, amr="pwd")
    await _enrol(totp, sid, sessions.get_session(sid))
    assert totp.user.totp_enabled
    assert _amr(sessions, sid) == "pwd+mfa"


@pytest.mark.asyncio
async def test_a_session_without_a_recorded_method_becomes_pwd_mfa_and_full(
    monkeypatch, sessions, totp
):
    set_policy(monkeypatch, "all")
    sid = sessions.create_session(ENROLLER)
    assert _amr(sessions, sid) is None
    await _enrol(totp, sid, sessions.get_session(sid))
    assert _amr(sessions, sid) == "pwd+mfa"
    patch_state(monkeypatch, IN_SCOPE_TOTP)
    assert (await session_verdict(sessions.get_session(sid))).verdict == "full"


@pytest.mark.asyncio
@pytest.mark.parametrize("amr", ["pwd+mfa", "passkey", "oauth"])
async def test_other_methods_are_left_as_they_are(monkeypatch, sessions, totp, amr):
    set_policy(monkeypatch, "all")
    sid = sessions.create_session(ENROLLER, amr=amr)
    await _enrol(totp, sid, sessions.get_session(sid))
    assert _amr(sessions, sid) == amr


@pytest.mark.asyncio
async def test_a_pwd_session_adding_totp_to_a_passkey_account_stays_pwd_with_the_mode_off(
    monkeypatch, sessions, totp
):
    set_policy(monkeypatch, "off")
    totp.state = PASSKEY_ONLY
    sid = sessions.create_session(ENROLLER, amr="pwd")
    await _enrol(totp, sid, sessions.get_session(sid))
    assert totp.user.totp_enabled
    assert _amr(sessions, sid) == "pwd"


@pytest.mark.asyncio
async def test_and_is_refused_under_the_lock_when_the_mode_covers_the_account(
    monkeypatch, sessions, totp
):
    set_policy(monkeypatch, "all")
    totp.state = PASSKEY_ONLY
    sid = sessions.create_session(ENROLLER, amr="pwd")
    with pytest.raises(SignInAgainRequiredError) as refused:
        await _enrol(totp, sid, sessions.get_session(sid))
    assert (refused.value.status_code, refused.value.error_code) == (401, "AUTH-313")
    # Before any attempt was counted, and nothing written.
    assert totp.counts == {}
    assert not totp.user.totp_enabled
    totp.db.commit.assert_not_awaited()
    assert _amr(sessions, sid) == "pwd"


@pytest.mark.asyncio
async def test_a_session_not_opened_with_the_password_alone_may_add_another_factor(
    monkeypatch, sessions, totp
):
    set_policy(monkeypatch, "all")
    totp.state = PASSKEY_ONLY
    sid = sessions.create_session(ENROLLER, amr="passkey")
    await _enrol(totp, sid, sessions.get_session(sid))
    assert totp.user.totp_enabled
    assert _amr(sessions, sid) == "passkey"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["raises", "false"])
async def test_a_failed_lift_does_not_fail_the_request(monkeypatch, sessions, totp, failure):
    set_policy(monkeypatch, "all")
    if failure == "raises":
        mark = MagicMock(side_effect=RuntimeError("redis down"))
    else:
        mark = MagicMock(return_value=False)
    monkeypatch.setattr(sessions, "mark_second_factor", mark)
    sid = sessions.create_session(ENROLLER, amr="pwd")
    codes = await _enrol(totp, sid, sessions.get_session(sid))
    assert len(codes.recovery_codes) == 8
    mark.assert_called_once_with(sid, "u-enrol")
    # Not upgraded: the verdict is then "sign in again", which is safe.
    assert _amr(sessions, sid) == "pwd"


@pytest.mark.asyncio
async def test_the_lift_marks_the_enrolling_account_after_the_active_one_changed(
    monkeypatch, sessions, totp
):
    set_policy(monkeypatch, "all")
    sid = sessions.create_session(OTHER, amr="oauth")
    sessions.add_account(sid, ENROLLER, amr="pwd")
    session_user = sessions.get_session(sid)
    assert session_user["user_id"] == "u-enrol"
    real_commit = routes._commit_change

    async def _commit_then_switch(*args, **kwargs):
        await real_commit(*args, **kwargs)
        # Another tab switches the active account between commit and lift.
        assert sessions.switch_account(sid, "u-other")

    monkeypatch.setattr(routes, "_commit_change", _commit_then_switch)
    await _enrol(totp, sid, session_user)
    assert _amr(sessions, sid, "u-enrol") == "pwd+mfa"
    assert _amr(sessions, sid, "u-other") == "oauth"


# --- the enrolment counter ------------------------------------------------------------


@pytest.mark.asyncio
async def test_five_wrong_passwords_do_not_block_enrolment(monkeypatch, sessions, totp):
    set_policy(monkeypatch, "all")
    rate_key = auth._account_rate_key("u-enrol")
    sessions._redis.store[f"login_attempts:{rate_key}"] = str(auth._MAX_LOGIN_ATTEMPTS)
    with pytest.raises(Exception) as spent:
        auth._check_login_rate_limit(rate_key)
    assert getattr(spent.value, "status_code", None) == 429
    sid = sessions.create_session(ENROLLER, amr="pwd")
    codes = await _enrol(totp, sid, sessions.get_session(sid))
    assert len(codes.recovery_codes) == 8


@pytest.mark.asyncio
async def test_the_sixth_wrong_code_in_the_window_is_429(monkeypatch, sessions, totp):
    set_policy(monkeypatch, "all")
    sid = sessions.create_session(ENROLLER, amr="pwd")
    session_user = sessions.get_session(sid)
    for _ in range(5):
        with pytest.raises(AuthenticationError):
            await _enrol(totp, sid, session_user, code="000000")
    with pytest.raises(RateLimitError):
        await _enrol(totp, sid, session_user, code="000000")
    assert totp.counts == {"mfa_enroll_attempts:u-enrol": 6}


@pytest.mark.asyncio
async def test_a_successful_enable_clears_the_counter(monkeypatch, sessions, totp):
    """The budget a set-up drew on is given back once it succeeds."""
    set_policy(monkeypatch, "all")
    sid = sessions.create_session(ENROLLER, amr="pwd")
    session_user = sessions.get_session(sid)
    for _ in range(4):
        with pytest.raises(AuthenticationError):
            await _enrol(totp, sid, session_user, code="000000")
    assert totp.counts == {"mfa_enroll_attempts:u-enrol": 4}
    codes = await _enrol(totp, sid, session_user)
    assert len(codes.recovery_codes) == 8
    assert totp.counts == {}


def test_the_counter_is_a_fixed_window_of_its_own():
    assert routes._ENROLL_ATTEMPTS_KEY.format(user_id="u") == "mfa_enroll_attempts:u"
    assert (routes._ENROLL_ATTEMPTS, routes._ENROLL_WINDOW_SECONDS) == (5, 300)


# --- a failed read under the lock -----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "all"])
async def test_a_failed_read_in_enable_answers_503_with_nothing_counted(
    monkeypatch, sessions, totp, mode
):
    set_policy(monkeypatch, mode)
    monkeypatch.setattr(routes, "locked_account_state", sign_in_policy.locked_account_state)
    monkeypatch.setattr(
        sign_in_policy, "load_account_state", AsyncMock(side_effect=RuntimeError("db down"))
    )
    sid = sessions.create_session(ENROLLER, amr="pwd")
    with pytest.raises(MemoryCloudException) as failed:
        await _enrol(totp, sid, sessions.get_session(sid))
    assert (failed.value.status_code, failed.value.error_code) == (503, "AUTH-304")
    assert totp.counts == {}
    assert not totp.user.totp_enabled
    totp.db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_read_in_register_verify_answers_503_with_nothing_written(
    db_session,
    ceremony,  # noqa: F811
    monkeypatch,
):
    """Mode on, a session opened with the password alone, a second passkey."""
    owner = await enrolled(db_session, ceremony)
    owner.password_hash = hash_password("pass")
    await db_session.commit()
    second = Authenticator()
    body = await pending_registration(db_session, owner, second)
    set_policy(monkeypatch, "all")
    monkeypatch.setattr(
        sign_in_policy, "load_account_state", AsyncMock(side_effect=RuntimeError("db down"))
    )
    before = set(pk.get_redis_client().values)
    user_id = owner.user_id
    with pytest.raises(MemoryCloudException) as failed:
        await pk.register_verify(
            body, request(), {"user_id": user_id, "amr": "pwd"}, BackgroundTasks(), db_session
        )
    assert (failed.value.status_code, failed.value.error_code) == (503, "AUTH-304")
    # The challenge was not consumed, and no credential was written.
    assert set(pk.get_redis_client().values) == before
    await db_session.rollback()
    keys = await db_session.scalars(
        select(WebAuthnCredential).where(WebAuthnCredential.user_id == user_id)
    )
    assert len(list(keys)) == 1


@pytest.mark.asyncio
async def test_register_verify_refuses_a_pwd_session_on_an_account_with_a_factor(
    db_session,
    ceremony,  # noqa: F811
    monkeypatch,
):
    owner = await enrolled(db_session, ceremony)
    owner.password_hash = hash_password("pass")
    await db_session.commit()
    body = await pending_registration(db_session, owner, Authenticator())
    set_policy(monkeypatch, "all")
    with pytest.raises(SignInAgainRequiredError):
        await pk.register_verify(
            body, request(), {"user_id": owner.user_id, "amr": "pwd"}, BackgroundTasks(), db_session
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "all"])
async def test_a_first_passkey_lifts_the_session(db_session, ceremony, monkeypatch, mode):  # noqa: F811
    set_policy(monkeypatch, mode)
    account = User(
        user_id=uuid4().hex,
        email=f"{uuid4().hex}@example.org",
        password_hash=hash_password("pass"),
        auth_provider="password",
    )
    db_session.add(account)
    await db_session.commit()
    body = await pending_registration(db_session, account, ceremony)
    marks: list[tuple[str, str]] = []
    pk.auth._session_manager.mark_second_factor = lambda sid, uid: marks.append((sid, uid)) or True
    await pk.register_verify(
        body, request(), {"user_id": account.user_id, "amr": "pwd"}, BackgroundTasks(), db_session
    )
    assert marks == [("browser", account.user_id)]
    # A second passkey is not a first factor: no lift.
    marks.clear()
    body = await pending_registration(db_session, account, Authenticator())
    await pk.register_verify(
        body,
        request(),
        {"user_id": account.user_id, "amr": "pwd+mfa"},
        BackgroundTasks(),
        db_session,
    )
    assert marks == []


# --- removing a factor, and removing the password at the gate ----------------------------

_AMR_INPUTS: list[Any] = ["pwd", "pwd+mfa", "passkey", "oauth", None, "totp", 42]


@pytest.mark.asyncio
async def test_removing_the_last_factor_puts_every_session_at_the_gate(db_session, monkeypatch):
    set_policy(monkeypatch, "all")
    account = User(
        user_id=uuid4().hex,
        email=f"{uuid4().hex}@example.org",
        password_hash="h",
        totp_enabled=True,
        totp_secret="enc",
    )
    db_session.add(account)
    await db_session.commit()
    account.totp_enabled = False
    account.totp_secret = None
    await db_session.commit()
    for amr in _AMR_INPUTS:
        identity = {"user_id": account.user_id, "role": "user"}
        if amr is not None:
            identity["amr"] = amr
        assert (await session_verdict(identity, db_session)).verdict == "enrol", amr


@pytest.mark.asyncio
async def test_removing_the_password_at_the_gate_takes_the_account_out_of_scope(
    db_session, monkeypatch
):
    """An ``oauth`` session with a provider attached: the next request is full."""
    set_policy(monkeypatch, "all")
    account = User(
        user_id=uuid4().hex,
        email=f"{uuid4().hex}@example.org",
        password_hash=hash_password("pass"),
        auth_provider="google",
    )
    db_session.add(account)
    db_session.add(
        UserOAuthProvider(user_id=account.user_id, provider="google", oauth_sub=uuid4().hex)
    )
    await db_session.commit()
    identity = {"user_id": account.user_id, "amr": "oauth", "role": "user"}
    assert (await session_verdict(identity, db_session)).verdict == "enrol"

    monkeypatch.setattr(password_routes, "_over_limit", AsyncMock(return_value=False))
    monkeypatch.setattr(password_routes, "_session_revoker", lambda **_kw: lambda _uid: None)
    monkeypatch.setattr(password_routes, "schedule_security_notification", MagicMock())
    req = SimpleNamespace(
        cookies={SESSION_COOKIE_NAME: "browser"},
        headers={},
        client=SimpleNamespace(host="198.51.100.1"),
    )
    response = await password_routes.remove_password(
        password_routes.PasswordRemoveBody(current_password="pass"),
        req,  # type: ignore[arg-type]
        identity,
        BackgroundTasks(),
        db_session,
    )
    assert response.status_code == 204
    verdict = await session_verdict(identity, db_session)
    assert verdict.verdict == "full" and verdict.in_scope is False
