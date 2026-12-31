"""Which second step a password sign-in stops at (#3162).

``_second_factor_plan`` replaces the single TOTP condition of
``POST /auth/login``. With no enforcement mode (PR 1) its table has three rows:

| TOTP | Passkey | Outcome                                 | New I/O        |
|------|---------|-----------------------------------------|----------------|
| no   | any     | a full ``pwd`` session, today's body    | none           |
| yes  | no      | pending step, ``mfa_methods=["totp"]``   | one statement  |
| yes  | yes     | pending step, ``["totp", "passkey"]``    | one statement  |

The pending keys and their values are unchanged, and the body of a sign-in
without a step is byte-identical to the one before this change.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pyotp
import pytest

from api.routes import auth as auth_routes
from auth.password import hash_password
from auth.sign_in_policy import SignInPlan
from models.auth import User, WebAuthnCredential
from tests.redis_fake_ops import SessionFakeOps

PASSWORD = "Correct-Horse-1!"
SECRET = pyotp.random_base32()


class FakeRedis(SessionFakeOps):
    def __init__(self) -> None:
        self.store: dict[str, object] = {}
        self.ttls: dict[str, int] = {}

    def get(self, key: str):
        return self.store.get(key)

    def delete(self, *keys: str) -> int:
        return sum(1 for k in keys if self.store.pop(k, None) is not None)

    def setex(self, key: str, ttl: int, value) -> None:
        self.store[key] = value
        self.ttls[key] = ttl

    def incr(self, key: str) -> int:
        self.store[key] = int(self.store.get(key, 0)) + 1  # type: ignore[arg-type]
        return self.store[key]  # type: ignore[return-value]


def _request() -> SimpleNamespace:
    return SimpleNamespace(
        cookies={}, headers={"user-agent": "pytest"}, client=SimpleNamespace(host="198.51.100.9")
    )


def _user(**kw) -> SimpleNamespace:
    base = {
        "id": 1,
        "user_id": "u-plan",
        "email": "person@example.test",
        "name": "Person",
        "role": "user",
        "password_hash": hash_password(PASSWORD),
        "totp_enabled": False,
        "totp_secret": None,
        "mfa_generation": None,
    }
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture
def redis(monkeypatch) -> FakeRedis:
    manager = MagicMock()
    manager._redis = FakeRedis()
    monkeypatch.setattr(auth_routes, "_session_manager", manager)
    return manager._redis


@pytest.fixture
def signed_in(monkeypatch, redis):
    """The side effects of a completed sign-in, stubbed."""
    opened = AsyncMock(return_value="sess-1")
    monkeypatch.setattr(auth_routes, "_open_password_session", opened)
    monkeypatch.setattr(auth_routes, "_record_terms_acceptance", AsyncMock())
    monkeypatch.setattr(auth_routes, "note_browser_sign_in", AsyncMock())
    return opened


def _no_database(monkeypatch) -> None:
    def _refuse():
        raise AssertionError("no database call expected")

    monkeypatch.setattr(auth_routes, "get_db", _refuse)


async def _login(monkeypatch, user, return_to: str | None = None) -> object:
    monkeypatch.setattr(auth_routes, "resolve_password_login_user", AsyncMock(return_value=user))
    body = auth_routes.PasswordLoginRequest(login_id="person@example.test", password=PASSWORD)
    return await auth_routes.password_login(body, _request(), return_to=return_to)


class TestPlan:
    @pytest.mark.asyncio
    async def test_no_totp_needs_no_step_and_no_database(self, monkeypatch):
        _no_database(monkeypatch)
        assert (await auth_routes._second_factor_plan(_user())).methods == []
        # A secret without the switch, or the switch without a secret, is no TOTP.
        assert (await auth_routes._second_factor_plan(_user(totp_secret="enc"))).methods == []
        assert (await auth_routes._second_factor_plan(_user(totp_enabled=True))).methods == []

    @pytest.mark.asyncio
    async def test_totp_and_a_passkey_offer_both(self, db_session, monkeypatch):
        user = User(
            user_id=uuid4().hex,
            email=f"{uuid4().hex}@example.org",
            password_hash="h",
            totp_enabled=True,
            totp_secret="enc",
        )
        db_session.add(user)
        await db_session.commit()

        async def _db():
            yield db_session

        monkeypatch.setattr(auth_routes, "get_db", _db)
        assert (await auth_routes._second_factor_plan(user)).methods == ["totp"]

        db_session.add(
            WebAuthnCredential(
                user_id=user.user_id,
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
        assert (await auth_routes._second_factor_plan(user)).methods == ["totp", "passkey"]

    @pytest.mark.asyncio
    async def test_a_row_gone_meanwhile_still_stops_at_the_step(self, monkeypatch):
        """Fail closed: the TOTP step, which the next request refuses."""
        monkeypatch.setattr(auth_routes, "load_account_state", AsyncMock(return_value=None))

        async def _gen():
            yield MagicMock()

        monkeypatch.setattr(auth_routes, "get_db", _gen)
        user = _user(totp_enabled=True, totp_secret="enc")
        assert (await auth_routes._second_factor_plan(user)).methods == ["totp"]


class TestLoginBody:
    @pytest.mark.asyncio
    async def test_without_a_step_the_body_is_unchanged(self, monkeypatch, redis, signed_in):
        opened = []

        async def _lookup_only():
            opened.append(1)
            yield MagicMock()

        monkeypatch.setattr(auth_routes, "get_db", _lookup_only)
        response = await _login(monkeypatch, _user())

        # The account lookup only: no second-step probe.
        assert opened == [1]

        assert json.loads(response.body) == {
            "success": True,
            "mfa_required": False,
            "mfa_session_token": None,
            "redirect_url": auth_routes._safe_redirect_url(None),
        }
        assert response.body == (
            auth_routes.PasswordLoginResponse(
                success=True, mfa_required=False, redirect_url=auth_routes._safe_redirect_url(None)
            )
            .model_dump_json()
            .encode()
        )
        assert signed_in.await_args.kwargs == {"amr": "pwd", "host_profile": "default"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("return_to", "expected"),
        [
            ("/device?user_code=X", "/device?user_code=X"),
            ("///other.example/x", "http://localhost:3000/workspace/dashboard"),
            ("////other.example", "http://localhost:3000/workspace/dashboard"),
            ("http:other.example", "http://localhost:3000/workspace/dashboard"),
            ("http:/other.example/a", "http://localhost:3000/workspace/dashboard"),
            ("https:///other.example", "http://localhost:3000/workspace/dashboard"),
            ("\x01///other.example", "http://localhost:3000/workspace/dashboard"),
            ("http://[", "http://localhost:3000/workspace/dashboard"),
        ],
    )
    async def test_the_body_names_a_path_or_the_dashboard(
        self, monkeypatch, redis, signed_in, return_to, expected
    ):
        async def _lookup_only():
            yield MagicMock()

        monkeypatch.setattr(auth_routes, "get_db", _lookup_only)
        monkeypatch.setenv("FRONTEND_URL", "http://localhost:3000")
        response = await _login(monkeypatch, _user(), return_to)
        assert json.loads(response.body)["redirect_url"] == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize("methods", [["totp"], ["totp", "passkey"]])
    async def test_the_pending_step_names_its_methods(self, monkeypatch, redis, signed_in, methods):
        monkeypatch.setattr(
            auth_routes, "_second_factor_plan", AsyncMock(return_value=SignInPlan(methods))
        )
        user = _user(totp_enabled=True, totp_secret="enc")
        result = await _login(monkeypatch, user)

        assert isinstance(result, auth_routes.PasswordLoginStep)
        assert result.model_dump() == {
            "success": True,
            "mfa_required": True,
            "mfa_session_token": result.mfa_session_token,
            "redirect_url": None,
            "mfa_methods": methods,
        }
        token = result.mfa_session_token
        # The pending keys and their values are as before.
        assert redis.store[f"mfa_pending:{token}"] == user.user_id
        assert redis.ttls[f"mfa_pending:{token}"] == 300
        assert redis.store[f"mfa_pending_cred:{token}"] == auth_routes.credential_fingerprint(
            user.password_hash, None
        )
        signed_in.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_plan_is_asked_after_the_password_is_checked(
        self, monkeypatch, redis, signed_in
    ):
        plan = AsyncMock(return_value=SignInPlan([]))
        monkeypatch.setattr(auth_routes, "_second_factor_plan", plan)
        monkeypatch.setattr(
            auth_routes, "resolve_password_login_user", AsyncMock(return_value=_user())
        )
        body = auth_routes.PasswordLoginRequest(login_id="person@example.test", password="wrong")
        with pytest.raises(auth_routes.InvalidCredentialsError):
            await auth_routes.password_login(body, _request(), return_to=None)
        plan.assert_not_awaited()


class TestSecondStepMethod:
    @pytest.mark.asyncio
    async def test_the_totp_step_opens_a_pwd_mfa_session(self, monkeypatch, redis, signed_in):
        user = _user(totp_enabled=True, totp_secret="enc")
        monkeypatch.setattr(
            auth_routes, "_second_factor_plan", AsyncMock(return_value=SignInPlan(["totp"]))
        )
        lookup = MagicMock()
        lookup.scalar_one_or_none.return_value = user
        db = MagicMock()
        db.execute = AsyncMock(return_value=lookup)

        async def _db():
            yield db

        monkeypatch.setattr(auth_routes, "get_db", _db)
        monkeypatch.setattr(
            auth_routes, "get_encryptor", lambda: MagicMock(decrypt=lambda _: SECRET)
        )
        step = await _login(monkeypatch, user)
        body = auth_routes.MfaVerifyRequest(
            mfa_session_token=step.mfa_session_token, totp_code=pyotp.TOTP(SECRET).now()
        )
        await auth_routes.mfa_verify(body, _request(), return_to=None)
        assert signed_in.await_args.kwargs == {"amr": "pwd+mfa", "host_profile": "default"}
