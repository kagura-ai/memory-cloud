"""Password sign-in under ``REQUIRE_MFA_FOR_PASSWORD`` (#3162).

The plan rows with the mode on, end to end where it matters:

- an account in scope without a second step gets its session (``pwd``), the
  gate holds it, and one ``mfa_enrolment_required`` audit row records that
  the sign-in was held (not written out of scope; a failed insert does not
  fail the sign-in);
- an account in scope whose only factor is a passkey stops at the passkey
  step: the TOTP route refuses that pending token before it takes an attempt
  from the shared budget, and the passkey route completes it as ``pwd+mfa``,
  which the verdict takes as full;
- an email sign-up opens a ``pwd`` session, held at the gate on its first
  request while the account is in scope;
- a session opened with the password alone while the mode was off, on an
  account whose second step is a passkey, must sign in again once the mode is
  on.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from api.main import app
from api.routes import auth as auth_routes
from api.routes import passkeys as pk
from auth.password import hash_password
from auth.session import SESSION_COOKIE_NAME
from auth.sign_in_policy import SignInPlan, session_verdict
from models.auth import AuditLog, User, WebAuthnCredential
from tests.api.test_mfa_passkey_step import finish, pending, snapshot, step  # noqa: F401
from tests.api.test_passkeys import (  # noqa: F401  (fixtures)
    attempts,
    ceremony,
    enrolled,
)
from tests.api.test_session_mfa_gate import (  # noqa: F401
    GATED,
    _answer,
    _replica,
    _verdict,
    manager,
)
from tests.auth._mfa_policy import set_policy
from tests.redis_fake_ops import SessionFakeOps
from utils.exceptions import AuthenticationError, MemoryCloudException

PASSWORD = "Correct-Horse-1!"
SRC_ROOT = Path(__file__).resolve().parents[2] / "src"


class FakeRedis(SessionFakeOps):
    def __init__(self) -> None:
        self.store: dict[str, object] = {}

    def get(self, key: str):
        return self.store.get(key)

    def delete(self, *keys: str) -> int:
        return sum(1 for k in keys if self.store.pop(k, None) is not None)

    def setex(self, key: str, _ttl: int, value) -> None:
        self.store[key] = value

    def incr(self, key: str) -> int:
        self.store[key] = int(self.store.get(key, 0)) + 1  # type: ignore[arg-type]
        return self.store[key]  # type: ignore[return-value]


def _request() -> SimpleNamespace:
    return SimpleNamespace(
        cookies={}, headers={"user-agent": "pytest-ua"}, client=SimpleNamespace(host="198.51.100.9")
    )


@pytest.fixture
def redis(monkeypatch) -> FakeRedis:
    stub = MagicMock()
    stub._redis = FakeRedis()
    monkeypatch.setattr(auth_routes, "_session_manager", stub)
    return stub._redis


@pytest.fixture
def signed_in(monkeypatch, redis):
    """The side effects of a completed sign-in, stubbed."""
    opened = AsyncMock(return_value="sess-1")
    monkeypatch.setattr(auth_routes, "_open_password_session", opened)
    monkeypatch.setattr(auth_routes, "_record_terms_acceptance", AsyncMock())
    monkeypatch.setattr(auth_routes, "note_browser_sign_in", AsyncMock())
    return opened


def _use_db(monkeypatch, db) -> None:
    async def _db():
        yield db
        await db.commit()

    monkeypatch.setattr(auth_routes, "get_db", _db)


async def _account(db, **kw) -> User:
    user = User(
        user_id=uuid4().hex,
        email=f"{uuid4().hex}@example.org",
        password_hash=hash_password(PASSWORD),
        auth_provider="password",
        **kw,
    )
    db.add(user)
    await db.commit()
    return user


async def _login(monkeypatch, user):
    monkeypatch.setattr(auth_routes, "resolve_password_login_user", AsyncMock(return_value=user))
    body = auth_routes.PasswordLoginRequest(login_id=user.email, password=PASSWORD)
    return await auth_routes.password_login(body, _request(), return_to=None)


async def _audit_rows(db, user_id: str) -> list[AuditLog]:
    return list(
        await db.scalars(
            select(AuditLog).where(
                AuditLog.user_id == user_id, AuditLog.action == "mfa_enrolment_required"
            )
        )
    )


# --- the held sign-in and its audit row --------------------------------------------


@pytest.mark.asyncio
async def test_a_held_sign_in_opens_a_pwd_session_and_writes_one_row(
    db_session, monkeypatch, redis, signed_in
):
    set_policy(monkeypatch, "all")
    _use_db(monkeypatch, db_session)
    user = await _account(db_session)

    response = await _login(monkeypatch, user)

    # The body says nothing about the gate: /auth/me is the one source.
    assert json.loads(response.body) == {
        "success": True,
        "mfa_required": False,
        "mfa_session_token": None,
        "redirect_url": auth_routes._safe_redirect_url(None),
    }
    assert signed_in.await_args.kwargs == {"amr": "pwd", "host_profile": "default"}
    rows = await _audit_rows(db_session, user.user_id)
    assert len(rows) == 1
    row = rows[0]
    assert (row.resource, row.user_email, row.ip_address, row.user_agent) == (
        "user:mfa",
        "self-service",
        "198.51.100.9",
        "pytest-ua",
    )
    assert row.user_metadata in (None, {})


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "role"), [("off", "user"), ("admins", "user")])
async def test_no_row_out_of_scope(db_session, monkeypatch, redis, signed_in, mode, role):
    set_policy(monkeypatch, mode)
    _use_db(monkeypatch, db_session)
    user = await _account(db_session, role=role)

    await _login(monkeypatch, user)

    assert signed_in.await_args.kwargs == {"amr": "pwd", "host_profile": "default"}
    assert await _audit_rows(db_session, user.user_id) == []


@pytest.mark.asyncio
async def test_a_failed_insert_does_not_fail_the_sign_in(monkeypatch, redis, signed_in):
    set_policy(monkeypatch, "all")
    monkeypatch.setattr(
        auth_routes,
        "_second_factor_plan",
        AsyncMock(return_value=SignInPlan([], enrolment_required=True)),
    )

    async def _broken_db():
        db = MagicMock()
        db.add.side_effect = RuntimeError("database down")
        yield db

    monkeypatch.setattr(auth_routes, "get_db", _broken_db)
    user = SimpleNamespace(
        id=1,
        user_id="u-1",
        email="p@example.test",
        name="P",
        role="user",
        password_hash=hash_password(PASSWORD),
        totp_enabled=False,
        totp_secret=None,
        mfa_generation=None,
    )
    response = await _login(monkeypatch, user)
    assert response.status_code == 200
    assert signed_in.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [SQLAlchemyError("database down"), RuntimeError("boom")])
async def test_a_failed_policy_read_is_503_and_opens_nothing(monkeypatch, redis, signed_in, error):
    """A failed plan read answers 503 ``AUTH-304``, not ``DB-002`` or a 500.

    No session opens, no pending step is written and the budget is not cleared.
    """
    set_policy(monkeypatch, "all")
    monkeypatch.setattr(auth_routes, "load_account_state", AsyncMock(side_effect=error))

    async def _db():
        yield MagicMock()

    monkeypatch.setattr(auth_routes, "get_db", _db)
    user = SimpleNamespace(
        id=1,
        user_id="u-1",
        email="p@example.test",
        name="P",
        role="user",
        password_hash=hash_password(PASSWORD),
        totp_enabled=False,
        totp_secret=None,
        mfa_generation=None,
    )
    redis.store["login_attempts:sentinel"] = 1

    with pytest.raises(MemoryCloudException) as failed:
        await _login(monkeypatch, user)

    assert (failed.value.status_code, failed.value.error_code) == (503, "AUTH-304")
    assert signed_in.await_count == 0
    assert list(redis.store) == ["login_attempts:sentinel"]


# --- the passkey plan row ---------------------------------------------------------------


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
async def test_a_passkey_only_account_in_scope_stops_at_the_passkey_step(
    db_session, monkeypatch, redis, signed_in
):
    set_policy(monkeypatch, "all")
    _use_db(monkeypatch, db_session)
    user = await _account(db_session)
    db_session.add(_passkey(user.user_id))
    await db_session.commit()

    result = await _login(monkeypatch, user)

    assert isinstance(result, auth_routes.PasswordLoginStep)
    assert result.mfa_methods == ["passkey"]
    signed_in.assert_not_awaited()
    assert await _audit_rows(db_session, user.user_id) == []


@pytest.mark.asyncio
async def test_the_totp_route_refuses_that_token_before_taking_an_attempt(
    db_session, monkeypatch, redis
):
    set_policy(monkeypatch, "all")
    _use_db(monkeypatch, db_session)
    user = await _account(db_session)
    redis.setex("mfa_pending:tok-p", 300, user.user_id)
    reserve = Mock(wraps=auth_routes._reserve_login_attempt)
    monkeypatch.setattr(auth_routes, "_reserve_login_attempt", reserve)

    body = auth_routes.MfaVerifyRequest(mfa_session_token="tok-p", totp_code="123456")
    with pytest.raises(AuthenticationError, match="MFA not configured"):
        await auth_routes.mfa_verify(body, _request(), return_to=None)

    reserve.assert_not_called()
    assert not [k for k in redis.store if k.startswith("login_attempts:")]
    # The pending step is still there for the passkey route.
    assert redis.store["mfa_pending:tok-p"] == user.user_id


@pytest.mark.asyncio
async def test_the_passkey_route_completes_it_as_pwd_mfa_which_is_full(
    db_session,
    step,  # noqa: F811
    monkeypatch,
):
    owner = await enrolled(db_session, step.device)
    owner.password_hash = pk.auth.hash_password("correct horse")
    await db_session.commit()
    account = snapshot(owner)
    token = pending(step.redis, account)

    await finish(db_session, account, step.device, token, count=2)

    create = pk.auth._create_password_session
    assert create.await_args.kwargs == {
        "amr": "pwd+mfa",
        "host_profile": "default",
        "db": db_session,
    }
    set_policy(monkeypatch, "all")
    verdict = await session_verdict({"user_id": account.user_id, "amr": "pwd+mfa"}, db_session)
    assert verdict.verdict == "full" and verdict.in_scope is True


# --- email sign-up -------------------------------------------------------------------


def test_email_sign_up_opens_a_pwd_session():
    tree = ast.parse((SRC_ROOT / "api/routes/email_signup.py").read_text(encoding="utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "_create_password_session"
    ]
    assert len(calls) == 1
    (amr,) = [kw.value for kw in calls[0].keywords if kw.arg == "amr"]
    assert isinstance(amr, ast.Constant) and amr.value == "pwd"


@pytest.mark.asyncio
async def test_an_email_sign_up_session_is_held_on_its_first_request(
    db_session,
    monkeypatch,
    manager,  # noqa: F811
):
    """Design 6.8 adds no code for it: the ``pwd`` session meets the gate."""
    set_policy(monkeypatch, "all")
    user = await _account(db_session, email_verified_at=None)
    identity = {"sub": user.user_id, "user_id": user.user_id, "email": user.email, "role": "user"}

    async def _verdict(identity, db=None):
        return await session_verdict(identity, db_session)

    monkeypatch.setattr("auth.sign_in_policy.session_verdict", _verdict)
    replica, seen = _replica(manager)
    client = TestClient(replica)
    client.cookies.set(SESSION_COOKIE_NAME, manager.create_session(identity, amr="pwd"))
    client.get("/probe")
    assert seen[0]["user"] == "unset" and seen[0]["gate"] == "enrol"


# --- the password-only session that exists at switch-on -----------------------------------


@pytest.mark.asyncio
async def test_a_password_only_session_on_a_passkey_account_signs_in_again_at_switch_on(
    db_session,
    monkeypatch,
    redis,
    signed_in,
):
    set_policy(monkeypatch, "off")
    _use_db(monkeypatch, db_session)
    user = await _account(db_session)
    db_session.add(_passkey(user.user_id))
    await db_session.commit()

    # With the mode off a password sign-in asks for no second step here.
    response = await _login(monkeypatch, user)
    assert json.loads(response.body)["mfa_required"] is False
    assert signed_in.await_args.kwargs == {"amr": "pwd", "host_profile": "default"}

    set_policy(monkeypatch, "all")
    identity = {"sub": user.user_id, "user_id": user.user_id, "amr": "pwd", "role": "user"}
    assert (await session_verdict(identity, db_session)).verdict == "reauth"


def test_the_switch_on_answer_off_the_allow_list_is_auth_313(monkeypatch, manager):  # noqa: F811
    _verdict(monkeypatch, "reauth")
    client = TestClient(app, raise_server_exceptions=False)
    client.cookies.set(SESSION_COOKIE_NAME, manager.create_session(GATED, amr="pwd"))
    assert _answer(client.get("/api/v1/agents")) == (401, "AUTH-313")
    assert _answer(client.get("/api/v1/auth/me")) == (401, "AUTH-313")
