"""The passkey as the second step of a password sign-in (#3162).

``POST /auth/passkeys/mfa/options`` and ``/mfa/verify`` finish the pending step
that ``POST /auth/login`` left for an account with TOTP, with one of the
account's passkeys instead of a code. Pinned here, with the software
authenticator of ``test_passkeys``:

- success writes a ``pwd+mfa`` session while the ``users`` and credential rows
  are still locked;
- another account's passkey, a replayed challenge, a challenge of another
  purpose, a token already completed by the TOTP route and a password changed
  since the first step are all refused;
- the step draws on the account's shared sign-in budget (the one wrong
  passwords and wrong codes count against) and never on the passkey sign-in
  counter; the fifth refusal tells the owner, the sixth is 429 with the
  pending step left in place;
- the options route reads the pending step without consuming it, and names
  no credential ID (the password alone does not disclose them).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException, Response
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker
from webauthn.helpers import bytes_to_base64url

from api.routes import passkeys as pk
from models.auth import User, WebAuthnCredential
from services.password_account_service import credential_fingerprint
from services.security_notification_service import SecurityEvent
from tests.api.test_mfa_attempt_limit import FakeRedis
from tests.api.test_passkeys import (  # noqa: F401  (fixtures)
    Authenticator,
    attempts,
    ceremony,
    enrolled,
    request,
    stored_sign_count,
)
from utils.exceptions import MemoryCloudException, RateLimitError
from utils.hashing import hmac_sha256_hex

# The real budget helpers; the ``ceremony`` fixture replaces them with mocks.
_RESERVE = pk.auth._reserve_login_attempt
_CLEAR = pk.auth._clear_login_failures
_REAL_CREATE = pk.auth._create_password_session
_REAL_COMPLETE = pk.auth._complete_password_sign_in
MAX = pk.auth._MAX_LOGIN_ATTEMPTS
TERMS = "2026-01-01"


def keyed(*parts: str) -> str:
    """What the step derives from a pending token: an HMAC under a server key."""
    return hmac_sha256_hex(
        json.dumps(["passkey-second-step", *parts]), pk.get_settings().audit_hmac_key
    )


@pytest.fixture
def step(ceremony, attempts, monkeypatch):  # noqa: F811
    """A pending-step store on the session manager's Redis, with the real budget."""
    redis = FakeRedis()
    pk.auth._session_manager._redis = redis
    monkeypatch.setattr(pk.auth, "_reserve_login_attempt", Mock(wraps=_RESERVE))
    monkeypatch.setattr(pk.auth, "_clear_login_failures", Mock(wraps=_CLEAR))
    notice = Mock()
    monkeypatch.setattr(pk.auth, "spawn_security_notification", notice)
    return SimpleNamespace(redis=redis, notice=notice, device=ceremony, attempts=attempts)


async def password_account(db, device) -> User:
    """An account with a password, TOTP and one passkey (sign count 1)."""
    owner = await enrolled(db, device)
    owner.password_hash = pk.auth.hash_password("correct horse")
    owner.totp_enabled = True
    owner.totp_secret = "enc"
    await db.commit()
    return owner


def snapshot(account: User) -> SimpleNamespace:
    """The account's fields as plain values: a refused step rolls the session back."""
    return SimpleNamespace(
        id=account.id,
        user_id=account.user_id,
        password_hash=account.password_hash,
        mfa_generation=account.mfa_generation,
    )


def pending(redis, account, token="tok-1", terms=None) -> str:
    """The keys ``POST /auth/login`` leaves for a pending second step."""
    redis.setex(f"mfa_pending:{token}", 300, account.user_id)
    redis.setex(
        f"mfa_pending_cred:{token}",
        300,
        credential_fingerprint(account.password_hash, account.mfa_generation),
    )
    if terms:
        redis.setex(f"mfa_pending_terms:{token}", 300, terms)
    return token


async def options_for(db, token):
    return await pk.second_step_options(pk.MfaOptions(mfa_session_token=token), request(), db)


async def finish(db, account, device, token, *, options=None, **kwargs):
    options = options or await options_for(db, token)
    body = pk.MfaPasskeyVerify(
        mfa_session_token=token,
        challenge=options["challenge"],
        credential=device.response(options["challenge"], pk._handle(account), **kwargs),
    )
    return await pk.second_step_verify(body, request(), Response(), "/profile", db)


def step_keys(redis, token) -> set[str]:
    return {k for k in redis.store if k.endswith(f":{token}")}


@pytest.mark.asyncio
async def test_success_opens_a_pwd_mfa_session(db_session, step, monkeypatch):
    owner = snapshot(await password_account(db_session, step.device))
    token = pending(step.redis, owner, terms=TERMS)
    monkeypatch.setattr(pk.auth, "current_terms_version", lambda: TERMS)

    result = await finish(db_session, owner, step.device, token, count=2)

    assert result == {"redirect_url": pk.auth._safe_redirect_url("/profile")}
    create = pk.auth._create_password_session
    assert create.await_count == 1
    assert create.await_args.args[0] == owner.user_id
    assert create.await_args.kwargs == {
        "amr": "pwd+mfa",
        "host_profile": "default",
        "db": db_session,
    }
    assert step_keys(step.redis, token) == set()
    pk.auth._complete_password_sign_in.assert_awaited_once()
    pk.auth._clear_login_failures.assert_called_with(f"user:{owner.user_id}")
    assert f"login_attempts:user:{owner.user_id}" not in step.redis.store
    terms = pk.auth._record_terms_acceptance.await_args.kwargs
    assert terms["accepted_terms"] == TERMS and terms["source"] == "password"
    assert pk.note_browser_sign_in.await_args.kwargs["sign_in_method"] == "Password"
    pk.auth._set_session_cookie.assert_called_once()
    user_id = owner.user_id
    await db_session.rollback()
    assert await stored_sign_count(db_session, user_id) == 2
    # The challenge was one-shot.
    assert not [k for k in step.attempts.values if k.startswith("webauthn:")]


@pytest.mark.asyncio
async def test_options_name_no_credential_and_keep_the_step(db_session, step):
    owner = snapshot(await password_account(db_session, step.device))
    token = pending(step.redis, owner)
    before = dict(step.redis.store)

    options = await options_for(db_session, token)

    # The password alone does not disclose the account's credential IDs: with
    # one, a forged assertion at the passkey sign-in spends that counter.
    # Every passkey is discoverable, so the browser finds it without a list.
    assert not options.get("allowCredentials")
    assert bytes_to_base64url(step.device.credential_id) not in json.dumps(options)
    assert options["userVerification"] == "required"
    assert step.redis.store == before
    binding = keyed("challenge", token, owner.user_id)
    assert step.attempts.values[f"webauthn:{binding}:{options['challenge']}"] == "mfa"


@pytest.mark.asyncio
async def test_another_accounts_passkey_is_refused(db_session, step):
    owner = snapshot(await password_account(db_session, step.device))
    stranger_device = Authenticator()
    await enrolled(db_session, stranger_device)
    token = pending(step.redis, owner)
    options = await options_for(db_session, token)
    body = pk.MfaPasskeyVerify(
        mfa_session_token=token,
        challenge=options["challenge"],
        credential=stranger_device.response(options["challenge"], b"x" * 32, count=2),
    )

    with pytest.raises(MemoryCloudException, match="Passkey not accepted") as denied:
        await pk.second_step_verify(body, request(), Response(), None, db_session)

    assert denied.value.status_code == 401
    assert step_keys(step.redis, token) == set()
    assert pk.auth._create_password_session.await_count == 0


@pytest.mark.asyncio
async def test_a_challenge_is_bound_to_its_token_and_purpose(db_session, step):
    owner = snapshot(await password_account(db_session, step.device))
    first = pending(step.redis, owner, token="tok-a")
    second = pending(step.redis, owner, token="tok-b")
    options = await options_for(db_session, first)

    # The challenge of one pending step does not finish another.
    with pytest.raises(MemoryCloudException, match="Passkey not accepted"):
        await finish(db_session, owner, step.device, second, options=options, count=2)
    # Nor does a discoverable sign-in challenge.
    sign_in = await pk.authenticate_options(request(), Response())
    third = pending(step.redis, owner, token="tok-c")
    with pytest.raises(MemoryCloudException, match="Passkey not accepted"):
        await finish(db_session, owner, step.device, third, options=sign_in, count=2)
    assert pk.auth._create_password_session.await_count == 0

    # A second-step challenge is not a sign-in challenge either, even under
    # its own binding sent as the browser cookie.
    binding = keyed("challenge", first, owner.user_id)
    signin = pk.SignIn(
        challenge=options["challenge"],
        credential=step.device.response(options["challenge"], pk._handle(owner), count=2),
    )
    with pytest.raises(MemoryCloudException, match="expired"):
        await pk.authenticate_verify(signin, request(binding), Response(), None, db_session)
    assert pk.auth._create_password_session.await_count == 0


@pytest.mark.asyncio
async def test_a_replayed_challenge_is_refused(db_session, step):
    owner = snapshot(await password_account(db_session, step.device))
    token = pending(step.redis, owner)
    options = await options_for(db_session, token)
    await finish(db_session, owner, step.device, token, options=options, count=2)

    again = pending(step.redis, owner, token=token)
    with pytest.raises(MemoryCloudException, match="Passkey not accepted"):
        await finish(db_session, owner, step.device, again, options=options, count=3)
    assert pk.auth._create_password_session.await_count == 1


@pytest.mark.asyncio
async def test_a_token_completes_once_across_both_factors(db_session, step):
    owner = snapshot(await password_account(db_session, step.device))
    token = pending(step.redis, owner, terms=TERMS)
    options = await options_for(db_session, token)
    # The TOTP route won the race for this token: it took the fingerprint.
    pk.auth._take_pending_fingerprint(token)
    step.redis.setex(f"mfa_pending:{token}", 300, owner.user_id)

    with pytest.raises(MemoryCloudException, match="expired") as denied:
        await finish(db_session, owner, step.device, token, options=options, count=2)

    assert denied.value.status_code == 401
    assert pk.auth._create_password_session.await_count == 0
    # The loser leaves the winner's terms acceptance alone.
    assert step.redis.store[f"mfa_pending_terms:{token}"] == TERMS

    # And once the passkey step completes, the TOTP route finds nothing.
    token = pending(step.redis, owner, token="tok-2")
    await finish(db_session, owner, step.device, token, count=2)
    with pytest.raises(MemoryCloudException, match="expired"):
        pk.auth._pending_user_id(token)


@pytest.mark.asyncio
async def test_the_shared_budget_moves_and_the_passkey_counter_does_not(db_session, step):
    owner = snapshot(await password_account(db_session, step.device))
    user_id = owner.user_id
    token = pending(step.redis, owner)

    with pytest.raises(MemoryCloudException, match="Passkey not accepted"):
        await finish(db_session, owner, step.device, token, count=1)  # stale counter

    assert step.redis.store[f"login_attempts:user:{user_id}"] == 1
    assert not [k for k, _ in step.attempts.calls if k.startswith("webauthn_signin:")]


@pytest.mark.asyncio
async def test_the_fifth_refusal_tells_the_owner_and_the_sixth_is_429(db_session, step):
    owner = snapshot(await password_account(db_session, step.device))
    user_id = owner.user_id
    step.redis.store[f"login_attempts:user:{user_id}"] = MAX - 1
    token = pending(step.redis, owner)

    with pytest.raises(MemoryCloudException, match="Passkey not accepted"):
        await finish(db_session, owner, step.device, token, count=1)

    step.notice.assert_called_once()
    assert step.notice.call_args.kwargs["event"] == SecurityEvent.SECOND_FACTOR_LOCKED
    assert step.notice.call_args.kwargs["user_id"] == user_id

    # Options are refused once the budget is spent ...
    token = pending(step.redis, owner, token="tok-2", terms=TERMS)
    with pytest.raises(HTTPException) as refused:
        await options_for(db_session, token)
    assert refused.value.status_code == 429
    # ... and so is a verify with a challenge issued before: nothing consumed.
    step.redis.store[f"login_attempts:user:{user_id}"] = MAX - 1
    options = await options_for(db_session, token)
    step.redis.store[f"login_attempts:user:{user_id}"] = MAX
    with pytest.raises(HTTPException) as refused:
        await finish(db_session, owner, step.device, token, options=options, count=2)
    assert refused.value.status_code == 429
    assert step_keys(step.redis, token) == {
        f"mfa_pending:{token}",
        f"mfa_pending_cred:{token}",
        f"mfa_pending_terms:{token}",
    }
    assert pk.auth._create_password_session.await_count == 0
    step.notice.assert_called_once()


@pytest.mark.asyncio
async def test_a_superseded_password_is_refused(db_session, step):
    account = await password_account(db_session, step.device)
    owner = snapshot(account)
    token = pending(step.redis, owner)
    account.password_hash = pk.auth.hash_password("changed meanwhile")
    await db_session.commit()
    user_id = owner.user_id

    with pytest.raises(MemoryCloudException, match="Passkey not accepted") as denied:
        await finish(db_session, owner, step.device, token, count=2)

    assert denied.value.status_code == 401
    assert pk.auth._create_password_session.await_count == 0
    await db_session.rollback()
    # Rolled back: the assertion's counter update is not kept.
    assert await stored_sign_count(db_session, user_id) == 1


@pytest.mark.asyncio
async def test_options_refusals(db_session, step, monkeypatch):
    with pytest.raises(MemoryCloudException, match="expired") as denied:
        await options_for(db_session, "never-issued")
    assert denied.value.status_code == 401

    no_key = User(user_id=uuid4().hex, email=f"{uuid4().hex}@example.org", password_hash="h")
    db_session.add(no_key)
    await db_session.commit()
    token = pending(step.redis, no_key)
    with pytest.raises(MemoryCloudException) as conflict:
        await options_for(db_session, token)
    assert conflict.value.status_code == 409

    owner = snapshot(await password_account(db_session, step.device))
    token = pending(step.redis, owner, token="tok-limit")
    for _ in range(5):
        await options_for(db_session, token)
    with pytest.raises(RateLimitError):
        await options_for(db_session, token)
    assert (f"webauthn_mfa_options:{keyed('options', 'tok-limit')}", 300) in step.attempts.calls
    # An unknown token never gets a counter.
    assert not [k for k, _ in step.attempts.calls if k.endswith(keyed("options", "never-issued"))]


@pytest.mark.asyncio
async def test_token_keys_are_keyed_by_a_server_secret(db_session, step, monkeypatch):
    """Redis holds no digest of the token that checks out without the server key."""
    owner = snapshot(await password_account(db_session, step.device))
    token = pending(step.redis, owner, token="tok-keyed")
    first = await options_for(db_session, token)
    rotated = SimpleNamespace(**{**vars(pk.get_settings()), "audit_hmac_key": "another-key"})
    monkeypatch.setattr(pk, "get_settings", lambda: rotated)
    second = await options_for(db_session, token)

    counters = [k for k, _ in step.attempts.calls if k.startswith("webauthn_mfa_options:")]
    assert len(set(counters)) == 2
    challenges = {k: v for k, v in step.attempts.values.items() if k.startswith("webauthn:")}
    bindings = {k.split(":")[1] for k in challenges}
    assert len(bindings) == 2
    assert set(challenges.values()) == {"mfa"}
    assert {k.rsplit(":", 1)[1] for k in challenges} == {first["challenge"], second["challenge"]}
    bare = hashlib.sha256(b"tok-keyed").hexdigest()
    assert not [k for k in step.attempts.values if bare in k]
    # A counter and a binding of one token are not the same value either.
    assert not bindings & {k.split(":", 1)[1] for k in counters}


@pytest.mark.asyncio
async def test_options_per_client_limit(db_session, step, monkeypatch):
    monkeypatch.setattr(pk, "increment_counter", AsyncMock(return_value=61))
    with pytest.raises(RateLimitError):
        await options_for(db_session, "anything")


@pytest.mark.asyncio
async def test_the_session_is_written_while_the_rows_are_locked(
    db_session, async_engine, step, monkeypatch
):
    """A password write or a passkey removal waits for the step to commit."""
    owner = snapshot(await password_account(db_session, step.device))
    token = pending(step.redis, owner)
    sessions = async_sessionmaker(async_engine, expire_on_commit=False)
    seen: list[str] = []

    async def _try_lock(statement):
        async with sessions() as other:
            await other.execute(text("SET LOCAL lock_timeout = '200ms'"))
            try:
                await other.execute(statement)
            except DBAPIError:
                seen.append("waited")
            else:
                seen.append("free")
            finally:
                await other.rollback()

    async def _create(*args, **kwargs):
        await _try_lock(select(User).where(User.user_id == owner.user_id).with_for_update())
        await _try_lock(
            select(WebAuthnCredential)
            .where(WebAuthnCredential.user_id == owner.user_id)
            .with_for_update()
        )
        return "new-session"

    monkeypatch.setattr(pk.auth, "_create_password_session", AsyncMock(side_effect=_create))

    await asyncio.wait_for(finish(db_session, owner, step.device, token, count=2), timeout=20)

    assert seen == ["waited", "waited"]
    await _try_lock(select(User).where(User.user_id == owner.user_id).with_for_update())
    assert seen[-1] == "free"


@pytest.mark.asyncio
async def test_any_failure_after_the_session_deletes_it(db_session, step):
    owner = snapshot(await password_account(db_session, step.device))
    token = pending(step.redis, owner)
    pk.auth._complete_password_sign_in.return_value = False

    with pytest.raises(MemoryCloudException) as unavailable:
        await finish(db_session, owner, step.device, token, count=2)

    assert unavailable.value.status_code == 503
    pk.auth._session_manager.delete_session.assert_called_once_with("new-session")

    token = pending(step.redis, owner, token="tok-2")
    pk.auth._complete_password_sign_in.return_value = True
    pk.note_browser_sign_in.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await finish(db_session, owner, step.device, token, count=3)
    assert pk.auth._session_manager.delete_session.call_count == 2


@pytest.mark.asyncio
async def test_the_real_completion_does_not_wait_on_the_steps_own_locks(
    db_session, async_engine, step, monkeypatch
):
    """The completion stamps ``last_login_at`` in another database session.

    Run for real (session store, sweep, personal workspace, ``last_login_at``)
    against the test database: had the route not committed its row locks
    first, that write would wait on the request's own ``FOR UPDATE``.
    """
    from contextlib import suppress

    import fakeredis

    from auth.session import SessionManager, session_amr

    account = await password_account(db_session, step.device)
    owner = snapshot(account)
    fake = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(
        SessionManager, "_get_or_create_redis_client", staticmethod(lambda _url: fake)
    )
    manager = SessionManager(redis_url="redis://fake:6379")
    monkeypatch.setattr(pk.auth, "_session_manager", manager)
    monkeypatch.setattr(pk.auth, "_create_password_session", _REAL_CREATE)
    monkeypatch.setattr(pk.auth, "_complete_password_sign_in", _REAL_COMPLETE)
    sessions = async_sessionmaker(async_engine, expire_on_commit=False)

    async def _db():
        async with sessions() as db:
            try:
                yield db
                await db.commit()
            except BaseException:
                await db.rollback()
                raise

    monkeypatch.setattr(pk.auth, "get_db", _db)
    token = pending(fake, owner)

    await asyncio.wait_for(finish(db_session, owner, step.device, token, count=2), timeout=30)

    sid = pk.auth._set_session_cookie.call_args.args[1]
    stored = manager.get_session(sid)
    assert stored is not None and session_amr(stored) == "pwd+mfa"
    async with sessions() as db:
        stamped = await db.scalar(select(User.last_login_at).where(User.user_id == owner.user_id))
    assert stamped is not None
    with suppress(Exception):
        await db_session.rollback()
