"""What ``REQUIRE_MFA_FOR_PASSWORD`` publishes (#3162).

- ``GET /auth/me`` gains ``mfa_enrolment_required``, ``mfa_enforced`` and
  ``mfa_password_removal_allowed``: all false, with no statement, while the
  mode is off. The last needs a session at the gate that was not opened with
  the password alone and a sign-in provider attached (one EXISTS, only then).
- ``GET /system/info`` ``features.require_mfa_for_password``: a boolean, the
  exact mode is not published.
- Startup logs one ``mfa_enforcement_enabled`` line while the mode is on, with
  the count of accounts it covers that have no second step; a failed count is
  logged and startup goes on.

Neither endpoint has a ``response_model``, so each key is asserted here; the
sign-in method itself appears in no response.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from api.routes import auth as auth_routes
from auth import sign_in_policy
from auth.sign_in_policy import (
    AccountState,
    RequestCheck,
    SessionVerdict,
    count_in_scope_without_factor,
    log_enforcement_at_startup,
)
from models.auth import User, UserOAuthProvider, WebAuthnCredential, Workspace
from tests.api.test_system_info import info_with  # noqa: F401  (fixture)
from tests.auth._mfa_policy import set_policy
from utils.exceptions import MemoryCloudException

KEYS = ("mfa_enrolment_required", "mfa_enforced", "mfa_password_removal_allowed")
STATE = AccountState(has_password=True, has_totp=False, role="user", has_passkey=False)


def _db() -> MagicMock:
    db = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=result)
    return db


def _request(verdict: str | None, amr: str, *, in_scope: bool = True) -> SimpleNamespace:
    state = SimpleNamespace()
    if verdict is not None:
        state.mfa_check = RequestCheck(
            verdict=SessionVerdict(verdict, STATE, in_scope),  # type: ignore[arg-type]
            amr=amr,  # type: ignore[arg-type]
            amr_recorded=True,
            admitted=True,
        )
        if verdict != "full":
            state.mfa_gate = verdict
    return SimpleNamespace(state=state)


async def _me(
    monkeypatch, request, amr: str, *, provider: bool = False
) -> tuple[dict[str, Any], AsyncMock]:
    exists = AsyncMock(return_value=provider)
    monkeypatch.setattr(auth_routes, "_has_sign_in_provider", exists)
    monkeypatch.setattr(auth_routes, "linked_user_ids", AsyncMock(return_value=set()))
    user = {"sub": "u-1", "user_id": "u-1", "email": "a@example.test", "role": "user", "amr": amr}
    body = await auth_routes.get_current_user_info(request=request, user=user, db=_db())
    return body, exists


@pytest.mark.asyncio
async def test_all_false_and_no_statement_with_the_mode_off(monkeypatch):
    set_policy(monkeypatch, "off")
    body, exists = await _me(monkeypatch, _request(None, "pwd"), "pwd")
    assert {key: body["user"][key] for key in KEYS} == dict.fromkeys(KEYS, False)
    exists.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("verdict", "amr", "in_scope", "provider", "expected", "probed"),
    [
        # At the gate, opened with a provider, a provider attached.
        ("enrol", "oauth", True, True, (True, True, True), True),
        ("enrol", "passkey", True, True, (True, True, True), True),
        ("enrol", "pwd+mfa", True, True, (True, True, True), True),
        # Without a provider the removal would only answer 409.
        ("enrol", "oauth", True, False, (True, True, False), True),
        # Opened with the password alone: no removal, no statement.
        ("enrol", "pwd", True, True, (True, True, False), False),
        # Full, in scope; full, out of scope.
        ("full", "pwd+mfa", True, True, (False, True, False), False),
        ("full", "pwd", False, True, (False, False, False), False),
    ],
)
async def test_the_keys_with_the_mode_on(
    monkeypatch, verdict, amr, in_scope, provider, expected, probed
):
    set_policy(monkeypatch, "all")
    body, exists = await _me(
        monkeypatch, _request(verdict, amr, in_scope=in_scope), amr, provider=provider
    )
    assert tuple(body["user"][key] for key in KEYS) == expected
    assert exists.await_count == (1 if probed else 0)
    assert "amr" not in json.dumps(body, default=str)


@pytest.mark.asyncio
async def test_a_failed_provider_read_answers_503_and_is_logged(monkeypatch):
    """The one ``/auth/me`` read of its own answers as an unavailable verdict does."""
    import structlog

    set_policy(monkeypatch, "all")
    failing = AsyncMock(side_effect=RuntimeError("db down"))
    monkeypatch.setattr(auth_routes, "linked_user_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(auth_routes, "_has_sign_in_provider", failing)
    user = {"sub": "u-1", "user_id": "u-1", "email": "a@example.test", "amr": "oauth"}
    with structlog.testing.capture_logs() as logs, pytest.raises(MemoryCloudException) as failed:
        await auth_routes.get_current_user_info(
            request=_request("enrol", "oauth"), user=user, db=_db()
        )
    assert (failed.value.status_code, failed.value.error_code) == (503, "AUTH-304")
    assert [e for e in logs if e["event"] == "sign_in_policy_read_failed"] == [
        {
            "event": "sign_in_policy_read_failed",
            "log_level": "error",
            "error_type": "RuntimeError",
        }
    ]


@pytest.mark.asyncio
async def test_a_failed_provider_read_leaves_the_callers_session_usable(db_session, monkeypatch):
    """The probe runs in a SAVEPOINT on the request's session."""
    from sqlalchemy import select, text

    async def _failing(db, user_id):
        await db.execute(text("SELECT 1 / 0"))

    account = User(user_id=uuid4().hex, email=f"{uuid4().hex}@example.org")
    db_session.add(account)
    await db_session.commit()
    monkeypatch.setattr(auth_routes, "_has_sign_in_provider", _failing)
    with pytest.raises(MemoryCloudException):
        await auth_routes._mfa_gate_keys(
            _request("enrol", "oauth"), {"user_id": account.user_id, "amr": "oauth"}, db_session
        )
    again = await db_session.scalar(select(User.user_id).where(User.user_id == account.user_id))
    assert again == account.user_id
    await db_session.rollback()


@pytest.mark.asyncio
async def test_the_provider_probe_reads_the_account_rows(db_session):
    with_provider = User(user_id=uuid4().hex, email=f"{uuid4().hex}@example.org")
    without = User(user_id=uuid4().hex, email=f"{uuid4().hex}@example.org")
    db_session.add_all([with_provider, without])
    db_session.add(
        UserOAuthProvider(user_id=with_provider.user_id, provider="github", oauth_sub=uuid4().hex)
    )
    await db_session.commit()
    assert await auth_routes._has_sign_in_provider(db_session, with_provider.user_id) is True
    assert await auth_routes._has_sign_in_provider(db_session, without.user_id) is False


# --- /system/info ------------------------------------------------------------------


@pytest.mark.parametrize(("mode", "expected"), [("off", False), ("admins", True), ("all", True)])
def test_system_info_publishes_a_boolean_only(info_with, mode, expected):  # noqa: F811
    features = info_with(require_mfa_for_password=mode).json()["features"]
    assert features["require_mfa_for_password"] is expected
    assert mode not in json.dumps(features) or mode == "off"


# --- startup -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_line_and_no_read_with_the_mode_off(monkeypatch):
    set_policy(monkeypatch, "off")
    log = MagicMock()
    monkeypatch.setattr(sign_in_policy, "logger", log)
    monkeypatch.setattr(
        sign_in_policy, "_policy_db", MagicMock(side_effect=AssertionError("no read"))
    )
    await log_enforcement_at_startup()
    log.info.assert_not_called()


@pytest.mark.asyncio
async def test_one_line_with_the_mode_and_the_count(monkeypatch):
    set_policy(monkeypatch, "admins")
    log = MagicMock()
    monkeypatch.setattr(sign_in_policy, "logger", log)
    monkeypatch.setattr(sign_in_policy, "count_in_scope_without_factor", AsyncMock(return_value=3))
    monkeypatch.setattr(sign_in_policy, "_policy_db", lambda: _AsyncNull())
    await log_enforcement_at_startup()
    log.info.assert_called_once_with(
        "mfa_enforcement_enabled", mode="admins", in_scope_without_second_step=3
    )


@pytest.mark.asyncio
async def test_a_failed_count_is_logged_and_startup_goes_on(monkeypatch):
    set_policy(monkeypatch, "all")
    log = MagicMock()
    monkeypatch.setattr(sign_in_policy, "logger", log)
    monkeypatch.setattr(
        sign_in_policy,
        "count_in_scope_without_factor",
        AsyncMock(side_effect=RuntimeError("db down")),
    )
    monkeypatch.setattr(sign_in_policy, "_policy_db", lambda: _AsyncNull())
    await log_enforcement_at_startup()
    log.error.assert_called_once()
    log.info.assert_called_once_with(
        "mfa_enforcement_enabled", mode="all", in_scope_without_second_step=None
    )


class _AsyncNull:
    async def __aenter__(self) -> object:
        return object()

    async def __aexit__(self, *_exc: object) -> None:
        return None


@pytest.mark.asyncio
async def test_the_count_follows_the_scope(db_session, monkeypatch):
    set_policy(monkeypatch, "admins")
    before_all = await count_in_scope_without_factor(db_session, "all")
    before_admins = await count_in_scope_without_factor(db_session, "admins")

    def _user(**kw) -> User:
        return User(user_id=uuid4().hex, email=f"{uuid4().hex}@example.org", **kw)

    plain = _user(password_hash="h")
    owner = _user(password_hash="h")
    admin = _user(password_hash="h", role="admin")
    with_totp = _user(password_hash="h", role="admin", totp_enabled=True, totp_secret="enc")
    with_passkey = _user(password_hash="h", role="admin")
    no_password = _user(role="admin")
    db_session.add_all([plain, owner, admin, with_totp, with_passkey, no_password])
    await db_session.flush()
    db_session.add(Workspace(name="ws", owner_user_id=owner.user_id))
    db_session.add(
        WebAuthnCredential(
            user_id=with_passkey.user_id,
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

    assert await count_in_scope_without_factor(db_session, "all") == before_all + 3
    assert await count_in_scope_without_factor(db_session, "admins") == before_admins + 2
    assert await count_in_scope_without_factor(db_session, "off") == 0
