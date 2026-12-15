"""Sign-in rows written by the sign-in routes, and their readers (#3164).

Each method writes one ``sign_in_succeeded`` row on success and one
coalesced ``sign_in_failed`` row per window on failure; the attempt that
spends a budget writes one ``sign_in_locked`` row. Covered here: password
(known account and unknown identifier), TOTP and recovery code, Google and
GitHub (the ``/login`` answers), device flow, email sign-up completion and
OAuth token issuance. Then the readers: ``GET /me/sign-ins`` (own rows only,
30 days, paged, session only) and the admin read's ``sign_in`` category.
The passkey methods are in ``test_sign_in_records_passkey.py``.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pyotp
import pytest
from fastapi import BackgroundTasks, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import delete, insert

from api.main import app
from api.routes import auth as auth_routes
from api.routes import email_signup as signup_routes
from api.routes import oauth as oauth_routes
from auth.dependencies import require_session_auth
from auth.oauth2_server import save_token
from auth.password import hash_password
from auth.roles import Role
from auth.sign_in_policy import SignInPlan
from db.base import get_db
from models.auth import AuditLog
from services import sign_in_records as sir
from services.audit_log_catalog import (
    OAUTH_TOKEN_ISSUED_ACTION,
    SIGN_IN_FAILED_ACTION,
    SIGN_IN_LOCKED_ACTION,
    SIGN_IN_SUCCEEDED_ACTION,
)
from services.email_signup_service import CreatedEmailAccount
from tests.api._sign_in_plan import totp_only_plan
from tests.api.test_admin_audit_logs_db import World, world  # noqa: F401  (fixture)
from tests.api.test_linked_provider_session import (  # noqa: F401  (fixtures)
    OWNER_ID,
    github_idp,
    google_idp,
    manager,
    signed_in_path,
)
from tests.api.test_linked_provider_session import _callback as _provider_callback
from tests.redis_fake_ops import SessionFakeOps
from utils.datetime import utcnow
from utils.exceptions import (
    AuthenticationError,
    InvalidCredentialsError,
    PasswordLinkInvalidError,
)

PASSWORD = "Correct-Horse-1!"
SECRET = pyotp.random_base32()
MAX = auth_routes._MAX_LOGIN_ATTEMPTS
IP = "198.51.100.9"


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
        cookies={}, headers={"user-agent": "pytest"}, client=SimpleNamespace(host=IP)
    )


def _user(**kw) -> SimpleNamespace:
    base = {
        "id": 1,
        "user_id": "u-signin",
        "email": "person@example.test",
        "name": "Person",
        "role": "user",
        "password_hash": hash_password(PASSWORD),
        "totp_enabled": False,
        "totp_secret": None,
    }
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture
def redis(monkeypatch) -> FakeRedis:
    session_manager = MagicMock()
    session_manager._redis = FakeRedis()
    monkeypatch.setattr(auth_routes, "_session_manager", session_manager)
    return session_manager._redis


@pytest.fixture
def login(monkeypatch, redis):
    """``password_login`` / ``mfa_verify`` with the account lookup and session stubbed."""
    lookup = MagicMock()
    db = MagicMock()
    db.execute = AsyncMock(return_value=lookup)

    async def _fake_db():
        yield db

    resolver = AsyncMock(return_value=None)
    monkeypatch.setattr(auth_routes, "get_db", _fake_db)
    monkeypatch.setattr(auth_routes, "resolve_password_login_user", resolver)
    monkeypatch.setattr(auth_routes, "_second_factor_plan", AsyncMock(return_value=SignInPlan([])))
    monkeypatch.setattr(auth_routes, "_open_password_session", AsyncMock(return_value="sess-1"))
    monkeypatch.setattr(auth_routes, "_record_terms_acceptance", AsyncMock())
    monkeypatch.setattr(auth_routes, "_record_enrolment_required", AsyncMock())
    monkeypatch.setattr(auth_routes, "note_browser_sign_in", AsyncMock())
    monkeypatch.setattr(auth_routes, "spawn_security_notification", MagicMock())
    monkeypatch.setattr(auth_routes, "get_encryptor", lambda: MagicMock(decrypt=lambda _: SECRET))

    def account(**kw):
        user = _user(**kw)
        resolver.return_value = user
        lookup.scalar_one_or_none.return_value = user
        return user

    return SimpleNamespace(account=account, resolver=resolver)


async def _password(login_id: str = "person@example.test", password: str = PASSWORD):
    body = auth_routes.PasswordLoginRequest(login_id=login_id, password=password)
    return await auth_routes.password_login(body, _request(), return_to=None)


async def _code(token: str, code: str):
    body = auth_routes.MfaVerifyRequest(mfa_session_token=token, totp_code=code)
    return await auth_routes.mfa_verify(body, _request(), return_to=None)


# --- password ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_password_success_writes_one_row(login, sign_in_sink):
    login.account()
    await _password()

    (row,) = sign_in_sink.rows
    assert (row.action, row.user_id, row.user_metadata) == (
        SIGN_IN_SUCCEEDED_ACTION,
        "u-signin",
        {"method": "password"},
    )
    assert (row.ip_address, row.user_agent) == (IP, "pytest")
    assert row.user_email == sir.SELF_SERVICE_EMAIL


@pytest.mark.asyncio
async def test_a_held_password_sign_in_is_a_success_marked_held(login, sign_in_sink, monkeypatch):
    login.account()
    monkeypatch.setattr(
        auth_routes,
        "_second_factor_plan",
        AsyncMock(return_value=SignInPlan([], enrolment_required=True)),
    )
    await _password()

    auth_routes._record_enrolment_required.assert_awaited_once()
    (row,) = sign_in_sink.rows
    assert row.user_metadata == {"method": "password", "held": True}


@pytest.mark.asyncio
async def test_wrong_passwords_coalesce_and_the_spending_one_locks(login, sign_in_sink):
    login.account()
    for _ in range(MAX):
        with pytest.raises(InvalidCredentialsError):
            await _password(password="wrong")
    with pytest.raises(HTTPException) as refused:
        await _password(password="wrong")
    assert refused.value.status_code == 429

    (failed,) = sign_in_sink.of(SIGN_IN_FAILED_ACTION)
    assert failed.user_id == "u-signin"
    assert failed.user_metadata["count"] == MAX
    assert failed.user_metadata["reason"] == "invalid_credentials"
    (locked,) = sign_in_sink.of(SIGN_IN_LOCKED_ACTION)
    assert locked.user_id == "u-signin"
    assert locked.user_metadata == {"method": "password"}


@pytest.mark.asyncio
async def test_an_unknown_identifier_is_recorded_by_keyed_hash(login, sign_in_sink):
    for _ in range(MAX):
        with pytest.raises(InvalidCredentialsError):
            await _password(login_id="Nobody@Example.test", password="x")

    failed, locked = sign_in_sink.rows
    assert (failed.action, locked.action) == (SIGN_IN_FAILED_ACTION, SIGN_IN_LOCKED_ACTION)
    for row in (failed, locked):
        assert row.user_id == sir.ANONYMOUS_ACTOR
        assert row.new_value_hash == sir.identifier_hash("nobody@example.test")
        assert "nobody" not in repr((row.resource, row.user_metadata, row.user_email)).lower()
    assert failed.user_metadata["count"] == MAX


@pytest.mark.asyncio
async def test_a_superseded_password_is_a_failure(login, sign_in_sink, monkeypatch):
    login.account()
    monkeypatch.setattr(
        auth_routes, "_open_password_session", AsyncMock(side_effect=InvalidCredentialsError())
    )
    with pytest.raises(InvalidCredentialsError):
        await _password()

    (row,) = sign_in_sink.rows
    assert row.action == SIGN_IN_FAILED_ACTION
    assert row.user_metadata["reason"] == "password_changed"


@pytest.mark.asyncio
async def test_a_failed_record_does_not_fail_the_sign_in(login, sign_in_sink, monkeypatch):
    async def boom(_row):
        raise RuntimeError("database down")

    monkeypatch.setattr(sir, "_insert", boom)
    login.account()
    response = await _password()
    assert response.status_code == 200


# --- second factor -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_totp_success_and_failures(login, sign_in_sink, monkeypatch):
    login.account(totp_enabled=True, totp_secret="enc")
    monkeypatch.setattr(auth_routes, "_second_factor_plan", totp_only_plan)

    # The step itself writes no row: it is not a sign-in yet.
    token = (await _password()).mfa_session_token
    assert sign_in_sink.rows == []
    with pytest.raises(AuthenticationError):
        await _code(token, "12345")
    token = (await _password()).mfa_session_token
    await _code(token, pyotp.TOTP(SECRET).now())

    failed, succeeded = sign_in_sink.rows
    assert failed.action == SIGN_IN_FAILED_ACTION
    assert failed.user_metadata["method"] == "password_totp"
    assert failed.user_metadata["reason"] == "invalid_code"
    assert succeeded.action == SIGN_IN_SUCCEEDED_ACTION
    assert succeeded.user_metadata == {"method": "password_totp"}


@pytest.mark.asyncio
async def test_the_code_that_spends_the_budget_locks(login, sign_in_sink, monkeypatch):
    login.account(totp_enabled=True, totp_secret="enc")
    monkeypatch.setattr(auth_routes, "_second_factor_plan", totp_only_plan)
    for _ in range(MAX):
        token = (await _password()).mfa_session_token
        with pytest.raises(AuthenticationError):
            await _code(token, "12345")

    (failed,) = sign_in_sink.of(SIGN_IN_FAILED_ACTION)
    assert failed.user_metadata["count"] == MAX
    (locked,) = sign_in_sink.of(SIGN_IN_LOCKED_ACTION)
    assert locked.user_metadata == {"method": "password_totp"}


@pytest.mark.asyncio
async def test_a_refused_recovery_code_is_its_own_method(login, sign_in_sink, monkeypatch):
    login.account(totp_enabled=True, totp_secret="enc")
    monkeypatch.setattr(auth_routes, "_second_factor_plan", totp_only_plan)
    monkeypatch.setattr(auth_routes, "claim_login_code", AsyncMock(return_value=None))

    token = (await _password()).mfa_session_token
    with pytest.raises(AuthenticationError):
        await _code(token, "abcd0123-abcd0123-abcd0123-abcd0123")

    (row,) = sign_in_sink.rows
    assert row.user_metadata["method"] == "password_recovery_code"
    assert "abcd" not in repr(row.user_metadata)


# --- Google / GitHub ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("location", "reason"),
    [
        (
            "http://localhost:3000/login?cancelled=1&provider=google&reason=access_denied",
            "cancelled",
        ),
        ("http://localhost:3000/login?error=oauth_expired&provider=github", "oauth_expired"),
        ("http://localhost:3000/login?error=email_in_use&link_hint=true", "email_in_use"),
        ("http://localhost:3000/login?error=something_new", "other"),
        ("http://localhost:3000/dashboard", None),
        ("http://localhost:3000/profile?error=refresh_state_expired", None),
        ("http://localhost:3000/signup-blocked?provider=google", None),
    ],
)
def test_the_failure_a_callback_answer_shows(location, reason):
    response = SimpleNamespace(headers={"location": location})
    assert auth_routes._provider_refusal_reason(response) == reason


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["google", "github"])
async def test_a_cancelled_provider_sign_in_writes_an_anonymous_failure(provider, sign_in_sink):
    callback = getattr(auth_routes, f"{provider}_callback")
    for _ in range(3):
        await callback(
            request=_request(), code=None, state="s", error="access_denied", error_description=None
        )
    await callback(request=_request(), code=None, state=None, error=None, error_description=None)

    cancelled, failed = sign_in_sink.rows
    assert cancelled.user_id == sir.ANONYMOUS_ACTOR
    assert cancelled.user_metadata["method"] == provider
    assert (cancelled.user_metadata["reason"], cancelled.user_metadata["count"]) == (
        "cancelled",
        3,
    )
    assert failed.user_metadata["reason"] == "oauth_failed"


def _provider_harness(request, provider: str):
    """The callback harness of ``test_linked_provider_session``, the IdP stubbed."""
    request.getfixturevalue(f"{provider}_idp")
    return request.getfixturevalue("manager"), request.getfixturevalue("signed_in_path")


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["google", "github"])
async def test_a_provider_sign_in_writes_the_owning_accounts_success(
    provider, request, sign_in_sink
):
    # The identity belongs to another account (#517): the row is the owner's,
    # not the provider's sub.
    _provider_harness(request, provider)

    response = await _provider_callback(provider)

    assert response.status_code == 303
    (row,) = sign_in_sink.rows
    assert (row.action, row.user_id, row.user_metadata) == (
        SIGN_IN_SUCCEEDED_ACTION,
        OWNER_ID,
        {"method": provider},
    )
    assert row.user_agent == "pytest"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["google", "github"])
async def test_add_another_account_marks_the_added_account(
    provider, request, sign_in_sink, monkeypatch
):
    # "Add another account" (#1488): the browser's session belongs to someone
    # else; the row names the account that joined it.
    idp_manager, _ = _provider_harness(request, provider)
    monkeypatch.setattr(
        auth_routes,
        "_take_add_account_intent",
        lambda _state, _req: auth_routes.AddAccountIntent("add", "sess-A"),
    )
    idp_manager.add_account.return_value = True

    await _provider_callback(provider)

    (row,) = sign_in_sink.rows
    assert row.user_id == OWNER_ID
    assert row.user_metadata == {"method": provider, "added_to_session": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["google", "github"])
async def test_a_refused_provider_sign_in_writes_no_success(provider, request, sign_in_sink):
    _, path = _provider_harness(request, provider)
    path.owning.return_value = None  # provider_unlinked

    await _provider_callback(provider)

    (row,) = sign_in_sink.rows
    assert row.action == SIGN_IN_FAILED_ACTION
    assert row.user_metadata["reason"] == "provider_unlinked"


def test_the_callback_routes_keep_their_query_parameters():
    # The wrapper keeps the endpoint's signature for FastAPI (``functools.wraps``).
    for router in (auth_routes.google_router, auth_routes.github_router):
        (route,) = [r for r in router.routes if r.path.endswith("/callback")]
        assert sorted(p.name for p in route.dependant.query_params) == [
            "code",
            "error",
            "error_description",
            "state",
        ]


# --- device flow -------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "action", "metadata"),
    [
        (
            ("approved", "u-dev", "client-1"),
            SIGN_IN_SUCCEEDED_ACTION,
            {"method": "device_flow", "client_id": "client-1"},
        ),
        (("denied", None, "client-1"), SIGN_IN_FAILED_ACTION, None),
        (HTTPException(status_code=404, detail="Invalid user code"), SIGN_IN_FAILED_ACTION, None),
    ],
)
async def test_device_confirmation_rows(outcome, action, metadata, sign_in_sink, monkeypatch):
    monkeypatch.setattr(
        oauth_routes, "_get_user_from_session", lambda _r: {"user_id": "u-dev", "session_id": "s"}
    )
    run = (
        AsyncMock(side_effect=outcome)
        if isinstance(outcome, Exception)
        else AsyncMock(return_value=outcome)
    )
    monkeypatch.setattr(oauth_routes, "_run_sync", run)
    monkeypatch.setattr(oauth_routes, "schedule_security_notification", MagicMock())
    body = oauth_routes.DeviceConfirmRequest(
        user_code="ABCD1234", approve=outcome != ("denied", None, "client-1")
    )

    if isinstance(outcome, Exception):
        with pytest.raises(HTTPException):
            await oauth_routes.device_confirm(_request(), body, BackgroundTasks())
    else:
        await oauth_routes.device_confirm(_request(), body, BackgroundTasks())

    (row,) = sign_in_sink.rows
    assert row.action == action
    assert row.user_id == "u-dev"
    if metadata is not None:
        assert row.user_metadata == metadata
    else:
        assert row.user_metadata["reason"] in {"denied", "invalid_user_code"}
        assert "ABCD" not in repr(row.user_metadata)


# --- email sign-up -----------------------------------------------------------------------


@pytest.fixture
def signup(monkeypatch):
    monkeypatch.setattr(signup_routes, "_link_attempt", AsyncMock())
    service = MagicMock()
    monkeypatch.setattr(signup_routes, "EmailSignupService", MagicMock(return_value=service))
    monkeypatch.setattr(signup_routes, "ensure_first_workspace", AsyncMock())
    monkeypatch.setattr(signup_routes, "note_browser_sign_in", AsyncMock())
    monkeypatch.setattr(
        signup_routes.auth_module, "_create_password_session", AsyncMock(return_value="s")
    )
    monkeypatch.setattr(signup_routes.auth_module, "_set_session_cookie", MagicMock())
    return service


def _complete():
    return signup_routes.complete_email_signup(
        signup_routes.EmailSignupCompleteBody(token="t", new_password="pw"),
        _request(),
        db=MagicMock(),
    )


@pytest.mark.asyncio
async def test_email_signup_completion_writes_a_success(signup, sign_in_sink):
    signup.complete = AsyncMock(
        return_value=CreatedEmailAccount(
            user_id="email:new",
            email="a@example.test",
            name="A",
            role=Role.USER,
            admission="open_registration",
        )
    )
    await _complete()

    (row,) = sign_in_sink.rows
    assert (row.action, row.user_id, row.user_metadata) == (
        SIGN_IN_SUCCEEDED_ACTION,
        "email:new",
        {"method": "email_signup"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("verdict", "held"), [("enrol", True), ("full", False)])
async def test_a_sign_up_held_at_the_set_up_page_is_marked_held(
    signup, sign_in_sink, monkeypatch, verdict, held
):
    # REQUIRE_MFA_FOR_PASSWORD covering the new account: its password session
    # is held at the set-up page, as a held password sign-in is.
    signup.complete = AsyncMock(
        return_value=CreatedEmailAccount(
            user_id="email:held",
            email="h@example.test",
            name="H",
            role=Role.USER,
            admission="open_registration",
        )
    )
    judged = AsyncMock(return_value=SimpleNamespace(verdict=verdict))
    monkeypatch.setattr(signup_routes, "session_verdict", judged)

    await _complete()

    (row,) = sign_in_sink.rows
    assert row.user_metadata.get("held", False) is held
    identity = judged.await_args.args[0]
    assert identity == {"user_id": "email:held", "role": "user", "amr": "pwd"}


@pytest.mark.asyncio
async def test_a_sign_up_is_judged_by_the_real_policy(signup, sign_in_sink, monkeypatch):
    from auth import sign_in_policy

    signup.complete = AsyncMock(
        return_value=CreatedEmailAccount(
            user_id="email:all",
            email="all@example.test",
            name="All",
            role=Role.USER,
            admission="open_registration",
        )
    )
    monkeypatch.setattr(sign_in_policy, "enforcement_mode", lambda: "all")
    state = sign_in_policy.AccountState(
        has_password=True, has_totp=False, role="user", has_passkey=False
    )
    monkeypatch.setattr(sign_in_policy, "_read_account_state", AsyncMock(return_value=state))

    await _complete()

    (row,) = sign_in_sink.rows
    assert row.user_metadata == {"method": "email_signup", "held": True}


@pytest.mark.asyncio
async def test_a_dead_sign_up_link_writes_an_anonymous_failure(signup, sign_in_sink):
    signup.complete = AsyncMock(side_effect=PasswordLinkInvalidError())
    with pytest.raises(PasswordLinkInvalidError):
        await _complete()

    (row,) = sign_in_sink.rows
    assert row.user_id == sir.ANONYMOUS_ACTOR
    assert row.user_metadata["reason"] == "invalid_link"


# --- OAuth token issuance ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("grant_type", "stored"),
    [
        ("authorization_code", "authorization_code"),
        ("refresh_token", "refresh_token"),
        ("urn:ietf:params:oauth:grant-type:device_code", "device_code"),
    ],
)
def test_token_issuance_adds_its_row_to_the_token_transaction(grant_type, stored, monkeypatch):
    from auth import oauth2_server

    monkeypatch.setattr(oauth2_server, "issuance_storage_mode", lambda _s: "hashed")
    session = MagicMock()
    starlette = SimpleNamespace(client=SimpleNamespace(host=IP), headers={"user-agent": "cli"})
    request = SimpleNamespace(
        client=SimpleNamespace(client_id="client-9"),
        user=SimpleNamespace(user_id="u-tok"),
        _request=starlette,
    )
    save_token(
        {"access_token": "at-secret", "refresh_token": "rt-secret", "expires_in": 3600},
        request,
        session,
        grant_type=grant_type,
    )

    added = [call.args[0] for call in session.add.call_args_list]
    (row,) = [obj for obj in added if isinstance(obj, AuditLog)]
    assert row.action == OAUTH_TOKEN_ISSUED_ACTION
    assert row.user_id == "u-tok"
    assert row.user_metadata == {"client_id": "client-9", "grant_type": stored}
    assert (row.ip_address, row.user_agent) == (IP, "cli")
    assert "secret" not in repr((row.user_metadata, row.resource))
    session.commit.assert_called_once()


# --- readers -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_owner_reads_only_their_own_recent_sign_ins(async_engine):
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    maker = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    me, other = f"u-{uuid4().hex}", f"u-{uuid4().hex}"
    now = utcnow().replace(tzinfo=None)

    def row(user_id, action, metadata, created_at=now, ua="agent"):
        return {
            "user_id": user_id,
            "user_email": sir.SELF_SERVICE_EMAIL,
            "action": action,
            "resource": "sign_in:password",
            "user_metadata": metadata,
            "ip_address": IP,
            "user_agent": ua,
            "new_value_hash": "f" * 64,
            "created_at": created_at,
        }

    rows = [
        row(
            me,
            SIGN_IN_FAILED_ACTION,
            {
                "method": "password",
                "reason": "invalid_credentials",
                "count": 3,
                "last_at": "2026-12-15T00:00:00Z",
            },
        ),
        row(me, SIGN_IN_SUCCEEDED_ACTION, {"method": "password", "held": True}, ua="x" * 900),
        row(me, OAUTH_TOKEN_ISSUED_ACTION, {"client_id": "c", "grant_type": "refresh_token"}),
        row(
            me, SIGN_IN_SUCCEEDED_ACTION, {"method": "google"}, created_at=now - timedelta(days=31)
        ),
        row(other, SIGN_IN_SUCCEEDED_ACTION, {"method": "github"}),
        row(me, "password_changed", None),
    ]
    async with maker() as db:
        ids = list(
            (await db.execute(insert(AuditLog).values(rows).returning(AuditLog.id))).scalars()
        )
        await db.commit()

    async def _db():
        async with maker() as db:
            yield db

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[require_session_auth] = lambda: {"user_id": me}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            first = await client.get("/api/v1/me/sign-ins", params={"limit": 1})
            second = await client.get(
                "/api/v1/me/sign-ins",
                params={"limit": 1, "before_id": first.json()["next_before_id"]},
            )
    finally:
        app.dependency_overrides.clear()
        async with maker() as db:
            await db.execute(delete(AuditLog).where(AuditLog.id.in_(ids)))
            await db.commit()

    assert first.status_code == 200, first.text
    (newest,) = first.json()["entries"]
    assert newest["outcome"] == "succeeded"
    assert newest["held"] is True
    assert newest["method"] == "password"
    assert len(newest["user_agent"]) == sir.USER_AGENT_MAX_CHARS
    assert newest["ip_address"] == IP
    (older,) = second.json()["entries"]
    assert older["outcome"] == "failed"
    assert (older["reason"], older["count"]) == ("invalid_credentials", 3)
    assert second.json()["next_before_id"] is None
    for body in (first.text, second.text):
        assert "f" * 64 not in body
        assert "github" not in body and "google" not in body and "refresh_token" not in body


def test_the_owner_list_needs_a_browser_session():
    response = TestClient(app).get("/api/v1/me/sign-ins")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_the_admin_read_answers_the_sign_in_category(world: World):  # noqa: F811
    ids = [
        await world.seed(
            SIGN_IN_FAILED_ACTION,
            user_id=sir.ANONYMOUS_ACTOR,
            user_email=sir.SELF_SERVICE_EMAIL,
            resource="sign_in:password",
            new_value_hash="a" * 64,
            user_metadata={"method": "password", "reason": "invalid_credentials", "count": 2},
        ),
        await world.seed(
            OAUTH_TOKEN_ISSUED_ACTION,
            user_id="u-1",
            user_email=sir.SELF_SERVICE_EMAIL,
            resource="oauth_client:c",
            user_metadata={"client_id": "c", "grant_type": "authorization_code"},
        ),
    ]
    response = await world.get(params={"category": "sign_in"})

    assert response.status_code == 200, response.text
    entries = {e["id"]: e for e in response.json()["entries"]}
    assert set(ids) <= set(entries)
    failed = entries[ids[0]]
    assert failed["category"] == "sign_in"
    assert failed["metadata"] == {"method": "password", "reason": "invalid_credentials", "count": 2}
    assert failed["new_value"] is None
    assert "a" * 64 not in response.text
    assert entries[ids[1]]["metadata"] == {"client_id": "c", "grant_type": "authorization_code"}


def test_a_failed_issuance_row_does_not_fail_the_token():
    """The row's savepoint rolls back alone; the token is committed (#3164)."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from models.auth import OAuth2Client, OAuth2Token, OAuthTokenStorage, User

    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    # No audit_logs table: the row's INSERT fails.
    for model in (User, OAuth2Client, OAuth2Token, OAuthTokenStorage):
        model.__table__.create(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as db:
        db.add(OAuthTokenStorage(id=1, mode="hashed"))
        db.commit()
    request = SimpleNamespace(
        client=SimpleNamespace(client_id="client-9"), user=SimpleNamespace(user_id="u-tok")
    )
    with factory() as db:
        save_token(
            {"access_token": "at", "refresh_token": "rt", "expires_in": 60},
            request,
            db,
            grant_type="authorization_code",
        )
    with factory() as db:
        assert db.query(OAuth2Token).filter_by(user_id="u-tok").count() == 1


# --- rejected credentials (AUDIT_REJECTED_CREDENTIALS) -------------------------------------


@pytest.fixture
def rejections_on(monkeypatch):
    from config.settings import get_settings

    monkeypatch.setattr(get_settings(), "audit_rejected_credentials", True)


def _rest_request() -> SimpleNamespace:
    return SimpleNamespace(
        headers={"user-agent": "pytest"},
        client=SimpleNamespace(host=IP),
        method="GET",
        url=SimpleNamespace(path="/api/v1/x"),
        cookies={},
        state=SimpleNamespace(),
    )


def _no_key(monkeypatch):
    from auth import api_keys

    monkeypatch.setattr(api_keys.APIKeyManager, "verify_key", AsyncMock(return_value=None))


@pytest.mark.asyncio
async def test_a_rejected_api_key_on_the_key_only_routes(rejections_on, sign_in_sink, monkeypatch):
    from auth import dependencies

    _no_key(monkeypatch)
    with pytest.raises(HTTPException) as info:
        await dependencies.verify_api_key_user(
            _rest_request(), api_key="kagura_wrong_key_123", db=MagicMock()
        )
    assert info.value.status_code == 401

    (row,) = sign_in_sink.rows
    assert row.action == "credential_rejected"
    assert row.user_metadata["method"] == "api_key"
    assert row.user_metadata["surface"] == "rest"
    assert row.new_value_hash == sir.credential_hash("kagura_wrong_key_123")
    assert row.ip_address == IP


@pytest.mark.asyncio
async def test_a_missing_api_key_is_not_a_rejected_credential(
    rejections_on, sign_in_sink, monkeypatch
):
    from auth import dependencies

    with pytest.raises(HTTPException):
        await dependencies.verify_api_key_user(_rest_request(), api_key=None, db=MagicMock())
    assert sign_in_sink.rows == []


@pytest.mark.asyncio
async def test_rejected_credentials_on_the_key_or_session_routes(
    rejections_on, sign_in_sink, monkeypatch
):
    from auth import dependencies

    _no_key(monkeypatch)
    monkeypatch.setattr(dependencies, "verify_oauth_bearer_token", AsyncMock(return_value=None))
    bearer = "b" * 43
    assert dependencies.is_oauth_bearer_token(bearer)

    for credential in (bearer, "kagura_wrong_key_456"):
        with pytest.raises(HTTPException) as info:
            await dependencies.get_user_from_api_key_or_session(
                _rest_request(), api_key=credential, db=MagicMock()
            )
        assert info.value.status_code == 401

    oauth, key = sign_in_sink.rows
    assert (oauth.user_metadata["method"], oauth.resource) == (
        "oauth_bearer",
        "credential:oauth_bearer",
    )
    assert oauth.new_value_hash == sir.credential_hash(bearer)
    assert (key.user_metadata["method"], key.user_metadata["surface"]) == ("api_key", "rest")


@pytest.mark.asyncio
async def test_rejected_credentials_stay_unrecorded_when_off(sign_in_sink, monkeypatch):
    from auth import dependencies

    _no_key(monkeypatch)
    with pytest.raises(HTTPException):
        await dependencies.verify_api_key_user(
            _rest_request(), api_key="kagura_wrong", db=MagicMock()
        )
    assert sign_in_sink.rows == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token", "kind"), [("kagura_bad_mcp_key", "api_key"), ("m" * 43, "oauth_bearer")]
)
async def test_a_rejected_mcp_credential(rejections_on, sign_in_sink, monkeypatch, token, kind):
    from mcp_server import auth as mcp_auth

    monkeypatch.setattr(mcp_auth, "_verify_api_key", AsyncMock(return_value=None))
    monkeypatch.setattr(mcp_auth, "_verify_oauth2_token", AsyncMock(return_value=None))

    with pytest.raises(mcp_auth.InvalidTokenError):
        await mcp_auth.authenticate_mcp_request(f"Bearer {token}", None)

    (row,) = sign_in_sink.rows
    assert row.user_metadata["method"] == kind
    assert row.user_metadata["surface"] == "mcp"
    assert row.new_value_hash == sir.credential_hash(token)
    assert (row.ip_address, row.user_agent) == (None, None)
