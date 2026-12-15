"""``PASSWORD_LOGIN_ENABLED=false`` (#3162).

- The password paths answer 403 ``AUTH-312`` before any lookup, password
  check or attempt budget: ``POST /auth/login``, both second steps of a
  password sign-in (TOTP and passkey), the emailed reset and set-up links and
  the request for a set-up link.
- Email sign-up is off with it in all three readers (the routes, the
  system-info feature and the invitation preview).
- ``GET /auth/config`` and ``/system/info`` publish the switch.
- A session opened with a password ends (verdict rows 0a to 0c); passkey and
  provider sessions stay.
- Changing or removing a password from a session stays available.
- Security notices stop pointing at "Forgot password?".
- One startup line counts who is left without a way in.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest
import structlog
from fastapi.testclient import TestClient

import api.main as api_main
import config.settings as config_settings
from api.main import app
from api.routes import auth as auth_routes
from api.routes import password as password_routes
from auth import sign_in_policy
from auth.session import SESSION_COOKIE_NAME, SessionManager
from auth.sign_in_policy import PasswordOffCounts, require_password_login
from services import audit_envelope, sign_in_records
from services.audit_log_catalog import SIGN_IN_FAILED_ACTION
from services.security_notification_service import (
    SecurityEvent,
    SecurityOccurrence,
    render_security_notification,
)
from tests.api.test_session_mfa_gate import GATED, _replica
from tests.auth._mfa_policy import (
    FakePolicyDb,
    no_policy_db,
    patch_state,
    set_password_login,
    set_policy,
    set_providers,
    state,
)
from tests.auth.test_session_container import FakeRedis


@pytest.fixture
def manager(monkeypatch) -> SessionManager:
    fake = FakeRedis()
    monkeypatch.setattr(
        SessionManager, "_get_or_create_redis_client", staticmethod(lambda _url: fake)
    )
    mgr = SessionManager(redis_url="redis://fake:6379")
    monkeypatch.setattr(api_main, "_session_middleware_manager", mgr)
    monkeypatch.setattr(auth_routes, "_session_manager", mgr)
    return mgr


@pytest.fixture
def switch_off(monkeypatch):
    set_policy(monkeypatch, "off")
    set_password_login(monkeypatch, False)


def _answer(response: Any) -> tuple[int, str | None]:
    try:
        body = response.json()
    except ValueError:
        body = None
    return response.status_code, body.get("error") if isinstance(body, dict) else None


# --- the password paths -------------------------------------------------------------

_TOKEN = "t" * 43
REFUSED: list[tuple[str, str, dict[str, Any]]] = [
    ("POST", "/api/v1/auth/login", {"login_id": "admin", "password": "secret-Pass-1"}),
    ("POST", "/api/v1/auth/mfa/verify", {"mfa_session_token": _TOKEN, "totp_code": "123456"}),
    ("POST", "/api/v1/auth/passkeys/mfa/options", {"mfa_session_token": _TOKEN}),
    (
        "POST",
        "/api/v1/auth/passkeys/mfa/verify",
        {"mfa_session_token": _TOKEN, "challenge": "c" * 32, "credential": {}},
    ),
    ("POST", "/api/v1/auth/password/reset-request", {"email": "a@example.org"}),
    ("POST", "/api/v1/auth/password/reset", {"token": _TOKEN, "new_password": "x"}),
    ("POST", "/api/v1/auth/password/setup", {"token": _TOKEN, "new_password": "x"}),
    ("POST", "/api/v1/me/password/setup-request", {}),
]


def _refuse_work(monkeypatch) -> None:
    """Any lookup, password check, budget or pending-step read fails the test."""
    boom = AssertionError("nothing may run before the switch")
    monkeypatch.setattr(auth_routes, "resolve_password_login_user", AsyncMock(side_effect=boom))
    for name in ("_check_login_rate_limit", "_pending_user_id", "_reserve_login_attempt"):
        monkeypatch.setattr(auth_routes, name, lambda *a, _b=boom, **k: (_ for _ in ()).throw(_b))
    monkeypatch.setattr(password_routes, "_over_limit", AsyncMock(side_effect=boom))
    monkeypatch.setattr("api.routes.passkeys.increment_counter", AsyncMock(side_effect=boom))


@pytest.mark.parametrize(("method", "path", "body"), REFUSED)
def test_each_password_path_is_refused_before_any_work(
    monkeypatch, manager, switch_off, method, path, body
):
    _refuse_work(monkeypatch)
    client = TestClient(app, raise_server_exceptions=False)
    with structlog.testing.capture_logs() as logs:
        response = client.request(method, path, json=body)
    assert _answer(response) == (403, "AUTH-312")
    assert "Password sign-in is turned off" in response.json()["message"]
    events = [entry["event"] for entry in logs]
    assert events.count("password_login_disabled_refused") == 1
    assert "exception_occurred" not in events


@pytest.mark.parametrize(("method", "path", "body"), REFUSED)
def test_the_password_paths_are_not_refused_by_the_switch_when_it_is_on(
    monkeypatch, manager, method, path, body
):
    set_password_login(monkeypatch, True)
    client = TestClient(app, raise_server_exceptions=False)
    assert _answer(client.request(method, path, json=body))[1] != "AUTH-312"


def test_the_emailed_links_are_refused_by_a_dependency_with_no_database_parameter():
    """The pins on reset-request hold: the switch reads settings only."""
    import inspect

    assert inspect.signature(require_password_login).parameters == {}
    router_deps = [d.dependency for d in password_routes.router.dependencies]
    assert router_deps == [require_password_login]
    setup_request = next(
        r for r in password_routes.me_router.routes if r.path.endswith("/setup-request")
    )
    assert [d.dependency for d in setup_request.dependencies] == [require_password_login]


@pytest.mark.parametrize("path", ["/change", ""])
def test_change_and_remove_from_a_session_stay_available(path):
    """Neither route carries the switch: they need a session, not a password sign-in."""
    route = next(r for r in password_routes.me_router.routes if r.path == f"/me/password{path}")
    assert require_password_login not in [d.dependency for d in route.dependencies]
    assert require_password_login not in [
        d.dependency for d in password_routes.me_router.dependencies
    ]


# --- the sign-in row of a refused password step (#3164) -----------------------------


def test_a_refused_password_step_writes_one_coalesced_anonymous_row(
    monkeypatch, manager, switch_off, sign_in_sink
):
    """Keyed by the typed identifier's hash (nothing is looked up), never a lockout."""
    _refuse_work(monkeypatch)
    client = TestClient(app, raise_server_exceptions=False)
    for login_id in ("Admin", "admin ", "admin"):
        response = client.post(
            "/api/v1/auth/login", json={"login_id": login_id, "password": "secret-Pass-1"}
        )
        assert _answer(response) == (403, "AUTH-312")

    (row,) = sign_in_sink.rows
    assert row.action == SIGN_IN_FAILED_ACTION
    assert row.user_id == sign_in_records.ANONYMOUS_ACTOR
    assert row.new_value_hash == sign_in_records.identifier_hash("admin")
    assert {k: row.user_metadata[k] for k in ("method", "reason", "count")} == {
        "method": "password",
        "reason": "password_login_disabled",
        "count": 3,
    }
    assert "admin" not in repr((row.resource, row.user_metadata, row.user_email)).lower()


def test_a_refused_unencodable_identifier_is_counted_without_a_hash(
    monkeypatch, manager, switch_off, sign_in_sink
):
    """A login id that cannot be hashed counts in the shared anonymous row."""
    _refuse_work(monkeypatch)
    client = TestClient(app, raise_server_exceptions=False)
    response = client.post(
        "/api/v1/auth/login",
        content='{"login_id": "\\ud800", "password": "secret-Pass-1"}',
        headers={"content-type": "application/json"},
    )
    assert _answer(response) == (403, "AUTH-312")
    (row,) = sign_in_sink.rows
    assert (row.user_id, row.new_value_hash) == (sign_in_records.ANONYMOUS_ACTOR, None)
    assert row.user_metadata["reason"] == "password_login_disabled"


@pytest.mark.parametrize(("method", "path", "body"), REFUSED[1:])
def test_the_other_refused_paths_write_no_sign_in_row(
    monkeypatch, manager, switch_off, sign_in_sink, method, path, body
):
    """The second steps carry only a pending token, the links are not sign-ins."""
    _refuse_work(monkeypatch)
    client = TestClient(app, raise_server_exceptions=False)
    assert _answer(client.request(method, path, json=body)) == (403, "AUTH-312")
    assert sign_in_sink.rows == []
    assert sign_in_sink.redis == {}


def test_the_refusal_reason_is_a_closed_export_value():
    assert "password_login_disabled" in sign_in_records.FAILURE_REASONS
    assert (
        "password_login_disabled"
        in audit_envelope.CLOSED_VALUE_KEYS[SIGN_IN_FAILED_ACTION]["reason"]
    )


# --- email sign-up in all three readers ---------------------------------------------


def test_email_signup_routes_404_with_the_switch_off(monkeypatch, manager, switch_off):
    monkeypatch.setattr(config_settings.get_settings(), "enable_email_signup", True)
    client = TestClient(app, raise_server_exceptions=False)
    response = client.post("/api/v1/auth/signup/email/request", json={"email": "a@example.org"})
    assert response.status_code == 404


@pytest.mark.parametrize(("switch", "expected"), [(True, True), (False, False)])
def test_system_info_publishes_the_switch_and_email_signup_follows_it(
    monkeypatch, switch, expected
):
    monkeypatch.setattr(config_settings.get_settings(), "enable_email_signup", True)
    set_policy(monkeypatch, "all")
    set_password_login(monkeypatch, switch)
    features = TestClient(app).get("/api/v1/system/info").json()["features"]
    assert features["password_login"] is expected
    assert features["email_signup"] is expected
    # The requirement has no effect while password sign-in is off.
    assert features["require_mfa_for_password"] is expected


@pytest.mark.asyncio
async def test_the_invitation_preview_offers_no_email_form(monkeypatch, switch_off):
    from services.signup_gate_service import SignupGateService

    monkeypatch.setattr(config_settings.get_settings(), "enable_email_signup", True)
    service = SignupGateService(AsyncMock())
    assert (
        await service.email_signup_available_for_invitation(
            email_restricted=True, plan_blocked=False, owner_role=False, workspace_deleted=False
        )
        is False
    )


@pytest.mark.parametrize("switch", [True, False])
def test_auth_config_publishes_the_switch(monkeypatch, switch):
    set_password_login(monkeypatch, switch)
    body = TestClient(app).get("/api/v1/auth/config").json()
    assert body["password_login_enabled"] is switch


# --- sessions --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("amr", "admitted"),
    [("pwd", False), ("pwd+mfa", False), ("passkey", True), ("oauth", True)],
)
def test_password_sessions_end_and_the_others_stay(monkeypatch, manager, switch_off, amr, admitted):
    no_policy_db(monkeypatch)
    replica, seen = _replica(manager)
    client = TestClient(replica)
    client.cookies.set(SESSION_COOKIE_NAME, manager.create_session(GATED, amr=amr))
    client.get("/probe")
    if admitted:
        assert seen[0]["user"]["user_id"] == "u-gated" and seen[0]["gate"] == "unset"
    else:
        assert seen[0]["user"] == "unset" and seen[0]["gate"] == "reauth"
    assert seen[0]["user_id"] == "u-gated"


@pytest.mark.parametrize(("has_password", "admitted"), [(True, False), (False, True)])
def test_a_session_without_a_recorded_method_is_judged_by_the_account(
    monkeypatch, manager, switch_off, has_password, admitted
):
    fake_db = patch_state(monkeypatch, state(has_password=has_password, has_passkey=True))
    replica, seen = _replica(manager)
    client = TestClient(replica)
    # A session written before the sign-in method was recorded.
    sid = "flat-1"
    manager._redis.store[f"session:{sid}"] = json.dumps(dict(GATED))
    client.cookies.set(SESSION_COOKIE_NAME, sid)
    client.get("/probe")
    assert (seen[0]["gate"] == "unset") is admitted
    assert fake_db.opened == fake_db.closed == 1


def test_a_password_session_answers_auth_313_with_the_reason(monkeypatch, manager, switch_off):
    no_policy_db(monkeypatch)
    client = TestClient(app, raise_server_exceptions=False)
    client.cookies.set(SESSION_COOKIE_NAME, manager.create_session(GATED, amr="pwd"))
    response = client.get("/api/v1/agents")
    assert _answer(response) == (401, "AUTH-313")
    assert "Password sign-in is turned off" in response.json()["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("amr", "expected"), [("pwd", None), ("passkey", "u-gated")])
async def test_the_mcp_cookie_reader_follows_the_switch(
    monkeypatch, manager, switch_off, amr, expected
):
    from mcp_server.auth import _verify_session_cookie

    no_policy_db(monkeypatch)
    sid = manager.create_session(GATED, amr=amr)
    assert await _verify_session_cookie(f"{SESSION_COOKIE_NAME}={sid}".encode()) == expected


# --- security notices ---------------------------------------------------------------

_ACCOUNT_EVENTS = [e for e in SecurityEvent if e is not SecurityEvent.FILE_BLOCKED]


def _render(event: SecurityEvent) -> str:
    _subject, text = render_security_notification(
        event,
        [
            SecurityOccurrence(
                occurred_at="2026-09-30T10:00:00 UTC", ip="192.0.2.1", user_agent="UA"
            )
        ],
        digest=False,
        window_minutes=10,
        profile_page_url="https://app.example/profile",
    )
    return text


@pytest.mark.parametrize("event", _ACCOUNT_EVENTS)
def test_notices_do_not_point_at_forgot_password_while_it_is_off(monkeypatch, event):
    set_password_login(monkeypatch, False)
    text = _render(event)
    assert "Forgot password" not in text
    assert "review your sign-in methods" in text
    assert "ask the administrator of this service" in text


@pytest.mark.parametrize("event", _ACCOUNT_EVENTS)
def test_notices_are_unchanged_with_the_switch_on(monkeypatch, event):
    set_password_login(monkeypatch, True)
    text = _render(event)
    assert 'use "Forgot password?" on the sign-in page to reset your' in text
    assert "administrator of this service" not in text


# --- startup ------------------------------------------------------------------------


def _startup_logs(monkeypatch, counts: PasswordOffCounts | Exception) -> list[dict[str, Any]]:
    import asyncio

    fake_db = FakePolicyDb()
    monkeypatch.setattr(sign_in_policy, "_policy_db", fake_db)
    if isinstance(counts, Exception):
        monkeypatch.setattr(sign_in_policy, "count_password_off", AsyncMock(side_effect=counts))
    else:
        monkeypatch.setattr(sign_in_policy, "count_password_off", AsyncMock(return_value=counts))
    with structlog.testing.capture_logs() as logs:
        asyncio.run(sign_in_policy.log_password_login_at_startup())
    return [entry for entry in logs if entry["event"].startswith("password_login_disabled")]


def test_no_startup_line_with_the_switch_on(monkeypatch):
    set_password_login(monkeypatch, True)
    no_policy_db(monkeypatch)
    assert _startup_logs(monkeypatch, PasswordOffCounts(1, 1, 0)) == []


@pytest.mark.parametrize(
    ("counts", "level"),
    [
        (PasswordOffCounts(3, 2, 1), "warning"),
        (PasswordOffCounts(0, 0, 0), "warning"),
        (PasswordOffCounts(2, 1, 0), "error"),
    ],
)
def test_the_startup_line_counts_and_is_an_error_when_no_admin_can_sign_in(
    monkeypatch, switch_off, counts, level
):
    (line,) = _startup_logs(monkeypatch, counts)
    assert line["event"] == "password_login_disabled"
    assert line["log_level"] == level
    assert line["password_only_accounts"] == counts.password_only
    assert line["system_admins_who_can_sign_in"] == counts.system_admins_who_can_sign_in


def test_a_failed_startup_count_never_raises(monkeypatch, switch_off):
    lines = _startup_logs(monkeypatch, RuntimeError("down"))
    assert [line["event"] for line in lines] == [
        "password_login_disabled_count_failed",
        "password_login_disabled",
    ]


@pytest.mark.asyncio
async def test_the_startup_count_reads_the_database(monkeypatch, db_session):
    from uuid import uuid4

    from models.auth import User, UserOAuthProvider

    set_policy(monkeypatch, "off")
    set_providers(monkeypatch, "google", "github")
    before = await sign_in_policy.count_password_off(db_session)
    users = [
        User(user_id=f"u-{uuid4().hex[:8]}", email=f"{uuid4().hex[:8]}@example.org", **kw)
        for kw in (
            {"password_hash": "h", "role": "admin"},
            {"password_hash": "h", "role": "admin"},
            {"password_hash": "h"},
            {},
        )
    ]
    db_session.add_all(users)
    await db_session.flush()
    db_session.add(UserOAuthProvider(user_id=users[1].user_id, provider="google", oauth_sub="s1"))
    db_session.add(UserOAuthProvider(user_id=users[3].user_id, provider="github", oauth_sub="s2"))
    await db_session.flush()
    after = await sign_in_policy.count_password_off(db_session)
    assert after.password_only - before.password_only == 2
    assert after.system_admins - before.system_admins == 2
    assert after.system_admins_who_can_sign_in - before.system_admins_who_can_sign_in == 1


@pytest.mark.asyncio
async def test_the_startup_count_skips_a_provider_not_configured_here(monkeypatch, db_session):
    """A link to a provider whose client id is unset is no way in: the login page hides it."""
    from uuid import uuid4

    from models.auth import User, UserOAuthProvider

    set_policy(monkeypatch, "off")
    admin = User(
        user_id=f"u-{uuid4().hex[:8]}",
        email=f"{uuid4().hex[:8]}@example.org",
        password_hash="h",
        role="admin",
    )
    db_session.add(admin)
    await db_session.flush()
    db_session.add(UserOAuthProvider(user_id=admin.user_id, provider="github", oauth_sub="s3"))
    await db_session.flush()

    from sqlalchemy import select

    async def usable() -> bool:
        statement = select(sign_in_policy.usable_without_password()).where(
            User.user_id == admin.user_id
        )
        return bool(await db_session.scalar(statement))

    set_providers(monkeypatch, "google", "github")
    assert await usable()
    set_providers(monkeypatch, "google")
    assert not await usable()
    set_providers(monkeypatch)
    assert sign_in_policy.configured_sign_in_providers() == ()
    assert not await usable()
    db_session.add(_passkey_row(admin.user_id))
    await db_session.flush()
    assert await usable()


def _passkey_row(user_id: str):
    from uuid import uuid4

    from models.auth import WebAuthnCredential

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
